"""Unit and integration tests for Home Assistant update compatibility guard."""

import asyncio
import copy
import hashlib
import io
import logging
import math
import os
import tempfile
import uuid
from collections.abc import AsyncGenerator
from contextlib import nullcontext, suppress
from datetime import timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import orjson
import pytest
from homeassistant import data_entry_flow
from homeassistant.components.blueprint import importer, models
from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
from homeassistant.components.device_automation.exceptions import (
    EntityNotFound,
    InvalidDeviceAutomationConfig,
)
from homeassistant.const import CONF_VARIABLES, __version__
from homeassistant.core import CoreState
from homeassistant.exceptions import HomeAssistantError, TemplateError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import frame
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.template import Template, TemplateEnvironment
from homeassistant.util import yaml as yaml_util
from homeassistant.util.yaml.objects import Input

from custom_components.blueprints_updater import (
    async_setup_entry,
    async_unload_entry,
)
from custom_components.blueprints_updater.blueprint_validation import (
    SyntheticDummyEntry,
    SyntheticDummyValues,
    _derive_value_for_path,
    _resolve_config_path,
    _wrap_action_target_blocks,
    detect_unsupported_yaml_constructs,
    extract_synthetic_dummy_values,
    get_blueprint_schema,
    hash_content,
    is_dummy_validation_error,
    is_invalid_for_input_default,
    is_synthetic_identifier,
    modernize_legacy_blueprint_yaml,
    normalize_config_path,
    read_and_diff,
)
from custom_components.blueprints_updater.const import (
    BLUEPRINTS_DATA_DIR,
    CONF_CHECK_COMPATIBILITY,
    DOMAIN,
    STORAGE_KEY_LAST_HA_VERSION,
    STORAGE_KEY_LAST_INTEGRATION_VERSION,
    UNKNOWN_VERSION,
    FunctionalDomain,
    IncompatibilitySeverity,
    IntegrationService,
    PinReason,
    RepairForkAction,
    RepairIncompatibleAction,
    RepairIssueType,
)
from custom_components.blueprints_updater.coordinator import (
    BlueprintUpdateCoordinator,
    CompatibilityReport,
    ValidationDiagnostics,
    capture_structural_validation_diagnostics,
    diff_structural_configs,
    format_validation_error,
)
from custom_components.blueprints_updater.file_store import (
    BlueprintFileStore,
    FileRevisionMismatchError,
    FileRevisionPrecondition,
)
from custom_components.blueprints_updater.ha_compat import httpx, vol
from custom_components.blueprints_updater.providers import _strip_yaml_extension
from custom_components.blueprints_updater.repairs import (
    IncompatibleBlueprintRepairFlow,
    async_create_fix_flow,
)
from custom_components.blueprints_updater.utils import (
    get_ha_version,
    stringify_keys,
)

from .ha_test_harness import async_test_home_assistant
from .real_world_blueprints import (
    RECORD_ENV,
    get_blueprint_content,
    get_snapshot,
    record_mode_enabled,
    update_snapshot,
)


@pytest.fixture
def hass(_mock_hass):
    """Fixture providing mocked Home Assistant instance."""
    _mock_hass.config.version = "2024.12.0"
    return _mock_hass


@pytest.fixture
def coordinator(hass, monkeypatch) -> BlueprintUpdateCoordinator:
    """Fixture for BlueprintUpdateCoordinator."""
    entry = MagicMock()
    entry.options = MappingProxyType({CONF_CHECK_COMPATIBILITY: True})
    entry.data = {}
    entry.entry_id = "test_entry_id"
    coord = BlueprintUpdateCoordinator(
        hass,
        entry,
        timedelta(hours=24),
    )

    def _mock_set_data(data: dict) -> None:
        coord.data = data

    monkeypatch.setattr(coord, "async_set_updated_data", MagicMock(side_effect=_mock_set_data))
    monkeypatch.setattr(coord, "async_update_listeners", MagicMock())
    monkeypatch.setattr(coord, "async_request_refresh", AsyncMock())
    monkeypatch.setattr(coord, "async_reconcile_reload_services", AsyncMock())
    coord.setup_complete = True
    coord.last_update_success = True
    monkeypatch.setattr(coord, "_filter_existing_metadata", lambda root, meta: meta)
    monkeypatch.setattr(coord, "_is_safe_path", MagicMock(return_value=True))
    monkeypatch.setattr(coord, "_is_safe_url", AsyncMock(return_value=True))
    hass.data = {DOMAIN: {"coordinators": {entry.entry_id: coord}}}
    return coord


async def test_template_action_alias_conflict_is_a_blueprint_validation_error(
    real_world_coordinator, tmp_path, monkeypatch
):
    """Core versions that normalize action report duplicates per blueprint."""
    template = (
        "blueprint:\n  name: Test\n  domain: template\n"
        "triggers:\n  - trigger: event\n    event_type: example\n"
        "action: []\nsensor:\n  - name: Example\n    state: '{{ 1 }}'\n"
    )
    normalized = get_blueprint_schema("template")(yaml_util.parse_yaml(template))
    assert isinstance(normalized, dict)
    if "action" in normalized:
        pytest.skip("This Core template schema does not normalize the action alias")
    assert normalized["actions"] == []

    root = tmp_path / "blueprints" / "template"
    root.mkdir(parents=True)
    (root / "a_conflict.yaml").write_text(template + "actions: []\n", encoding="utf-8")
    (root / "b_legacy.yaml").write_text(template, encoding="utf-8")
    coordinator = real_world_coordinator
    monkeypatch.setattr(coordinator.hass.config, "config_dir", str(tmp_path))
    validate = coordinator.async_validate_local_blueprint_compatibility
    reports = {}

    async def collect(relative, path, content):
        """Retain real per-blueprint reports as the scan progresses."""
        report = await validate(relative, path, content)
        reports[relative] = report
        return report

    monkeypatch.setattr(coordinator, "async_validate_local_blueprint_compatibility", collect)
    monkeypatch.setattr(coordinator, "_async_create_incompatibility_issue", MagicMock())
    await coordinator.async_run_post_update_compatibility_guard(force=True)
    conflict = reports["template/a_conflict.yaml"]
    assert conflict.severity == IncompatibilitySeverity.BREAKING
    assert any("Cannot specify both 'action' and 'actions'" in err for err in conflict.errors)
    assert not reports["template/b_legacy.yaml"].errors


async def test_version_comparison_and_state_storage(coordinator, hass):
    """Test Home Assistant version tracking and update detection."""
    # First boot: last_ha_version is None (triggers check on initial install)
    coordinator._last_ha_version = None
    assert await coordinator.async_check_ha_version_update() is True
    assert coordinator._last_ha_version is None

    # Version is saved on clean completion
    await coordinator.async_save_ha_version("2024.12.0")
    assert coordinator._last_ha_version == "2024.12.0"

    # Same version: no update
    assert await coordinator.async_check_ha_version_update() is False

    # Force: returns True
    assert await coordinator.async_check_ha_version_update(force=True) is True

    # Version upgraded
    hass.config.version = "2025.1.0"
    assert await coordinator.async_check_ha_version_update() is True

    # Save version
    await coordinator.async_save_ha_version("2025.1.0")
    assert coordinator._last_ha_version == "2025.1.0"
    assert await coordinator.async_check_ha_version_update() is False

    # Assert persisted storage payload and metadata preservation
    coordinator._store.async_save.assert_awaited()
    save_payload = coordinator._store.async_save.call_args[0][0]
    assert save_payload[STORAGE_KEY_LAST_HA_VERSION] == "2025.1.0"
    assert "compatibility_stamp_evidence" not in save_payload
    assert coordinator._version_evidence is None

    coordinator._persisted_metadata = {
        "automation/test.yaml": {"remote_hash": "abc1234", "pinned": True}
    }
    await coordinator.async_save_ha_version("2025.2.0")
    save_payload_with_meta = coordinator._store.async_save.call_args[0][0]
    assert save_payload_with_meta[STORAGE_KEY_LAST_HA_VERSION] == "2025.2.0"
    assert "automation/test.yaml" in save_payload_with_meta["metadata"]
    assert save_payload_with_meta["metadata"]["automation/test.yaml"]["remote_hash"] == "abc1234"
    assert save_payload_with_meta["metadata"]["automation/test.yaml"]["pinned"] is True

    # Verify failure resilience when async_save raises: an unconfirmed
    # write accepts no stamp at all, in memory or persisted.
    coordinator._store.async_save.side_effect = OSError("Disk write failed")
    prev_persisted_ver = coordinator._persisted_last_ha_version
    assert await coordinator.async_save_ha_version("2025.3.0") is False
    assert coordinator._last_ha_version == "2025.2.0"
    assert coordinator._persisted_last_ha_version == prev_persisted_ver

    # Verify recovery once storage succeeds again
    coordinator._store.async_save.side_effect = None
    await coordinator.async_save_ha_version("2025.3.0")
    recovered_payload = coordinator._store.async_save.call_args[0][0]
    assert recovered_payload[STORAGE_KEY_LAST_HA_VERSION] == "2025.3.0"
    assert coordinator._persisted_last_ha_version == "2025.3.0"


async def test_local_blueprint_discovery(coordinator, hass):
    """Test discovering local blueprints with and without source_url across domains."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        hass.config.path.side_effect = lambda *args: os.path.join(tmp_dir, *args[1:])

        # Setup automation blueprint with source_url
        auto_dir = os.path.join(tmp_dir, "automation", "test_author")
        os.makedirs(auto_dir, exist_ok=True)
        auto_file = os.path.join(auto_dir, "auto.yaml")
        with open(auto_file, "w", encoding="utf-8") as f:
            f.write(
                "blueprint:\n"
                "  name: Auto Blueprint\n"
                "  domain: automation\n"
                "  source_url: https://github.com/author/repo/blob/main/auto.yaml\n"
            )

        # Setup local custom script blueprint without source_url
        script_dir = os.path.join(tmp_dir, "script", "local_custom")
        os.makedirs(script_dir, exist_ok=True)
        script_file = os.path.join(script_dir, "custom_script.yaml")
        with open(script_file, "w", encoding="utf-8") as f:
            f.write("blueprint:\n  name: Custom Script\n  domain: script\n")

        # Discover blueprints
        blueprints = await coordinator.async_scan_all_local_blueprint_files()

        assert auto_file in blueprints
        assert blueprints[auto_file]["name"] == "Auto Blueprint"
        assert (
            blueprints[auto_file]["source_url"]
            == "https://github.com/author/repo/blob/main/auto.yaml"
        )
        assert blueprints[auto_file]["domain"] == FunctionalDomain.AUTOMATION

        assert script_file in blueprints
        assert blueprints[script_file]["name"] == "Custom Script"
        assert blueprints[script_file]["source_url"] == ""
        assert blueprints[script_file]["domain"] == FunctionalDomain.SCRIPT


def _assert_modernization_substitutions(
    modernized: str,
    *,
    expected_absent: tuple[str, ...],
    expected_present: tuple[str, ...],
) -> None:
    """Assert expected modernization substitutions are present and obsolete syntax is absent.

    Args:
        modernized: The modernized YAML string.
        expected_absent: Strings that must not appear in the modernized output.
        expected_present: Strings that must appear in the modernized output.

    """
    for item in expected_absent:
        assert item not in modernized
    for item in expected_present:
        assert item in modernized


def test_legacy_blueprint_modernization_engine() -> None:
    """Test modernization engine transformations."""
    legacy_content = (
        "blueprint:\n"
        "  name: Legacy Blueprint\n"
        "  domain: automation\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: sensor.temp\n"
        "  - platform: custom_integration_trigger\n"
        "    event_data: test\n"
        "action:\n"
        "  - service: light.turn_on\n"
        "    entity_id: light.living_room\n"
        "    data_template:\n"
        '      brightness: "{{ math.floor(2.55) | float }}"\n'
        "  - service_template: light.turn_off\n"
        "    entity_id: light.kitchen\n"
    )

    modernized = modernize_legacy_blueprint_yaml(
        legacy_content,
        FunctionalDomain.AUTOMATION,
        dynamic_replacements={"legacy_param": "modern_param"},
    )

    _assert_modernization_substitutions(
        modernized,
        expected_absent=(
            "service:",
            "service_template:",
            "data_template:",
            "round(",
        ),
        expected_present=(
            "action: light.turn_on",
            "action: light.turn_off",
            "data:",
            "trigger: state",
            "math.floor(2.55) | float(0)",
            "target:",
            "entity_id: light.living_room",
        ),
    )


def test_legacy_blueprint_modernization_list_target() -> None:
    """Test list of entity IDs target wrapping during blueprint modernization."""
    list_target_content = (
        "blueprint:\n"
        "  name: List Target BP\n"
        "  domain: automation\n"
        "  input:\n"
        "    service:\n"
        "      name: Service\n"
        "action:\n"
        "  - service: light.turn_on\n"
        "    entity_id:\n"
        "      - light.living_room\n"
        "      - light.kitchen\n"
        "    data:\n"
        '      brightness: "{{ math.floor(math.ceil(1.5)) }}"\n'
        "  - action: choose\n"
        "    choose:\n"
        "      - conditions:\n"
        "          - condition: state\n"
        "            entity_id: light.test\n"
        "            state: 'on'\n"
        "        sequence:\n"
        "          - delay: 5\n"
    )
    modernized_list = modernize_legacy_blueprint_yaml(
        list_target_content, FunctionalDomain.AUTOMATION
    )
    # Verify input service: is NOT renamed inside blueprint section
    assert "    service:\n" in modernized_list
    # A caller can supply the math object used by both calls.
    assert 'brightness: "{{ math.floor(math.ceil(1.5)) }}"' in modernized_list
    # Verify list target was wrapped under target: without breaking syntax
    assert "target:\n" in modernized_list
    assert "- light.living_room" in modernized_list
    assert "- light.kitchen" in modernized_list
    # Verify conditions inside choose are not wrapped
    assert "condition: state\n            entity_id: light.test" in modernized_list
    # Verify valid YAML parsing
    parsed = yaml_util.parse_yaml(modernized_list)
    assert isinstance(parsed, dict)
    action_item = parsed["action"][0]
    assert "target" in action_item
    assert action_item["target"]["entity_id"] == ["light.living_room", "light.kitchen"]


async def test_async_generate_modernized_candidate(coordinator, monkeypatch):
    """Test candidate generation and validation gating."""
    rel_path = "automation/test.yaml"
    full_path = "/config/blueprints/automation/test.yaml"
    content = (
        "blueprint:\n  name: Test\n  domain: automation\naction:\n  - service: light.turn_on\n"
    )

    # Case 1: Valid modernized candidate passes validation
    report_mock = CompatibilityReport(severity=None)
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(return_value=report_mock),
    )

    result = await coordinator.async_generate_modernized_candidate(
        rel_path, full_path, content, FunctionalDomain.AUTOMATION
    )
    assert result is not None
    modernized_content, diff_text = result
    assert "action: light.turn_on" in modernized_content
    assert "-  - service: light.turn_on" in diff_text
    assert "+  - action: light.turn_on" in diff_text

    # Case 2: Candidate fails validation with breaking errors -> rejected (None)
    broken_report = CompatibilityReport(
        severity=IncompatibilitySeverity.BREAKING, errors=["Fatal schema violation"]
    )
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(return_value=broken_report),
    )

    result_broken = await coordinator.async_generate_modernized_candidate(
        rel_path, full_path, content, FunctionalDomain.AUTOMATION
    )
    assert result_broken is None

    # Case 3: Content unchanged -> returns None
    unchanged_content = "blueprint:\n  name: Modern\n  domain: automation\n"
    result_unchanged = await coordinator.async_generate_modernized_candidate(
        rel_path, full_path, unchanged_content, FunctionalDomain.AUTOMATION
    )
    assert result_unchanged is None


async def test_async_generate_modernized_candidate_runs_modernize_in_executor(
    coordinator, monkeypatch
):
    """CPU-bound modernization is dispatched to the executor, not the loop."""
    content = (
        "blueprint:\n  name: Test\n  domain: automation\naction:\n  - service: light.turn_on\n"
    )
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(return_value=CompatibilityReport(severity=None)),
    )

    dispatched = False

    async def _recording_executor(target, *args, **kwargs):
        """Record executor dispatches, then run the target inline."""
        nonlocal dispatched
        dispatched |= target is modernize_legacy_blueprint_yaml
        return target(*args, **kwargs)

    monkeypatch.setattr(coordinator.hass, "async_add_executor_job", _recording_executor)

    result = await coordinator.async_generate_modernized_candidate(
        "automation/test.yaml",
        "/config/blueprints/automation/test.yaml",
        content,
        FunctionalDomain.AUTOMATION,
    )

    assert result is not None
    assert dispatched


async def test_candidate_with_definite_variables_binding_is_accepted(coordinator, monkeypatch):
    """A payload bound by top-level ``variables:`` survives candidate validation.

    The modernizer keeps ``{{ math.pi }}`` when the blueprint itself binds
    ``math``; the compatibility pass must honor that definite, run-time
    binding instead of reporting the payload with an empty scope. The
    same reference in a trigger (attach-time) field stays unbound.

    Assertions run at the template-validation level (plus candidate
    generation with the version-sensitive domain baseline mocked out,
    as in the neighboring candidate tests): intermediate Core versions
    reject ``data:`` templates in baseline domain validation for
    reasons unrelated to the binding logic under test.
    """
    rel_path = "automation/test.yaml"
    full_path = "/config/blueprints/automation/test.yaml"
    content = (
        "blueprint:\n  name: Test\n  domain: automation\n"
        "  source_url: https://example.com/bp.yaml\n"
        "variables:\n  math:\n    pi: 9\n"
        "trigger:\n  - trigger: time\n    at: '10:00:00'\n"
        "action:\n  - service: light.turn_on\n"
        "    data:\n      note: 'pi is {{ math.pi }}'\n"
    )

    monkeypatch.setattr(coordinator, "_async_run_baseline_validation", AsyncMock())
    candidate = await coordinator.async_generate_modernized_candidate(
        rel_path, full_path, content, FunctionalDomain.AUTOMATION
    )
    assert candidate is not None
    modernized_content, _diff_text = candidate
    assert "action: light.turn_on" in modernized_content
    assert "pi is {{ math.pi }}" in modernized_content

    # The real template pass accepts the bound payload in the action
    # field and still reports the same reference in a trigger field,
    # where run-time ``variables:`` are not yet bound.
    assert (
        await coordinator._async_validate_templates_with_fresh_fallback(
            yaml_util.parse_yaml(modernized_content)
        )
        is None
    )

    trigger_content = (
        "blueprint:\n  name: Test\n  domain: automation\n"
        "  source_url: https://example.com/bp.yaml\n"
        "variables:\n  math:\n    pi: 9\n"
        "trigger:\n  - trigger: template\n"
        "    value_template: '{{ math.pi > 3 }}'\n"
        "action:\n  - action: light.turn_on\n"
    )
    trigger_error = await coordinator._async_validate_templates_with_fresh_fallback(
        yaml_util.parse_yaml(trigger_content)
    )
    assert trigger_error is not None
    assert "'math' is not available" in trigger_error[1]

    unbound = trigger_content.replace("action: light.turn_on", "service: light.turn_on").replace(
        "math.pi > 3", "math"
    )
    rewritten = modernize_legacy_blueprint_yaml(unbound)
    assert "action: light.turn_on" in rewritten
    assert "{{ math }}" in rewritten
    assert (
        await coordinator.async_generate_modernized_candidate(
            rel_path, full_path, unbound, FunctionalDomain.AUTOMATION
        )
        is None
    )

    binding = {"variables": {"math": {"pi": 9}, "later": "{{ math.pi }}"}}
    event = {"event": "example", "event_data": {"value": "{{ math.pi }}"}}
    validate = coordinator._async_validate_templates_with_fresh_fallback
    assert await validate({"actions": [binding, event]}) is None
    assert await validate({"actions": binding}) is None
    repeat = {"repeat": {"count": 1, "sequence": [binding, event]}}
    assert await validate({"actions": repeat}) is None
    assert await validate({"actions": {"if": [], "then": [binding], "else": [event]}}) is not None
    branch = {"sequence": [binding, event]}
    assert await validate({"actions": [{"parallel": [branch]}]}) is None
    assert await validate({"actions": [{"parallel": [[binding, event]]}]}) is None
    assert await validate({"actions": [{"parallel": [[binding], [event]]}]}) is not None
    assert await validate({"actions": [{"parallel": [branch, {"sequence": [event]}]}]}) is not None
    for possible in (
        {"parallel": [branch]},
        {"if": [], "then": [binding]},
        {**binding, "enabled": False},
        {"event": "example", "event_data": {"items": [binding]}},
    ):
        error = await validate({"actions": [possible, event]})
        assert error is not None
        assert "'math' is not available" in error[1]


async def test_compatibility_inspection_and_urls(coordinator):
    """Test compatibility inspection and multi-link URL resolution."""
    rel_path = "automation/test.yaml"
    full_path = "/config/blueprints/automation/test.yaml"

    # Test broken YAML
    broken_content = "blueprint: [unclosed mapping"
    report_broken = await coordinator.async_validate_local_blueprint_compatibility(
        rel_path, full_path, broken_content
    )
    assert report_broken.severity == IncompatibilitySeverity.BREAKING
    assert any("Invalid YAML" in e for e in report_broken.errors)

    # Test URL resolution
    test_report = CompatibilityReport(
        errors=["Service keyword removed"],
        renamed_keys={"service": "action"},
    )
    primary, author, docs = coordinator._resolve_learn_more_url(
        "https://github.com/home-assistant/blueprints/blob/main/test.yaml",
        test_report,
        "2025.1.0",
    )
    assert author == "https://github.com/home-assistant/blueprints/issues"
    assert docs == "https://www.home-assistant.io/blog/2024/08/07/release-20248/"
    assert primary == docs

    # GitHub with owner named "gist"
    _, author_gh_gist_owner, _ = coordinator._resolve_learn_more_url(
        "https://github.com/gist/my_repo/blob/main/test.yaml",
        test_report,
        "2025.1.0",
    )
    assert author_gh_gist_owner == "https://github.com/gist/my_repo/issues"

    # Community forum URL
    _primary_forum, author_forum, _ = coordinator._resolve_learn_more_url(
        "https://community.home-assistant.io/t/awesome-blueprint/12345",
        test_report,
        "2025.1.0",
    )
    assert author_forum == "https://community.home-assistant.io/t/12345"

    # Gist URL (gist.github.com)
    _primary_gist, author_gist, _ = coordinator._resolve_learn_more_url(
        "https://gist.github.com/test_author/1234567890abcdef",
        test_report,
        "2025.1.0",
    )
    assert author_gist == "https://gist.github.com/1234567890abcdef#comments"

    # Raw Gist URL (gist.githubusercontent.com)
    _primary_gist_raw, author_gist_raw, _ = coordinator._resolve_learn_more_url(
        "https://gist.githubusercontent.com/test_author/1234567890abcdef/raw/blueprint.yaml",
        test_report,
        "2025.1.0",
    )
    assert author_gist_raw == "https://gist.github.com/1234567890abcdef#comments"

    # GitLab with /-/raw/
    _primary_gl, author_gl, _ = coordinator._resolve_learn_more_url(
        "https://gitlab.com/test_author/test_repo/-/raw/main/blueprint.yaml",
        test_report,
        "2025.1.0",
    )
    assert author_gl == "https://gitlab.com/test_author/test_repo/-/issues"

    # GitLab with /-/snippets/
    _primary_gl_snippet, author_gl_snippet, _ = coordinator._resolve_learn_more_url(
        "https://gitlab.com/-/snippets/12345/raw/main/blueprint.yaml",
        test_report,
        "2025.1.0",
    )
    assert author_gl_snippet == "https://gitlab.com/-/snippets/12345"

    # GitLab with plain /snippets/
    _primary_gl_snippet_plain, author_gl_snippet_plain, _ = coordinator._resolve_learn_more_url(
        "https://gitlab.com/snippets/54321",
        test_report,
        "2025.1.0",
    )
    assert author_gl_snippet_plain == "https://gitlab.com/-/snippets/54321"

    # GitLab without /-/
    _primary_gl_no_dash, author_gl_no_dash, _ = coordinator._resolve_learn_more_url(
        "https://gitlab.com/test_author/test_repo/raw/main/blueprint.yaml",
        test_report,
        "2025.1.0",
    )
    assert author_gl_no_dash == "https://gitlab.com/test_author/test_repo/-/issues"

    # GitLab nested groups with /-/
    _, author_gl_nested, _ = coordinator._resolve_learn_more_url(
        "https://gitlab.com/org/group/subgroup/test_repo/-/raw/main/blueprint.yaml",
        test_report,
        "2025.1.0",
    )
    assert author_gl_nested == "https://gitlab.com/org/group/subgroup/test_repo/-/issues"

    # GitLab nested groups without /-/
    _, author_gl_nested_no_dash, _ = coordinator._resolve_learn_more_url(
        "https://gitlab.com/org/group/subgroup/test_repo/raw/main/blueprint.yaml",
        test_report,
        "2025.1.0",
    )
    assert author_gl_nested_no_dash == "https://gitlab.com/org/group/subgroup/test_repo/-/issues"

    # GitLab nested groups with route-named subgroup without /-/
    _, author_gl_route_subgroup, _ = coordinator._resolve_learn_more_url(
        "https://gitlab.com/org/raw/subgroup/test_repo/raw/main/blueprint.yaml",
        test_report,
        "2025.1.0",
    )
    assert author_gl_route_subgroup == "https://gitlab.com/org/raw/subgroup/test_repo/-/issues"

    # GitLab without /-/ with route-named branch
    _, author_gl_branch_route_marker, _ = coordinator._resolve_learn_more_url(
        "https://gitlab.com/test_author/test_repo/raw/tree/blueprint.yaml",
        test_report,
        "2025.1.0",
    )
    assert author_gl_branch_route_marker == "https://gitlab.com/test_author/test_repo/-/issues"

    # GitLab without /-/ with route-named file-path segment
    _, author_gl_filepath_route_marker, _ = coordinator._resolve_learn_more_url(
        "https://gitlab.com/test_author/test_repo/raw/main/raw/blueprint.yaml",
        test_report,
        "2025.1.0",
    )
    assert author_gl_filepath_route_marker == "https://gitlab.com/test_author/test_repo/-/issues"

    # GitLab nested group snippet
    _, author_gl_nested_snippet, _ = coordinator._resolve_learn_more_url(
        "https://gitlab.com/org/group/subgroup/test_repo/-/snippets/67890/raw",
        test_report,
        "2025.1.0",
    )
    assert (
        author_gl_nested_snippet
        == "https://gitlab.com/org/group/subgroup/test_repo/-/snippets/67890"
    )

    # GitLab malformed snippet without ID
    _, author_gl_bad_snippet, _ = coordinator._resolve_learn_more_url(
        "https://gitlab.com/-/snippets",
        test_report,
        "2025.1.0",
    )
    assert author_gl_bad_snippet == "https://gitlab.com/-/snippets"

    # GitLab project with user/group named snippets
    _, author_gl_snippets_owner, _ = coordinator._resolve_learn_more_url(
        "https://gitlab.com/snippets/my_repo/-/raw/main/blueprint.yaml",
        test_report,
        "2025.1.0",
    )
    assert author_gl_snippets_owner == "https://gitlab.com/snippets/my_repo/-/issues"

    # GitLab project with subgroup named snippets
    _, author_gl_snippets_subgroup, _ = coordinator._resolve_learn_more_url(
        "https://gitlab.com/my_org/snippets/my_repo/-/raw/main/blueprint.yaml",
        test_report,
        "2025.1.0",
    )
    assert author_gl_snippets_subgroup == "https://gitlab.com/my_org/snippets/my_repo/-/issues"

    # Codeberg
    _primary_cb, author_cb, _ = coordinator._resolve_learn_more_url(
        "https://codeberg.org/test_author/test_repo/raw/branch/main/blueprint.yaml",
        test_report,
        "2025.1.0",
    )
    assert author_cb == "https://codeberg.org/test_author/test_repo/issues"

    # Bitbucket (repository root)
    _primary_bb, author_bb, _ = coordinator._resolve_learn_more_url(
        "https://bitbucket.org/test_workspace/test_repo/raw/main/blueprint.yaml",
        test_report,
        "2025.1.0",
    )
    assert author_bb == "https://bitbucket.org/test_workspace/test_repo"


async def test_auto_pin_and_auto_unpin_state_machine(coordinator, monkeypatch):
    """Test auto-pinning on fix and auto-unpinning on compatible author release."""
    path = "/config/blueprints/automation/motion.yaml"
    rel_path = "automation/motion.yaml"

    coordinator.data = {
        path: {
            "relative_path": rel_path,
            "local_hash": "local_patched_hash",
            "remote_hash": "upstream_broken_hash",
            "pinned": True,
            "upstream_incompatible_hash": "upstream_broken_hash",
        }
    }
    coordinator._persisted_metadata = {
        rel_path: {
            "pinned": True,
            "upstream_incompatible_hash": "upstream_broken_hash",
        }
    }

    # 1. While remote hash matches upstream_incompatible_hash, update is suppressed
    prev_data = coordinator.data[path]
    info = {"local_hash": "local_patched_hash", "relative_path": rel_path}
    is_updatable, _, _, _ = coordinator._apply_ghost_update_detection(path, info, prev_data)
    assert is_updatable is False

    # 2. Author pushes a new commit! Remote hash changes
    new_remote_content = (
        "blueprint:\n"
        "  name: Motion\n"
        "  domain: automation\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: binary_sensor.motion\n"
        "action:\n"
        "  - action: light.turn_on\n"
        "    target:\n"
        "      entity_id: light.living_room\n"
    )

    # Case A: Author's new commit is STILL broken
    broken_report = CompatibilityReport(
        severity=IncompatibilitySeverity.BREAKING, errors=["Still broken"]
    )
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(return_value=broken_report),
    )

    await coordinator._process_blueprint_content(
        path,
        coordinator.data[path],
        new_remote_content,
        "https://github.com/author/motion.yaml",
        [],
        set(),
    )
    # Stays pinned
    assert coordinator._persisted_metadata[rel_path]["pinned"] is True
    assert (
        coordinator._persisted_metadata[rel_path]["upstream_incompatible_hash"]
        != "upstream_broken_hash"
    )

    # Case A2: Author's new commit has DEPRECATION severity (still incompatible)
    depr_report = CompatibilityReport(
        severity=IncompatibilitySeverity.DEPRECATION, warnings=["Deprecated service syntax"]
    )
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(return_value=depr_report),
    )
    unpin_spy = AsyncMock(side_effect=coordinator.async_unpin_blueprint)
    monkeypatch.setattr(coordinator, "async_unpin_blueprint", unpin_spy)

    depr_remote_content = (
        "blueprint:\n"
        "  name: Motion Deprecated\n"
        "  domain: automation\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: binary_sensor.motion\n"
        "action:\n"
        "  - service: light.turn_on\n"
        "    target:\n"
        "      entity_id: light.living_room\n"
    )
    await coordinator._process_blueprint_content(
        path,
        coordinator.data[path],
        depr_remote_content,
        "https://github.com/author/motion.yaml",
        [],
        set(),
    )
    # Stays pinned, non-updatable, and unpin was not called
    assert coordinator._persisted_metadata[rel_path]["pinned"] is True
    assert coordinator.data[path]["updatable"] is False
    unpin_spy.assert_not_called()

    # Case B: Author fixed compatibility!
    fixed_remote_content = (
        "blueprint:\n"
        "  name: Motion Fixed\n"
        "  domain: automation\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: binary_sensor.motion\n"
        "action:\n"
        "  - action: light.turn_on\n"
        "    target:\n"
        "      entity_id: light.living_room\n"
    )
    clean_report = CompatibilityReport(severity=None)
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(return_value=clean_report),
    )

    with (
        patch.object(coordinator._store, "async_save", side_effect=[OSError("sync"), None]),
        patch.object(coordinator, "_async_delete_withdrawn_issue") as clear_withdrawn,
    ):
        await coordinator._process_blueprint_content(
            path,
            coordinator.data[path],
            fixed_remote_content,
            "https://github.com/author/motion.yaml",
            [],
            set(),
            new_etag="clean",
            new_last_modified="today",
        )
    clear_withdrawn.assert_called_once_with(path)
    assert coordinator.data[path]["pinned"] is True
    assert coordinator.data[path]["etag"] is None
    assert coordinator.data[path]["last_modified"] is None
    assert coordinator.data[path]["last_error"].startswith("processing_error")
    assert coordinator.data[path]["invalid_remote_hash"] is None
    scanned = dict(info)
    coordinator._merge_previous_row(path, scanned)
    assert scanned["updatable"] is False
    assert scanned["pinned"] is True
    unpin_spy.reset_mock()
    await coordinator._process_blueprint_content(
        path,
        coordinator.data[path],
        fixed_remote_content,
        "https://github.com/author/motion.yaml",
        [],
        set(),
    )
    # Auto-unpinned!
    assert coordinator.data[path]["last_error"] is None
    assert "pinned" not in coordinator._persisted_metadata.get(rel_path, {})
    assert "upstream_incompatible_hash" not in coordinator._persisted_metadata.get(rel_path, {})
    unpin_spy.assert_called_once_with(
        rel_path, path, expected_pin=ANY, refresh_work=ANY, raise_errors=True
    )

    # Case C: Unpinned blueprint with no prior metadata does not insert empty entry
    unpinned_path = "/config/blueprints/automation/clean.yaml"
    unpinned_rel = "automation/clean.yaml"
    coordinator.data[unpinned_path] = {
        "relative_path": unpinned_rel,
        "local_hash": "clean_hash",
        "remote_hash": "clean_hash",
        "pinned": False,
    }
    await coordinator._process_blueprint_content(
        unpinned_path,
        coordinator.data[unpinned_path],
        fixed_remote_content,
        "https://github.com/author/clean.yaml",
        [],
        set(),
    )
    assert unpinned_rel not in coordinator._persisted_metadata
    assert "" not in coordinator._persisted_metadata


@pytest.mark.asyncio
async def test_manual_pin_during_validation_survives_clean_report(coordinator, monkeypatch):
    """A manual pin recorded mid-validation is not removed by a clean report."""
    path = "/config/blueprints/automation/motion.yaml"
    rel_path = "automation/motion.yaml"
    coordinator.data = {
        path: {
            "relative_path": rel_path,
            "local_hash": "local_patched_hash",
            "remote_hash": "upstream_broken_hash",
            "pinned": True,
            "upstream_incompatible_hash": "upstream_broken_hash",
        }
    }
    coordinator._persisted_metadata = {
        rel_path: {
            "pinned": True,
            "upstream_incompatible_hash": "upstream_broken_hash",
        }
    }
    started = asyncio.Event()
    release = asyncio.Event()

    async def _gated_validate(*_args, **_kwargs):
        """Pause validation so a manual pin lands mid-check."""
        started.set()
        await release.wait()
        return CompatibilityReport(severity=None)

    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(side_effect=_gated_validate),
    )
    remote_content = (
        "blueprint:\n"
        "  name: Motion Fixed\n"
        "  domain: automation\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: binary_sensor.motion\n"
        "action:\n"
        "  - action: light.turn_on\n"
        "    target:\n"
        "      entity_id: light.living_room\n"
    )
    task = asyncio.create_task(
        coordinator._process_blueprint_content(
            path,
            coordinator.data[path],
            remote_content,
            "https://github.com/author/motion.yaml",
            [],
            set(),
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        await coordinator.async_pin_blueprint(rel_path, path, PinReason.MANUAL.value)
    finally:
        release.set()
        try:
            await asyncio.wait_for(task, timeout=10)
        except TimeoutError:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            raise
    # The manual pin recorded while validation ran remains in place.
    assert coordinator._persisted_metadata[rel_path]["pinned"] is True
    assert coordinator._persisted_metadata[rel_path]["pinned_reason"] == PinReason.MANUAL.value
    # The rejected unpin must not publish the stale updatable verdict.
    assert coordinator.data[path]["updatable"] is False

    # Control: with an unchanged compatibility pin, a clean report clears it.
    coordinator._persisted_metadata[rel_path].pop("pinned_reason", None)
    coordinator.data[path].pop("pinned_reason", None)
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(return_value=CompatibilityReport(severity=None)),
    )
    await coordinator._process_blueprint_content(
        path,
        coordinator.data[path],
        remote_content,
        "https://github.com/author/motion.yaml",
        [],
        set(),
    )
    assert "pinned" not in coordinator._persisted_metadata.get(rel_path, {})


@pytest.mark.asyncio
async def test_manual_pin_before_branch_selection_is_not_auto_unpinned(coordinator, monkeypatch):
    """A manual pin landing before branch selection suppresses auto-unpin."""
    path = "/config/blueprints/automation/motion.yaml"
    rel_path = "automation/motion.yaml"
    coordinator.data = {
        path: {
            "relative_path": rel_path,
            "local_hash": "local_patched_hash",
            "remote_hash": "upstream_broken_hash",
            "pinned": True,
            "pinned_reason": PinReason.HA_UPDATE_INCOMPATIBILITY.value,
            "upstream_incompatible_hash": "upstream_broken_hash",
        }
    }
    coordinator._persisted_metadata = {
        rel_path: {
            "pinned": True,
            "pinned_reason": PinReason.HA_UPDATE_INCOMPATIBILITY.value,
            "upstream_incompatible_hash": "upstream_broken_hash",
        }
    }
    # The queued info snapshot still shows the compatibility pin...
    stale_info = dict(coordinator.data[path])

    async def _pin_manual_then_validate(*_args, **_kwargs):
        """Land a manual pin during remote validation, then pass validation."""
        await coordinator.async_pin_blueprint(rel_path, path, PinReason.MANUAL.value)
        return

    monkeypatch.setattr(
        coordinator,
        "_async_validate_blueprint_with_fresh_fallback",
        AsyncMock(side_effect=_pin_manual_then_validate),
    )
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(return_value=CompatibilityReport(severity=None)),
    )
    unpin_spy = AsyncMock(side_effect=coordinator.async_unpin_blueprint)
    monkeypatch.setattr(coordinator, "async_unpin_blueprint", unpin_spy)

    remote_content = (
        "blueprint:\n"
        "  name: Motion Fixed\n"
        "  domain: automation\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: binary_sensor.motion\n"
        "action:\n"
        "  - action: light.turn_on\n"
        "    target:\n"
        "      entity_id: light.living_room\n"
    )
    await coordinator._process_blueprint_content(
        path,
        stale_info,
        remote_content,
        "https://github.com/author/motion.yaml",
        [],
        set(),
    )

    # The authoritative manual pin wins: no auto-unpin branch is entered.
    unpin_spy.assert_not_called()
    assert coordinator._persisted_metadata[rel_path]["pinned"] is True
    assert coordinator._persisted_metadata[rel_path]["pinned_reason"] == PinReason.MANUAL.value
    assert coordinator.data[path]["updatable"] is False


@pytest.mark.asyncio
async def test_unpin_rejects_snapshot_superseded_by_manual_pin(coordinator):
    """expected_pin compares the scanned snapshot under the lock."""
    path = "/config/blueprints/automation/motion.yaml"
    rel_path = "automation/motion.yaml"
    coordinator.data = {path: {"relative_path": rel_path}}
    coordinator._persisted_metadata = {
        rel_path: {
            "pinned": True,
            "pinned_reason": PinReason.HA_UPDATE_INCOMPATIBILITY.value,
            "upstream_incompatible_hash": "bad_hash",
        }
    }
    scanned_snapshot = coordinator._current_pin_snapshot(rel_path)
    # A manual pin lands after the snapshot but before the unpin lock.
    await coordinator.async_pin_blueprint(rel_path, path, PinReason.MANUAL.value)
    assert (
        await coordinator.async_unpin_blueprint(rel_path, path, expected_pin=scanned_snapshot)
        is False
    )
    assert coordinator._persisted_metadata[rel_path]["pinned_reason"] == PinReason.MANUAL.value

    current_snapshot = coordinator._current_pin_snapshot(rel_path)
    assert (
        await coordinator.async_unpin_blueprint(rel_path, path, expected_pin=current_snapshot)
        is True
    )
    assert "pinned" not in coordinator._persisted_metadata.get(rel_path, {})


async def test_dismissal_lifecycle(coordinator, monkeypatch):
    """Test acknowledgment dismissal and automatic re-evaluation on file/version change."""
    rel_path = "automation/depr.yaml"
    full_path = "/config/blueprints/automation/depr.yaml"

    coordinator._persisted_metadata[rel_path] = {
        "dismissed_warning": {
            "dismissed_at_hash": "hash_v1",
            "dismissed_at_ha_version": "2024.12.0",
            "issue_id": "test_issue",
        }
    }

    # Same hash and version: warning stays dismissed
    depr_report = CompatibilityReport(
        severity=IncompatibilitySeverity.DEPRECATION, warnings=["Deprecated service keyword"]
    )
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(return_value=depr_report),
    )
    monkeypatch.setattr(
        coordinator,
        "async_scan_all_local_blueprint_files",
        AsyncMock(
            return_value={
                full_path: {
                    "relative_path": rel_path,
                    "content": "content_v1",
                    "domain": FunctionalDomain.AUTOMATION,
                    "local_hash": "hash_v1",
                }
            }
        ),
    )
    issue_mock = MagicMock()
    monkeypatch.setattr(coordinator, "_async_create_incompatibility_issue", issue_mock)
    generate_candidate = AsyncMock(return_value=None)
    monkeypatch.setattr(coordinator, "async_generate_modernized_candidate", generate_candidate)

    await coordinator.async_run_post_update_compatibility_guard(force=True)
    issue_mock.assert_not_called()
    generate_candidate.assert_not_awaited()

    # Blueprint content changed (hash_v2): dismissal cleared and re-evaluated
    monkeypatch.setattr(
        coordinator,
        "async_scan_all_local_blueprint_files",
        AsyncMock(
            return_value={
                full_path: {
                    "relative_path": rel_path,
                    "content": "content_v2",
                    "domain": FunctionalDomain.AUTOMATION,
                    "local_hash": "hash_v2",
                }
            }
        ),
    )
    await coordinator.async_run_post_update_compatibility_guard(force=True)
    issue_mock.assert_called_once()
    generate_candidate.assert_awaited_once()
    assert "dismissed_warning" not in coordinator._persisted_metadata.get(rel_path, {})


async def test_incompatible_blueprint_repair_flow(coordinator, hass, monkeypatch, tmp_path):
    """Test all steps of IncompatibleBlueprintRepairFlow."""
    bp = tmp_path / "blueprints" / "automation" / "broken.yaml"
    bp.parent.mkdir(parents=True)
    bp.write_text("blueprint:\n  name: Broken\n  domain: automation\n", encoding="utf-8")
    monkeypatch.setattr(hass.config, "path", lambda *parts: str(tmp_path.joinpath(*parts)))
    issue_id = coordinator.get_incompatible_issue_id(
        "automation/broken.yaml", FunctionalDomain.AUTOMATION
    )
    issue_data = {
        "config_entry_id": coordinator.config_entry.entry_id,
        "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
        "path": str(bp),
        "relative_path": "automation/broken.yaml",
        "domain": FunctionalDomain.AUTOMATION.value,
        "name": "Broken Blueprint",
        "source_url": "https://github.com/author/broken.yaml",
        "has_auto_fix": "true",
        "candidate_content": "blueprint:\n  name: Fixed\n  domain: automation\n",
        "diff_text": "- service: light\n+ action: light\n",
        "breaks_in_ha_version": "2025.2.0",
        "severity": IncompatibilitySeverity.BREAKING.value,
        "errors": "service keyword removed",
    }

    # 1. Routing check
    flow = await async_create_fix_flow(hass, issue_id, issue_data)
    assert isinstance(flow, IncompatibleBlueprintRepairFlow)

    # 2. Step init
    result_init = await flow.async_step_init()
    assert result_init.get("type") == data_entry_flow.FlowResultType.MENU
    menu_options = result_init.get("menu_options") or []
    assert RepairIncompatibleAction.AUTO_FIX.value in menu_options
    assert RepairIncompatibleAction.ACKNOWLEDGE.value not in menu_options
    assert RepairIncompatibleAction.CHANGE_URL.value in menu_options

    # Verify deprecation severity DOES include acknowledge
    flow.severity = IncompatibilitySeverity.DEPRECATION.value
    result_init_depr = await flow.async_step_init()
    assert RepairIncompatibleAction.ACKNOWLEDGE.value in (
        result_init_depr.get("menu_options") or []
    )

    # 3. Step auto_fix: preview diff and execute
    result_af_form = await flow.async_step_auto_fix()
    assert result_af_form.get("type") == data_entry_flow.FlowResultType.FORM

    delete_issue_mock = MagicMock()
    monkeypatch.setattr(ir, "async_delete_issue", delete_issue_mock)

    result_af_apply = await flow.async_step_auto_fix(_auto_fix_choice(result_af_form))
    assert result_af_apply.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert coordinator._persisted_metadata["automation/broken.yaml"]["pinned"] is True
    delete_issue_mock.assert_called_with(hass, DOMAIN, issue_id)

    # 4. Step unpin
    coordinator._persisted_metadata["automation/broken.yaml"]["upstream_incompatible_hash"] = (
        "bad_hash"
    )
    result_unpin_form = await flow.async_step_unpin()
    assert result_unpin_form.get("type") == data_entry_flow.FlowResultType.FORM
    result_unpin = await flow.async_step_unpin({"confirm_unpin": True})
    assert result_unpin.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert "pinned" not in coordinator._persisted_metadata.get("automation/broken.yaml", {})
    assert "upstream_incompatible_hash" not in coordinator._persisted_metadata.get(
        "automation/broken.yaml", {}
    )

    # 5. Step acknowledge
    result_ack_form = await flow.async_step_acknowledge()
    assert result_ack_form.get("type") == data_entry_flow.FlowResultType.FORM
    result_ack = await flow.async_step_acknowledge({"confirm_acknowledge": True})
    assert result_ack.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert "dismissed_warning" in coordinator._persisted_metadata["automation/broken.yaml"]


def _auto_fix_choice(form) -> dict[str, object]:
    """Return the confirmation value from a rendered auto-fix form."""
    selector = next(iter(form["data_schema"].schema.values()))
    return {"confirm_apply": selector.config["options"][0]["value"]}


def _fork_choice(form, action: RepairForkAction) -> dict[str, object]:
    """Read the review-bound value for the requested choice."""
    selector = next(iter(form["data_schema"].schema.values()))
    return {
        "fork_action": next(
            option["value"]
            for option in selector.config["options"]
            if option["value"].rsplit(":", 1)[-1] == action.value
        )
    }


async def test_repair_flow_change_url_fork_parity(coordinator, hass, monkeypatch, tmp_path):
    """Test switching to a community fork and handling deprecation parity."""
    issue_id = coordinator.get_incompatible_issue_id(
        "automation/fork_test.yaml", FunctionalDomain.AUTOMATION
    )
    bp = tmp_path / "blueprints" / "automation" / "fork_test.yaml"
    bp.parent.mkdir(parents=True)
    original = "blueprint:\n  name: DistinctiveOldSnapshotLine\n  domain: automation\n"
    bp.write_text(original, encoding="utf-8")
    monkeypatch.setattr(hass.config, "path", lambda *parts: str(tmp_path.joinpath(*parts)))
    issue_data = {
        "config_entry_id": coordinator.config_entry.entry_id,
        "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
        "path": str(bp),
        "relative_path": "automation/fork_test.yaml",
        "domain": FunctionalDomain.AUTOMATION.value,
        "name": "Fork Test",
        "source_url": "https://github.com/original/fork_test.yaml",
        "has_auto_fix": "true",
        "candidate_content": "",
        "diff_text": "",
        "breaks_in_ha_version": "2025.3.0",
        "severity": IncompatibilitySeverity.DEPRECATION.value,
        "warnings": "Deprecated service syntax",
    }

    flow = IncompatibleBlueprintRepairFlow(coordinator, issue_id, issue_data)

    # Mock coordinator fetching fork data safely
    monkeypatch.setattr(
        coordinator,
        "_async_fetch_import_data",
        AsyncMock(
            return_value=(
                "blueprint:\n  name: Forked\n  domain: automation\n"
                "  source_url: https://github.com/original/fork_test.yaml\n",
                "https://github.com/parity_fork/fork.yaml",
                "author",
                "Forked",
                MagicMock(),
            )
        ),
    )

    # Case A: Fork has breaking error -> rejected
    breaking_report = CompatibilityReport(
        severity=IncompatibilitySeverity.BREAKING, errors=["Syntax error in fork"]
    )
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(return_value=breaking_report),
    )
    result_breaking = await flow.async_step_change_url(
        {"url": "https://github.com/broken_fork/fork.yaml"}
    )
    assert result_breaking.get("type") == data_entry_flow.FlowResultType.FORM
    assert (result_breaking.get("errors") or {}).get("base") == "fork_breaking_error"

    # Case B: Fork has same deprecation warning -> displays parity notice
    parity_report = CompatibilityReport(
        severity=IncompatibilitySeverity.DEPRECATION, warnings=["Deprecated service syntax"]
    )
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(return_value=parity_report),
    )
    result_confirm = await flow.async_step_change_url(
        {"url": "https://github.com/parity_fork/fork.yaml"}
    )
    assert result_confirm.get("type") == data_entry_flow.FlowResultType.FORM
    assert result_confirm.get("step_id") == "confirm_fork"
    # The install precondition is bound to the same snapshot as the diff.
    assert flow._pending_precondition is not None
    assert flow._pending_precondition.content_hash == BlueprintFileStore._hash_file(str(bp))
    placeholders = result_confirm.get("description_placeholders") or {}
    assert "Fork Contains the Same Deprecation Warning" in str(placeholders.get("fork_notice"))
    # The displayed diff is computed from the snapshot text, shown removed.
    assert "-  name: DistinctiveOldSnapshotLine" in str(placeholders.get("diff_text"))

    # Proceed with fork
    delete_mock = MagicMock()
    monkeypatch.setattr(ir, "async_delete_issue", delete_mock)

    coordinator._persisted_metadata["automation/fork_test.yaml"] = {
        "upstream_incompatible_hash": "bad_hash"
    }
    result_exec = await flow.async_step_confirm_fork(
        _fork_choice(result_confirm, RepairForkAction.PROCEED)
    )
    assert result_exec.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert coordinator.data[str(bp)]["source_url"] == "https://github.com/parity_fork/fork.yaml"
    assert (
        coordinator._persisted_metadata["automation/fork_test.yaml"]["source_url"]
        == "https://github.com/parity_fork/fork.yaml"
    )
    assert (
        "upstream_incompatible_hash"
        not in coordinator._persisted_metadata["automation/fork_test.yaml"]
    )
    coordinator._start_background_refresh = MagicMock()
    coordinator.data = {}
    coordinator._persisted_metadata.clear()
    scanned = await coordinator._async_update_data()
    assert scanned[str(bp)]["source_url"] == "https://github.com/parity_fork/fork.yaml"
    assert Path(BlueprintFileStore.backup_path(str(bp), 1)).read_text(encoding="utf-8") == original
    delete_mock.assert_called_with(hass, DOMAIN, issue_id)


@pytest.mark.asyncio
async def test_fork_change_url_concurrent_submission_redisplays_form(
    coordinator, hass, monkeypatch, tmp_path
):
    """Only the current fork review can apply, even if auto-fix capture overlaps it."""
    relative = "automation/fork_test.yaml"
    bp_file = tmp_path / "blueprints" / relative
    bp_file.parent.mkdir(parents=True)
    bp_file.write_text("blueprint:\n  name: Original\n  domain: automation\n", encoding="utf-8")
    monkeypatch.setattr(hass.config, "path", lambda *parts: str(tmp_path.joinpath(*parts)))
    coordinator.data[str(bp_file)] = {"relative_path": relative, "remote_hash": "original-hash"}
    issue_data = {
        "config_entry_id": coordinator.config_entry.entry_id,
        "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
        "path": str(bp_file),
        "relative_path": "automation/fork_test.yaml",
        "domain": FunctionalDomain.AUTOMATION.value,
        "name": "Fork Test",
        "source_url": "https://github.com/original/fork_test.yaml",
        "has_auto_fix": "true",
        "candidate_content": "",
        "diff_text": "",
        "warnings": "Deprecated service syntax",
    }
    flow = IncompatibleBlueprintRepairFlow(coordinator, "fork_issue", issue_data)
    flow.hass = hass
    contents = {
        "https://a.example/fork.yaml": "blueprint:\n  name: AAA\n  domain: automation\n",
        "https://b.example/fork.yaml": "blueprint:\n  name: BBB\n  domain: automation\n",
    }
    started = asyncio.Event()
    release = asyncio.Event()
    capturing, release_capture = asyncio.Event(), asyncio.Event()
    fetch_calls = {"count": 0}
    capture = BlueprintFileStore.capture_precondition
    real_executor = hass.async_add_executor_job.side_effect

    async def gated_capture(target, *args, **kwargs):
        """Let the local auto-fix read complete after the newer fork review."""
        result = await real_executor(target, *args, **kwargs)
        if target is capture:
            capturing.set()
            await release_capture.wait()
        return result

    monkeypatch.setattr(hass.async_add_executor_job, "side_effect", gated_capture)

    async def gated_fetch(url):
        """Block the first fetch so a second submission overlaps it."""
        fetch_calls["count"] += 1
        if fetch_calls["count"] == 1:
            started.set()
            await release.wait()
        return (contents[url], url, "author", "name", MagicMock())

    monkeypatch.setattr(coordinator, "_async_fetch_import_data", AsyncMock(side_effect=gated_fetch))
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(
            return_value=CompatibilityReport(
                severity=IncompatibilitySeverity.DEPRECATION,
                warnings=["Deprecated service syntax"],
            )
        ),
    )
    monkeypatch.setattr(
        coordinator,
        "async_generate_modernized_candidate",
        AsyncMock(
            side_effect=lambda rel, path, content, domain, dynamic_replacements=None: (
                content.replace("name: BBB", "name: Modernized BBB"),
                "https://fork.example/candidate.yaml",
            )
        ),
    )

    local_auto_fix = asyncio.create_task(flow.async_step_auto_fix())
    first = asyncio.create_task(flow.async_step_change_url({"url": "https://a.example/fork.yaml"}))
    try:
        await asyncio.wait_for(capturing.wait(), timeout=10)
        await asyncio.wait_for(started.wait(), timeout=10)
        second_task = asyncio.create_task(
            flow.async_step_change_url({"url": "https://b.example/fork.yaml"})
        )
        second = await asyncio.wait_for(second_task, timeout=10)
        assert second.get("step_id") == "change_url"
        assert fetch_calls["count"] == 1
        release.set()
        first_result = await asyncio.wait_for(first, timeout=10)
        assert first_result.get("step_id") == "confirm_fork"
        assert flow._pending_content == contents["https://a.example/fork.yaml"]

        bp_file.write_text("blueprint:\n  name: Edited\n  domain: automation\n", encoding="utf-8")
        current_revision = capture(str(bp_file))
        fork_url = "https://b.example/fork.yaml"
        review = await flow.async_step_change_url({"url": fork_url})
        assert review.get("step_id") == "confirm_fork"
    finally:
        release.set()
        release_capture.set()
        await asyncio.wait_for(asyncio.gather(first, local_auto_fix), timeout=10)

    assert flow._pending_precondition == current_revision
    review_schema = review.get("data_schema")
    assert review_schema is not None
    for action in (RepairForkAction.PROCEED, RepairForkAction.AUTO_FIX):
        stale = _fork_choice(first_result, action)
        shown = await flow.async_step_confirm_fork(review_schema(stale))
        assert _fork_choice(shown, action) == _fork_choice(review, action)
    assert "name: Edited" in bp_file.read_text(encoding="utf-8")

    patch_review = await flow.async_step_confirm_fork(
        _fork_choice(review, RepairForkAction.AUTO_FIX)
    )
    assert patch_review.get("step_id") == "auto_fix"
    assert "-  name: Edited" in (patch_review.get("description_placeholders") or {})["diff_text"]
    monkeypatch.setattr(ir, "async_delete_issue", MagicMock())
    stale_local_choice = _auto_fix_choice(local_auto_fix.result())
    patch_schema = patch_review.get("data_schema")
    assert patch_schema is not None
    stale_result = await flow.async_step_auto_fix(patch_schema(stale_local_choice))
    assert stale_result.get("errors") == {"base": "confirmation_required"}
    assert "name: Edited" in bp_file.read_text(encoding="utf-8")
    applied = await flow.async_step_auto_fix(_auto_fix_choice(patch_review))
    assert applied.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert "name: Modernized BBB" in bp_file.read_text(encoding="utf-8")
    remote = contents[fork_url]
    baseline = hash_content(remote, fork_url, expected_domain=FunctionalDomain.AUTOMATION)
    assert coordinator._persisted_metadata[relative]["upstream_incompatible_hash"] == baseline
    coordinator._start_background_refresh = MagicMock()
    scan = await coordinator._async_update_data()
    assert scan[str(bp_file)]["local_hash"] != baseline
    validate = AsyncMock(return_value=CompatibilityReport(severity=None))
    monkeypatch.setattr(coordinator, "async_validate_local_blueprint_compatibility", validate)
    await coordinator._process_blueprint_content(
        str(bp_file), scan[str(bp_file)], remote, fork_url, [], set()
    )
    validate.assert_not_awaited()
    assert coordinator.data[str(bp_file)]["pinned"] is True
    assert coordinator.data[str(bp_file)]["updatable"] is False


@pytest.mark.asyncio
async def test_fork_stale_precondition_preserves_edited_file(
    coordinator, hass, monkeypatch, tmp_path
):
    """An edit after review makes the fork install CAS reject; nothing publishes."""
    bp_file = tmp_path / "fork_test.yaml"
    original = (
        "blueprint:\n  name: Original\n  domain: automation\n"
        "  source_url: https://original.example/fork.yaml\n"
    )
    bp_file.write_text(original, encoding="utf-8")
    path = str(bp_file)
    rel_path = "automation/fork_test.yaml"
    coordinator.data = {
        path: {"relative_path": rel_path, "source_url": "https://original.example/fork.yaml"}
    }
    coordinator._persisted_metadata = {
        rel_path: {
            "source_url": "https://original.example/fork.yaml",
            "upstream_incompatible_hash": "bad_hash",
        }
    }
    issue_data = {
        "config_entry_id": coordinator.config_entry.entry_id,
        "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
        "path": path,
        "relative_path": rel_path,
        "domain": FunctionalDomain.AUTOMATION.value,
        "name": "Fork Test",
        "source_url": "https://original.example/fork.yaml",
        "has_auto_fix": "true",
        "candidate_content": "",
        "diff_text": "",
        "warnings": "Deprecated service syntax",
    }
    flow = IncompatibleBlueprintRepairFlow(coordinator, "fork_issue", issue_data)
    flow.hass = hass
    fork_content = "blueprint:\n  name: Forked\n  domain: automation\n"
    monkeypatch.setattr(
        coordinator,
        "_async_fetch_import_data",
        AsyncMock(
            return_value=(
                fork_content,
                "https://fork.example/fork.yaml",
                "author",
                "Forked",
                MagicMock(),
            )
        ),
    )
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(
            return_value=CompatibilityReport(
                severity=IncompatibilitySeverity.DEPRECATION,
                warnings=["Deprecated service syntax"],
            )
        ),
    )
    monkeypatch.setattr(
        coordinator,
        "async_generate_modernized_candidate",
        AsyncMock(
            side_effect=lambda rel, p, content, domain, dynamic_replacements=None: (
                content,
                "https://fork.example/fork.yaml",
            )
        ),
    )
    delete_mock = MagicMock()
    monkeypatch.setattr(ir, "async_delete_issue", delete_mock)

    review = await flow.async_step_change_url({"url": "https://fork.example/fork.yaml"})
    assert review.get("step_id") == "confirm_fork"
    assert flow._pending_precondition is not None
    assert flow._pending_precondition.content_hash == BlueprintFileStore._hash_file(path)

    edited = "blueprint:\n  name: User Edit\n  domain: automation\n"
    bp_file.write_text(edited, encoding="utf-8")

    result = await flow.async_step_confirm_fork(_fork_choice(review, RepairForkAction.PROCEED))
    assert result.get("type") == data_entry_flow.FlowResultType.FORM
    assert result.get("step_id") == "change_url"
    assert result.get("errors") == {"url": "file_changed"}
    assert bp_file.read_text(encoding="utf-8") == edited
    assert coordinator.data[path]["source_url"] == "https://original.example/fork.yaml"
    assert coordinator._persisted_metadata[rel_path]["source_url"] == (
        "https://original.example/fork.yaml"
    )
    delete_mock.assert_not_called()
    refreshed = await flow.async_step_change_url({"url": "https://fork.example/fork.yaml"})
    assert refreshed.get("step_id") == "confirm_fork"
    assert "User Edit" in (refreshed.get("description_placeholders") or {})["diff_text"]


async def test_incompatible_repair_flow_edge_cases(coordinator, hass, monkeypatch):
    """Test edge cases, aborts, and input validation in IncompatibleBlueprintRepairFlow."""
    issue_id = "test_incompatible_issue"

    # Case 1: Missing path/relative_path -> abort
    flow_missing = IncompatibleBlueprintRepairFlow(
        coordinator, issue_id, {"relative_path": "", "path": ""}
    )
    result_abort = await flow_missing.async_step_init()
    assert result_abort.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result_abort.get("reason") == "missing_issue_data"

    issue_data = {
        "config_entry_id": coordinator.config_entry.entry_id,
        "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
        "path": "/config/blueprints/automation/test.yaml",
        "relative_path": "automation/test.yaml",
        "domain": FunctionalDomain.AUTOMATION.value,
        "has_auto_fix": "true",
        "candidate_content": "modern content",
        "diff_text": "diff",
    }
    flow = IncompatibleBlueprintRepairFlow(coordinator, issue_id, issue_data)

    # Case 2: Auto-fix unconfirmed -> validation error
    result_af_no_confirm = await flow.async_step_auto_fix({"confirm_apply": False})
    assert (result_af_no_confirm.get("errors") or {}).get("base") == "confirmation_required"

    # Case 3: Auto-fix install fails -> patch_failed abort
    monkeypatch.setattr(
        coordinator,
        "async_install_blueprint",
        AsyncMock(side_effect=RuntimeError("Disk write failed")),
    )
    result_af_fail = await flow.async_step_auto_fix(_auto_fix_choice(result_af_no_confirm))
    assert result_af_fail.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result_af_fail.get("reason") == "patch_failed"

    # Case 4: Acknowledge unconfirmed -> validation error
    result_ack_no_confirm = await flow.async_step_acknowledge({"confirm_acknowledge": False})
    assert (result_ack_no_confirm.get("errors") or {}).get("base") == "confirmation_required"

    # Case 5: Unpin unconfirmed -> validation error
    result_unpin_no_confirm = await flow.async_step_unpin({"confirm_unpin": False})
    assert (result_unpin_no_confirm.get("errors") or {}).get("base") == "confirmation_required"

    # Case 6: Change URL empty -> missing_url
    result_url_empty = await flow.async_step_change_url({"url": ""})
    assert (result_url_empty.get("errors") or {}).get("url") == "missing_url"

    # Case 7: Change URL client fetch error -> invalid_url
    monkeypatch.setattr(
        coordinator,
        "_async_fetch_import_data",
        AsyncMock(side_effect=HomeAssistantError("Network connection failed")),
    )
    result_url_err = await flow.async_step_change_url(
        {"url": "https://invalid.example.com/bp.yaml"}
    )
    assert (result_url_err.get("errors") or {}).get("url") == "invalid_url"

    # Case 8: Confirm fork routing to auto-fix and different URL
    flow._pending_url = "https://example.com/fork.yaml"
    flow._pending_content = "blueprint:\n  name: Test\n  domain: automation\n"
    flow._fork_candidate = ("modern content", "- old\n+ modern")
    flow._fork_review_token = "review"
    schema = flow._show_fork_confirmation().get("data_schema")
    assert schema is not None
    with pytest.raises(vol.Invalid):
        schema({})
    flow._pending_precondition = FileRevisionPrecondition.existing("precondition_hash")
    flow._pending_reviewed_text = "old\n"
    monkeypatch.setattr(
        BlueprintFileStore,
        "read_revision_snapshot",
        MagicMock(return_value=("old\n", flow._pending_precondition)),
    )
    result_fork_to_af = await flow.async_step_confirm_fork(
        _fork_choice(flow._show_fork_confirmation(), RepairForkAction.AUTO_FIX)
    )
    assert result_fork_to_af.get("step_id") == "auto_fix"
    assert flow.candidate_content == "modern content"
    assert "-old\n+modern content" in flow.diff_text

    # A superseded AUTO_FIX choice cannot apply a fork as-is.
    flow._fork_candidate = None
    flow._fork_review_token = "another-review"
    monkeypatch.setattr(coordinator, "async_install_blueprint", AsyncMock(return_value=None))
    result_fork_no_candidate = await flow.async_step_confirm_fork(
        {"fork_action": "review:auto_fix"}
    )
    assert result_fork_no_candidate.get("step_id") == "confirm_fork"
    coordinator.async_install_blueprint.assert_not_awaited()

    result_fork_to_diff_url = await flow.async_step_confirm_fork(
        {"fork_action": RepairForkAction.DIFFERENT_URL.value}
    )
    assert result_fork_to_diff_url.get("step_id") == "change_url"

    # Case 9: Fork install failure -> error in form
    flow._fork_review_token = "retry-review"
    monkeypatch.setattr(
        coordinator,
        "async_install_blueprint",
        AsyncMock(side_effect=RuntimeError("Install failed")),
    )
    result_fork_fail = await flow.async_step_confirm_fork(
        _fork_choice(flow._show_fork_confirmation(), RepairForkAction.PROCEED)
    )
    assert (result_fork_fail.get("errors") or {}).get("base") == "Install failed"

    # Case 10: Auto-fix aborts with file_changed on FileRevisionMismatchError
    monkeypatch.setattr(
        coordinator,
        "async_install_blueprint",
        AsyncMock(side_effect=FileRevisionMismatchError("Revision mismatch")),
    )
    flow.candidate_source_file_hash = "stale_hash"
    result_af_file_changed = await flow.async_step_auto_fix(
        _auto_fix_choice(await flow.async_step_auto_fix())
    )
    assert result_af_file_changed.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result_af_file_changed.get("reason") == "file_changed"

    # Case 11: Passing a fork URL without an installation receipt cannot publish it.
    install_mock = AsyncMock(return_value=None)
    reconcile = AsyncMock()
    monkeypatch.setattr(coordinator, "async_reconcile_reload_services", reconcile)
    monkeypatch.setattr(coordinator, "async_install_blueprint", install_mock)
    coordinator.data[flow.path] = {"source_url": "https://example.com/old.yaml"}
    flow._pending_url = "https://example.com/fork_updated.yaml"
    flow._pending_content = "blueprint:\n  name: Fork\n"
    result_fork_switch_url = await flow._async_execute_fork_switch()
    assert result_fork_switch_url.get("reason") == "file_changed"
    reconcile.assert_not_awaited()
    assert coordinator.data[flow.path]["source_url"] == "https://example.com/old.yaml"
    assert "source_url" not in coordinator._persisted_metadata.get(flow.relative_path, {})
    install_mock.assert_called_once()
    assert (
        install_mock.call_args.kwargs.get("source_url") == "https://example.com/fork_updated.yaml"
    )


async def test_async_create_and_delete_incompatibility_issue(coordinator, hass):
    """Test issue creation and deletion behaviors."""
    path = "/config/blueprints/automation/test.yaml"
    rel_path = "automation/test.yaml"

    report_breaking = CompatibilityReport(
        severity=IncompatibilitySeverity.BREAKING,
        errors=["Service call deprecated"],
        warnings=["Some warning"],
        affected_entities=["automation.kitchen_lights"],
        breaks_in_ha_version="2025.1.0",
        author_report_url="https://github.com/author/repo/issues",
        ha_docs_url="https://www.home-assistant.io/docs",
    )
    info = {
        "relative_path": rel_path,
        "name": "Test BP",
        "domain": FunctionalDomain.AUTOMATION,
        "source_url": "https://github.com/author/repo/blob/main/test.yaml",
    }

    # 1. Breaking issue creation with auto-fix candidate
    with patch("homeassistant.helpers.issue_registry.async_create_issue") as mock_create:
        coordinator._async_create_incompatibility_issue(
            path, report_breaking, info=info, candidate=("new content", "diff content")
        )
        mock_create.assert_called_once()
        _, kwargs = mock_create.call_args
        assert kwargs["domain"] == DOMAIN
        assert kwargs["severity"] == ir.IssueSeverity.ERROR
        assert kwargs["is_persistent"] is False
        assert kwargs["data"]["has_auto_fix"] == "true"
        assert kwargs["data"]["candidate_content"] == "new content"
        assert kwargs["data"]["diff_text"] == "diff content"

    # 2. Deprecation issue creation without candidate
    report_depr = CompatibilityReport(
        severity=IncompatibilitySeverity.DEPRECATION,
        warnings=["Deprecated syntax"],
    )
    with patch("homeassistant.helpers.issue_registry.async_create_issue") as mock_create_depr:
        coordinator._async_create_incompatibility_issue(path, report_depr, info=info)
        mock_create_depr.assert_called_once()
        _, kwargs = mock_create_depr.call_args
        assert kwargs["severity"] == ir.IssueSeverity.WARNING
        assert kwargs["is_persistent"] is False
        assert kwargs["data"]["has_auto_fix"] == "false"

    # 3. None severity -> no-op
    report_none = CompatibilityReport(severity=None)
    with patch("homeassistant.helpers.issue_registry.async_create_issue") as mock_create_none:
        coordinator._async_create_incompatibility_issue(path, report_none, info=info)
        mock_create_none.assert_not_called()

    # 4. Missing relative path -> no-op
    with (
        patch(
            "custom_components.blueprints_updater.coordinator.get_blueprint_relative_path",
            return_value=None,
        ),
        patch("homeassistant.helpers.issue_registry.async_create_issue") as mock_create_no_path,
    ):
        coordinator._async_create_incompatibility_issue(
            "invalid_path", report_breaking, info={"relative_path": ""}
        )
        mock_create_no_path.assert_not_called()

    # 5. Delete issue
    coordinator.data = {path: {"relative_path": rel_path, "domain": "automation"}}
    with patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_del:
        coordinator._async_delete_incompatibility_issue(path)
        mock_del.assert_called_once_with(
            hass,
            DOMAIN,
            coordinator.get_incompatible_issue_id(rel_path, FunctionalDomain.AUTOMATION),
        )


async def test_async_validate_local_blueprint_compatibility_deep(coordinator, monkeypatch):
    """Test deep code paths in async_validate_local_blueprint_compatibility."""
    path = "/config/blueprints/automation/test.yaml"
    rel_path = "automation/test.yaml"

    # 1. Non-dict root
    report_list = await coordinator.async_validate_local_blueprint_compatibility(
        rel_path, path, "- item1\n- item2\n"
    )
    assert report_list.severity == IncompatibilitySeverity.BREAKING
    assert any("mapping" in e for e in report_list.errors)

    # 2. Template syntax error
    invalid_template = (
        "blueprint:\n"
        "  name: Bad Template\n"
        "  domain: automation\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: binary_sensor.motion\n"
        "action:\n"
        "  - action: light.turn_on\n"
        "    data:\n"
        '      brightness: "{{ unclosed template "\n'
    )
    report_tmpl = await coordinator.async_validate_local_blueprint_compatibility(
        rel_path, path, invalid_template
    )
    assert report_tmpl.severity == IncompatibilitySeverity.BREAKING
    assert any("Template compatibility error" in e for e in report_tmpl.errors)

    # 3. Schema error / Baseline validation error
    invalid_schema_content = (
        "blueprint:\n"
        "  name: Bad Action\n"
        "  domain: automation\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: binary_sensor.motion\n"
        "action:\n"
        "  - invalid_action: light.turn_on\n"
    )

    async def _mock_baseline_fail(*args, **kwargs):
        """Simulate baseline validation failure."""
        raise vol.Invalid("Invalid action key")

    monkeypatch.setattr(coordinator, "_async_run_baseline_validation", _mock_baseline_fail)
    report_schema = await coordinator.async_validate_local_blueprint_compatibility(
        rel_path, path, invalid_schema_content
    )
    assert report_schema.severity == IncompatibilitySeverity.BREAKING
    assert any("Baseline validation failed" in e for e in report_schema.errors)

    # 4. Valid blueprint with baseline validation success and captured diagnostics
    valid_content = (
        "blueprint:\n"
        "  name: Valid Motion\n"
        "  domain: automation\n"
        "  source_url: https://github.com/author/motion/blob/main/motion.yaml\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: binary_sensor.motion\n"
        "action:\n"
        "  - action: light.turn_on\n"
        "    target:\n"
        "      entity_id: light.living_room\n"
    )

    async def _mock_baseline(blueprint_dict, blueprint_obj, rel_path, domain, diagnostics):
        """Simulate baseline validation capturing diagnostics."""
        diagnostics.deprecated_keys.append("legacy_key")
        diagnostics.renamed_keys["service"] = "action"
        diagnostics.reports.append(
            (
                "test_report",
                {"what": "Deprecated platform", "breaks_in_ha_version": "2025.5.0"},
            )
        )

    monkeypatch.setattr(coordinator, "_async_run_baseline_validation", _mock_baseline)

    report_valid = await coordinator.async_validate_local_blueprint_compatibility(
        rel_path, path, valid_content
    )
    assert report_valid.severity == IncompatibilitySeverity.DEPRECATION
    assert report_valid.breaks_in_ha_version == "2025.5.0"
    assert "Deprecated platform" in report_valid.warnings
    assert report_valid.author_report_url == "https://github.com/author/motion/issues"
    assert report_valid.ha_docs_url is not None


async def test_async_validate_local_blueprint_compatibility_min_version(
    coordinator: BlueprintUpdateCoordinator,
) -> None:
    """Test async_validate_local_blueprint_compatibility reports error on low HA version."""
    rel_path = "automation/future.yaml"
    path = f"/config/blueprints/{rel_path}"
    future_content = (
        "blueprint:\n"
        "  name: Future Version Blueprint\n"
        "  domain: automation\n"
        "  homeassistant:\n"
        '    min_version: "2099.1.0"\n'
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: binary_sensor.motion\n"
        "action:\n"
        "  - action: light.turn_on\n"
        "    target:\n"
        "      entity_id: light.living_room\n"
    )
    report = await coordinator.async_validate_local_blueprint_compatibility(
        rel_path, path, future_content
    )
    assert report.severity == IncompatibilitySeverity.BREAKING
    assert any("Requires at least Home Assistant 2099.1.0" in e for e in report.errors)


async def test_async_validate_local_blueprint_compatibility_min_version_supported(
    coordinator: BlueprintUpdateCoordinator,
) -> None:
    """Test async_validate_local_blueprint_compatibility passes on supported HA version."""
    rel_path = "automation/supported.yaml"
    path = f"/config/blueprints/{rel_path}"
    supported_content = (
        "blueprint:\n"
        "  name: Supported Version Blueprint\n"
        "  domain: automation\n"
        "  homeassistant:\n"
        '    min_version: "2020.1.0"\n'
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: binary_sensor.motion\n"
        "action:\n"
        "  - action: light.turn_on\n"
        "    target:\n"
        "      entity_id: light.living_room\n"
    )
    report = await coordinator.async_validate_local_blueprint_compatibility(
        rel_path, path, supported_content
    )
    assert all("Requires at least Home Assistant" not in e for e in report.errors)
    assert all("Invalid Home Assistant minimum version" not in e for e in report.errors)


async def test_async_validate_local_blueprint_compatibility_min_version_invalid(
    coordinator: BlueprintUpdateCoordinator,
) -> None:
    """Test async_validate_local_blueprint_compatibility fails on invalid min_version."""
    rel_path = "automation/invalid_version.yaml"
    path = f"/config/blueprints/{rel_path}"
    invalid_content = (
        "blueprint:\n"
        "  name: Invalid Version Blueprint\n"
        "  domain: automation\n"
        "  homeassistant:\n"
        '    min_version: "invalid.ha.version"\n'
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: binary_sensor.motion\n"
        "action:\n"
        "  - action: light.turn_on\n"
        "    target:\n"
        "      entity_id: light.living_room\n"
    )
    report = await coordinator.async_validate_local_blueprint_compatibility(
        rel_path, path, invalid_content
    )
    assert report.severity == IncompatibilitySeverity.BREAKING
    assert any("min_version" in error for error in report.errors)


async def test_guard_requires_even_unreferenced_mandatory_inputs(coordinator, monkeypatch):
    """Core checks missing inputs even when substitution would succeed without them."""
    rel = "automation/required.yaml"
    entity = "automation.example"
    config = {"use_blueprint": {"path": "required.yaml", "input": {}}}
    monkeypatch.setattr(coordinator, "_get_blueprint_consumers", lambda _: [entity])
    monkeypatch.setattr(coordinator, "_get_entities_configs", lambda _: {entity: config})
    content = (
        "blueprint:\n  name: Required\n  domain: automation\n"
        "  input:\n    mandatory:\n      name: Required field\n"
        "triggers: []\nactions: []\n"
    )
    report = await coordinator.async_validate_local_blueprint_compatibility(
        rel, f"/config/blueprints/{rel}", content
    )
    assert report.severity == IncompatibilitySeverity.BREAKING
    assert any(entity in error and "Missing input mandatory" in error for error in report.errors)


async def test_async_validate_local_blueprint_compatibility_consumers(coordinator, monkeypatch):
    """Test consumer substitution and validation handling in compatibility inspection."""
    path = "/config/blueprints/automation/test.yaml"
    rel_path = "automation/test.yaml"
    content = (
        "blueprint:\n"
        "  name: Consumer BP\n"
        "  domain: automation\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: binary_sensor.motion\n"
        "action:\n"
        "  - service: light.turn_on\n"
        "    target:\n"
        "      entity_id: light.living_room\n"
    )

    # Mock consumers
    monkeypatch.setattr(
        coordinator,
        "_get_blueprint_consumers",
        MagicMock(
            return_value=[
                "automation.consumer_1",
                "automation.consumer_2",
                "automation.consumer_3",
            ]
        ),
    )
    monkeypatch.setattr(
        coordinator,
        "_get_entities_configs",
        MagicMock(
            return_value={
                "automation.consumer_1": {"use_blueprint": {"path": rel_path, "input": {}}},
                "automation.consumer_2": {"use_blueprint": {"path": rel_path, "input": {}}},
                "automation.consumer_3": {"use_blueprint": {"path": rel_path, "input": {}}},
            }
        ),
    )

    # Consumer 1 succeeds and rewrites service to action
    # Consumer 2 raises vol.Invalid with path
    # Consumer 3 raises general Exception
    async def _mock_run_domain(domain, eid, sub_cfg):
        """Simulate domain validation for consumer entities."""
        if eid == "automation.consumer_1":
            return {
                "action": [
                    {
                        "action": "light.turn_on",
                        "target": {"entity_id": "light.living_room"},
                    }
                ]
            }
        if eid == "automation.consumer_2":
            raise vol.Invalid("Invalid target", path=["action", 0, "target"])
        raise RuntimeError("Crash in validator")

    monkeypatch.setattr(coordinator, "_async_run_domain_validator", _mock_run_domain)

    report = await coordinator.async_validate_local_blueprint_compatibility(rel_path, path, content)
    assert report.severity == IncompatibilitySeverity.BREAKING
    assert any(
        "automation.consumer_2: At action -> 0 -> target: Invalid target" in e
        for e in report.errors
    )
    assert any(
        "automation.consumer_3: Validation error: Crash in validator" in e for e in report.errors
    )
    assert report.affected_entities == [
        "automation.consumer_1",
        "automation.consumer_2",
        "automation.consumer_3",
    ]


async def test_async_validate_diagnostics_and_errors(coordinator, monkeypatch):
    """Test diagnostics exceptions and new issues reporting."""
    path = "/config/blueprints/automation/test.yaml"
    rel_path = "automation/test.yaml"
    content = (
        "blueprint:\n"
        "  name: Diagnostics BP\n"
        "  domain: automation\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: binary_sensor.motion\n"
        "action:\n"
        "  - action: light.turn_on\n"
        "    target:\n"
        "      entity_id: light.living_room\n"
    )

    # 1. capture_structural_validation_diagnostics exception
    class _FailingContext:
        """Context manager simulating a diagnostics failure."""

        async def __aenter__(self):
            """Raise runtime error on enter."""
            raise RuntimeError("Capture context failure")

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            """Exit the context manager."""

    with patch(
        "custom_components.blueprints_updater.coordinator.capture_structural_validation_diagnostics",
        return_value=_FailingContext(),
    ):
        report_fail = await coordinator.async_validate_local_blueprint_compatibility(
            rel_path, path, content
        )
        assert report_fail.severity == IncompatibilitySeverity.BREAKING
        assert any("Diagnostics error: Capture context failure" in e for e in report_fail.errors)

    # 2. Diagnostics with new_issues reporting
    class _MockIssue:
        """Mock issue with version and issue id."""

        breaks_in_ha_version = "2025.4.0"
        issue_id = "deprecated_action_issue"

    async def _mock_baseline_issue(blueprint_dict, blueprint_obj, rel_path, domain, diagnostics):
        """Simulate baseline validation appending a new issue."""
        diagnostics.new_issues.append(_MockIssue())

    monkeypatch.setattr(coordinator, "_async_run_baseline_validation", _mock_baseline_issue)
    report_issue = await coordinator.async_validate_local_blueprint_compatibility(
        rel_path, path, content
    )
    assert report_issue.severity == IncompatibilitySeverity.DEPRECATION
    assert report_issue.breaks_in_ha_version == "2025.4.0"
    assert any("Home Assistant issue: deprecated_action_issue" in w for w in report_issue.warnings)


async def test_modernize_preserves_multiline_and_plain_strings() -> None:
    """Test modernize_legacy_blueprint_yaml preserves multiline scalars and non-template text."""
    content = (
        "blueprint:\n"
        "  name: Test Multiline BP\n"
        '  description: "Documentation: use math.floor and | float safely."\n'
        "  domain: automation\n"
        "# Note: service: and platform: should not be replaced in comments\n"
        "action:\n"
        "  - action: notify.notify\n"
        "    data:\n"
        "      message: |\n"
        "        Here is example text:\n"
        "        service: light.turn_on\n"
        "        platform: state\n"
        "        Template inside multiline: {{ math.floor(states('sensor.x') | float * 2) }}\n"
        "  - service: light.turn_on\n"
        "    entity_id: light.kitchen\n"
    )

    modernized = modernize_legacy_blueprint_yaml(content, FunctionalDomain.AUTOMATION)
    # Plain text description preserved
    assert "use math.floor and | float safely." in modernized
    # Comments preserved
    assert "# Note: service: and platform: should not be replaced in comments" in modernized
    # Multiline plain scalar lines preserved
    assert "        service: light.turn_on\n" in modernized
    assert "        platform: state\n" in modernized
    # The numeric filter is independent of the caller's math binding.
    assert "math.floor(states('sensor.x') | float(0) * 2)" in modernized
    # Actual action outside multiline modernized
    assert "  - action: light.turn_on\n" in modernized


async def test_async_generate_modernized_candidate_roundtrip_validation(
    coordinator, monkeypatch
) -> None:
    """Test modernized candidate generation rejects candidates failing round-trip validation."""
    rel_path = "automation/test.yaml"
    full_path = "/config/blueprints/automation/test.yaml"
    content = (
        "blueprint:\n  name: Test\n  domain: automation\naction:\n  - service: light.turn_on\n"
    )

    # 1. Invalid YAML candidate is rejected
    with patch(
        "custom_components.blueprints_updater.coordinator.modernize_legacy_blueprint_yaml",
        return_value="invalid: yaml: [unbalanced",
    ):
        candidate = await coordinator.async_generate_modernized_candidate(
            rel_path, full_path, content, FunctionalDomain.AUTOMATION
        )
        assert candidate is None

    # 2. Candidate that corrupts blueprint section is rejected by structural round-trip
    corrupted_bp = (
        "blueprint:\n"
        "  name: Corrupted Name\n"
        "  domain: automation\n"
        "action:\n"
        "  - action: light.turn_on\n"
    )
    with patch(
        "custom_components.blueprints_updater.coordinator.modernize_legacy_blueprint_yaml",
        return_value=corrupted_bp,
    ):
        candidate = await coordinator.async_generate_modernized_candidate(
            rel_path, full_path, content, FunctionalDomain.AUTOMATION
        )
        assert candidate is None

    # 3. Candidate that corrupts any invariant top-level key is rejected
    from custom_components.blueprints_updater.const import BLUEPRINT_ROUNDTRIP_INVARIANT_KEYS

    for inv_key in BLUEPRINT_ROUNDTRIP_INVARIANT_KEYS:
        inv_content = (
            "blueprint:\n"
            "  name: Test\n"
            "  domain: automation\n"
            f"{inv_key}: original\n"
            "action:\n"
            "  - service: light.turn_on\n"
        )
        corrupted_inv = (
            "blueprint:\n"
            "  name: Test\n"
            "  domain: automation\n"
            f"{inv_key}: corrupted\n"
            "action:\n"
            "  - action: light.turn_on\n"
        )
        with patch(
            "custom_components.blueprints_updater.coordinator.modernize_legacy_blueprint_yaml",
            return_value=corrupted_inv,
        ):
            candidate = await coordinator.async_generate_modernized_candidate(
                rel_path, full_path, inv_content, FunctionalDomain.AUTOMATION
            )
            assert candidate is None


async def test_capture_structural_validation_diagnostics_isolation(hass, monkeypatch) -> None:
    """Test diagnostics capture ignores calls from other tasks and isolates issue registry."""
    import asyncio
    from unittest.mock import MagicMock

    from homeassistant.core import CoreState
    from homeassistant.helpers import frame

    hass.state = CoreState.running
    hass.loop = asyncio.get_running_loop()
    registry = ir.async_get(hass)
    monkeypatch.setattr(registry, "async_schedule_save", MagicMock())
    ir.async_create_issue(
        hass,
        "existing_domain",
        "existing_issue",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="existing",
    )

    base_report = MagicMock()
    monkeypatch.setattr(frame, "report_usage", base_report)

    async with capture_structural_validation_diagnostics(hass) as diagnostics:
        frame.report_usage("validation deprecation", breaks_in_ha_version="2025.6.0")
        ir.async_create_issue(
            hass,
            "automation",
            "validation_task_issue",
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="val_issue",
        )
        ir.async_create_issue(
            hass,
            "existing_domain",
            "existing_issue",
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="existing_mutated",
        )

        async def _unrelated_task() -> None:
            """Simulate an unrelated background task in Home Assistant."""
            frame.report_usage("unrelated integration usage")
            ir.async_create_issue(
                hass,
                "unrelated_domain",
                "unrelated_issue",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="unrelated",
            )

        task = asyncio.create_task(_unrelated_task())
        await task

    # Current task's report captured, unrelated task's report ignored
    captured_whats = [item[1]["what"] for item in diagnostics.reports]
    assert "validation deprecation" in captured_whats
    assert "unrelated integration usage" not in captured_whats
    assert base_report.call_count == 2

    # Validation task issue captured in new_issues and deleted from registry
    assert any(i.issue_id == "validation_task_issue" for i in diagnostics.new_issues)
    assert ("automation", "validation_task_issue") not in registry.issues

    # Existing issue not captured in new_issues and original state restored
    assert all(i.issue_id != "existing_issue" for i in diagnostics.new_issues)
    assert ("existing_domain", "existing_issue") in registry.issues
    existing_entry = registry.issues[("existing_domain", "existing_issue")]
    assert existing_entry.severity == ir.IssueSeverity.WARNING
    assert existing_entry.translation_key == "existing"

    # Unrelated task issue preserved in registry
    assert ("unrelated_domain", "unrelated_issue") in registry.issues


@pytest.mark.parametrize("validation_error", [None, RuntimeError, asyncio.CancelledError])
async def test_capture_diagnostics_restores_issue_notifications(hass, validation_error) -> None:
    """Test restored issues are published and saved even when validation is interrupted."""
    hass.loop = asyncio.get_running_loop()
    registry = ir.async_get(hass)
    with patch.object(registry, "async_schedule_save") as save:
        for issue_id in ("first", "second"):
            ir.async_create_issue(
                hass,
                "automation",
                issue_id,
                is_fixable=False,
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key="original",
            )
        snapshot = dict(registry.issues)
        observed_entries = []

        def observe_restoration(event_type, event_data) -> None:
            """Read restored issue data when the notification is published."""
            assert event_type == ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED
            assert event_data["action"] == "update"
            key = (event_data["domain"], event_data["issue_id"])
            observed_entries.append(registry.issues[key])

        with (
            pytest.raises(validation_error) if validation_error else nullcontext(),
            patch.object(hass.bus, "async_fire", side_effect=observe_restoration),
        ):
            async with capture_structural_validation_diagnostics(hass) as diagnostics:
                for issue_id in ("first", "second", "first"):
                    ir.async_create_issue(
                        hass,
                        "automation",
                        issue_id,
                        is_fixable=False,
                        is_persistent=True,
                        severity=ir.IssueSeverity.ERROR,
                        translation_key="temporary",
                    )
                observed_entries.clear()
                save.reset_mock()
                if validation_error:
                    raise validation_error()

        assert observed_entries == list(snapshot.values())
        assert registry.issues == snapshot
        assert diagnostics.new_issues == []
        save.assert_called_once_with()


async def test_setup_entry_ha_running_triggers_compatibility_guard(hass) -> None:
    """Test async_setup_entry schedules compatibility guard immediately when HA is running."""
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.data = {}
    entry.options = MappingProxyType({CONF_CHECK_COMPATIBILITY: True})
    entry.add_update_listener = MagicMock(return_value=lambda: None)
    entry.async_on_unload = MagicMock()

    hass.state = CoreState.running
    hass.is_running = True
    hass.config_entries = MagicMock()
    hass.config_entries.async_update_entry = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock(return_value=True)
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    hass.bus.async_listen_once = MagicMock()

    coordinator_mock = MagicMock(spec=BlueprintUpdateCoordinator)
    coordinator_mock.async_setup = AsyncMock()
    coordinator_mock.async_config_entry_first_refresh = AsyncMock()
    coordinator_mock.async_schedule_post_update_compatibility_guard = MagicMock()
    coordinator_mock.data = {}

    with patch(
        "custom_components.blueprints_updater.BlueprintUpdateCoordinator",
        return_value=coordinator_mock,
    ):
        assert await async_setup_entry(hass, entry) is True

    coordinator_mock.async_schedule_post_update_compatibility_guard.assert_called_once()
    hass.bus.async_listen_once.assert_not_called()


async def test_setup_entry_ha_not_running_waits_for_startup_event(hass) -> None:
    """Test async_setup_entry registers startup listener when HA is not running."""
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.data = {}
    entry.options = MappingProxyType({CONF_CHECK_COMPATIBILITY: True})
    entry.add_update_listener = MagicMock(return_value=lambda: None)
    entry.async_on_unload = MagicMock()

    hass.state = CoreState.not_running
    hass.is_running = False
    hass.config_entries = MagicMock()
    hass.config_entries.async_update_entry = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock(return_value=True)
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)

    startup_listener = None

    def _mock_listen_once(event_type, callback):
        """Capture registered startup listener."""
        nonlocal startup_listener
        startup_listener = callback
        return MagicMock()

    hass.bus.async_listen_once = MagicMock(side_effect=_mock_listen_once)

    coordinator_mock = MagicMock(spec=BlueprintUpdateCoordinator)
    coordinator_mock.async_setup = AsyncMock()
    coordinator_mock.async_config_entry_first_refresh = AsyncMock()
    coordinator_mock.async_schedule_post_update_compatibility_guard = MagicMock()
    coordinator_mock.data = {}

    with patch(
        "custom_components.blueprints_updater.BlueprintUpdateCoordinator",
        return_value=coordinator_mock,
    ):
        assert await async_setup_entry(hass, entry) is True

    assert startup_listener is not None
    coordinator_mock.async_schedule_post_update_compatibility_guard.assert_not_called()

    # Simulate HA startup event firing
    startup_listener(None)
    coordinator_mock.async_schedule_post_update_compatibility_guard.assert_called_once()


async def test_schedule_post_update_guard_disabled(coordinator) -> None:
    """Test scheduling compatibility guard when check_compatibility is disabled."""
    coordinator.config_entry.options = MappingProxyType({CONF_CHECK_COMPATIBILITY: False})
    task = coordinator.async_schedule_post_update_compatibility_guard()
    assert task is None
    assert coordinator._post_ha_update_task is None


async def test_schedule_post_update_guard_lifecycle_and_deduplication(coordinator) -> None:
    """Test scheduling compatibility guard deduplication, completion, and cleanup."""
    coordinator.config_entry.options = MappingProxyType({CONF_CHECK_COMPATIBILITY: True})
    guard_executed = False

    async def _mock_guard(force: bool = False) -> None:
        """Mock compatibility guard execution."""
        nonlocal guard_executed
        guard_executed = True

    coordinator.async_run_post_update_compatibility_guard = _mock_guard
    task1 = coordinator.async_schedule_post_update_compatibility_guard()
    assert task1 is not None
    assert coordinator._post_ha_update_task is task1

    # Scheduling again while active returns same task
    task2 = coordinator.async_schedule_post_update_compatibility_guard()
    assert task2 is task1

    await task1
    assert guard_executed
    # Reference should be cleared after completion
    assert coordinator._post_ha_update_task is None


async def test_schedule_post_update_guard_error_handling(coordinator) -> None:
    """Test that unexpected exceptions during post-update check are caught and cleared."""
    coordinator.config_entry.options = MappingProxyType({CONF_CHECK_COMPATIBILITY: True})

    async def _failing_guard(force: bool = False) -> None:
        """Simulate failing compatibility guard execution."""
        raise RuntimeError("simulated error")

    coordinator.async_run_post_update_compatibility_guard = _failing_guard
    task = coordinator.async_schedule_post_update_compatibility_guard()
    assert task is not None

    # Should complete without propagating the exception to caller
    await task
    assert coordinator._post_ha_update_task is None


async def test_unload_cancels_post_update_guard_task(coordinator) -> None:
    """Test that unloading and cancellation cancels running post-update check."""
    coordinator.config_entry.options = MappingProxyType({CONF_CHECK_COMPATIBILITY: True})

    started = asyncio.Event()
    stop_event = asyncio.Event()
    cancelled = False

    async def _long_running(force: bool = False) -> None:
        """Simulate a long-running compatibility guard task."""
        nonlocal cancelled
        started.set()
        try:
            await stop_event.wait()
        except asyncio.CancelledError:
            cancelled = True
            raise

    coordinator.async_run_post_update_compatibility_guard = _long_running
    task = coordinator.async_schedule_post_update_compatibility_guard()
    assert task is not None
    assert not task.done()

    # Ensure the task has entered execution and reached sleep
    await started.wait()

    # Cancel via coordinator unload hook
    coordinator._async_cancel_background_task()
    assert task.cancelling() > 0 or task.cancelled()

    # Shutdown should also clean up
    await coordinator.async_shutdown()
    assert coordinator._post_ha_update_task is None
    assert cancelled
    assert task.cancelled()


async def test_async_unload_entry_cleans_up_coordinator(hass) -> None:
    """Test that async_unload_entry shuts down coordinator and unloads entry."""
    entry = MagicMock()
    entry.entry_id = "test_entry"
    coordinator_mock = MagicMock(spec=BlueprintUpdateCoordinator)
    coordinator_mock.async_shutdown = AsyncMock()
    hass.data = {DOMAIN: {"coordinators": {entry.entry_id: coordinator_mock}}}
    hass.config_entries = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)

    assert await async_unload_entry(hass, entry) is True
    coordinator_mock.async_shutdown.assert_awaited_once()
    assert entry.entry_id not in hass.data[DOMAIN]["coordinators"]


def test_modernize_math_conversions() -> None:
    """Test modernize_legacy_blueprint_yaml converts math.floor and math.ceil to round filters."""
    content = (
        "blueprint:\n"
        "  name: Math Test\n"
        "  domain: automation\n"
        "trigger:\n"
        '  - trigger: template\n    value_template: "{{ math.floor(1.5) }}"\n'
        '  - trigger: template\n    value_template: "{{ math.ceil(1.2) }}"\n'
        '  - trigger: template\n    value_template: "{{ math.floor(math.ceil(2.3)) }}"\n'
        '  - trigger: template\n    value_template: "{{ math.sin(0.5) }}"\n'
    )
    modernized = modernize_legacy_blueprint_yaml(content, FunctionalDomain.AUTOMATION)
    assert "{{ ((1.5) | round(0, 'floor')) }}" in modernized
    assert "{{ ((1.2) | round(0, 'ceil')) }}" in modernized
    assert "{{ ((2.3) | round(0, 'ceil')) }}" in modernized
    assert "{{ sin(0.5) }}" in modernized
    assert "math.floor" not in modernized
    assert "math.ceil" not in modernized
    assert "math.sin" not in modernized


def test_modernize_math_rejections() -> None:
    """Test modernize_legacy_blueprint_yaml rejects unsafe math candidates."""
    base = (
        "blueprint:\n"
        "  name: Math Rejection Test\n"
        "  domain: automation\n"
        "trigger:\n"
        '  - trigger: template\n    value_template: "{}"\n'
    )

    unsafe_cases = [
        "{{ math.floor }}",
        "{{ math.floor() }}",
        "{{ math.floor(1, 2) }}",
        "{{ math.floor(1 }}",
        "{{ math.ceil }}",
        "{{ math.ceil() }}",
        "{{ math.ceil(1, 2) }}",
        "{{ math.unknown(1) }}",
        "{{ math.isclose(1, 2) }}",
    ]

    for expr in unsafe_cases:
        content = base.format(expr)
        modernized = modernize_legacy_blueprint_yaml(content, FunctionalDomain.AUTOMATION)
        # Should reject conversion and revert to original content
        assert modernized == content, f"Expected candidate with {expr} to be rejected"


async def test_live_template_registries(coordinator, hass) -> None:
    """The next scan must see changes to the actual HA render environment."""
    source = "{{ future_decoder(payload) }}"
    template = Template(source, hass)
    env = coordinator._template_environment(template)
    validate = coordinator._validate_template_value
    assert validate(source, "")
    env.filters["future_decoder"] = env.filters["from_json"]
    error = validate(source, "")
    assert error
    assert "| future_decoder" in error[1]
    env.globals["future_decoder"] = env.globals["dict"]
    assert template.async_render({"payload": {"key": 1}}, parse_result=False) == "{'key': 1}"
    assert validate(source, "") is None
    del env.globals["future_decoder"]
    assert validate(source, "")
    assert validate("{{ future_decoder(x) if future_decoder is defined else x }}", "") is None
    assert validate("{{ future_decoder(x) }} {{ future_decoder is defined }}", "")
    assert validate("{% if future_decoder is undefined %}{{ future_decoder(x) }}{% endif %}", "")
    assert not validate("{{ future_decoder is defined and future_decoder(x) }}", "")
    assert not validate("{% if future_decoder is defined %}{{ future_decoder(x) }}{% endif %}", "")


@pytest.mark.parametrize("default", ["state", "event"])
def test_input_trigger_preserves_literal_comparisons(default) -> None:
    """The trigger input can select state regardless of its declared default."""
    content = (
        "blueprint:\n  name: Literal\n  domain: automation\n"
        f"  input:\n    kind:\n      default: {default}\n"
        "triggers:\n  - trigger: !input kind\n    entity_id: sensor.message\n"
        '    to: "state_\\x7b\\x7b 5 | int }}"\n'
        "  - trigger: template\n    value_template: '{{ math . pi > 3 }}'\n"
        "actions: []\n"
    )
    assert modernize_legacy_blueprint_yaml(content, FunctionalDomain.AUTOMATION) == content.replace(
        "math . pi", "pi"
    )


@pytest.mark.parametrize("field", ["from", "to", "not_from", "not_to"])
async def test_state_trigger_literals(coordinator, field) -> None:
    """Core matches state strings verbatim, including list entries that look like Jinja."""
    content = (
        "blueprint:\n  name: Literal\n  domain: automation\n"
        "triggers:\n  - trigger: state\n    entity_id: sensor.message\n"
        f'    {field}: ["{{{{ math . pi }}}}", "{{{{ custom_fn() }}}}"]\n'
        "actions: []\n"
    )
    assert not coordinator._validate_template_value(yaml_util.parse_yaml(content), "")
    assert modernize_legacy_blueprint_yaml(content, FunctionalDomain.AUTOMATION) == content


@pytest.mark.parametrize(
    "source",
    [
        "{{ states('sun.sun') }}",
        "{{ 'sun.sun' | states }}",
        "{{ 'sun.sun' is is_state('above_horizon') }}",
    ],
)
async def test_limited_template_registries(coordinator, hass, source) -> None:
    """Match Core's limited render without blocking full template triggers or payloads."""
    template = Template(source, hass)
    with pytest.raises(TemplateError, match=r"limited templates|No (filter|test) named"):
        template.async_render(limited=True)
    validate = coordinator._validate_template_value
    for config in (
        {"trigger_variables": {"x": source}},
        {"trigger": [{"platform": "event", "event_data": {"x": source}}]},
        {"triggers": [{"trigger": "mqtt", "topic": source}]},
        {"sequence": [{"wait_for_trigger": [{"trigger": "time", "at": source}]}]},
        {"conditions": [{"condition": "template", "enabled": source}]},
    ):
        error = validate(config, "")
        assert error
        assert "limited templates" in error[1]
    assert not validate({"trigger": [{"platform": "template", "value_template": source}]}, "")
    assert not validate({"action": [{"event_data": {"topic": source}}]}, "")
    payload = {"conditions": {"enabled": source}}
    assert not validate({"actions": [{"event": "example", "event_data": payload}]}, "")


async def test_filter_call_in_script_sequence(coordinator) -> None:
    """A filter name may be bound by an earlier script action."""
    step = {"variables": {"parsed": "{{ from_json(payload) }}"}}
    error = coordinator._validate_template_value({"sequence": [step]}, "")
    assert error
    assert error[0] == "sequence[0].variables.parsed"
    assert "| from_json" in error[1]

    binding = {"variables": {"from_json": "{{ decoder }}"}}
    assert coordinator._validate_template_value({"sequence": [binding, step]}, "") is None


@pytest.mark.parametrize("payload", ["data", "event_data"])
async def test_template_validation_distinguishes_alias_payloads(coordinator, payload) -> None:
    """Literal action labels are not templates, but identically named payload values are."""
    action = {"alias": "Room {{ math.pi }}"}
    assert coordinator._validate_template_value({"action": [action]}, "") is None
    nested = {**action, payload: {"alias": "{{ invalid syntax here {{"}}
    error = coordinator._validate_template_value({"action": [nested]}, "")
    assert error
    assert error[0] == f"action[0].{payload}.alias"


async def test_validate_blueprint_compatibility_skips_metadata_templates(coordinator) -> None:
    """Test that template syntax in blueprint metadata description is excluded from validation."""
    rel_path = "automation/tmpl_meta.yaml"
    full_path = "/config/blueprints/automation/tmpl_meta.yaml"
    content = (
        "blueprint:\n"
        "  name: Meta Template Test\n"
        "  description: 'Example: {{ invalid syntax here {{'\n"
        "  domain: automation\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: binary_sensor.motion\n"
        "action:\n"
        "  - action: light.turn_on\n"
        "    target:\n"
        "      entity_id: light.living_room\n"
    )
    report = await coordinator.async_validate_local_blueprint_compatibility(
        rel_path, full_path, content
    )
    assert all("Template compatibility error" not in err for err in report.errors)


def test_diff_structural_configs_top_level_plural_keys() -> None:
    """Test diff_structural_configs skips deprecation inference for top-level plural aliases."""
    input_cfg = {
        "trigger": [{"platform": "state", "entity_id": "binary_sensor.test"}],
        "action": [
            {
                "service": "light.turn_on",
                "target": {"entity_id": "light.test"},
            }
        ],
    }
    validated_cfg = {
        "triggers": [{"platform": "state", "entity_id": "binary_sensor.test"}],
        "actions": [
            {
                "action": "light.turn_on",
                "target": {"entity_id": "light.test"},
            }
        ],
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert "trigger" not in diagnostics.deprecated_keys
    assert "action" not in diagnostics.deprecated_keys
    assert "trigger" not in diagnostics.renamed_keys
    assert "action" not in diagnostics.renamed_keys
    # Nested service -> action must be detected
    assert diagnostics.renamed_keys.get("service") == "action"


def test_diff_structural_configs_nested_trigger_groups_not_deprecated() -> None:
    """Test diff_structural_configs unwraps nested triggers and avoids deprecated warnings."""
    input_cfg = {
        "triggers": [
            {
                "triggers": [
                    {"platform": "state", "entity_id": "binary_sensor.test1"},
                    {"platform": "state", "entity_id": "binary_sensor.test2"},
                ]
            },
            {"platform": "state", "entity_id": "binary_sensor.test3"},
        ]
    }
    validated_cfg = {
        "triggers": [
            {"platform": "state", "entity_id": "binary_sensor.test1"},
            {"platform": "state", "entity_id": "binary_sensor.test2"},
            {"platform": "state", "entity_id": "binary_sensor.test3"},
        ]
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert "triggers" not in diagnostics.deprecated_keys
    assert diagnostics.deprecated_keys == []


def test_flatten_trigger_list() -> None:
    """Test _flatten_trigger_list recursively flattens single-key trigger/triggers dicts."""
    from custom_components.blueprints_updater.coordinator import (
        _flatten_trigger_list,
        _is_nested_trigger_group,
    )

    nested = [
        {"triggers": [{"platform": "state", "entity_id": "binary_sensor.a"}]},
        {"trigger": [{"platform": "event", "event_type": "b"}]},
        {"platform": "time", "at": "12:00:00"},
    ]
    flattened = _flatten_trigger_list(nested)
    assert len(flattened) == 3
    assert flattened[0] == {"platform": "state", "entity_id": "binary_sensor.a"}
    assert flattened[1] == {"platform": "event", "event_type": "b"}
    assert flattened[2] == {"platform": "time", "at": "12:00:00"}

    # Multi-key mappings remain unflattened
    multi_key = [{"triggers": [{"platform": "state"}], "id": "my_group"}]
    assert _flatten_trigger_list(multi_key) == multi_key
    assert not _is_nested_trigger_group(multi_key[0])

    # Empty groups are handled
    empty_triggers = [{"triggers": []}]
    empty_trigger = [{"trigger": []}]
    assert _flatten_trigger_list(empty_triggers) == []
    assert _flatten_trigger_list(empty_trigger) == []
    assert _is_nested_trigger_group(empty_triggers[0])
    assert _is_nested_trigger_group(empty_trigger[0])

    # Nested groups recurse through both trigger and triggers wrappers
    deep_nested = [
        {
            "triggers": [
                {
                    "trigger": [
                        {"platform": "state", "entity_id": "binary_sensor.deep"},
                    ]
                }
            ]
        }
    ]
    assert _flatten_trigger_list(deep_nested) == [
        {"platform": "state", "entity_id": "binary_sensor.deep"}
    ]

    # Non-list mappings remain unflattened
    non_list_val = [{"triggers": "invalid_string"}]
    assert _flatten_trigger_list(non_list_val) == non_list_val
    assert not _is_nested_trigger_group(non_list_val[0])


def test_diff_structural_configs_trigger_flattening_restricted_to_trigger_paths() -> None:
    """Test trigger list flattening is restricted to known trigger configuration paths."""
    input_actions = {
        "actions": [
            {"trigger": [{"platform": "state", "entity_id": "binary_sensor.test"}]},
            {"action": "light.turn_on", "target": {"entity_id": "light.a"}},
        ]
    }
    validated_actions = {
        "actions": [
            {"trigger": [{"platform": "state", "entity_id": "binary_sensor.test"}]},
            {"action": "light.turn_on", "target": {"entity_id": "light.a"}},
        ]
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_actions, validated_actions, diagnostics)
    assert diagnostics.deprecated_keys == []
    assert diagnostics.renamed_keys == {}


def test_diff_structural_configs_empty_nested_trigger_group() -> None:
    """Test diff_structural_configs handles empty nested trigger groups cleanly."""
    input_cfg = {
        "triggers": [
            {"triggers": []},
            {"platform": "state", "entity_id": "binary_sensor.test"},
        ]
    }
    validated_cfg = {
        "triggers": [
            {"platform": "state", "entity_id": "binary_sensor.test"},
        ]
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)
    assert "triggers" not in diagnostics.deprecated_keys
    assert diagnostics.deprecated_keys == []


def test_derive_substituted_baseline_config(hass) -> None:
    """Test _derive_substituted_baseline_config builds config for executable blueprints."""
    from homeassistant.components.blueprint.models import Blueprint

    from custom_components.blueprints_updater.blueprint_validation import (
        get_blueprint_schema,
    )

    schema = get_blueprint_schema("automation")
    valid_dict: dict[str, object] = {
        "blueprint": {
            "name": "Test",
            "domain": "automation",
            "input": {
                "test_entity": {
                    "name": "Entity",
                    "selector": {"entity": {}},
                }
            },
        },
        "trigger": [{"platform": "state", "entity_id": "!input test_entity"}],
        "action": [{"action": "light.turn_on"}],
    }
    bp_obj = Blueprint(valid_dict, schema=schema)
    res = BlueprintUpdateCoordinator._derive_substituted_baseline_config(
        valid_dict, bp_obj, "automation/test.yaml", FunctionalDomain.AUTOMATION
    )
    assert res is not None
    assert "trigger" in res or "triggers" in res

    # Non-executable blueprint returns None
    invalid_dict: dict[str, object] = {
        "blueprint": {"name": "Empty", "domain": "automation"},
    }
    bp_empty = Blueprint(invalid_dict, schema=schema)
    res_none = BlueprintUpdateCoordinator._derive_substituted_baseline_config(
        invalid_dict, bp_empty, "automation/empty.yaml", FunctionalDomain.AUTOMATION
    )
    assert res_none is None


async def test_post_update_guard_does_not_persist_version_on_exception(
    coordinator: BlueprintUpdateCoordinator, hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that HA version is NOT persisted if an exception occurs during blueprint scan."""
    hass.config.version = "2026.10.0"
    coordinator._last_ha_version = "2026.9.0"
    coordinator.config_entry.options = MappingProxyType({CONF_CHECK_COMPATIBILITY: True})

    monkeypatch.setattr(
        coordinator,
        "async_scan_all_local_blueprint_files",
        AsyncMock(side_effect=RuntimeError("Filesystem scan error")),
    )
    save_spy = AsyncMock(side_effect=coordinator.async_save_ha_version)
    monkeypatch.setattr(coordinator, "async_save_ha_version", save_spy)

    with pytest.raises(RuntimeError, match="Filesystem scan error"):
        await coordinator.async_run_post_update_compatibility_guard()

    save_spy.assert_not_called()
    assert coordinator._last_ha_version == "2026.9.0"


async def test_post_update_guard_does_not_persist_version_on_timeout(
    coordinator: BlueprintUpdateCoordinator, hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that HA version is NOT persisted if validation times out."""
    hass.config.version = "2026.10.0"
    coordinator._last_ha_version = "2026.9.0"
    coordinator.config_entry.options = MappingProxyType({CONF_CHECK_COMPATIBILITY: True})

    monkeypatch.setattr(
        coordinator,
        "async_scan_all_local_blueprint_files",
        AsyncMock(
            return_value={
                "/config/blueprints/automation/test.yaml": {
                    "relative_path": "automation/test.yaml",
                    "content": "blueprint: ...",
                    "domain": "automation",
                    "local_hash": "hash1",
                }
            }
        ),
    )
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(side_effect=TimeoutError()),
    )
    save_spy = AsyncMock(side_effect=coordinator.async_save_ha_version)
    monkeypatch.setattr(coordinator, "async_save_ha_version", save_spy)

    await coordinator.async_run_post_update_compatibility_guard()

    save_spy.assert_not_called()
    assert coordinator._last_ha_version == "2026.9.0"


@pytest.mark.parametrize("edit_after_validation", [False, True])
async def test_post_update_guard_persists_version_on_clean_completion(
    coordinator: BlueprintUpdateCoordinator,
    hass,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    edit_after_validation: bool,
) -> None:
    """Test that HA version is persisted when all scans and validations succeed cleanly."""
    hass.config.version = "2026.10.0"
    coordinator._last_ha_version = "2026.9.0"
    coordinator.config_entry.options = MappingProxyType({CONF_CHECK_COMPATIBILITY: True})

    monkeypatch.setattr(hass.config, "path", lambda *parts: str(tmp_path.joinpath(*parts)))
    relative_path = "automation/test.yaml"
    path = tmp_path / "blueprints" / relative_path
    path.parent.mkdir(parents=True)
    content = "blueprint:\n  name: Original\n  domain: automation\n"
    path.write_text(content, encoding="utf-8")
    digest = hashlib.sha256(content.encode()).hexdigest()
    clean_report = CompatibilityReport(severity=None)
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(return_value=clean_report),
    )
    real_save = coordinator.async_save_ha_version

    async def save_after_validation(*args, **kwargs):
        """Edit after the final guard walk and before the actual version write."""
        if edit_after_validation:
            path.write_text(content.replace("Original", "Edited"), encoding="utf-8")
        return await real_save(*args, **kwargs)

    save_spy = AsyncMock(side_effect=save_after_validation)
    monkeypatch.setattr(coordinator, "async_save_ha_version", save_spy)

    await coordinator.async_run_post_update_compatibility_guard()

    save_spy.assert_awaited_once_with(
        "2026.10.0",
        expected_generation=0,
        expected_cancel_generation=0,
        validated_files={relative_path: digest},
    )
    assert coordinator._last_ha_version == ("2026.9.0" if edit_after_validation else "2026.10.0")
    assert coordinator._guard_pass_incomplete is edit_after_validation


async def test_post_update_guard_initial_boot_retried_after_interruption(
    coordinator: BlueprintUpdateCoordinator, hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that HA version is not persisted when first boot scan is interrupted, allowing retry."""
    hass.config.version = "2026.10.0"
    coordinator._last_ha_version = None
    coordinator.config_entry.options = MappingProxyType({CONF_CHECK_COMPATIBILITY: True})

    monkeypatch.setattr(
        coordinator,
        "async_scan_all_local_blueprint_files",
        AsyncMock(side_effect=RuntimeError("Interrupted scan")),
    )
    save_spy = AsyncMock(side_effect=coordinator.async_save_ha_version)
    monkeypatch.setattr(coordinator, "async_save_ha_version", save_spy)

    with pytest.raises(RuntimeError, match="Interrupted scan"):
        await coordinator.async_run_post_update_compatibility_guard()

    save_spy.assert_not_called()
    assert coordinator._last_ha_version is None
    assert await coordinator.async_check_ha_version_update() is True


def test_detect_unsupported_yaml_constructs() -> None:
    """Test AST detection of unsupported YAML constructs for automated modernization."""
    # Anchors
    anchor_yaml = (
        "blueprint:\n"
        "  name: Anchor\n"
        "variables: &var\n"
        "  val: 1\n"
        "action:\n"
        "  - service: light.turn_on\n"
    )
    assert detect_unsupported_yaml_constructs(anchor_yaml) is not None
    assert "anchors" in str(detect_unsupported_yaml_constructs(anchor_yaml))

    # Aliases
    alias_yaml = "blueprint:\n  name: Alias\naction:\n  - service: light.turn_on\n    data: *var\n"
    assert detect_unsupported_yaml_constructs(alias_yaml) is not None
    assert "alias" in str(detect_unsupported_yaml_constructs(alias_yaml)).lower()

    # Flow-style mapping in action
    flow_action_yaml = "blueprint:\n  name: Flow Action\naction: [{service: light.turn_on}]\n"
    assert detect_unsupported_yaml_constructs(flow_action_yaml) is not None
    assert "flow-style mapping" in str(detect_unsupported_yaml_constructs(flow_action_yaml))

    # Flow-style mapping in trigger
    flow_trigger_yaml = (
        "blueprint:\n"
        "  name: Flow Trigger\n"
        "trigger: [{platform: state, entity_id: light.foo}]\n"
        "action:\n"
        "  - service: light.turn_on\n"
    )
    assert detect_unsupported_yaml_constructs(flow_trigger_yaml) is not None
    assert "flow-style mapping" in str(detect_unsupported_yaml_constructs(flow_trigger_yaml))

    # Invalid YAML syntax
    invalid_yaml = "blueprint:\n  name: [unclosed"
    assert detect_unsupported_yaml_constructs(invalid_yaml) is not None

    # Normal block YAML with flow scalar list
    normal_yaml = (
        "blueprint:\n"
        "  name: Normal\n"
        "action:\n"
        "  - service: light.turn_on\n"
        "    target:\n"
        "      entity_id: [light.a, light.b]\n"
    )
    assert detect_unsupported_yaml_constructs(normal_yaml) is None

    # Home Assistant !input custom tag parses successfully without standard
    # PyYAML constructor failure
    input_tag_yaml = (
        "blueprint:\n"
        "  name: HA Input Tag\n"
        "action:\n"
        "  - service: light.turn_on\n"
        "    target:\n"
        "      entity_id: !input target_light\n"
    )
    assert detect_unsupported_yaml_constructs(input_tag_yaml) is None


def test_modernize_preserves_variables_and_trigger_variables() -> None:
    """Test modernize_legacy_blueprint_yaml strictly constrains action/trigger transformations."""
    content = (
        "blueprint:\n"
        "  name: Variable Isolation\n"
        "  domain: automation\n"
        "variables:\n"
        '  service: "my_custom_service"\n'
        '  service_template: "tpl_val"\n'
        '  platform: "ios"\n'
        "trigger_variables:\n"
        '  platform: "custom_trigger"\n'
        '  service: "custom_service"\n'
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: input_boolean.test\n"
        "action:\n"
        "  - service: light.turn_on\n"
        "    data_template:\n"
        "      brightness: 255\n"
    )
    modernized = modernize_legacy_blueprint_yaml(content, FunctionalDomain.AUTOMATION)

    # In variables and trigger_variables, keys must remain untouched
    assert '  service: "my_custom_service"' in modernized
    assert '  service_template: "tpl_val"' in modernized
    assert '  platform: "ios"' in modernized
    assert '  platform: "custom_trigger"' in modernized
    assert '  service: "custom_service"' in modernized

    # In trigger and action, legacy keywords must be modernized
    assert "  - trigger: state\n" in modernized
    assert "  - action: light.turn_on\n" in modernized
    assert "    data:\n" in modernized

    # Parsed AST round-trip verification
    orig_parsed = yaml_util.parse_yaml(content)
    mod_parsed = yaml_util.parse_yaml(modernized)
    assert isinstance(orig_parsed, dict)
    assert isinstance(mod_parsed, dict)
    assert orig_parsed["variables"] == mod_parsed["variables"]
    assert orig_parsed["trigger_variables"] == mod_parsed["trigger_variables"]
    assert orig_parsed["blueprint"] == mod_parsed["blueprint"]


def test_modernize_target_blocks_isolated_to_action_sections() -> None:
    """Test modernize_legacy_blueprint_yaml constrains target block wrapping to action sections."""
    content = (
        "blueprint:\n"
        "  name: Scalar and Non-Action Preservation\n"
        "  domain: automation\n"
        "  description: |\n"
        "    Example configuration:\n"
        "    action: light.turn_on\n"
        "    entity_id: light.living_room\n"
        "variables:\n"
        "  action: light.turn_on\n"
        "  entity_id: light.kitchen\n"
        "action:\n"
        "  - action: light.turn_on\n"
        "    entity_id: light.patio\n"
    )
    modernized = modernize_legacy_blueprint_yaml(content, FunctionalDomain.AUTOMATION)

    # In blueprint description multiline scalar, target should NOT be wrapped
    assert (
        "Example configuration:\n    action: light.turn_on\n    entity_id: light.living_room\n"
    ) in modernized
    # In variables, target should NOT be wrapped
    assert "variables:\n  action: light.turn_on\n  entity_id: light.kitchen\n" in modernized
    # In action section, target MUST be wrapped
    assert (
        "action:\n  - action: light.turn_on\n    target:\n      entity_id: light.patio\n"
    ) in modernized

    parsed = yaml_util.parse_yaml(modernized)
    assert isinstance(parsed, dict)
    assert parsed["variables"] == {"action": "light.turn_on", "entity_id": "light.kitchen"}
    assert parsed["action"][0]["target"] == {"entity_id": "light.patio"}


def test_modernize_handles_quoted_keys() -> None:
    """Test modernize_legacy_blueprint_yaml preserves quotes on quoted keys."""
    content = (
        "blueprint:\n"
        "  name: Quoted Keys\n"
        "  domain: automation\n"
        "trigger:\n"
        '  - "platform": state\n'
        "    entity_id: input_boolean.test\n"
        "action:\n"
        "  - 'service': light.turn_on\n"
        "    'data_template':\n"
        "      brightness: 255\n"
        "    'entity_id': light.living_room\n"
    )
    modernized = modernize_legacy_blueprint_yaml(content, FunctionalDomain.AUTOMATION)

    assert '  - "trigger": state\n' in modernized
    assert "  - 'action': light.turn_on\n" in modernized
    assert "    'data':\n" in modernized
    assert "    target:\n" in modernized
    assert "      'entity_id': light.living_room\n" in modernized

    parsed = yaml_util.parse_yaml(modernized)
    assert isinstance(parsed, dict)
    action_list = parsed["action"]
    assert isinstance(action_list, list)
    first_action = action_list[0]
    assert isinstance(first_action, dict)
    assert first_action["action"] == "light.turn_on"
    target = first_action["target"]
    assert isinstance(target, dict)
    assert target["entity_id"] == "light.living_room"


async def test_async_generate_modernized_candidate_rejects_unsupported_constructs(
    coordinator: BlueprintUpdateCoordinator,
) -> None:
    """Test candidate generator rejects blueprints with unsupported constructs like anchors."""
    anchor_content = (
        "blueprint:\n"
        "  name: Anchor Blueprint\n"
        "  domain: automation\n"
        "variables: &v\n"
        "  x: 1\n"
        "action:\n"
        "  - service: light.turn_on\n"
    )
    candidate = await coordinator.async_generate_modernized_candidate(
        "automation/anchor.yaml",
        "/config/blueprints/automation/anchor.yaml",
        anchor_content,
        FunctionalDomain.AUTOMATION,
    )
    assert candidate is None

    flow_content = (
        "blueprint:\n"
        "  name: Flow Blueprint\n"
        "  domain: automation\n"
        "action: [{service: light.turn_on}]\n"
    )
    flow_candidate = await coordinator.async_generate_modernized_candidate(
        "automation/flow.yaml",
        "/config/blueprints/automation/flow.yaml",
        flow_content,
        FunctionalDomain.AUTOMATION,
    )
    assert flow_candidate is None


def test_wrap_action_target_preserves_subsequent_fields() -> None:
    """Test target wrapping retains all fields when target block precedes other fields."""
    content = (
        "blueprint:\n"
        "  name: Existing Target\n"
        "  domain: automation\n"
        "action:\n"
        "  - service: light.turn_on\n"
        "    target:\n"
        "      entity_id: light.living_room\n"
        "    data:\n"
        "      brightness: 150\n"
        "    response_variable: result\n"
        "    continue_on_error: true\n"
    )
    modernized = modernize_legacy_blueprint_yaml(content, domain=FunctionalDomain.AUTOMATION)
    assert "action: light.turn_on" in modernized
    assert "target:" in modernized
    assert "brightness: 150" in modernized
    assert "response_variable: result" in modernized
    assert "continue_on_error: true" in modernized
    parsed = yaml_util.parse_yaml(modernized)
    assert isinstance(parsed, dict)
    act = parsed["action"][0]
    assert act["action"] == "light.turn_on"
    assert act["target"]["entity_id"] == "light.living_room"
    assert act["data"]["brightness"] == 150
    assert act["response_variable"] == "result"
    assert act["continue_on_error"] is True


async def test_post_update_compatibility_guard_handles_timeout(
    coordinator: BlueprintUpdateCoordinator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test post-update guard gracefully handles per-blueprint validation timeouts."""
    full_path = "/config/blueprints/automation/slow.yaml"
    rel_path = "automation/slow.yaml"

    monkeypatch.setattr(
        coordinator,
        "async_scan_all_local_blueprint_files",
        AsyncMock(
            return_value={
                full_path: {
                    "relative_path": rel_path,
                    "content": "blueprint:\n  name: Slow\n  domain: automation\n",
                    "domain": FunctionalDomain.AUTOMATION,
                    "local_hash": "slow_hash",
                }
            }
        ),
    )

    async def _slow_validation(*args: object, **kwargs: object) -> None:
        """Simulate a validation that exceeds timeout."""
        raise TimeoutError

    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        _slow_validation,
    )
    issue_mock = MagicMock()
    monkeypatch.setattr(coordinator, "_async_create_incompatibility_issue", issue_mock)

    await coordinator.async_run_post_update_compatibility_guard(force=True)
    issue_mock.assert_not_called()


def test_modernization_uses_active_registry() -> None:
    """Do not offer rewrites after a global or filter disappears or changes."""
    env = TemplateEnvironment(None)
    source = "action:\n  - data:\n      x: '{{ math.sin(1) }}'\n      y: '{{ math.ceil(1.25) }}'\n"
    modernized = modernize_legacy_blueprint_yaml(source, env=env)
    assert "{{ sin(1) }}" in modernized
    assert "| round(" in modernized
    env.filters["round"] = lambda value, precision, method: float(math.ceil(value))
    only_ceil = "action:\n  - data:\n      y: '{{ math.ceil(1.25) is integer }}'\n"
    assert modernize_legacy_blueprint_yaml(only_ceil, env=env) == only_ceil
    del env.globals["sin"]
    del env.filters["round"]
    assert modernize_legacy_blueprint_yaml(source, env=env) == source
    env.filters["round"] = lambda value, precision, method: round(value, precision)
    assert modernize_legacy_blueprint_yaml(source, env=env) == source
    env = TemplateEnvironment(None)
    env.globals["sin"] = env.globals["dict"]
    only_sin = "action:\n  - data:\n      x: '{{ math.sin(1) }}'\n"
    assert modernize_legacy_blueprint_yaml(only_sin, env=env) == only_sin
    env = TemplateEnvironment(None)
    env.globals["math"] = env.globals["dict"]
    assert modernize_legacy_blueprint_yaml(only_sin, env=env) == only_sin


def test_block_scalar_preservation_uses_ast_not_indentation() -> None:
    """Test block scalar preservation handles explicit indentation indicator."""
    content = (
        "blueprint:\n"
        "  name: Block Scalar Test\n"
        "  domain: automation\n"
        "action:\n"
        "  - choose:\n"
        "      - conditions: []\n"
        "        sequence:\n"
        "          - description: |2\n"
        "              line 1: service: light.turn_on\n"
        "              line 2: platform: state\n"
        "          - service: light.turn_off\n"
    )
    modernized = modernize_legacy_blueprint_yaml(content, domain=FunctionalDomain.AUTOMATION)
    assert "line 1: service: light.turn_on" in modernized
    assert "action: light.turn_off" in modernized


def test_modernize_preserves_jinja_in_variables_and_trigger_variables() -> None:
    """Test modernize_legacy_blueprint_yaml preserves Jinja expressions outside action/trigger."""
    content = (
        "blueprint:\n"
        "  name: Jinja Isolation\n"
        "  domain: automation\n"
        "variables:\n"
        "  test_var: \"{{ states('sensor.test') | float }}\"\n"
        '  math_var: "{{ math.custom_func(1.5) }}"\n'
        "trigger_variables:\n"
        '  trig_var: "{{ 10 | int }}"\n'
        "trigger:\n"
        "  - trigger: state\n"
        "    entity_id: sensor.test\n"
        "action:\n"
        "  - action: light.turn_on\n"
        "    data:\n"
        "      brightness: \"{{ states('sensor.bright') | float }}\"\n"
    )
    modernized = modernize_legacy_blueprint_yaml(content, domain=FunctionalDomain.AUTOMATION)
    # Jinja in variables and trigger_variables must remain un-modernized
    assert "test_var: \"{{ states('sensor.test') | float }}\"" in modernized
    assert 'math_var: "{{ math.custom_func(1.5) }}"' in modernized
    assert 'trig_var: "{{ 10 | int }}"' in modernized
    # Jinja in action must be modernized
    assert "brightness: \"{{ states('sensor.bright') | float(0) }}\"" in modernized


def test_derive_value_for_path_indexed_scalar_fields() -> None:
    """Test _derive_value_for_path distinguishes scalar fields inside indexed items from blocks."""
    # Scalar action inside indexed action item
    assert _derive_value_for_path("action[0].action") == "homeassistant.update_entity"
    assert _derive_value_for_path("action[0].service") == "homeassistant.update_entity"
    # Action sequence block vs indexed action item
    assert _derive_value_for_path("action") == []
    assert _derive_value_for_path("action[0]") == {
        "action": "homeassistant.update_entity",
        "target": {"entity_id": "test.dummy"},
    }

    # Scalar trigger inside indexed trigger item
    assert _derive_value_for_path("trigger[0].trigger") == "state"
    assert _derive_value_for_path("trigger[0].platform") == "state"
    # Trigger sequence block vs indexed trigger item
    assert _derive_value_for_path("trigger") == [{"trigger": "state", "entity_id": "test.dummy"}]
    assert _derive_value_for_path("trigger[0]") == {
        "trigger": "state",
        "entity_id": "test.dummy",
    }

    # Scalar condition inside indexed condition item
    assert _derive_value_for_path("condition[0].condition") == "state"
    # Condition sequence block vs indexed condition item
    assert _derive_value_for_path("condition") == [
        {"condition": "state", "entity_id": "test.dummy", "state": "on"}
    ]
    assert _derive_value_for_path("condition[0]") == {
        "condition": "state",
        "entity_id": "test.dummy",
        "state": "on",
    }

    # Block keys inside indexed items must remain list-valued, not scalar
    assert _derive_value_for_path("action[0].sequence") == []
    assert _derive_value_for_path("action[0].then") == []
    assert _derive_value_for_path("action[0].else") == []
    assert _derive_value_for_path("action[0].default") == []
    assert _derive_value_for_path("condition[0].conditions") == [
        {"condition": "state", "entity_id": "test.dummy", "state": "on"}
    ]

    # Variables blocks vs variable named variables
    assert _derive_value_for_path("variables") == {}
    assert _derive_value_for_path("trigger_variables") == {}
    assert _derive_value_for_path("action[0].variables") == {}
    assert _derive_value_for_path("action[0].sequence[0].variables") == {}
    assert _derive_value_for_path("variables.my_var") == "test.dummy"
    assert _derive_value_for_path("variables.variables") == "test.dummy"
    assert _derive_value_for_path("trigger_variables.variables") == "test.dummy"
    assert _derive_value_for_path("action[0].variables.my_var") == "test.dummy"
    assert _derive_value_for_path("action[0].variables.variables") == "test.dummy"


def test_wrap_action_target_blocks_preserves_ancestors_across_comments_and_blank_lines() -> None:
    """Test ancestor tracking preserves payload context across blank and comment lines."""
    lines = [
        "action:\n",
        "  - service: mqtt.publish\n",
        "    data:\n",
        "\n",
        "      # Structural comment line\n",
        "      action: notify.notify\n",
        "      entity_id: notify.admin\n",
    ]
    target_keys = frozenset({"entity_id"})
    wrapped = _wrap_action_target_blocks(lines, target_keys)
    wrapped_text = "".join(wrapped)
    # The action line inside data must NOT be treated as a service call or wrapped with target:
    assert "target:" not in wrapped_text


async def test_diagnostics_interceptor_forwards_args_and_kwargs(hass, monkeypatch) -> None:
    """Test diagnostics interceptor forwards arbitrary args and kwargs and extends exclusions."""
    base_report = MagicMock()
    monkeypatch.setattr(frame, "report_usage", base_report)
    base_create_issue = MagicMock()
    monkeypatch.setattr(ir, "async_create_issue", base_create_issue)

    async with capture_structural_validation_diagnostics(hass) as diagnostics:
        # Call from current task with extra kwargs
        cast(Any, frame.report_usage)(
            "msg", breaks_in_ha_version="2026.1.0", extra_field="test_extra"
        )
        cast(Any, ir.async_create_issue)(
            hass,
            "automation",
            "issue_1",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="trans_key",
            extra_issue_param="custom_val",
        )

        async def _other_task() -> None:
            """Simulate an unrelated background task calling report_usage and async_create_issue."""
            cast(Any, frame.report_usage)(
                "other_msg",
                exclude_integrations={"other_integration"},
                custom_kw="other_val",
            )
            ir.async_create_issue(
                hass,
                "domain_other",
                "issue_other",
                is_fixable=True,
                severity=ir.IssueSeverity.ERROR,
                translation_key="key_other",
            )

        task = asyncio.create_task(_other_task())
        await task

    # Current task's report captured in diagnostics
    assert len(diagnostics.reports) == 1
    assert diagnostics.reports[0][1]["what"] == "msg"
    assert diagnostics.reports[0][1]["extra_field"] == "test_extra"
    assert diagnostics.reports[0][1]["breaks_in_ha_version"] == "2026.1.0"

    # Both report calls forwarded
    assert base_report.call_count == 2
    # Second call (from other task) forwarded with DOMAIN in exclude_integrations
    other_call_kwargs = base_report.call_args_list[1].kwargs
    assert other_call_kwargs["custom_kw"] == "other_val"
    assert "blueprints_updater" in other_call_kwargs["exclude_integrations"]
    assert "other_integration" in other_call_kwargs["exclude_integrations"]

    # Both issue calls forwarded with extra params
    assert base_create_issue.call_count == 2
    first_issue_kwargs = base_create_issue.call_args_list[0].kwargs
    assert first_issue_kwargs["extra_issue_param"] == "custom_val"


async def test_fork_repair_restores_url_on_failure(coordinator: BlueprintUpdateCoordinator) -> None:
    """Test fork repair restores runtime and persisted source URL on install failure."""
    path = "/config/blueprints/automation/test/bp.yaml"
    rel_path = "automation/test/bp.yaml"
    coordinator.data[path] = {"source_url": "https://example.com/original.yaml"}
    coordinator._persisted_metadata[rel_path] = {"source_url": "https://example.com/original.yaml"}

    issue_data: dict[str, object] = {
        "path": path,
        "relative_path": rel_path,
        "name": "Original Name",
        "source_url": "https://example.com/original.yaml",
    }
    flow = IncompatibleBlueprintRepairFlow(coordinator, "test_issue", issue_data)
    flow._pending_url = "https://example.com/fork.yaml"
    flow._pending_content = "blueprint:\n  name: Fork\n  domain: automation\n"
    flow._pending_precondition = FileRevisionPrecondition.existing("precondition_hash")

    with patch.object(
        coordinator,
        "async_install_blueprint",
        AsyncMock(side_effect=HomeAssistantError("Disk write failed")),
    ):
        result = await flow._async_execute_fork_switch()

    assert result.get("type") == data_entry_flow.FlowResultType.FORM
    assert result.get("errors") == {"base": "Disk write failed"}
    # Source URLs must be restored
    assert coordinator.data[path]["source_url"] == "https://example.com/original.yaml"
    assert coordinator._persisted_metadata[rel_path]["source_url"] == (
        "https://example.com/original.yaml"
    )


async def test_async_execute_fork_switch_serialization_failure_restores_urls(
    coordinator: BlueprintUpdateCoordinator,
) -> None:
    """Test that YAML serialization failure during fork switch restores source URLs."""
    path = "/config/blueprints/automation/test/bp.yaml"
    rel_path = "automation/test/bp.yaml"
    coordinator.data[path] = {"source_url": "https://example.com/original.yaml"}
    coordinator._persisted_metadata[rel_path] = {"source_url": "https://example.com/original.yaml"}

    issue_data: dict[str, object] = {
        "path": path,
        "relative_path": rel_path,
        "name": "Original Name",
        "source_url": "https://example.com/original.yaml",
    }
    flow = IncompatibleBlueprintRepairFlow(coordinator, "test_issue", issue_data)
    flow._pending_url = "https://example.com/fork.yaml"
    flow._pending_content = "blueprint:\n  name: Fork\n  domain: automation\n"
    flow._pending_precondition = FileRevisionPrecondition.existing("precondition_hash")

    with patch(
        "custom_components.blueprints_updater.coordinator.ensure_source_url",
        side_effect=HomeAssistantError("Serialization failed"),
    ):
        result = await flow._async_execute_fork_switch()

    assert result.get("type") == data_entry_flow.FlowResultType.FORM
    assert result.get("errors") == {"base": "Serialization failed"}
    # Source URLs must be restored
    assert coordinator.data[path]["source_url"] == "https://example.com/original.yaml"
    assert coordinator._persisted_metadata[rel_path]["source_url"] == (
        "https://example.com/original.yaml"
    )


def test_modernize_preserves_payload_keys_under_data_target_variables() -> None:
    """Test modernize_legacy_blueprint_yaml preserves keys beneath data, target, and variables."""
    content = (
        "blueprint:\n"
        "  name: Payload Preservation Test\n"
        "  domain: automation\n"
        "action:\n"
        "  - service: notify.notify\n"
        "    data:\n"
        "      service: internal_service_payload\n"
        "      platform: ios\n"
        "      old_custom_key: payload_value\n"
        "    target:\n"
        "      entity_id: light.test\n"
        "      service: target_payload\n"
        "  - service: light.turn_on\n"
        "    old_custom_key: item_level_value\n"
        "trigger:\n"
        "  - platform: event\n"
        "    event_data:\n"
        "      platform: special_event\n"
        "      service: trigger_event_payload\n"
    )
    dynamic_replacements = {
        "old_custom_key": "new_custom_key",
        "service": "action",
        "platform": "trigger",
    }
    modernized = modernize_legacy_blueprint_yaml(
        content,
        domain=FunctionalDomain.AUTOMATION,
        dynamic_replacements=dynamic_replacements,
    )
    # Item-level keys must be modernized
    assert "  - action: notify.notify\n" in modernized
    assert "  - action: light.turn_on\n" in modernized
    assert "    new_custom_key: item_level_value\n" in modernized
    assert "  - trigger: event\n" in modernized

    # Payload keys inside data, target, event_data must NOT be modernized
    assert "      service: internal_service_payload\n" in modernized
    assert "      platform: ios\n" in modernized
    assert "      old_custom_key: payload_value\n" in modernized
    assert "      service: target_payload\n" in modernized
    assert "      platform: special_event\n" in modernized
    assert "      service: trigger_event_payload\n" in modernized


async def test_compatibility_report_renamed_keys_no_warnings_no_severity(
    coordinator: BlueprintUpdateCoordinator, monkeypatch
) -> None:
    """Test renamed_keys are available for modernization without adding warnings or severity."""
    rel_path = "automation/test/clean.yaml"
    path = "/config/blueprints/automation/test/clean.yaml"
    content = (
        "blueprint:\n"
        "  name: Clean Blueprint\n"
        "  domain: automation\n"
        "action:\n"
        "  - action: light.turn_on\n"
    )

    async def _mock_baseline(blueprint_dict, blueprint_obj, rel_path, domain, diagnostics):
        """Simulate baseline capturing only renamed_keys."""
        diagnostics.renamed_keys["old_prop"] = "new_prop"

    monkeypatch.setattr(coordinator, "_async_run_baseline_validation", _mock_baseline)

    report = await coordinator.async_validate_local_blueprint_compatibility(rel_path, path, content)
    # renamed_keys must be captured for candidate generation
    assert report.renamed_keys == {"old_prop": "new_prop"}
    # Must NOT add warning strings
    assert report.warnings == []
    # Must NOT determine severity
    assert report.severity is None


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (OSError("unreadable"), "revision_capture_failed"),
        (FileRevisionMismatchError("changed"), "file_changed"),
    ],
)
async def test_incompatible_repair_fork_fails_closed_without_precondition(
    coordinator: BlueprintUpdateCoordinator,
    hass,
    monkeypatch: pytest.MonkeyPatch,
    error: OSError,
    reason: str,
) -> None:
    """Test fork repair fails closed when local file revision precondition cannot be captured."""
    issue_id = coordinator.get_incompatible_issue_id(
        "automation/fork_test.yaml", FunctionalDomain.AUTOMATION
    )
    issue_data: dict[str, object] = {
        "config_entry_id": coordinator.config_entry.entry_id,
        "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
        "path": "/config/blueprints/automation/fork_test.yaml",
        "relative_path": "automation/fork_test.yaml",
        "domain": FunctionalDomain.AUTOMATION.value,
        "name": "Fork Test",
        "source_url": "https://github.com/original/fork_test.yaml",
        "has_auto_fix": "false",
        "candidate_content": "",
        "diff_text": "",
        "breaks_in_ha_version": "2025.3.0",
        "severity": IncompatibilitySeverity.DEPRECATION.value,
        "warnings": "Deprecated service syntax",
    }
    flow = IncompatibleBlueprintRepairFlow(coordinator, issue_id, issue_data)

    monkeypatch.setattr(
        coordinator,
        "_async_fetch_import_data",
        AsyncMock(
            return_value=(
                "blueprint:\n  name: Fork Content\n",
                "https://github.com/fork/fork.yaml",
                "author",
                "Fork",
                None,
            )
        ),
    )
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(return_value=CompatibilityReport(severity=None)),
    )
    # The fork path snapshots via read_revision_snapshot; fail that read.
    monkeypatch.setattr(
        BlueprintFileStore,
        "read_revision_snapshot",
        MagicMock(side_effect=error),
    )

    result = await flow.async_step_change_url({"url": "https://github.com/fork/fork.yaml"})
    # Must fail closed back to change_url with a revision-capture error (the
    # local snapshot cannot be read), not proceed to confirm_fork.
    assert result.get("type") == data_entry_flow.FlowResultType.FORM
    assert result.get("step_id") == "change_url"
    assert (result.get("errors") or {}).get("url") == reason
    assert flow._pending_content is None
    assert flow._fork_review_token is None

    # Also test _async_execute_fork_switch fails closed when precondition is missing
    flow._pending_url = "https://github.com/fork/fork.yaml"
    flow._pending_content = "blueprint:\n  name: Fork Content\n"
    flow._pending_precondition = None

    result_exec = await flow._async_execute_fork_switch()
    assert result_exec.get("type") == data_entry_flow.FlowResultType.FORM
    assert result_exec.get("step_id") == "change_url"
    assert (result_exec.get("errors") or {}).get("url") == "invalid_url"


async def test_incompatible_repair_fork_auto_fix_diff_against_local_file(
    coordinator: BlueprintUpdateCoordinator, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bind the fork auto-fix diff to the reviewed file even if a later read changes."""
    bp_file = tmp_path / "local_diff_test.yaml"
    reviewed_text = "blueprint:\n  name: User Local Customized\n"
    edited_text = "blueprint:\n  name: Edited After Revision Check\n"
    bp_file.write_text(reviewed_text, encoding="utf-8")
    issue_id = coordinator.get_incompatible_issue_id(
        "automation/local_diff_test.yaml", FunctionalDomain.AUTOMATION
    )
    issue_data: dict[str, object] = {
        "config_entry_id": coordinator.config_entry.entry_id,
        "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
        "path": str(bp_file),
        "relative_path": "automation/local_diff_test.yaml",
        "domain": FunctionalDomain.AUTOMATION.value,
        "name": "Local Diff Test",
        "source_url": "https://github.com/original/bp.yaml",
        "has_auto_fix": "false",
        "candidate_content": "",
        "diff_text": "",
        "severity": IncompatibilitySeverity.DEPRECATION.value,
    }
    flow = IncompatibleBlueprintRepairFlow(coordinator, issue_id, issue_data)
    flow._pending_url = "https://github.com/fork/bp.yaml"
    flow._pending_content = "blueprint:\n  name: Community Fork\n"
    modernized_content = "blueprint:\n  name: Modernized Candidate\n"
    flow._fork_candidate = (modernized_content, "- fork\n+ modernized")
    reviewed_revision = BlueprintFileStore.capture_precondition(str(bp_file))
    flow._pending_precondition = reviewed_revision
    flow._pending_reviewed_text = reviewed_text
    read_snapshot = BlueprintFileStore.read_revision_snapshot

    def read_then_edit(path: str) -> tuple[str, FileRevisionPrecondition]:
        """Return the matching snapshot, then let later reads see the edit."""
        snapshot = read_snapshot(path)
        if snapshot[1] == reviewed_revision:
            bp_file.write_text(edited_text, encoding="utf-8")
        return snapshot

    monkeypatch.setattr(
        BlueprintFileStore,
        "read_revision_snapshot",
        MagicMock(side_effect=read_then_edit),
    )

    flow._fork_review_token = "review"
    result = await flow.async_step_confirm_fork(
        _fork_choice(flow._show_fork_confirmation(), RepairForkAction.AUTO_FIX)
    )
    assert result.get("step_id") == "auto_fix"
    assert flow.candidate_content == modernized_content
    placeholders = result.get("description_placeholders") or {}
    assert "https://github.com/fork/bp.yaml" in placeholders["patch_notice"]
    assert "-  name: User Local Customized\n" in flow.diff_text
    assert "+  name: Modernized Candidate\n" in flow.diff_text
    assert "Edited After Revision Check" not in flow.diff_text
    assert flow.candidate_source_file_hash == reviewed_revision.content_hash
    assert bp_file.read_text(encoding="utf-8") == edited_text


@pytest.mark.parametrize("deleted", [False, True])
async def test_incompatible_repair_fork_auto_fix_changed_file_returns_to_review(
    coordinator: BlueprintUpdateCoordinator, tmp_path: Path, deleted: bool
) -> None:
    """A file changed since fork review returns to review, not the auto-fix form."""
    bp_file = tmp_path / "bp.yaml"
    reviewed = "blueprint:\n  name: Reviewed\n  domain: automation\n"
    bp_file.write_text(reviewed, encoding="utf-8")
    issue_id = coordinator.get_incompatible_issue_id(
        "automation/fork_changed.yaml", FunctionalDomain.AUTOMATION
    )
    issue_data: dict[str, object] = {
        "config_entry_id": coordinator.config_entry.entry_id,
        "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
        "path": str(bp_file),
        "relative_path": "automation/bp.yaml",
        "domain": FunctionalDomain.AUTOMATION.value,
        "name": "Fork Changed",
        "source_url": "https://github.com/original/bp.yaml",
        "has_auto_fix": "false",
        "candidate_content": "",
        "diff_text": "",
        "severity": IncompatibilitySeverity.DEPRECATION.value,
    }
    flow = IncompatibleBlueprintRepairFlow(coordinator, issue_id, issue_data)
    flow._pending_url = "https://github.com/fork/bp.yaml"
    flow._pending_content = "blueprint:\n  name: Community Fork\n"
    flow._fork_candidate = ("blueprint:\n  name: Modernized Candidate\n", "- fork\n+ modernized")
    flow._pending_precondition = BlueprintFileStore.capture_precondition(str(bp_file))
    flow._pending_reviewed_text = reviewed
    flow.diff_text = "UNCHANGED-DIFF"
    # The file moves on after the review snapshot was taken.
    if deleted:
        bp_file.unlink()
    else:
        bp_file.write_text("blueprint:\n  name: Edited After Review\n  domain: automation\n")

    flow._fork_review_token = "review"
    result = await flow.async_step_confirm_fork(
        _fork_choice(flow._show_fork_confirmation(), RepairForkAction.AUTO_FIX)
    )

    assert result.get("step_id") == "change_url"
    assert (result.get("errors") or {}).get("url") == "file_changed"
    # No diff was generated against the newer revision under the old
    # precondition, and the candidate hash was not bound to it.
    assert flow.diff_text == "UNCHANGED-DIFF"
    assert flow.candidate_source_file_hash is None
    assert flow._apply_in_progress is False


async def test_incompatible_repair_apply_guard_blocks_second_submission(
    coordinator: BlueprintUpdateCoordinator,
) -> None:
    """While an apply runs, a second confirmation only redisplays the form."""
    flow = IncompatibleBlueprintRepairFlow(
        coordinator,
        "issue-id",
        {
            "path": "/config/blueprints/automation/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION.value,
            "candidate_content": "blueprint:\n  name: Candidate\n",
        },
    )
    flow._apply_in_progress = True
    execute_auto_fix = AsyncMock(return_value=MagicMock())
    with patch.object(flow, "_async_execute_auto_fix", execute_auto_fix):
        result = await flow.async_step_auto_fix(_auto_fix_choice(await flow.async_step_auto_fix()))
    assert result.get("step_id") == "auto_fix"
    execute_auto_fix.assert_not_awaited()

    # The same guard redisplays confirm_fork instead of dispatching.
    flow._pending_content = "blueprint:\n  name: Fork\n"
    flow._fork_review_token = "reviewed-fork"
    fork = await flow.async_step_confirm_fork()
    with patch.object(flow, "_async_execute_fork_switch", new_callable=AsyncMock) as execute_fork:
        fork_result = await flow.async_step_confirm_fork(
            _fork_choice(fork, RepairForkAction.PROCEED)
        )
    execute_fork.assert_not_awaited()
    assert fork_result.get("step_id") == "confirm_fork"


async def test_manual_pin_preserved_during_update_checks(
    coordinator: BlueprintUpdateCoordinator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that blueprints pinned with PinReason.MANUAL are never auto-unpinned."""
    rel_path = "automation/manually_pinned.yaml"
    full_path = f"/config/blueprints/{rel_path}"

    coordinator._persisted_metadata[rel_path] = {
        "pinned": True,
        "pinned_reason": PinReason.MANUAL.value,
        "remote_hash": "hash_v1",
        "source_url": "https://github.com/author/bp.yaml",
    }
    coordinator.data[full_path] = {
        "relative_path": rel_path,
        "pinned": True,
        "pinned_reason": PinReason.MANUAL.value,
        "local_hash": "hash_v1",
        "remote_hash": "hash_v2",
        "source_url": "https://github.com/author/bp.yaml",
        "domain": FunctionalDomain.AUTOMATION,
    }

    # 1. Source URL change must preserve manual pin
    info_new = {
        **coordinator.data[full_path],
        "source_url": "https://github.com/new_author/bp.yaml",
    }
    prev_dict = {
        **coordinator.data[full_path],
        "source_url": "https://github.com/author/bp.yaml",
    }
    coordinator._handle_source_url_change(full_path, info_new, prev_dict)
    assert coordinator._persisted_metadata[rel_path].get("pinned") is True
    assert coordinator._persisted_metadata[rel_path].get("pinned_reason") == PinReason.MANUAL.value
    assert coordinator._persisted_metadata[rel_path].get("remote_hash") is None
    assert (
        coordinator._persisted_metadata[rel_path].get("source_url")
        == "https://github.com/new_author/bp.yaml"
    )

    # 2. Ghost update detection must NOT clear pinned flag or make updatable
    info_ghost: dict[str, object] = {
        "local_hash": "hash_v1",
        "relative_path": rel_path,
        "pinned": True,
        "pinned_reason": PinReason.MANUAL.value,
    }
    prev_ghost: dict[str, object] = {
        "pinned": True,
        "pinned_reason": PinReason.MANUAL.value,
        "remote_hash": "hash_v2",
    }
    is_updatable, _, _, _ = coordinator._apply_ghost_update_detection(
        full_path, info_ghost, prev_ghost
    )
    assert is_updatable is False

    # 3. _process_blueprint_content must not auto-unpin manual pins
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(return_value=CompatibilityReport(severity=None)),
    )
    unpin_mock = AsyncMock()
    monkeypatch.setattr(coordinator, "async_unpin_blueprint", unpin_mock)

    await coordinator._process_blueprint_content(
        full_path,
        coordinator.data[full_path],
        "blueprint:\n  name: V2\n",
        "https://github.com/author/bp.yaml",
        results_to_notify=[],
        updated_domains=set(),
    )
    unpin_mock.assert_not_called()
    assert coordinator._persisted_metadata[rel_path].get("pinned") is True


@pytest.mark.parametrize("unreadable", [False, True])
async def test_post_update_compatibility_guard_deletes_orphaned_issues(
    coordinator: BlueprintUpdateCoordinator,
    hass,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    unreadable: bool,
) -> None:
    """Test that orphaned incompatible blueprint issues are purged when file is deleted."""
    monkeypatch.setattr(coordinator, "async_check_ha_version_update", AsyncMock(return_value=True))
    monkeypatch.setattr(coordinator, "async_save_ha_version", AsyncMock())

    all_blueprints = {
        "/config/blueprints/automation/existing.yaml": {
            "relative_path": "automation/existing.yaml",
            "content": "blueprint:\n  name: Existing\n",
            "domain": FunctionalDomain.AUTOMATION,
            "local_hash": "existing_hash",
        }
    }
    monkeypatch.setattr(
        coordinator, "async_scan_all_local_blueprint_files", AsyncMock(return_value=all_blueprints)
    )
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(return_value=CompatibilityReport(severity=None)),
    )

    issue_registry = ir.async_get(hass)
    orphaned_issue_id = coordinator.get_incompatible_issue_id(
        "automation/deleted.yaml", FunctionalDomain.AUTOMATION
    )
    deleted_path = str(tmp_path / "deleted.yaml")
    issue_registry.issues[(DOMAIN, orphaned_issue_id)] = MagicMock(
        data={"path": deleted_path, "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value}
    )
    if unreadable:
        stat = os.stat

        def fail_stat(path, *args, **kwargs):
            """Leave this issue's file presence unknown."""
            if path == deleted_path:
                raise PermissionError("cannot inspect blueprint")
            return stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", fail_stat)

    delete_mock = MagicMock()
    monkeypatch.setattr(ir, "async_delete_issue", delete_mock)

    await coordinator.async_run_post_update_compatibility_guard(force=True)
    if unreadable:
        assert (hass, DOMAIN, orphaned_issue_id) not in [
            call.args for call in delete_mock.call_args_list
        ]
        assert coordinator._guard_pass_incomplete
    else:
        delete_mock.assert_any_call(hass, DOMAIN, orphaned_issue_id)


async def test_superseded_compatibility_prune_keeps_issue(
    coordinator: BlueprintUpdateCoordinator, hass, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A superseded absence probe cannot retire the issue for a recreated file."""
    monkeypatch.setattr(coordinator, "async_check_ha_version_update", AsyncMock(return_value=True))
    scan = AsyncMock(side_effect=[{}, OSError("rescan failed")])
    monkeypatch.setattr(coordinator, "async_scan_all_local_blueprint_files", scan)
    issue_id = coordinator.get_incompatible_issue_id("automation/recreated.yaml", "automation")
    path = tmp_path / "recreated.yaml"
    ir.async_get(hass).issues[(DOMAIN, issue_id)] = MagicMock(
        data={"path": str(path), "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value}
    )

    def stale_absence(_path):
        """Simulate a refresh publishing after the executor's absence snapshot."""
        path.write_text("blueprint:\n  name: Recreated\n", encoding="utf-8")
        coordinator._refresh_generation += 1
        return "absent"

    monkeypatch.setattr(BlueprintFileStore, "_path_presence", staticmethod(stale_absence))
    deleted = MagicMock()
    monkeypatch.setattr(ir, "async_delete_issue", deleted)

    await coordinator.async_run_post_update_compatibility_guard(force=True)

    assert scan.await_count == 2
    deleted.assert_not_called()


async def test_post_update_compatibility_guard_preserves_orphaned_issues_on_scan_failure(
    coordinator: BlueprintUpdateCoordinator, hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that orphaned issues are NOT purged if blueprint validation fails."""
    monkeypatch.setattr(coordinator, "async_check_ha_version_update", AsyncMock(return_value=True))
    monkeypatch.setattr(coordinator, "async_save_ha_version", AsyncMock())

    all_blueprints = {
        "/config/blueprints/automation/broken.yaml": {
            "relative_path": "automation/broken.yaml",
            "content": "blueprint:\n  name: Broken\n",
            "domain": FunctionalDomain.AUTOMATION,
            "local_hash": "broken_hash",
        }
    }
    monkeypatch.setattr(
        coordinator, "async_scan_all_local_blueprint_files", AsyncMock(return_value=all_blueprints)
    )
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(side_effect=RuntimeError("Validation crashed")),
    )

    issue_registry = ir.async_get(hass)
    orphaned_issue_id = coordinator.get_incompatible_issue_id(
        "automation/deleted.yaml", FunctionalDomain.AUTOMATION
    )
    issue_registry.issues[(DOMAIN, orphaned_issue_id)] = MagicMock()

    delete_mock = MagicMock()
    monkeypatch.setattr(ir, "async_delete_issue", delete_mock)

    await coordinator.async_run_post_update_compatibility_guard(force=True)
    delete_mock.assert_not_called()


async def test_post_update_compatibility_guard_handles_missing_relative_path(
    coordinator: BlueprintUpdateCoordinator,
    hass,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Test post-update guard handles blueprints with missing relative_path gracefully."""
    monkeypatch.setattr(coordinator, "async_check_ha_version_update", AsyncMock(return_value=True))
    monkeypatch.setattr(coordinator, "async_save_ha_version", AsyncMock())

    all_blueprints = {
        "/config/blueprints/automation/malformed.yaml": {
            "content": "blueprint:\n  name: Malformed\n",
            "domain": FunctionalDomain.AUTOMATION,
        },
        "/invalid/path/none.yaml": {
            "content": "",
        },
    }
    monkeypatch.setattr(
        coordinator, "async_scan_all_local_blueprint_files", AsyncMock(return_value=all_blueprints)
    )
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(return_value=CompatibilityReport(severity=None)),
    )

    issue_registry = ir.async_get(hass)
    orphaned_issue_id = coordinator.get_incompatible_issue_id(
        "automation/deleted.yaml", FunctionalDomain.AUTOMATION
    )
    issue_registry.issues[(DOMAIN, orphaned_issue_id)] = MagicMock(
        data={
            "path": str(tmp_path / "deleted.yaml"),
            "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
        }
    )

    delete_mock = MagicMock()
    monkeypatch.setattr(ir, "async_delete_issue", delete_mock)

    await coordinator.async_run_post_update_compatibility_guard(force=True)
    delete_mock.assert_any_call(hass, DOMAIN, orphaned_issue_id)


async def test_post_update_compatibility_guard_ignores_unrelated_prefix_issues(
    coordinator: BlueprintUpdateCoordinator, hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test post-update guard does not delete unrelated repair issues that share ID prefix."""
    monkeypatch.setattr(coordinator, "async_check_ha_version_update", AsyncMock(return_value=True))
    monkeypatch.setattr(coordinator, "async_save_ha_version", AsyncMock())

    all_blueprints = {
        "/config/blueprints/automation/valid.yaml": {
            "relative_path": "automation/valid.yaml",
            "content": "blueprint:\n  name: Valid\n",
            "domain": FunctionalDomain.AUTOMATION,
            "local_hash": "valid_hash",
        }
    }
    monkeypatch.setattr(
        coordinator, "async_scan_all_local_blueprint_files", AsyncMock(return_value=all_blueprints)
    )
    monkeypatch.setattr(
        coordinator,
        "async_validate_local_blueprint_compatibility",
        AsyncMock(return_value=CompatibilityReport(severity=None)),
    )

    issue_registry = ir.async_get(hass)
    unrelated_prefix_issue_id = "incompatible_blueprint_summary"
    unrelated_mock_1 = MagicMock()
    unrelated_mock_1.translation_key = "summary"
    issue_registry.issues[(DOMAIN, unrelated_prefix_issue_id)] = unrelated_mock_1

    unrelated_hash_issue_id = f"{RepairIssueType.INCOMPATIBLE_BLUEPRINT.value}_0123456789abcdef"
    unrelated_mock_2 = MagicMock()
    unrelated_mock_2.translation_key = "other_repair"
    unrelated_mock_2.data = {"issue_type": "other_repair"}
    issue_registry.issues[(DOMAIN, unrelated_hash_issue_id)] = unrelated_mock_2

    mismatched_issue_id = f"{RepairIssueType.INCOMPATIBLE_BLUEPRINT.value}_abcdef0123456789"
    unrelated_mock_3 = MagicMock()
    unrelated_mock_3.translation_key = RepairIssueType.INCOMPATIBLE_BLUEPRINT.value
    unrelated_mock_3.data = {
        "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
        "relative_path": "automation/different.yaml",
    }
    issue_registry.issues[(DOMAIN, mismatched_issue_id)] = unrelated_mock_3

    orphaned_issue_id = coordinator.get_incompatible_issue_id(
        "automation/deleted.yaml", FunctionalDomain.AUTOMATION
    )
    legit_orphaned_mock = MagicMock()
    legit_orphaned_mock.translation_key = RepairIssueType.INCOMPATIBLE_BLUEPRINT.value
    legit_orphaned_mock.data = {
        "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
        "relative_path": "automation/deleted.yaml",
        "domain": "automation",
    }
    issue_registry.issues[(DOMAIN, orphaned_issue_id)] = legit_orphaned_mock

    delete_mock = MagicMock()
    monkeypatch.setattr(ir, "async_delete_issue", delete_mock)

    await coordinator.async_run_post_update_compatibility_guard(force=True)

    valid_issue_id = coordinator.get_incompatible_issue_id(
        "automation/valid.yaml", FunctionalDomain.AUTOMATION
    )
    # The valid blueprint has its issue cleared, and the orphaned issue is purged
    delete_mock.assert_any_call(hass, DOMAIN, valid_issue_id)
    delete_mock.assert_any_call(hass, DOMAIN, orphaned_issue_id)
    assert delete_mock.call_count == 2

    # None of the unrelated prefix issues should have been deleted
    deleted_issue_ids = [call.args[2] for call in delete_mock.call_args_list]
    assert unrelated_prefix_issue_id not in deleted_issue_ids
    assert unrelated_hash_issue_id not in deleted_issue_ids
    assert mismatched_issue_id not in deleted_issue_ids


async def test_modernize_legacy_blueprint_numeric_filter_defaults() -> None:
    """Test modernize_legacy_blueprint_yaml preserves existing numeric filter defaults."""
    legacy_content = """blueprint:
  name: Numeric Filters Test
  domain: automation
action:
  - choose:
      - conditions:
          - condition: template
            value_template: "{{ states('sensor.temperature') | float > 20.0 }}"
          - condition: template
            value_template: "{{ states('sensor.humidity') | float(2) > 50.0 }}"
          - condition: template
            value_template: "{{ states('sensor.pressure') | float('1013.25') > 1000.0 }}"
        sequence:
          - action: notify.notify
            data:
              message: "{{ states('sensor.count') | int }}"
              extra: "{{ states('sensor.level') | int(3) }}"
              quoted: "{{ states('sensor.offset') | int('5') }}"
              templated: "{{ states('sensor.step') | int(default=1) }}"
"""
    modernized = modernize_legacy_blueprint_yaml(legacy_content, FunctionalDomain.AUTOMATION)
    # Filters without defaults are updated to (0)
    assert "| float(0)" in modernized
    assert "| int(0)" in modernized
    # Existing defaults are preserved without duplication
    assert "| float(2)" in modernized
    assert "| float('1013.25')" in modernized
    assert "| int(3)" in modernized
    assert "| int('5')" in modernized
    assert "| int(default=1)" in modernized
    assert "| float(2)(0)" not in modernized
    assert "| int(3)(0)" not in modernized


@pytest.mark.parametrize(
    "section",
    [
        "action:\n  - action: notify.notify\n    data:\n      message: |-\n        ",
        "trigger:\n  - trigger: template\n    value_template: |-\n      ",
    ],
    ids=["action", "trigger"],
)
@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("{{ '| float and | int' }}", "{{ '| float and | int' }}"),
        ('{{ "| float and | int" }}', '{{ "| float and | int" }}'),
        ("{{ '| float' | float }}", "{{ '| float' | float(0) }}"),
        ('{{ "| int" | int }}', '{{ "| int" | int(0) }}'),
        (
            r"{{ 'it\'s | float' | int }}",
            r"{{ 'it\'s | float' | int(0) }}",
        ),
        (
            r'{{ "say \"| int\"" | float }}',
            r'{{ "say \"| int\"" | float(0) }}',
        ),
        (
            r"{{ 'path\\' | float | int }}",
            r"{{ 'path\\' | float(0) | int(0) }}",
        ),
        (
            "{{ (value | int) ~ '| float' ~ (other | float) }}",
            "{{ (value | int(0)) ~ '| float' ~ (other | float(0)) }}",
        ),
        (
            "{{ value | float(default='| int') | int(2) }}",
            "{{ value | float(default='| int') | int(2) }}",
        ),
        (
            "{% set value = '| float' %}{{ value | float }}",
            "{% set value = '| float' %}{{ value | float(0) }}",
        ),
        (
            '{% set value = "| int" | int %}{{ value }}',
            '{% set value = "| int" | int(0) %}{{ value }}',
        ),
        (
            "{{ '| float }}' | int }}",
            "{{ '| float }}' | int(0) }}",
        ),
        (
            '{% set value = "| int %}" | float %}{{ value }}',
            '{% set value = "| int %}" | float(0) %}{{ value }}',
        ),
    ],
)
def test_modernize_numeric_filters_preserves_jinja_strings(
    section: str, template: str, expected: str
) -> None:
    """Preserve Jinja string literals while modernizing action and trigger filters."""
    prefix = "blueprint:\n  name: Quoted Numeric Filters\n  domain: automation\n" + section
    content = prefix + template + "\n"
    expected_content = prefix + expected + "\n"

    modernized = modernize_legacy_blueprint_yaml(content, FunctionalDomain.AUTOMATION)

    assert modernized == expected_content
    assert modernize_legacy_blueprint_yaml(modernized, FunctionalDomain.AUTOMATION) == modernized


async def test_wrap_action_target_blocks_sequence_no_dash() -> None:
    """Test target wrapping when action property line starts after a dash on sequence item."""
    legacy_content = """blueprint:
  name: Sequence Formatting Test
  domain: automation
sequence:
  - action: light.turn_on
    entity_id: light.bulb
"""
    modernized = modernize_legacy_blueprint_yaml(legacy_content, FunctionalDomain.AUTOMATION)
    assert "target:" in modernized
    assert "entity_id: light.bulb" in modernized


@pytest.mark.parametrize(
    "guard_error", [None, RuntimeError("guard failed"), asyncio.CancelledError()]
)
async def test_check_compatibility_service(
    coordinator: BlueprintUpdateCoordinator, hass, guard_error, caplog
) -> None:
    """Test forced checks isolate coordinator errors while propagating cancellation."""
    entry = coordinator.config_entry
    coordinator_mock = MagicMock(spec=BlueprintUpdateCoordinator)
    coordinator_mock.async_setup = AsyncMock()
    coordinator_mock.async_config_entry_first_refresh = AsyncMock()
    coordinator_mock.async_schedule_post_update_compatibility_guard = MagicMock()
    coordinator_mock.async_run_post_update_compatibility_guard = AsyncMock(side_effect=guard_error)
    coordinator_mock.config_entry = entry
    coordinator_mock.data = {}

    hass.config_entries = MagicMock()
    hass.config_entries.async_update_entry = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock(return_value=True)
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)

    with (
        patch(
            "custom_components.blueprints_updater.BlueprintUpdateCoordinator",
            return_value=coordinator_mock,
        ),
        patch("custom_components.blueprints_updater.async_register_admin_service") as mock_register,
        patch.object(hass.services, "has_service", return_value=False),
    ):
        assert await async_setup_entry(hass, entry) is True

    check_call = next(
        call
        for call in mock_register.call_args_list
        if (len(call.args) > 2 and call.args[2] == IntegrationService.CHECK_COMPATIBILITY)
        or call.kwargs.get("service") == IntegrationService.CHECK_COMPATIBILITY
    )
    handler = check_call.args[3] if len(check_call.args) > 3 else check_call.kwargs["handler"]
    next_coordinator = MagicMock(spec=BlueprintUpdateCoordinator)
    next_guard = next_coordinator.async_run_post_update_compatibility_guard = AsyncMock()
    hass.data[DOMAIN]["coordinators"]["next_entry"] = next_coordinator
    if isinstance(guard_error, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await handler(MagicMock())
        next_guard.assert_not_awaited()
        assert "Error checking blueprint compatibility" not in caplog.text
    else:
        await handler(MagicMock())
        next_guard.assert_awaited_once_with(force=True)
        if guard_error is not None:
            assert (
                f"Error checking blueprint compatibility for entry {entry.entry_id}" in caplog.text
            )
            assert "guard failed" in caplog.text
    coordinator_mock.async_run_post_update_compatibility_guard.assert_awaited_once_with(force=True)


async def test_wrap_action_target_blocks_nested_list_items() -> None:
    """Test target wrapping does not truncate nested list items such as multiple entities."""
    legacy_content = """blueprint:
  name: Nested Lists Test
  domain: automation
action:
  - service: light.turn_on
    entity_id:
      - light.kitchen
      - light.living_room
    data:
      brightness: 100
"""
    modernized = modernize_legacy_blueprint_yaml(legacy_content, FunctionalDomain.AUTOMATION)
    assert "target:" in modernized
    assert "entity_id:" in modernized
    assert "- light.kitchen" in modernized
    assert "- light.living_room" in modernized
    assert "brightness: 100" in modernized


def test_get_ha_version_detection(hass: MagicMock) -> None:
    """Test get_ha_version returns configured version or core constant."""
    hass.config.version = "2025.1.0"
    assert get_ha_version(hass) == "2025.1.0"

    del hass.config.version
    assert get_ha_version(hass) == __version__
    assert get_ha_version(None) == __version__


def _device_error_at(message: str, path: list[str | int]) -> InvalidDeviceAutomationConfig:
    """Attach a failure path using Core's validation API when available."""
    error = InvalidDeviceAutomationConfig(message)
    prepend = getattr(error, "prepend", None)
    if prepend is None:
        # Older Core device errors carry no path; use the underlying schema error.
        error.__context__ = vol.Invalid(message, path=path)
    else:
        prepend(path)
    return error


def test_is_dummy_validation_error_matching() -> None:
    """Test is_dummy_validation_error detects dummy devices, entities, areas, and labels."""
    # Standard dummy identifiers when synthetic_values is None
    for err in (
        HomeAssistantError("Unknown device 'dummy_device_id'"),
        vol.Invalid("Unknown entity 'test.dummy'"),
        HomeAssistantError("Unknown area 'dummy_area_id'"),
        HomeAssistantError("Unknown floor 'dummy_floor_id'"),
        HomeAssistantError("Unknown label 'dummy_label_id'"),
        HomeAssistantError("Device not found: dummy_device_id"),
        HomeAssistantError("Device not found: dummy_device_id."),
        HomeAssistantError("Device dummy_device_id not found."),
        HomeAssistantError("Could not find device dummy_device_id-"),
        vol.Invalid("Entity not found: test.dummy"),
        vol.Invalid("Entity not found: test.dummy."),
        vol.Invalid("Entity test.dummy does not exist."),
        vol.Invalid("Entity not found: test.dummy..."),
    ):
        assert is_dummy_validation_error(err)

    # Errors where blueprint author uses 'dummy' string must NOT match
    for err in (
        vol.Invalid("extra keys not allowed @ data['dummy']"),
        vol.Invalid("extra keys not allowed @ data['dummy_key']"),
        vol.Invalid("Invalid action key 'dummy_action'"),
        HomeAssistantError("Service notify.dummy not found"),
        HomeAssistantError("Template error: 'dummy' is undefined"),
        HomeAssistantError("Unknown entity 'light.dummy_author_light'"),
        HomeAssistantError("Service light.turn_on not found"),
        vol.Invalid("Invalid action key"),
        vol.Invalid("extra keys not allowed @ data['custom_prop']"),
    ):
        assert not is_dummy_validation_error(err)

    # Contextual matching with injected synthetic_values
    synthetic = {"dummy_device_id", "person.dummy"}
    assert is_dummy_validation_error(
        HomeAssistantError("Unknown device 'dummy_device_id'"), synthetic
    )
    assert is_dummy_validation_error(vol.Invalid("Unknown entity 'person.dummy'"), synthetic)
    assert not is_dummy_validation_error(
        HomeAssistantError("Unknown device 'real_device_id'"), synthetic
    )
    assert not is_dummy_validation_error(vol.Invalid("Unknown entity 'light.dummy'"), synthetic)
    # Device automation exceptions without identifier must NOT be classified as dummy
    # merely because a synthetic value contains 'device'
    assert not is_dummy_validation_error(
        InvalidDeviceAutomationConfig("Unable to resolve webhook ID from the device ID"),
        synthetic,
    )
    assert not is_dummy_validation_error(
        InvalidDeviceAutomationConfig("Unable to resolve webhook ID from the device ID"),
        {"person.dummy"},
    )

    # When error message or attributes reference a synthetic device ID, classify as dummy
    assert is_dummy_validation_error(
        InvalidDeviceAutomationConfig("Device dummy_device_id not found"),
        synthetic,
    )

    class _MockDeviceAutomationException(InvalidDeviceAutomationConfig):
        """Mock device automation exception with structured attributes."""

        device_id: str

    exc_with_attr = _MockDeviceAutomationException(
        "Unable to resolve webhook ID from the device ID"
    )
    exc_with_attr.device_id = "dummy_device_id"
    assert is_dummy_validation_error(exc_with_attr, synthetic)

    exc_with_tp = InvalidDeviceAutomationConfig(
        "Device error",
        translation_placeholders={"device_id": "dummy_device_id"},
    )
    assert is_dummy_validation_error(exc_with_tp, synthetic)

    # When exception has no identifier, accept only when failing config path
    # resolves to synthetic input
    exc_with_path = _device_error_at(
        "Unable to resolve webhook ID from the device ID", ["trigger", 0, "device_id"]
    )
    cfg_with_dummy = {"trigger": [{"device_id": "dummy_device_id"}]}
    assert is_dummy_validation_error(exc_with_path, synthetic, substituted_config=cfg_with_dummy)

    cfg_with_author = {"trigger": [{"device_id": "author_device_123"}]}
    assert not is_dummy_validation_error(
        exc_with_path, synthetic, substituted_config=cfg_with_author
    )

    # Device automation exception caused by ImportError:
    # 1. Unrelated to synthetic dummy inputs: must NOT be suppressed
    unrelated_import_err = InvalidDeviceAutomationConfig(
        "Integration 'broken_domain' does not support device automation triggers"
    )
    unrelated_import_err.__cause__ = ImportError("No module named 'broken_domain'")
    assert not is_dummy_validation_error(unrelated_import_err, synthetic)
    cfg_with_device_domain = {"action": [{"domain": "device", "device_id": "dummy_device_id"}]}
    assert not is_dummy_validation_error(
        unrelated_import_err, synthetic, substituted_config=cfg_with_device_domain
    )

    # 2. Tied to synthetic dummy identifier: must be classified as dummy validation error
    dummy_import_err = InvalidDeviceAutomationConfig(
        "Integration 'test.dummy' does not support device automation triggers"
    )
    dummy_import_err.__cause__ = ImportError("No module named 'test.dummy'")
    assert is_dummy_validation_error(dummy_import_err, synthetic)

    # 3. Tied to synthetic dummy input via failing config path: must be classified as dummy
    path_import_err = _device_error_at(
        "Integration 'broken_domain' does not support device automation triggers",
        ["trigger", 0, "device_id"],
    )
    path_import_err.__cause__ = ImportError("No module named 'broken_domain'")
    assert is_dummy_validation_error(path_import_err, synthetic, substituted_config=cfg_with_dummy)

    # 4. Device automation import error with localized/changed wording or structured placeholders:
    # Tied to dummy input in substituted_config -> must be classified as dummy
    cfg_with_mobile_app_dummy = {
        "action": [{"domain": "mobile_app", "device_id": "dummy_device_id"}]
    }
    # Localized / rephrased error string without English "does not support device automation"
    localized_err = InvalidDeviceAutomationConfig("L'intégration 'mobile_app' n'est pas disponible")
    localized_err.__cause__ = ImportError(
        "No module named 'homeassistant.components.mobile_app.device_action'"
    )
    assert is_dummy_validation_error(
        localized_err, synthetic, substituted_config=cfg_with_mobile_app_dummy
    )

    # Structured placeholders support
    placeholder_err = InvalidDeviceAutomationConfig(
        "Platform load error", translation_placeholders={"domain": "mobile_app"}
    )
    placeholder_err.__cause__ = ImportError("cannot import")
    assert is_dummy_validation_error(
        placeholder_err, synthetic, substituted_config=cfg_with_mobile_app_dummy
    )

    # When substituted_config has author's hardcoded device id for mobile_app:
    # must NOT be suppressed
    cfg_with_mobile_app_author = {
        "action": [{"domain": "mobile_app", "device_id": "real_author_phone_456"}]
    }
    assert not is_dummy_validation_error(
        localized_err, synthetic, substituted_config=cfg_with_mobile_app_author
    )

    # Substring matching fallback must not classify author config as dummy error
    # even when SyntheticDummyValues entries have input names, raw values, synthetic IDs,
    # or ordinary strings that appear as substrings in the author configuration
    synthetic_with_entries = SyntheticDummyValues(
        synthetic_ids={"dummy_device_id"},
        entries=(
            SyntheticDummyEntry(
                input_name="phone",
                paths=(("action", 0, "device_id"),),
                raw_value="author",
                synthetic_ids=frozenset({"phone"}),
                ordinary_strings=frozenset({"456"}),
            ),
        ),
    )
    assert not is_dummy_validation_error(
        localized_err,
        synthetic_with_entries,
        substituted_config=cfg_with_mobile_app_author,
    )
    cfg_with_exact_dummy = {"action": [{"domain": "mobile_app", "device_id": "dummy_device_id"}]}
    assert is_dummy_validation_error(
        localized_err,
        synthetic_with_entries,
        substituted_config=cfg_with_exact_dummy,
    )
    assert is_dummy_validation_error(EntityNotFound("Unknown entity 'test.dummy'"))
    assert is_dummy_validation_error(EntityNotFound("Unknown entity 'person.dummy'"), synthetic)
    assert not is_dummy_validation_error(
        EntityNotFound("Unknown entity 'light.real_entity'"), synthetic
    )

    # Author uses dummy in extra keys or action with synthetic app input generating 'dummy'
    synthetic_app = {"dummy"}
    assert not is_dummy_validation_error(
        vol.Invalid("extra keys not allowed @ data['dummy_extra_key']"), synthetic_app
    )
    assert not is_dummy_validation_error(
        vol.Invalid("extra keys not allowed @ data['dummy']"), synthetic_app
    )
    assert not is_dummy_validation_error(
        vol.Invalid("Invalid action key 'dummy_action'"), synthetic_app
    )
    assert not is_dummy_validation_error(
        HomeAssistantError("Service notify.dummy not found"), synthetic_app
    )
    assert not is_dummy_validation_error(
        TemplateError("Template error: 'dummy' is undefined"), synthetic_app
    )
    assert not is_dummy_validation_error(
        HomeAssistantError("Unknown entity 'light.dummy_author_light'"), synthetic_app
    )
    assert is_dummy_validation_error(vol.Invalid("Unknown app 'dummy'"), synthetic_app)
    assert is_dummy_validation_error(vol.Invalid("App not found: dummy"), synthetic_app)


def test_error_identifies_synthetic_id_strips_trailing_punctuation() -> None:
    """Test _error_identifies_synthetic_id strips trailing periods and hyphens."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _error_identifies_synthetic_id,
    )

    assert _error_identifies_synthetic_id("Device dummy_device_id not found.", "dummy_device_id")
    assert _error_identifies_synthetic_id("Device not found: dummy_device_id.", "dummy_device_id")
    assert _error_identifies_synthetic_id("Device not found: dummy_device_id-", "dummy_device_id")
    assert _error_identifies_synthetic_id("Device not found: dummy_device_id...", "dummy_device_id")
    assert _error_identifies_synthetic_id("Entity light.dummy does not exist.", "light.dummy")
    assert _error_identifies_synthetic_id("Unknown entity: light.dummy.", "light.dummy")
    assert not _error_identifies_synthetic_id("Unknown entity: light.dummy_other.", "light.dummy")
    assert not _error_identifies_synthetic_id("Service notify.dummy not found.", "dummy")


def test_standard_dummy_ids_drift_prevention(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test standard dummy IDs are dynamically derived to avoid drift."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _ID_DUMMY_DEFAULTS,
        STANDARD_DUMMY_IDS,
        get_standard_dummy_ids,
    )

    # Verify standard dummy IDs contain all current _ID_DUMMY_DEFAULTS values
    standard_ids = get_standard_dummy_ids()
    assert isinstance(standard_ids, frozenset)
    assert standard_ids == STANDARD_DUMMY_IDS
    for expected_id in _ID_DUMMY_DEFAULTS.values():
        assert expected_id in standard_ids

    assert "test.dummy" in standard_ids
    assert "sensor.dummy" in standard_ids

    # Test dynamic reflection when _ID_DUMMY_DEFAULTS is updated
    monkeypatch.setitem(_ID_DUMMY_DEFAULTS, "custom_zone", "dummy_custom_zone_id")
    fresh_ids = get_standard_dummy_ids()
    assert "dummy_custom_zone_id" in fresh_ids
    assert is_dummy_validation_error(HomeAssistantError("Unknown zone 'dummy_custom_zone_id'"))


async def test_baseline_validation_ignores_dummy_device_error(
    coordinator: BlueprintUpdateCoordinator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test baseline validation ignores dummy device failures for unused blueprints."""
    rel_path = "automation/homeassistant/notify_leaving_zone.yaml"
    path = "/config/blueprints/automation/homeassistant/notify_leaving_zone.yaml"
    content = (
        "blueprint:\n"
        "  name: Zone Notification\n"
        "  domain: automation\n"
        "  input:\n"
        "    notify_device:\n"
        "      selector:\n"
        "        device:\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: sensor.test\n"
        "actions:\n"
        "  - domain: mobile_app\n"
        "    type: notify\n"
        "    device_id: !input notify_device\n"
        "    message: test\n"
    )

    async def _mock_run_domain_validator(*args: object, **kwargs: object) -> None:
        """Simulate device automation validation failure on unknown dummy device."""
        raise HomeAssistantError("Unknown device 'dummy_device_id'")

    monkeypatch.setattr(coordinator, "_async_run_domain_validator", _mock_run_domain_validator)
    report = await coordinator.async_validate_local_blueprint_compatibility(rel_path, path, content)

    # Must NOT report breaking failure or repair issue for missing dummy device
    assert report.severity is None
    assert report.errors == []


async def test_baseline_validation_ignores_dummy_entity_error(
    coordinator: BlueprintUpdateCoordinator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test baseline validation ignores dummy entity failures for unused blueprints."""
    rel_path = "automation/homeassistant/zone_notify.yaml"
    path = "/config/blueprints/automation/homeassistant/zone_notify.yaml"
    content = (
        "blueprint:\n"
        "  name: Zone Entity Test\n"
        "  domain: automation\n"
        "  input:\n"
        "    person_entity:\n"
        "      selector:\n"
        "        entity:\n"
        "          filter:\n"
        "            domain: person\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: sensor.test\n"
        "actions:\n"
        "  - action: notify.notify\n"
        "    target:\n"
        "      entity_id: !input person_entity\n"
    )

    async def _mock_run_domain_validator(*args: object, **kwargs: object) -> None:
        """Simulate entity validation failure on unknown dummy entity."""
        raise vol.Invalid("Unknown entity 'person.dummy'")

    monkeypatch.setattr(coordinator, "_async_run_domain_validator", _mock_run_domain_validator)
    report = await coordinator.async_validate_local_blueprint_compatibility(rel_path, path, content)

    assert report.severity is None
    assert report.errors == []


async def test_baseline_validation_reports_error_when_author_uses_dummy_string(
    coordinator: BlueprintUpdateCoordinator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test baseline validation does not suppress real errors containing 'dummy' string."""
    rel_path = "automation/homeassistant/author_dummy_test.yaml"
    path = "/config/blueprints/automation/homeassistant/author_dummy_test.yaml"
    content = (
        "blueprint:\n"
        "  name: Author Dummy Test\n"
        "  domain: automation\n"
        "  input:\n"
        "    notify_device:\n"
        "      selector:\n"
        "        device:\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: sensor.test\n"
        "actions:\n"
        "  - action: light.turn_on\n"
        "    target:\n"
        "      entity_id: light.living_room\n"
        "    dummy_extra_key: true\n"
    )

    async def _mock_run_domain_validator(*args: object, **kwargs: object) -> None:
        """Simulate schema validation error on author's dummy property."""
        raise vol.Invalid("extra keys not allowed @ data['dummy_extra_key']")

    monkeypatch.setattr(coordinator, "_async_run_domain_validator", _mock_run_domain_validator)
    report = await coordinator.async_validate_local_blueprint_compatibility(rel_path, path, content)

    assert report.severity == IncompatibilitySeverity.BREAKING
    assert any("dummy_extra_key" in err for err in report.errors)


def test_diff_structural_configs_variables_not_deprecated() -> None:
    """Test diff_structural_configs does not flag popped variables as deprecated."""
    input_cfg = {
        CONF_VARIABLES: {
            "reference_entity": "binary_sensor.test",
        },
        "binary_sensor": {
            "state": "{{ states(reference_entity) }}",
        },
    }
    validated_cfg = {
        "binary_sensor": [
            {
                "state": "{{ states(reference_entity) }}",
                CONF_VARIABLES: {
                    "reference_entity": "binary_sensor.test",
                },
            }
        ],
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert CONF_VARIABLES not in diagnostics.deprecated_keys
    assert diagnostics.deprecated_keys == []


def test_diff_structural_configs_deprecated_keys_detected() -> None:
    """Test diff_structural_configs detects genuinely removed keys and handles list reshaping."""
    input_cfg = {
        "legacy_root_key": "old_value",
        "binary_sensor": {
            "name": "Test Sensor",
            "deprecated_inner_key": "some_value",
        },
    }
    validated_cfg = {
        "binary_sensor": [
            {
                "name": "Test Sensor",
            }
        ],
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert "legacy_root_key" in diagnostics.deprecated_keys
    assert "deprecated_inner_key" in diagnostics.deprecated_keys
    assert not diagnostics.renamed_keys


def test_diff_structural_configs_parallel_shorthand_not_deprecated() -> None:
    """Test shorthand parallel items wrapped by Core into sequences are not deprecated."""
    input_cfg = {
        "actions": [
            {
                "parallel": [
                    {"action": "light.turn_on", "target": {"entity_id": "light.a"}},
                    {"action": "tts.speak", "data": {"message": "hi"}},
                ]
            }
        ]
    }
    validated_cfg = {"actions": cv.SCRIPT_SCHEMA(input_cfg["actions"])}
    assert "sequence" in validated_cfg["actions"][0]["parallel"][0]

    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert diagnostics.deprecated_keys == []
    assert not diagnostics.renamed_keys


def test_diff_structural_configs_parallel_wrapper_keeps_genuine_removals() -> None:
    """Test unwrapping a parallel sequence wrapper still reports genuinely removed keys."""
    input_cfg = {
        "actions": [
            {"parallel": [{"action": "light.turn_on", "legacy_inner_key": "old", "alias": "x"}]}
        ]
    }
    validated_cfg = {
        "actions": [
            {"parallel": [{"sequence": [{"action": "light.turn_on", "alias": "x"}]}]},
        ]
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert diagnostics.deprecated_keys == ["legacy_inner_key"]


def test_diff_structural_configs_explicit_sequence_not_unwrapped() -> None:
    """Test an input item that already has a sequence key is compared as written."""
    input_cfg = {"parallel": [{"sequence": [{"action": "light.turn_on"}], "legacy": "x"}]}
    validated_cfg = {"parallel": [{"sequence": [{"action": "light.turn_on"}]}]}
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert diagnostics.deprecated_keys == ["legacy"]


def test_diff_structural_configs_condition_shorthand_not_deprecated() -> None:
    """Test and/or/not shorthand expanded by Core into condition/conditions is not deprecated."""
    input_cfg = {
        "conditions": [
            {
                "and": [
                    {"alias": "a", "condition": "template", "value_template": "{{ 1 }}"},
                    {"or": [{"condition": "template", "value_template": "{{ 2 }}"}]},
                ]
            },
            {"not": [{"condition": "template", "value_template": "{{ 3 }}"}]},
        ]
    }
    # Shape produced by cv.CONDITIONS_SCHEMA + async_validate_conditions_config.
    validated_cfg = {
        "conditions": [
            {
                "condition": "and",
                "conditions": [
                    {"alias": "a", "condition": "template", "value_template": object()},
                    {
                        "condition": "or",
                        "conditions": [{"condition": "template", "value_template": object()}],
                    },
                ],
            },
            {
                "condition": "not",
                "conditions": [{"condition": "template", "value_template": object()}],
            },
        ]
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert diagnostics.deprecated_keys == []
    assert not diagnostics.renamed_keys


def test_diff_structural_configs_condition_shorthand_inner_removal_detected() -> None:
    """Test a genuinely removed key inside an expanded shorthand condition is still reported."""
    input_cfg = {
        "conditions": [
            {"and": [{"condition": "template", "value_template": "{{ 1 }}", "legacy": "x"}]}
        ]
    }
    validated_cfg = {
        "conditions": [
            {
                "condition": "and",
                "conditions": [{"condition": "template", "value_template": object()}],
            }
        ]
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert diagnostics.deprecated_keys == ["legacy"]


def test_diff_structural_configs_unexpanded_shorthand_key_still_deprecated() -> None:
    """Test a missing and/or/not key is reported when Core did not expand it."""
    input_cfg = {"conditions": [{"and": [{"condition": "template"}]}]}
    validated_cfg = {"conditions": [{"condition": "state"}]}
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert diagnostics.deprecated_keys == ["and"]


def test_diff_structural_configs_options_relocation_not_deprecated() -> None:
    """Test legacy trigger/condition fields moved under options by Core are not deprecated."""
    input_cfg = {
        "conditions": [
            {"condition": "sun", "before": "sunset", "before_offset": "-00:30:00"},
            {"condition": "sun", "after": "sunrise", "after_offset": "01:00:00"},
        ],
        "triggers": [
            {
                "trigger": "calendar",
                "event": "start",
                "entity_id": "calendar.personal",
                "offset": "-0:5:0",
            }
        ],
    }
    # Shapes produced by Core's sun condition and calendar trigger validation.
    validated_cfg = {
        "conditions": [
            {
                "condition": "sun",
                "options": {"before": "sunset", "before_offset": timedelta(minutes=-30)},
            },
            {
                "condition": "sun",
                "options": {"after": "sunrise", "after_offset": timedelta(hours=1)},
            },
        ],
        "triggers": [
            {
                "trigger": "calendar",
                "options": {
                    "event": "start",
                    "entity_id": "calendar.personal",
                    "offset": timedelta(minutes=-5),
                },
            }
        ],
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert diagnostics.deprecated_keys == []
    assert not diagnostics.renamed_keys


def test_diff_structural_configs_options_relocation_keeps_unrelated_removals() -> None:
    """Test keys absent from the validated options mapping are still reported."""
    input_cfg = {
        "conditions": [{"condition": "sun", "before": "sunset", "legacy_flag": True}],
    }
    validated_cfg = {
        "conditions": [{"condition": "sun", "options": {"before": "sunset"}}],
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert diagnostics.deprecated_keys == ["legacy_flag"]


def test_diff_structural_configs_user_options_key_not_treated_as_relocation() -> None:
    """Test a user-supplied options key disables the relocation shortcut."""
    input_cfg = {"options": {"mode": "x"}, "before": "sunset"}
    validated_cfg = {"options": {"before": "sunset"}}
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert "before" in diagnostics.deprecated_keys


def test_diff_structural_configs_unrelated_variables_still_deprecated() -> None:
    """Test root variables are deprecated when child variables differ."""
    input_cfg = {
        CONF_VARIABLES: {
            "deprecated_root_var": "legacy_val",
        },
        "binary_sensor": {
            "state": "on",
        },
    }
    validated_cfg = {
        "binary_sensor": [
            {
                "state": "on",
                CONF_VARIABLES: {
                    "unrelated_child_var": "other_val",
                },
            }
        ],
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert CONF_VARIABLES in diagnostics.deprecated_keys


def test_stringify_keys_serialization() -> None:
    """Test stringify_keys converts non-string dictionary keys for orjson."""
    data: dict[object, object] = {
        100: "numeric_key",
        ("nested", "tuple"): {
            200: "inner_val",
            "list": [{300: "item_val"}],
        },
    }
    stringified = stringify_keys(data)
    encoded = orjson.dumps(stringified)
    decoded = orjson.loads(encoded)

    assert decoded["100"] == "numeric_key"
    assert decoded["('nested', 'tuple')"]["200"] == "inner_val"
    assert decoded["('nested', 'tuple')"]["list"][0]["300"] == "item_val"


def test_stringify_keys_collision_handling() -> None:
    """Test stringify_keys detects collisions between distinct source keys."""
    colliding_data: dict[object, object] = {
        1: "int_key",
        "1": "str_key",
    }
    with pytest.raises(ValueError, match="Key collision detected in stringify_keys"):
        stringify_keys(colliding_data)

    preserved = stringify_keys(colliding_data, preserve_collisions=True)
    assert isinstance(preserved, dict)
    assert preserved.get("1") == "int_key"
    assert preserved.get("1_str") == "str_key"


def test_diff_structural_configs_key_collision_rejected() -> None:
    """Test diff_structural_configs detects and rejects colliding keys before storing renames."""
    input_cfg: dict[object, object] = {
        1: "service_val",
        "1": "other_val",
    }
    validated_cfg = {
        "action": "service_val",
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    # Collision is rejected rather than silently storing a corrupted rename
    assert "1" not in diagnostics.renamed_keys
    assert not diagnostics.renamed_keys


def test_diff_structural_configs_conflicting_rename_rejected() -> None:
    """Test diff_structural_configs does not overwrite existing rename diagnostics on conflict."""
    diagnostics = ValidationDiagnostics()
    diagnostics.renamed_keys["service"] = "action"

    input_cfg = {
        "service": "turn_on",
    }
    validated_cfg = {
        "perform_action": "turn_on",
    }
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    # Existing rename "service" -> "action" is preserved and not overwritten by "perform_action"
    assert diagnostics.renamed_keys["service"] == "action"


async def test_baseline_validation_reports_error_when_app_input_and_author_dummy_extra_key(
    coordinator: BlueprintUpdateCoordinator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test baseline validation preserves extra-key error when app input generates dummy."""
    from homeassistant.helpers import selector as ha_selector

    if "app" not in ha_selector.SELECTORS:
        # Use Core's callable string selector for the pre-app test fixture.
        monkeypatch.setitem(ha_selector.SELECTORS, "app", ha_selector.SELECTORS["addon"])

    rel_path = "automation/homeassistant/app_dummy_test.yaml"
    path = "/config/blueprints/automation/homeassistant/app_dummy_test.yaml"
    content = (
        "blueprint:\n"
        "  name: App Dummy Test\n"
        "  domain: automation\n"
        "  input:\n"
        "    app_target:\n"
        "      selector:\n"
        "        app: {}\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: sensor.test\n"
        "actions:\n"
        "  - action: media_player.play_media\n"
        "    target:\n"
        "      entity_id: media_player.living_room\n"
        "    dummy_extra_key: true\n"
    )

    async def _mock_run_domain_validator(*args: object, **kwargs: object) -> None:
        """Simulate schema validation error on author's dummy property."""
        raise vol.Invalid("extra keys not allowed @ data['dummy_extra_key']")

    monkeypatch.setattr(coordinator, "_async_run_domain_validator", _mock_run_domain_validator)
    report = await coordinator.async_validate_local_blueprint_compatibility(rel_path, path, content)

    assert report.severity == IncompatibilitySeverity.BREAKING
    assert any("dummy_extra_key" in err for err in report.errors)


def test_is_relocated_value_none_keys_and_missing_keys() -> None:
    """Test _is_relocated_value requires keys to exist in target even when value is None."""
    from custom_components.blueprints_updater.coordinator import _is_relocated_value

    assert _is_relocated_value({"a": None}, {"a": None})
    assert not _is_relocated_value({"a": None}, {})
    assert not _is_relocated_value({"a": None}, {"b": None})
    assert _is_relocated_value({"a": None, "b": 1}, {"a": None, "b": 1, "c": 2})
    assert not _is_relocated_value({"a": None, "b": 1}, {"b": 1})


def test_diff_structural_configs_variables_not_suppressed_when_already_in_child() -> None:
    """Test root variables are deprecated if the same value already existed in the child."""
    input_cfg = {
        CONF_VARIABLES: {
            "reference_entity": "binary_sensor.test",
        },
        "binary_sensor": {
            "state": "{{ states(reference_entity) }}",
            CONF_VARIABLES: {
                "reference_entity": "binary_sensor.test",
            },
        },
    }
    validated_cfg = {
        "binary_sensor": [
            {
                "state": "{{ states(reference_entity) }}",
                CONF_VARIABLES: {
                    "reference_entity": "binary_sensor.test",
                },
            }
        ],
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert CONF_VARIABLES in diagnostics.deprecated_keys


def test_diff_nested_values_wrapper_dict_triggers() -> None:
    """Test _diff_nested_values unwraps dict with single triggers list and uses triggers path."""
    input_cfg = {
        "triggers": {
            "triggers": [
                {
                    "platform": "state",
                    "entity_id": "light.first",
                    "service": "light.turn_on",
                },
                {
                    "platform": "state",
                    "entity_id": "light.second",
                    "service": "light.turn_off",
                },
            ]
        }
    }
    validated_cfg = {
        "triggers": [
            {
                "platform": "state",
                "entity_id": "light.first",
                "action": "light.turn_on",
            },
            {
                "platform": "state",
                "entity_id": "light.second",
                "action": "light.turn_off",
            },
        ]
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    # Renamed key "service" -> "action" is detected across items in the unwrapped triggers list
    assert diagnostics.renamed_keys.get("service") == "action"


def test_extract_synthetic_dummy_values_retains_metadata_and_suppresses_ordinary_errors() -> None:
    """Test dummy values retain input/path metadata and suppress appropriately."""
    bp_dict: dict[str, object] = {
        "blueprint": {
            "name": "Metadata Test",
            "domain": "automation",
            "input": {
                "state_inp": {
                    "name": "State Input",
                    "selector": {"state": {"entity_id": "light.dummy"}},
                },
                "device_inp": {
                    "name": "Device Input",
                    "selector": {"device": {}},
                },
            },
        },
        "trigger": [
            {
                "platform": "state",
                "entity_id": "light.dummy",
                "state": Input("state_inp"),
            }
        ],
        "action": [
            {
                "service": "light.turn_on",
                "target": {"device_id": Input("device_inp")},
            }
        ],
    }

    synthetic = extract_synthetic_dummy_values(bp_dict)
    assert isinstance(synthetic, SyntheticDummyValues)

    # Synthetic identifiers (e.g. dummy_device_id) are in the free-standing token set
    assert "dummy_device_id" in synthetic
    # Ordinary string values (e.g. "on") are NOT in the free-standing token set
    assert "on" not in synthetic

    # Verify per-input metadata retention
    entries_by_input = {entry.input_name: entry for entry in synthetic.entries}
    state_entry = entries_by_input["state_inp"]
    assert state_entry.input_name == "state_inp"
    assert ("trigger", 0, "state") in state_entry.paths
    assert "on" in state_entry.ordinary_strings
    assert not state_entry.synthetic_ids

    device_entry = entries_by_input["device_inp"]
    assert "dummy_device_id" in device_entry.synthetic_ids

    # 1. Free-standing error with ordinary string 'on' is NOT suppressed without matching path
    assert not is_dummy_validation_error(
        HomeAssistantError("Invalid state 'on'"),
        synthetic,
    )
    assert not is_dummy_validation_error(
        vol.Invalid("Invalid state 'on'"),
        synthetic,
    )

    # 2. Error at path matching the input's substituted path IS suppressed
    exc_matching = vol.Invalid("Invalid state 'on'", path=["trigger", 0, "state"])
    substituted_config = {
        "trigger": [
            {
                "platform": "state",
                "entity_id": "light.dummy",
                "state": "on",
            }
        ]
    }
    assert is_dummy_validation_error(
        exc_matching,
        synthetic,
        substituted_config=substituted_config,
    )

    # 3. Error at path NOT matching the input (e.g. another trigger) is NOT suppressed
    exc_author_error = vol.Invalid("Invalid state 'on'", path=["trigger", 1, "state"])
    assert not is_dummy_validation_error(
        exc_author_error,
        synthetic,
        substituted_config=substituted_config,
    )

    # 4. Extra-keys error at matching input path is NOT suppressed
    exc_extra_keys = vol.Invalid(
        "extra keys not allowed @ data['trigger'][0]['state']",
        path=["trigger", 0, "state"],
    )
    assert not is_dummy_validation_error(
        exc_extra_keys,
        synthetic,
        substituted_config=substituted_config,
    )

    # 5. MultipleInvalid with synthetic error and author error is NOT suppressed
    mult_with_author = vol.MultipleInvalid([exc_matching, exc_author_error])
    assert not is_dummy_validation_error(
        mult_with_author,
        synthetic,
        substituted_config=substituted_config,
    )

    # 6. MultipleInvalid where all errors are synthetic IS suppressed
    mult_all_synthetic = vol.MultipleInvalid([exc_matching])
    assert is_dummy_validation_error(
        mult_all_synthetic,
        synthetic,
        substituted_config=substituted_config,
    )

    # 7. Empty MultipleInvalid is NOT suppressed
    assert not is_dummy_validation_error(
        vol.MultipleInvalid([]),
        synthetic,
        substituted_config=substituted_config,
    )


def test_blueprint_select_option_extra_does_not_waive_extra_keys_error() -> None:
    """Test select option 'extra' cannot waive 'extra keys not allowed' errors."""
    bp_dict: dict[str, object] = {
        "blueprint": {
            "name": "Exploit Attempt",
            "domain": "automation",
            "input": {
                "select_input": {
                    "name": "Select Input",
                    "selector": {
                        "select": {
                            "options": ["extra", "normal"],
                        }
                    },
                },
            },
        },
        "trigger": [
            {
                "platform": "state",
                "entity_id": "light.test",
            }
        ],
        "action": [
            {
                "service": "light.turn_on",
                "target": {"entity_id": "light.test"},
                "data": {"mode": Input("select_input")},
            }
        ],
    }

    synthetic = extract_synthetic_dummy_values(bp_dict)

    # "extra" is a blueprint-controlled ordinary value and must NOT be in the synthetic tokens set
    assert "extra" not in synthetic
    entries_by_input = {entry.input_name: entry for entry in synthetic.entries}
    assert "extra" in entries_by_input["select_input"].ordinary_strings

    # An unrelated schema validation failure (e.g. author wrote invalid extra keys in action)
    unrelated_err = vol.Invalid(
        "extra keys not allowed @ data['action'][0]['unrelated_bad_key']",
        path=["action", 0, "unrelated_bad_key"],
    )
    substituted_config = {
        "trigger": [{"platform": "state", "entity_id": "light.test"}],
        "action": [
            {
                "service": "light.turn_on",
                "target": {"entity_id": "light.test"},
                "data": {"mode": "extra"},
                "unrelated_bad_key": "bad_value",
            }
        ],
    }

    # The unrelated error must NOT be classified as a dummy validation error
    assert not is_dummy_validation_error(
        unrelated_err,
        synthetic,
        substituted_config=substituted_config,
    )


def test_is_synthetic_identifier_restricts_to_generated_shapes() -> None:
    """Test is_synthetic_identifier matches explicit shapes and keeps author tokens ordinary."""
    # Standard and generated dummy shapes
    assert is_synthetic_identifier("dummy_device_id")
    assert is_synthetic_identifier("dummy_area_id")
    assert is_synthetic_identifier("test.dummy")
    assert is_synthetic_identifier("sensor.dummy")
    assert is_synthetic_identifier("dummy")

    # Author-defined values containing 'dummy' without explicit shapes
    assert not is_synthetic_identifier("my_dummy_mode")
    assert not is_synthetic_identifier("custom_dummy")
    assert not is_synthetic_identifier("is_dummy")
    assert not is_synthetic_identifier("dummy123")

    # Blueprint using select option 'my_dummy_mode'
    bp_dict: dict[str, object] = {
        "blueprint": {
            "name": "Select Dummy Mode Test",
            "domain": "automation",
            "input": {
                "mode_inp": {
                    "name": "Mode Input",
                    "selector": {
                        "select": {
                            "options": ["my_dummy_mode", "standard_mode"],
                        }
                    },
                },
            },
        },
        "trigger": [{"platform": "state", "entity_id": "light.test"}],
        "action": [
            {
                "service": "light.turn_on",
                "target": {"entity_id": "light.test"},
                "data": {"mode": Input("mode_inp")},
            }
        ],
    }

    synthetic = extract_synthetic_dummy_values(bp_dict)
    assert "my_dummy_mode" not in synthetic
    entries_by_input = {entry.input_name: entry for entry in synthetic.entries}
    assert "my_dummy_mode" in entries_by_input["mode_inp"].ordinary_strings

    # A generic baseline error mentioning my_dummy_mode without path is not suppressed
    unrelated_err = HomeAssistantError("Option my_dummy_mode failed during setup")
    assert not is_dummy_validation_error(unrelated_err, synthetic)


def test_maps_failing_path_rejects_unresolved_path_and_preserves_aliased_path() -> None:
    """Test failing path rejection on traversal failure and preservation of aliased paths."""
    # Test _resolve_config_path handles singular/plural aliases
    cfg_plural = {"actions": [{"target": {"device_id": "dummy_device_id"}}]}
    assert (
        _resolve_config_path(cfg_plural, ["action", 0, "target", "device_id"]) == "dummy_device_id"
    )

    cfg_singular = {"action": [{"target": {"device_id": "dummy_device_id"}}]}
    assert (
        _resolve_config_path(cfg_singular, ["actions", 0, "target", "device_id"])
        == "dummy_device_id"
    )

    cfg_trigger = {"triggers": [{"platform": "state", "entity_id": "test.dummy"}]}
    assert _resolve_config_path(cfg_trigger, ["trigger", 0, "entity_id"]) == "test.dummy"

    # Path traversal failure returns None
    assert _resolve_config_path(cfg_plural, ["action", 0, "target", "nonexistent"]) is None

    # Blueprint defining device input under plural actions
    bp_dict: dict[str, object] = {
        "blueprint": {
            "name": "Aliased Device Path Test",
            "domain": "automation",
            "input": {
                "dev_inp": {
                    "name": "Target Device",
                    "selector": {"device": {}},
                },
            },
        },
        "actions": [
            {
                "service": "light.turn_on",
                "target": {"device_id": Input("dev_inp")},
            }
        ],
    }
    synthetic = extract_synthetic_dummy_values(bp_dict)
    assert isinstance(synthetic, SyntheticDummyValues)

    # 1. Aliased path (HA reports 'action', config has 'actions') resolves and is suppressed
    aliased_err = _device_error_at(
        "Unable to resolve webhook ID from the device ID", ["action", 0, "target", "device_id"]
    )
    substituted_config = {
        "actions": [
            {
                "service": "light.turn_on",
                "target": {"device_id": "dummy_device_id"},
            }
        ]
    }
    assert is_dummy_validation_error(
        aliased_err,
        synthetic,
        substituted_config=substituted_config,
    )

    # 2. Unresolved sibling path under input prefix must NOT be matched or suppressed
    sibling_err = vol.Invalid("Invalid sibling", path=["action", 0, "target", "bad_sibling"])
    assert not is_dummy_validation_error(
        sibling_err,
        synthetic,
        substituted_config=substituted_config,
    )

    # 3. Direct call with resolved_val=None must not match
    assert not synthetic.maps_failing_path_to_input(
        ["action", 0, "target", "device_id"],
        resolved_val=None,
    )


def test_diff_structural_configs_variables_script_variables_not_deprecated() -> None:
    """Test diff_structural_configs does not flag variables when wrapped in ScriptVariables."""
    from homeassistant.helpers.script_variables import ScriptVariables

    input_cfg = {
        CONF_VARIABLES: {
            "reference_entity": "binary_sensor.test",
        },
        "binary_sensor": {
            "state": "{{ states(reference_entity) }}",
        },
    }
    validated_cfg = {
        "binary_sensor": [
            {
                "state": "{{ states(reference_entity) }}",
                CONF_VARIABLES: ScriptVariables(
                    {
                        "reference_entity": "binary_sensor.test",
                    }
                ),
            }
        ],
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert CONF_VARIABLES not in diagnostics.deprecated_keys
    assert diagnostics.deprecated_keys == []


def test_diff_structural_configs_script_variables_automation_root() -> None:
    """Test diff_structural_configs handles root ScriptVariables in automation/script domains."""
    from homeassistant.helpers.script_variables import ScriptVariables

    # 1. Valid automation with root variables wrapped in ScriptVariables: no deprecations
    input_cfg = {
        CONF_VARIABLES: {"my_var": "value"},
        "trigger": [{"platform": "state"}],
    }
    validated_cfg = {
        CONF_VARIABLES: ScriptVariables({"my_var": "value"}),
        "trigger": [{"platform": "state"}],
    }
    diag = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diag)
    assert diag.deprecated_keys == []

    # 2. Inner variable dropped inside ScriptVariables is correctly detected
    input_cfg_dropped = {
        CONF_VARIABLES: {"legacy_var": "value"},
        "trigger": [{"platform": "state"}],
    }
    validated_cfg_dropped = {
        CONF_VARIABLES: ScriptVariables({}),
        "trigger": [{"platform": "state"}],
    }
    diag_dropped = ValidationDiagnostics()
    diff_structural_configs(input_cfg_dropped, validated_cfg_dropped, diag_dropped)
    assert diag_dropped.deprecated_keys == ["legacy_var"]


def test_diff_structural_configs_transient_metadata_and_note_ignored() -> None:
    """Test diff_structural_configs ignores transient HA metadata and note keys."""
    from custom_components.blueprints_updater.const import CONF_NOTE

    input_cfg = {
        "action": [
            {
                "action": "light.turn_on",
                "target": {"entity_id": "light.test"},
                "metadata": {"secondary": False},
                CONF_NOTE: "Turn on kitchen lights",
            }
        ],
        "trigger": [
            {
                "platform": "state",
                "entity_id": "binary_sensor.motion",
                "metadata": {},
                CONF_NOTE: "Motion trigger note",
            }
        ],
        "condition": [
            {
                "condition": "state",
                "entity_id": "binary_sensor.motion",
                "state": "on",
                "metadata": {},
                CONF_NOTE: "Motion condition note",
            }
        ],
        "selector": {
            "entity": {"domain": "binary_sensor"},
            "metadata": {},
            CONF_NOTE: "Select motion entity",
        },
    }
    validated_cfg = {
        "actions": [
            {
                "action": "light.turn_on",
                "target": {"entity_id": "light.test"},
            }
        ],
        "triggers": [
            {
                "platform": "state",
                "entity_id": "binary_sensor.motion",
            }
        ],
        "conditions": [
            {
                "condition": "state",
                "entity_id": "binary_sensor.motion",
                "state": "on",
            }
        ],
        "selector": {
            "entity": {"domain": "binary_sensor"},
        },
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert "metadata" not in diagnostics.deprecated_keys
    assert CONF_NOTE not in diagnostics.deprecated_keys
    assert diagnostics.deprecated_keys == []
    assert diagnostics.renamed_keys == {}


def test_diff_structural_configs_transient_keys_preserve_genuine_deprecated_keys() -> None:
    """Test diff_structural_configs ignores transient keys while detecting genuine deprecations."""
    from custom_components.blueprints_updater.const import CONF_NOTE

    input_cfg = {
        "action": [
            {
                "action": "light.turn_on",
                "target": {"entity_id": "light.test"},
                "metadata": {},
                CONF_NOTE: "Schema note",
                "legacy_custom_key": "some_value",
                "data": {
                    "metadata": "user_payload_metadata",
                    CONF_NOTE: "user_payload_note",
                },
            }
        ],
    }
    validated_cfg = {
        "actions": [
            {
                "action": "light.turn_on",
                "target": {"entity_id": "light.test"},
                "data": {},
            }
        ],
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert diagnostics.deprecated_keys == ["legacy_custom_key", "metadata", CONF_NOTE]


def test_diff_structural_configs_transient_keys_preserve_data_template_payload() -> None:
    """Test user payload fields named metadata or note under data_template are preserved."""
    from custom_components.blueprints_updater.blueprint_validation import (
        CONF_SERVICE_DATA_TEMPLATE,
    )
    from custom_components.blueprints_updater.const import CONF_NOTE

    input_cfg = {
        "action": [
            {
                "service": "notify.notify",
                "target": {"entity_id": "notify.admin"},
                "metadata": {},
                CONF_NOTE: "Schema action note",
                CONF_SERVICE_DATA_TEMPLATE: {
                    "metadata": "user_payload_metadata",
                    CONF_NOTE: "user_payload_note",
                },
            }
        ],
    }
    validated_cfg = {
        "actions": [
            {
                "action": "notify.notify",
                "target": {"entity_id": "notify.admin"},
                CONF_SERVICE_DATA_TEMPLATE: {},
            }
        ],
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert diagnostics.deprecated_keys == ["metadata", CONF_NOTE]


def test_diff_structural_configs_transient_nested_control_flows() -> None:
    """Test transient metadata and notes are ignored in nested choose, if-then, and repeat."""
    from custom_components.blueprints_updater.const import CONF_NOTE

    input_cfg = {
        "action": [
            {
                "choose": [
                    {
                        "conditions": [
                            {
                                "condition": "state",
                                "entity_id": "binary_sensor.motion",
                                "state": "on",
                                "metadata": {},
                                CONF_NOTE: "Condition note",
                            }
                        ],
                        "sequence": [
                            {
                                "action": "light.turn_on",
                                "target": {"entity_id": "light.test"},
                                "metadata": {},
                                CONF_NOTE: "Sequence note",
                            }
                        ],
                    }
                ],
                "default": [
                    {
                        "action": "light.turn_off",
                        "target": {"entity_id": "light.test"},
                        "metadata": {},
                        CONF_NOTE: "Default note",
                    }
                ],
            }
        ]
    }
    validated_cfg = {
        "actions": [
            {
                "choose": [
                    {
                        "conditions": [
                            {
                                "condition": "state",
                                "entity_id": "binary_sensor.motion",
                                "state": "on",
                            }
                        ],
                        "sequence": [
                            {
                                "action": "light.turn_on",
                                "target": {"entity_id": "light.test"},
                            }
                        ],
                    }
                ],
                "default": [
                    {
                        "action": "light.turn_off",
                        "target": {"entity_id": "light.test"},
                    }
                ],
            }
        ]
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert diagnostics.deprecated_keys == []
    assert diagnostics.renamed_keys == {}


def test_diff_structural_configs_user_payload_rename_detected() -> None:
    """Test user payload field named note or metadata is correctly detected when renamed."""
    from custom_components.blueprints_updater.const import CONF_NOTE

    input_cfg = {
        "action": [
            {
                "action": "notify.persistent_notification",
                "metadata": {},
                CONF_NOTE: "Transient action note",
                "data": {
                    CONF_NOTE: "Important user message",
                },
            }
        ]
    }
    validated_cfg = {
        "actions": [
            {
                "action": "notify.persistent_notification",
                "data": {
                    "message": "Important user message",
                },
            }
        ]
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)

    assert diagnostics.deprecated_keys == []
    assert diagnostics.renamed_keys == {CONF_NOTE: "message"}


async def test_async_validate_local_blueprint_compatibility_metadata_not_deprecated(
    coordinator: BlueprintUpdateCoordinator,
) -> None:
    """Test blueprint compatibility check does not warn for HA metadata or note on actions."""
    bp_content = """blueprint:
  name: "Motion Activated Light"
  domain: automation
  input:
    motion_entity:
      name: Motion Sensor
      selector:
        entity:
          domain: binary_sensor
    light_target:
      name: Light Target
      selector:
        target:
          entity:
            domain: light

trigger:
  - platform: state
    entity_id: !input motion_entity
    to: "on"
    metadata: {}
    note: "Trigger motion note"

action:
  - action: light.turn_on
    target: !input light_target
    metadata: {}
    note: "Action turn on light note"
"""
    with patch.object(coordinator, "_get_blueprint_consumers", return_value=[]):
        report = await coordinator.async_validate_local_blueprint_compatibility(
            "automation/test_metadata.yaml",
            "/config/blueprints/automation/test_metadata.yaml",
            bp_content,
        )

    assert all("metadata" not in w for w in report.warnings)
    assert all("note" not in w for w in report.warnings)
    assert all("Deprecated key used: 'metadata'" not in w for w in report.warnings)
    assert all("Deprecated key used: 'note'" not in w for w in report.warnings)
    assert report.severity != IncompatibilitySeverity.DEPRECATION or not report.warnings


def test_ha_key_alignment_and_direct_imports() -> None:
    """Verify that configuration keys align with Home Assistant constants."""
    from homeassistant.components.automation.const import CONF_TRIGGER_VARIABLES
    from homeassistant.const import (
        CONF_ACTION,
        CONF_CONDITION,
        CONF_DESCRIPTION,
        CONF_NAME,
        CONF_TRIGGER,
        CONF_VARIABLES,
    )

    from custom_components.blueprints_updater.const import (
        CONF_ACTIONS,
        CONF_CONDITIONS,
        CONF_NOTE,
        CONF_TRIGGERS,
        HA_RESHAPED_KEYS,
        HA_TRANSIENT_CONFIG_KEYS,
        PLURAL_CONFIG_KEYS,
    )
    from custom_components.blueprints_updater.coordinator import (
        TOP_LEVEL_SELECTOR_PRESENTATION_KEYS,
    )

    assert PLURAL_CONFIG_KEYS == {
        CONF_TRIGGER: CONF_TRIGGERS,
        CONF_CONDITION: CONF_CONDITIONS,
        CONF_ACTION: CONF_ACTIONS,
    }
    assert {"metadata", CONF_NOTE} == HA_TRANSIENT_CONFIG_KEYS
    assert {CONF_VARIABLES, CONF_TRIGGER_VARIABLES} == HA_RESHAPED_KEYS
    assert CONF_NAME in TOP_LEVEL_SELECTOR_PRESENTATION_KEYS
    assert CONF_DESCRIPTION in TOP_LEVEL_SELECTOR_PRESENTATION_KEYS
    assert "label" in TOP_LEVEL_SELECTOR_PRESENTATION_KEYS
    assert "help" in TOP_LEVEL_SELECTOR_PRESENTATION_KEYS


async def test_async_clear_incompatibility_issues(
    coordinator: BlueprintUpdateCoordinator, hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test purging all incompatibility issues while preserving other issues."""
    from custom_components.blueprints_updater.const import RepairIssueType
    from custom_components.blueprints_updater.repairs import FunctionalDomain

    hass.loop = asyncio.get_running_loop()
    registry = ir.async_get(hass)
    monkeypatch.setattr(registry, "async_schedule_save", MagicMock())

    incompat_id1 = coordinator.get_incompatible_issue_id(
        "automation/bp1.yaml", FunctionalDomain.AUTOMATION
    )
    incompat_id2 = coordinator.get_incompatible_issue_id("script/bp2.yaml", FunctionalDomain.SCRIPT)
    withdrawn_id = coordinator.get_withdrawn_issue_id(
        "automation/bp_old.yaml", FunctionalDomain.AUTOMATION
    )

    ir.async_create_issue(
        hass,
        DOMAIN,
        incompat_id1,
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=RepairIssueType.INCOMPATIBLE_BLUEPRINT,
        data={
            "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
            "relative_path": "automation/bp1.yaml",
            "domain": "automation",
        },
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        incompat_id2,
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=RepairIssueType.INCOMPATIBLE_BLUEPRINT,
        data={
            "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
            "relative_path": "script/bp2.yaml",
            "domain": "script",
        },
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        withdrawn_id,
        is_fixable=True,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=RepairIssueType.WITHDRAWN_BLUEPRINT,
        data={
            "issue_type": RepairIssueType.WITHDRAWN_BLUEPRINT.value,
            "relative_path": "automation/bp_old.yaml",
        },
    )

    assert (DOMAIN, incompat_id1) in registry.issues
    assert (DOMAIN, incompat_id2) in registry.issues
    assert (DOMAIN, withdrawn_id) in registry.issues

    coordinator.async_clear_incompatibility_issues()

    assert (DOMAIN, incompat_id1) not in registry.issues
    assert (DOMAIN, incompat_id2) not in registry.issues
    assert (DOMAIN, withdrawn_id) in registry.issues


async def test_async_update_options_clears_issues_when_check_compatibility_disabled(
    coordinator: BlueprintUpdateCoordinator, hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test updating config entry options with check_compatibility=False clears issues."""
    from custom_components.blueprints_updater import async_update_options
    from custom_components.blueprints_updater.repairs import FunctionalDomain

    hass.loop = asyncio.get_running_loop()
    registry = ir.async_get(hass)
    monkeypatch.setattr(registry, "async_schedule_save", MagicMock())

    entry = coordinator.config_entry
    entry.options = MappingProxyType({CONF_CHECK_COMPATIBILITY: False})
    hass.data.setdefault(DOMAIN, {}).setdefault("coordinators", {})[entry.entry_id] = coordinator

    incompat_id = coordinator.get_incompatible_issue_id(
        "automation/bp1.yaml", FunctionalDomain.AUTOMATION
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        incompat_id,
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=RepairIssueType.INCOMPATIBLE_BLUEPRINT,
        data={
            "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
            "relative_path": "automation/bp1.yaml",
            "domain": "automation",
        },
    )
    assert (DOMAIN, incompat_id) in ir.async_get(hass).issues

    with patch.object(coordinator, "async_request_refresh", new_callable=AsyncMock):
        await async_update_options(hass, entry)

    assert (DOMAIN, incompat_id) not in ir.async_get(hass).issues


async def test_async_remove_entry_purges_domain_issues(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test async_remove_entry purges entry issues and preserves unrelated domain issues."""
    from custom_components.blueprints_updater import async_remove_entry
    from custom_components.blueprints_updater.repairs import FunctionalDomain

    hass.loop = asyncio.get_running_loop()
    registry = ir.async_get(hass)
    monkeypatch.setattr(registry, "async_schedule_save", MagicMock())

    entry = MagicMock()
    entry.entry_id = "test_entry"

    incompat_id = BlueprintUpdateCoordinator.get_incompatible_issue_id(
        "automation/bp_target.yaml", FunctionalDomain.AUTOMATION
    )

    ir.async_create_issue(
        hass,
        DOMAIN,
        "entry_issue",
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="test",
        data={"config_entry_id": "test_entry"},
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        incompat_id,
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=RepairIssueType.INCOMPATIBLE_BLUEPRINT,
        data={
            "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
            "relative_path": "automation/bp_target.yaml",
            "domain": "automation",
        },
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        "unrelated_domain_issue",
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="unrelated",
    )
    ir.async_create_issue(
        hass,
        "other_domain",
        "other_issue",
        is_fixable=True,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="other",
    )
    assert (DOMAIN, "entry_issue") in registry.issues
    assert (DOMAIN, incompat_id) in registry.issues
    assert (DOMAIN, "unrelated_domain_issue") in registry.issues
    assert ("other_domain", "other_issue") in registry.issues

    await async_remove_entry(hass, entry)

    assert (DOMAIN, "entry_issue") not in registry.issues
    assert (DOMAIN, incompat_id) not in registry.issues
    assert (DOMAIN, "unrelated_domain_issue") in registry.issues
    assert ("other_domain", "other_issue") in registry.issues


async def test_async_remove_entry_scoped_to_entry_issues_when_multiple_entries(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test async_remove_entry deletes issues for removed entry when others exist."""
    from custom_components.blueprints_updater import async_remove_entry

    hass.loop = asyncio.get_running_loop()
    registry = ir.async_get(hass)
    monkeypatch.setattr(registry, "async_schedule_save", MagicMock())

    entry1 = MagicMock()
    entry1.entry_id = "entry_1"
    entry2 = MagicMock()
    entry2.entry_id = "entry_2"

    monkeypatch.setattr(
        hass.config_entries,
        "async_entries",
        lambda domain: [entry1, entry2] if domain == DOMAIN else [],
    )

    ir.async_create_issue(
        hass,
        DOMAIN,
        "issue_entry_1",
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="test",
        data={"config_entry_id": "entry_1"},
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        "issue_entry_2",
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="test",
        data={"config_entry_id": "entry_2"},
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        "issue_no_entry",
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="test",
    )

    await async_remove_entry(hass, entry1)

    assert (DOMAIN, "issue_entry_1") not in registry.issues
    assert (DOMAIN, "issue_entry_2") in registry.issues
    assert (DOMAIN, "issue_no_entry") in registry.issues


@pytest.mark.parametrize(
    ("last_ha", "current_ha", "last_integ", "current_integ", "force", "expected"),
    [
        ("2026.10.0", "2026.10.0", "1.2.0", "1.2.0", False, False),
        ("2026.9.0", "2026.10.0", "1.2.0", "1.2.0", False, True),
        ("2026.10.0", "2026.10.0", "1.1.0", "1.2.0", False, True),
        ("2026.9.0", "2026.10.0", "1.1.0", "1.2.0", False, True),
        (None, "2026.10.0", "1.2.0", "1.2.0", False, True),
        ("2026.10.0", "2026.10.0", None, "1.2.0", False, True),
        (None, "2026.10.0", None, "1.2.0", False, True),
        ("2026.10.0", "2026.10.0", "1.2.0", "1.2.0", True, True),
        ("2026.10.0", "2026.10.0", "1.2.0", UNKNOWN_VERSION, False, False),
        ("2026.9.0", "2026.10.0", "1.2.0", UNKNOWN_VERSION, False, True),
        ("2026.10.0", "2026.10.0", None, UNKNOWN_VERSION, False, False),
    ],
)
async def test_version_tracking_and_upgrade_detection_matrix(
    coordinator: BlueprintUpdateCoordinator,
    hass,
    monkeypatch: pytest.MonkeyPatch,
    last_ha: str | None,
    current_ha: str,
    last_integ: str | None,
    current_integ: str,
    force: bool,
    expected: bool,
) -> None:
    """Test HA and integration version changes independently and combined."""
    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_ha_version",
        lambda _hass: current_ha,
    )
    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_integration_version",
        AsyncMock(return_value=current_integ),
    )

    coordinator._last_ha_version = last_ha
    coordinator._last_integration_version = last_integ

    assert await coordinator.async_check_ha_version_update(force=force) is expected


async def test_async_save_ha_version_updates_last_versions(
    coordinator: BlueprintUpdateCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test async_save_ha_version updates both versions and suppresses update check."""
    current_integ = "3.0.0"
    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_integration_version",
        AsyncMock(return_value=current_integ),
    )
    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_ha_version",
        lambda _hass: "2026.10.0",
    )

    coordinator._last_ha_version = "2026.9.0"
    coordinator._last_integration_version = "2.9.0"

    assert await coordinator.async_check_ha_version_update() is True

    await coordinator.async_save_ha_version("2026.10.0")

    assert coordinator._last_ha_version == "2026.10.0"
    assert coordinator._last_integration_version == current_integ
    assert await coordinator.async_check_ha_version_update() is False


async def test_async_save_ha_version_generation_mismatch_records_nothing(
    coordinator: BlueprintUpdateCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Generation 7 is current while the save expects 6: nothing is recorded."""
    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_integration_version",
        AsyncMock(return_value="3.0.0"),
    )
    coordinator._last_ha_version = "2026.9.0"
    coordinator._refresh_generation = 7
    save = AsyncMock(wraps=coordinator._store.async_save)
    monkeypatch.setattr(coordinator._store, "async_save", save)

    saved = await coordinator.async_save_ha_version("2026.10.0", expected_generation=6)

    assert saved is False
    assert coordinator._last_ha_version == "2026.9.0"
    save.assert_not_awaited()
    saved_current = await coordinator.async_save_ha_version("2026.10.0", expected_generation=7)
    assert saved_current is True
    assert coordinator._last_ha_version == "2026.10.0"


async def test_async_save_ha_version_generation_moved_during_write_rejects_stamp(
    coordinator: BlueprintUpdateCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A generation landing during the backend write rejects the stamp."""
    import asyncio

    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_integration_version",
        AsyncMock(return_value="3.0.0"),
    )
    coordinator._last_ha_version = "2026.9.0"
    coordinator._last_integration_version = "2.9.0"
    coordinator._refresh_generation = 7
    real_save = coordinator._store.async_save
    entered = asyncio.Event()
    release = asyncio.Event()
    payloads: list[dict] = []

    async def _gated_save(data):
        """Hold the backend write until the generation moves."""
        payloads.append(dict(data))
        entered.set()
        await release.wait()
        await real_save(data)

    coordinator._store.async_save = _gated_save
    task = asyncio.create_task(
        coordinator.async_save_ha_version("2026.10.0", expected_generation=7)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        coordinator._refresh_generation = 8
    except BaseException:
        release.set()
        task.cancel()
        with suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=10)
        raise
    finally:
        release.set()

    assert await asyncio.wait_for(task, timeout=10) is False
    assert coordinator._last_ha_version == "2026.9.0"
    # The superseded stamp must not remain committed durably: the final
    # backend write restored previous values, so restart needs the guard.
    assert payloads[-1][STORAGE_KEY_LAST_HA_VERSION] == "2026.9.0"
    assert payloads[-1][STORAGE_KEY_LAST_INTEGRATION_VERSION] == "2.9.0"
    durable_payload = coordinator._durable_payload
    assert isinstance(durable_payload, dict)
    assert durable_payload[STORAGE_KEY_LAST_HA_VERSION] == "2026.9.0"

    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_ha_version",
        lambda _hass: "2026.10.0",
    )
    fresh_coordinator = BlueprintUpdateCoordinator(
        coordinator.hass, coordinator.config_entry, timedelta(hours=24)
    )
    fresh_store = AsyncMock()
    fresh_store.async_load = AsyncMock(return_value=payloads[-1])
    fresh_coordinator._store = fresh_store
    await fresh_coordinator.async_setup()
    assert fresh_coordinator._last_ha_version == "2026.9.0"
    assert fresh_coordinator._last_integration_version == "2.9.0"
    assert await fresh_coordinator.async_check_ha_version_update() is True


@pytest.mark.parametrize("rejected_write", [1, 2])
async def test_async_save_ha_version_compensating_write_failure_still_rejects(
    coordinator: BlueprintUpdateCoordinator,
    monkeypatch: pytest.MonkeyPatch,
    rejected_write: int,
) -> None:
    """An unconfirmed compensating rewrite still rejects the superseded stamp."""
    import asyncio

    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_integration_version",
        AsyncMock(return_value="3.0.0"),
    )
    coordinator._last_ha_version = "2026.9.0"
    coordinator._last_integration_version = "2.9.0"
    coordinator._refresh_generation = 7
    real_save = coordinator._store.async_save
    save_calls = {"count": 0}
    entered = asyncio.Event()
    release = asyncio.Event()
    accepted: list[dict[str, object]] = []

    async def _fail_rollback(data):
        """Let the superseded write land; fail the compensating rewrite."""
        save_calls["count"] += 1
        if save_calls["count"] <= rejected_write:
            if save_calls["count"] == rejected_write:
                entered.set()
                await release.wait()
            await real_save(data)
            accepted.append(copy.deepcopy(data))
            return
        raise OSError("disk full")

    coordinator._store.async_save = _fail_rollback
    task = asyncio.create_task(
        coordinator.async_save_ha_version("2026.10.0", expected_generation=7, validated_files={})
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        coordinator._refresh_generation = 8
    except BaseException:
        release.set()
        task.cancel()
        with suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=10)
        raise
    finally:
        release.set()

    assert await asyncio.wait_for(task, timeout=10) is False
    assert coordinator._last_ha_version == "2026.9.0"
    assert coordinator._last_integration_version == "2.9.0"
    assert save_calls["count"] == rejected_write + 1
    await _assert_rejected_stamp_retries_after_restart(coordinator, monkeypatch, accepted[-1])


async def _assert_rejected_stamp_retries_after_restart(
    coordinator: BlueprintUpdateCoordinator,
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, object],
) -> None:
    """Reload the acknowledged payload with the attempted versions running."""
    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_ha_version",
        lambda _hass: "2026.10.0",
    )
    assert payload[STORAGE_KEY_LAST_HA_VERSION] == "2026.10.0"
    assert payload[STORAGE_KEY_LAST_INTEGRATION_VERSION] == "3.0.0"
    fresh = BlueprintUpdateCoordinator(
        coordinator.hass, coordinator.config_entry, timedelta(hours=24)
    )
    fresh._store = MagicMock(async_load=AsyncMock(return_value=payload))
    await fresh.async_setup()
    assert await fresh.async_check_ha_version_update() is True


async def test_async_save_ha_version_superseded_by_newer_stamp_keeps_newer(
    coordinator: BlueprintUpdateCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newer owner's stamp landing during the write is never clobbered."""
    import asyncio

    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_integration_version",
        AsyncMock(return_value="3.0.0"),
    )
    coordinator._last_ha_version = "2026.9.0"
    coordinator._last_integration_version = "2.9.0"
    coordinator._refresh_generation = 7
    real_save = coordinator._store.async_save
    entered = asyncio.Event()
    release = asyncio.Event()
    payloads: list[dict] = []

    async def _gated_save(data):
        """Hold the write while a newer owner records its own stamp."""
        payloads.append(dict(data))
        entered.set()
        await release.wait()
        await real_save(data)

    coordinator._store.async_save = _gated_save
    task = asyncio.create_task(
        coordinator.async_save_ha_version("2026.10.0", expected_generation=7)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        coordinator._refresh_generation = 8
        coordinator._last_ha_version = "2099.1.0"
        coordinator._last_integration_version = "9.9.9"
    except BaseException:
        release.set()
        task.cancel()
        with suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=10)
        raise
    finally:
        release.set()

    assert await asyncio.wait_for(task, timeout=10) is False
    assert coordinator._last_ha_version == "2099.1.0"
    assert coordinator._last_integration_version == "9.9.9"
    assert payloads[-1][STORAGE_KEY_LAST_HA_VERSION] == "2099.1.0"
    assert payloads[-1][STORAGE_KEY_LAST_INTEGRATION_VERSION] == "9.9.9"


async def test_async_save_ha_version_cancelled_leaves_previous_stamp(
    coordinator: BlueprintUpdateCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled version save never exposes its stamp to later saves."""
    import asyncio

    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_integration_version",
        AsyncMock(return_value="3.0.0"),
    )
    coordinator._last_ha_version = "2026.9.0"
    coordinator._last_integration_version = "2.9.0"
    entered = asyncio.Event()
    release = asyncio.Event()
    real_save = coordinator._store.async_save

    async def _gated_save(data):
        """Hold the write until the caller is cancelled and released."""
        entered.set()
        await release.wait()
        await real_save(data)

    payloads: list[dict] = []

    async def _capturing_gated_save(data):
        """Restart only from a confirmed backend write."""
        await _gated_save(data)
        if coordinator._store.last_write_succeeded is True:
            payloads.append(dict(data))

    coordinator._store.async_save = _capturing_gated_save
    task = asyncio.create_task(coordinator.async_save_ha_version("2026.10.0"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        task.cancel()
        for _ in range(10):
            await asyncio.sleep(0)
    except BaseException:
        release.set()
        task.cancel()
        with suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=10)
        raise
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=10)

    assert coordinator._last_ha_version == "2026.9.0"
    assert coordinator._last_integration_version == "2.9.0"
    # The confirmed attempt write was rolled back durably as well.
    assert payloads[-1][STORAGE_KEY_LAST_HA_VERSION] == "2026.9.0"
    assert payloads[-1][STORAGE_KEY_LAST_INTEGRATION_VERSION] == "2.9.0"

    # Restart from the last accepted payload: stamps do not suppress
    # revalidation.
    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_ha_version",
        lambda _hass: "2026.10.0",
    )
    fresh_coordinator = BlueprintUpdateCoordinator(
        coordinator.hass, coordinator.config_entry, timedelta(hours=24)
    )
    fresh_store = AsyncMock()
    fresh_store.async_load = AsyncMock(return_value=payloads[-1])
    fresh_coordinator._store = fresh_store
    await fresh_coordinator.async_setup()
    assert fresh_coordinator._last_ha_version == "2026.9.0"
    assert fresh_coordinator._last_integration_version == "2.9.0"
    assert await fresh_coordinator.async_check_ha_version_update() is True


async def test_apply_request_pacing_without_host_uses_default_bucket(
    coordinator: BlueprintUpdateCoordinator,
) -> None:
    """A URL without a host is paced under the default bucket."""
    await coordinator._apply_request_pacing("relative/path.yaml")
    assert "unknown" in coordinator._last_request_times


async def test_async_save_ha_version_unknown_integration_clears_unknown_stamp(
    coordinator: BlueprintUpdateCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unknown integration version clears a previously unknown stamp to None."""
    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_integration_version",
        AsyncMock(return_value=UNKNOWN_VERSION),
    )
    coordinator._last_ha_version = "2026.9.0"
    coordinator._has_inactive_incompatibility_issue = MagicMock(return_value=True)
    assert await coordinator.async_check_ha_version_update() is True
    coordinator._has_inactive_incompatibility_issue = MagicMock(return_value=False)
    coordinator._last_ha_version = None
    assert await coordinator.async_check_ha_version_update() is True
    coordinator._last_ha_version = "2026.9.0"
    coordinator._last_integration_version = UNKNOWN_VERSION

    saved = await coordinator.async_save_ha_version("2026.10.0")

    assert saved is True
    assert coordinator._last_ha_version == "2026.10.0"
    assert coordinator._last_integration_version is None


async def test_async_save_ha_version_avoids_recording_unknown_version(
    coordinator: BlueprintUpdateCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test async_save_ha_version does not record UNKNOWN_VERSION as integration version."""
    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_integration_version",
        AsyncMock(return_value=UNKNOWN_VERSION),
    )
    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_ha_version",
        lambda _hass: "2026.10.0",
    )

    coordinator._last_ha_version = "2026.9.0"
    coordinator._last_integration_version = "2.9.0"

    await coordinator.async_save_ha_version("2026.10.0")

    assert coordinator._last_ha_version == "2026.10.0"
    assert coordinator._last_integration_version == "2.9.0"
    assert await coordinator.async_check_ha_version_update() is False


async def test_coordinator_preserves_persisted_empty_version(
    coordinator: BlueprintUpdateCoordinator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that coordinator preserves explicitly persisted empty version string."""
    mock_store = AsyncMock()
    mock_store.async_load.return_value = {
        STORAGE_KEY_LAST_HA_VERSION: "2026.10.0",
        STORAGE_KEY_LAST_INTEGRATION_VERSION: "",
    }
    coordinator._store = mock_store

    await coordinator.async_setup()

    assert coordinator._last_integration_version == ""
    assert coordinator._persisted_last_integration_version == ""
    assert coordinator._last_ha_version == "2026.10.0"

    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_ha_version",
        lambda _hass: "2026.10.0",
    )
    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_integration_version",
        AsyncMock(return_value=""),
    )

    # Empty string should match current empty string and return False, not treated as None/missing
    assert await coordinator.async_check_ha_version_update() is False


async def test_coordinator_treats_persisted_unknown_version_as_missing(
    coordinator: BlueprintUpdateCoordinator,
) -> None:
    """Test coordinator treats persisted unknown integration version as missing."""
    mock_store = AsyncMock()
    mock_store.async_load.return_value = {
        STORAGE_KEY_LAST_HA_VERSION: "2026.10.0",
        STORAGE_KEY_LAST_INTEGRATION_VERSION: UNKNOWN_VERSION,
    }
    coordinator._store = mock_store

    await coordinator.async_setup()

    assert coordinator._last_integration_version is None
    assert coordinator._persisted_last_integration_version is None
    assert coordinator._last_ha_version == "2026.10.0"


async def test_get_integration_version_from_loaded_integration(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_integration_version retrieves version from duck-typed loaded integration."""
    from custom_components.blueprints_updater.utils import get_integration_version

    mock_integration = MagicMock()
    mock_integration.version = "9.9.9"

    monkeypatch.setattr(
        "homeassistant.loader.async_get_loaded_integration",
        lambda _hass, _domain: mock_integration,
    )

    assert await get_integration_version(hass) == "9.9.9"


async def test_get_integration_version_loaded_integration_empty_version_falls_back(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_integration_version falls back to manifest if loaded version is empty."""
    from custom_components.blueprints_updater.utils import get_integration_version

    mock_integration = MagicMock()
    mock_integration.version = ""

    monkeypatch.setattr(
        "homeassistant.loader.async_get_loaded_integration",
        lambda _hass, _domain: mock_integration,
    )

    mock_file = io.StringIO('{"version": "1.2.3"}')
    monkeypatch.setattr("builtins.open", lambda *args, **kwargs: mock_file)

    assert await get_integration_version(hass) == "1.2.3"


async def test_get_integration_version_fallback_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test get_integration_version falls back to reading manifest when loader fails."""
    from custom_components.blueprints_updater.utils import get_integration_version

    mock_file = io.StringIO('{"version": "1.2.3"}')
    monkeypatch.setattr("builtins.open", lambda *args, **kwargs: mock_file)

    assert await get_integration_version(None) == "1.2.3"


async def test_get_integration_version_fallback_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test get_integration_version returns UNKNOWN_VERSION when manifest cannot be read."""
    from custom_components.blueprints_updater.utils import get_integration_version

    def _raise_io_error(*args: Any, **kwargs: Any) -> Any:
        """Simulate an OSError when attempting to open a file."""
        raise OSError("File not found")

    monkeypatch.setattr("builtins.open", _raise_io_error)

    assert await get_integration_version(None) == UNKNOWN_VERSION


async def test_get_integration_version_missing_version_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test get_integration_version returns UNKNOWN_VERSION when version key is absent."""
    from custom_components.blueprints_updater.utils import get_integration_version

    mock_file = io.StringIO('{"domain": "blueprints_updater"}')
    monkeypatch.setattr("builtins.open", lambda *args, **kwargs: mock_file)

    assert await get_integration_version(None) == UNKNOWN_VERSION


async def test_get_integration_version_uses_executor_on_fallback(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_integration_version delegates file read to executor on fallback path."""
    from custom_components.blueprints_updater.utils import get_integration_version

    monkeypatch.setattr(
        "homeassistant.loader.async_get_loaded_integration",
        lambda _hass, _domain: None,
    )

    executor_spy = AsyncMock(return_value="2.3.4")
    hass.async_add_executor_job = executor_spy

    version = await get_integration_version(hass)
    assert version == "2.3.4"
    assert executor_spy.await_count == 1


async def test_async_setup_removes_persistent_issues(
    coordinator: BlueprintUpdateCoordinator, hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test async_setup removes persistent incompatibility issues and preserves non-targets."""
    from custom_components.blueprints_updater.repairs import FunctionalDomain

    hass.loop = asyncio.get_running_loop()
    registry = ir.async_get(hass)
    monkeypatch.setattr(registry, "async_schedule_save", MagicMock())

    incompat_id = coordinator.get_incompatible_issue_id(
        "automation/bp_persisted.yaml", FunctionalDomain.AUTOMATION
    )
    malformed_id = coordinator.get_incompatible_issue_id(
        "automation/bp_malformed.yaml", FunctionalDomain.AUTOMATION
    )
    non_persisted_id = coordinator.get_incompatible_issue_id(
        "automation/bp_non_persisted.yaml", FunctionalDomain.AUTOMATION
    )
    withdrawn_id = coordinator.get_withdrawn_issue_id(
        "automation/bp_withdrawn.yaml", FunctionalDomain.AUTOMATION
    )

    # 1. Target persistent incompatibility issue
    ir.async_create_issue(
        hass,
        DOMAIN,
        incompat_id,
        is_fixable=True,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=RepairIssueType.INCOMPATIBLE_BLUEPRINT,
        data={
            "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
            "relative_path": "automation/bp_persisted.yaml",
            "domain": "automation",
        },
    )

    # 2. Malformed target persistent issue (None translation_key / placeholders)
    ir.async_create_issue(
        hass,
        DOMAIN,
        malformed_id,
        is_fixable=True,
        is_persistent=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key="legacy_key",
        data={
            "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
            "relative_path": "automation/bp_malformed.yaml",
            "domain": "automation",
        },
    )
    object.__setattr__(registry.issues[(DOMAIN, malformed_id)], "translation_key", None)
    object.__setattr__(registry.issues[(DOMAIN, malformed_id)], "severity", None)
    object.__setattr__(registry.issues[(DOMAIN, malformed_id)], "translation_placeholders", None)

    # 3. Non-target: Already non-persistent incompatibility issue
    ir.async_create_issue(
        hass,
        DOMAIN,
        non_persisted_id,
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=RepairIssueType.INCOMPATIBLE_BLUEPRINT,
        data={
            "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
            "relative_path": "automation/bp_non_persisted.yaml",
            "domain": "automation",
        },
    )

    # 4. Non-target: Unrelated persistent issue under DOMAIN (withdrawn blueprint)
    ir.async_create_issue(
        hass,
        DOMAIN,
        withdrawn_id,
        is_fixable=True,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=RepairIssueType.WITHDRAWN_BLUEPRINT,
        data={
            "issue_type": RepairIssueType.WITHDRAWN_BLUEPRINT.value,
            "relative_path": "automation/bp_withdrawn.yaml",
            "domain": "automation",
        },
    )

    # 5. Non-target: Unrelated persistent issue in another domain
    ir.async_create_issue(
        hass,
        "other_domain",
        "other_issue",
        is_fixable=True,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="other",
    )

    assert registry.issues[(DOMAIN, incompat_id)].is_persistent is True
    assert registry.issues[(DOMAIN, malformed_id)].is_persistent is True
    assert registry.issues[(DOMAIN, non_persisted_id)].is_persistent is False
    assert registry.issues[(DOMAIN, withdrawn_id)].is_persistent is True
    assert registry.issues[("other_domain", "other_issue")].is_persistent is True

    delete_spy = MagicMock(side_effect=ir.async_delete_issue)
    monkeypatch.setattr("homeassistant.helpers.issue_registry.async_delete_issue", delete_spy)

    await coordinator.async_setup()

    assert delete_spy.call_count == 2
    delete_spy.assert_any_call(hass, DOMAIN, incompat_id)
    delete_spy.assert_any_call(hass, DOMAIN, malformed_id)

    assert (DOMAIN, incompat_id) not in registry.issues
    assert (DOMAIN, malformed_id) not in registry.issues

    assert registry.issues[(DOMAIN, non_persisted_id)].is_persistent is False
    assert registry.issues[(DOMAIN, withdrawn_id)].is_persistent is True
    assert registry.issues[("other_domain", "other_issue")].is_persistent is True
    assert await coordinator.async_check_ha_version_update() is True


async def test_async_migrate_persistent_incompatibility_issues_helper_directly(
    coordinator: BlueprintUpdateCoordinator, hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _async_migrate_persistent_incompatibility_issues helper method directly."""
    from custom_components.blueprints_updater.repairs import FunctionalDomain

    hass.loop = asyncio.get_running_loop()
    registry = ir.async_get(hass)
    monkeypatch.setattr(registry, "async_schedule_save", MagicMock())

    incompat_id = coordinator.get_incompatible_issue_id(
        "automation/bp_direct.yaml", FunctionalDomain.AUTOMATION
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        incompat_id,
        is_fixable=True,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=RepairIssueType.INCOMPATIBLE_BLUEPRINT,
        data={
            "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
            "relative_path": "automation/bp_direct.yaml",
            "domain": "automation",
        },
    )

    assert registry.issues[(DOMAIN, incompat_id)].is_persistent is True

    removed = coordinator._async_migrate_persistent_incompatibility_issues()

    assert removed == 1
    assert (DOMAIN, incompat_id) not in registry.issues


async def test_async_setup_skips_migration_when_integration_version_already_persisted(
    coordinator: BlueprintUpdateCoordinator, hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test async_setup skips persistent issue migration when version is already persisted."""
    from custom_components.blueprints_updater.repairs import FunctionalDomain

    hass.loop = asyncio.get_running_loop()
    registry = ir.async_get(hass)
    monkeypatch.setattr(registry, "async_schedule_save", MagicMock())

    incompat_id = coordinator.get_incompatible_issue_id(
        "automation/bp_persisted.yaml", FunctionalDomain.AUTOMATION
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        incompat_id,
        is_fixable=True,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=RepairIssueType.INCOMPATIBLE_BLUEPRINT,
        data={
            "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
            "relative_path": "automation/bp_persisted.yaml",
            "domain": "automation",
        },
    )

    delete_spy = MagicMock(side_effect=ir.async_delete_issue)
    monkeypatch.setattr("homeassistant.helpers.issue_registry.async_delete_issue", delete_spy)

    mock_store = AsyncMock()
    mock_store.async_load.return_value = {
        STORAGE_KEY_LAST_HA_VERSION: "2026.10.0",
        STORAGE_KEY_LAST_INTEGRATION_VERSION: "2.16.1",
    }
    coordinator._store = mock_store

    await coordinator.async_setup()

    assert delete_spy.call_count == 0
    assert (DOMAIN, incompat_id) in registry.issues


def test_normalize_config_path() -> None:
    """Test normalize_config_path collapses Voluptuous parallel schema fallback indices."""
    bp_config: dict[str, object] = {
        "actions": [
            {
                "choose": [
                    {
                        "sequence": [
                            {
                                "choose": [
                                    {
                                        "sequence": [
                                            None,
                                            None,
                                            {"parallel": [{"sequence": [{"target": None}]}]},
                                        ]
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ]
    }

    # 1. Standard Voluptuous fallback path for parallel explicit sequence:
    raw_path = (
        "actions",
        0,
        "choose",
        0,
        "sequence",
        0,
        "choose",
        0,
        "sequence",
        2,
        "parallel",
        0,
        0,
        "sequence",
        0,
        "target",
    )
    expected = (
        "actions",
        0,
        "choose",
        0,
        "sequence",
        0,
        "choose",
        0,
        "sequence",
        2,
        "parallel",
        0,
        "sequence",
        0,
        "target",
    )
    # When confirmed by configuration structure (mapping with sequence), index 0 is removed:
    assert normalize_config_path(raw_path, config=bp_config) == expected

    # 2. Parallel sequence action with string digit indices:
    raw_str_indices = ["parallel", "1", "0", "sequence", 0, "service"]
    str_config: dict[str, object] = {"parallel": [None, {"sequence": [{"service": None}]}]}
    assert normalize_config_path(raw_str_indices, config=str_config) == (
        "parallel",
        1,
        "sequence",
        0,
        "service",
    )

    # 3. Legitimate nested lists inside parallel preserve list indices:
    nested_config: dict[str, object] = {
        "actions": [{"parallel": [[{"sequence": [{"target": None}]}]]}]
    }
    raw_nested_path = ("actions", 0, "parallel", 0, 0, "sequence", 0, "target")
    assert normalize_config_path(raw_nested_path, config=nested_config) == raw_nested_path

    # 4. Without config or unconfirmed structure, index is preserved:
    assert normalize_config_path(raw_path) == raw_path

    # 5. Shorthand parallel actions preserve indices:
    raw_shorthand = ("parallel", 0, 0, "target")
    assert normalize_config_path(raw_shorthand, config=bp_config) == ("parallel", 0, 0, "target")

    # 6. Already normalized path remains unchanged:
    already_norm = ("parallel", 0, "sequence", 0, "target")
    assert normalize_config_path(already_norm, config=bp_config) == already_norm

    # 7. Empty path returns empty tuple:
    assert normalize_config_path(()) == ()

    # 8. Non-parallel paths untouched:
    non_parallel = ("choose", 0, "sequence", 0, "action")
    assert normalize_config_path(non_parallel) == non_parallel


def test_format_validation_error_normalizes_parallel_fallback_paths() -> None:
    """Test format_validation_error normalizes artificial schema indices in Voluptuous errors."""
    bp_config: dict[str, object] = {
        "actions": [
            {
                "choose": [
                    {
                        "sequence": [
                            {
                                "choose": [
                                    {
                                        "sequence": [
                                            None,
                                            None,
                                            {"parallel": [{"sequence": [{"target": None}]}]},
                                        ]
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ]
    }
    err = vol.Invalid(
        "expected a mapping",
        path=[
            "actions",
            0,
            "choose",
            0,
            "sequence",
            0,
            "choose",
            0,
            "sequence",
            2,
            "parallel",
            0,
            0,
            "sequence",
            0,
            "target",
        ],
    )
    formatted = format_validation_error(err, config=bp_config)
    expected_msg = (
        "At actions -> 0 -> choose -> 0 -> sequence -> 0 -> choose -> 0 -> sequence "
        "-> 2 -> parallel -> 0 -> sequence -> 0 -> target: expected a mapping"
    )
    assert formatted == expected_msg

    # Legitimate nested list preserves original path:
    nested_config: dict[str, object] = {
        "actions": [{"parallel": [[{"sequence": [{"target": None}]}]]}]
    }
    nested_err = vol.Invalid(
        "expected a mapping",
        path=["actions", 0, "parallel", 0, 0, "sequence", 0, "target"],
    )
    formatted_nested = format_validation_error(nested_err, config=nested_config)
    assert (
        formatted_nested
        == "At actions -> 0 -> parallel -> 0 -> 0 -> sequence -> 0 -> target: expected a mapping"
    )

    # Without config, path is preserved as-is:
    formatted_unconfirmed = format_validation_error(err)
    assert "parallel -> 0 -> 0 -> sequence" in formatted_unconfirmed


def test_derive_substituted_baseline_config_with_target_selector(hass) -> None:
    """Test _derive_substituted_baseline_config synthesizes dummy values for target inputs."""
    from homeassistant.components.blueprint.models import Blueprint

    from custom_components.blueprints_updater.blueprint_validation import get_blueprint_schema

    schema = get_blueprint_schema("automation")
    bp_dict: dict[str, object] = {
        "blueprint": {
            "name": "Target Selector Test",
            "domain": "automation",
            "input": {
                "target_input": {
                    "name": "Target Input",
                    "selector": {"target": {}},
                },
                "safe_default_input": {
                    "name": "Safe Input",
                    "default": "light.living_room",
                    "selector": {"entity": {}},
                },
            },
        },
        "trigger": [{"platform": "state", "entity_id": "binary_sensor.motion"}],
        "action": [
            {
                "service": "light.turn_on",
                "target": Input("target_input"),
                "data": {"entity_id": Input("safe_default_input")},
            }
        ],
    }

    bp_obj = Blueprint(bp_dict, schema=schema)
    res = BlueprintUpdateCoordinator._derive_substituted_baseline_config(
        bp_dict, bp_obj, "automation/target_test.yaml", FunctionalDomain.AUTOMATION
    )
    assert res is not None
    # Required target must have been synthesized into a valid mapping to satisfy SERVICE_SCHEMA
    actions = res.get("action") or res.get("actions")
    assert isinstance(actions, list)
    assert len(actions) == 1
    assert isinstance(actions[0], dict)
    assert isinstance(actions[0].get("target"), dict)
    assert actions[0]["target"].get("entity_id") == "test.dummy"
    # Safe default must be preserved as defined by author
    assert actions[0].get("data", {}).get("entity_id") == "light.living_room"


async def test_baseline_validation_nested_choose_parallel_sequence_suppressed(
    coordinator: BlueprintUpdateCoordinator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test baseline validation suppresses dummy target errors in nested parallel actions."""
    from homeassistant.components.blueprint.models import Blueprint

    from custom_components.blueprints_updater.blueprint_validation import get_blueprint_schema

    schema = get_blueprint_schema("automation")
    bp_dict: dict[str, object] = {
        "blueprint": {
            "name": "Complex Choose Parallel Automation",
            "domain": "automation",
            "input": {
                "target_device": {
                    "name": "Target Device",
                    "default": None,
                    "selector": {"target": {}},
                },
            },
        },
        "triggers": [{"platform": "homeassistant", "event": "start"}],
        "actions": [
            {
                "choose": [
                    {
                        "conditions": [],
                        "sequence": [
                            {
                                "choose": [
                                    {
                                        "conditions": [],
                                        "sequence": [
                                            {"action": "test.step_1"},
                                            {"action": "test.step_2"},
                                            {
                                                "parallel": [
                                                    {
                                                        "sequence": [
                                                            {
                                                                "action": "light.turn_on",
                                                                "target": Input("target_device"),
                                                            }
                                                        ]
                                                    }
                                                ]
                                            },
                                        ],
                                    }
                                ]
                            }
                        ],
                    }
                ]
            }
        ],
    }

    bp_obj = Blueprint(bp_dict, schema=schema)
    diagnostics = ValidationDiagnostics()

    # Simulate domain validator failing on synthetic entity under parallel fallback path
    async def _mock_run_domain_validator(
        domain: FunctionalDomain, rel_path: str, substituted: dict[str, object]
    ) -> None:
        """Simulate domain validation failure under parallel Voluptuous fallback path."""
        raise vol.Invalid(
            "expected a mapping",
            path=[
                "actions",
                0,
                "choose",
                0,
                "sequence",
                0,
                "choose",
                0,
                "sequence",
                2,
                "parallel",
                0,
                0,
                "sequence",
                0,
                "target",
            ],
        )

    monkeypatch.setattr(coordinator, "_async_run_domain_validator", _mock_run_domain_validator)

    # Must complete without raising schema validation errors
    await coordinator._async_run_baseline_validation(
        bp_dict,
        bp_obj,
        "automation/nested_choose_parallel.yaml",
        FunctionalDomain.AUTOMATION,
        diagnostics,
    )
    assert not diagnostics.deprecated_keys
    assert not diagnostics.renamed_keys
    assert not diagnostics.reports
    assert not diagnostics.new_issues

    # Non-dummy validation error on real action must not be suppressed
    async def _mock_run_domain_validator_real_err(*args: object, **kwargs: object) -> None:
        """Simulate real action validation failure."""
        raise vol.Invalid(
            "Service not found: light.nonexistent",
            path=["actions", 0, "choose", 0, "sequence", 0, "action"],
        )

    monkeypatch.setattr(
        coordinator,
        "_async_run_domain_validator",
        _mock_run_domain_validator_real_err,
    )
    with pytest.raises(vol.Invalid, match=r"Service not found: light\.nonexistent"):
        await coordinator._async_run_baseline_validation(
            bp_dict,
            bp_obj,
            "automation/nested_choose_parallel.yaml",
            FunctionalDomain.AUTOMATION,
            diagnostics,
        )


@pytest.mark.parametrize("service", ["reload_custom_templates", "reload_all"])
async def test_coordinator_custom_template_service_reload_invalidates_cache(
    real_world_coordinator: BlueprintUpdateCoordinator, service: str
) -> None:
    """Let Core dispatch the service event through the coordinator's real listener."""
    from tests.ha_test_harness import async_mock_service

    hass = real_world_coordinator.hass
    async_mock_service(hass, "homeassistant", service)
    real_world_coordinator._custom_template_paths_cache = {"template1.jinja"}
    await hass.services.async_call("homeassistant", service, blocking=True)
    await hass.async_block_till_done()
    assert real_world_coordinator._custom_template_paths_cache is None


async def test_baseline_compatibility_nested_choose_parallel_live_ha_core(
    real_world_coordinator: BlueprintUpdateCoordinator,
) -> None:
    """Test baseline compatibility on nested choose-parallel blueprint with live HA Core."""
    rel_path = "automation/nested_choose_parallel.yaml"
    path = "/config/blueprints/automation/nested_choose_parallel.yaml"
    content = (
        "blueprint:\n"
        "  name: Complex Choose Parallel Automation\n"
        "  domain: automation\n"
        "  input:\n"
        "    target_device:\n"
        "      name: Target Device\n"
        "      default: null\n"
        "      selector:\n"
        "        target: {}\n"
        "triggers:\n"
        "  - platform: homeassistant\n"
        "    event: start\n"
        "actions:\n"
        "  - choose:\n"
        "      - conditions: []\n"
        "        sequence:\n"
        "          - choose:\n"
        "              - conditions: []\n"
        "                sequence:\n"
        "                  - parallel:\n"
        "                      - sequence:\n"
        "                          - action: light.turn_on\n"
        "                            target: !input target_device\n"
    )

    report = await real_world_coordinator.async_validate_local_blueprint_compatibility(
        rel_path, path, content
    )
    assert report.errors == []
    assert report.severity is None


def test_is_dummy_validation_error_with_parallel_fallback_path() -> None:
    """Test is_dummy_validation_error suppresses errors with artificial parallel indices."""
    bp_dict: dict[str, object] = {
        "blueprint": {
            "name": "Dummy Parallel Test",
            "domain": "automation",
            "input": {
                "parallel_target": {
                    "name": "Parallel Target",
                    "selector": {"target": {}},
                }
            },
        },
        "actions": [
            {
                "parallel": [
                    {
                        "sequence": [
                            {
                                "action": "light.turn_on",
                                "target": Input("parallel_target"),
                            }
                        ]
                    }
                ]
            }
        ],
    }

    synthetic = extract_synthetic_dummy_values(bp_dict)
    assert "test.dummy" in synthetic

    substituted_config: dict[str, object] = {
        "actions": [
            {
                "parallel": [
                    {
                        "sequence": [
                            {
                                "action": "light.turn_on",
                                "target": {"entity_id": "test.dummy"},
                            }
                        ]
                    }
                ]
            }
        ]
    }

    # Error path produced by Home Assistant's Voluptuous fallback contains extra index 0:
    err = vol.Invalid(
        "Invalid target entity test.dummy",
        path=["actions", 0, "parallel", 0, 0, "sequence", 0, "target"],
    )

    assert is_dummy_validation_error(
        err,
        synthetic,
        substituted_config=substituted_config,
    )

    # Error when optional input defaulted to None (expected a mapping error):
    bp_dict_none: dict[str, object] = {
        "blueprint": {
            "name": "Dummy Parallel None Test",
            "domain": "automation",
            "input": {
                "parallel_target": {
                    "name": "Parallel Target",
                    "default": None,
                    "selector": {"target": {}},
                }
            },
        },
        "actions": [
            {
                "parallel": [
                    {
                        "sequence": [
                            {
                                "action": "light.turn_on",
                                "target": Input("parallel_target"),
                            }
                        ]
                    }
                ]
            }
        ],
    }
    synthetic_none = extract_synthetic_dummy_values(bp_dict_none)
    assert len(synthetic_none.entries) == 1
    assert synthetic_none.entries[0].input_name == "parallel_target"
    assert synthetic_none.entries[0].raw_value is None

    err_mapping = vol.Invalid(
        "expected a mapping",
        path=["actions", 0, "parallel", 0, 0, "sequence", 0, "target"],
    )
    substituted_none: dict[str, object] = {
        "actions": [
            {
                "parallel": [
                    {
                        "sequence": [
                            {
                                "action": "light.turn_on",
                                "target": None,
                            }
                        ]
                    }
                ]
            }
        ]
    }
    assert is_dummy_validation_error(
        err_mapping,
        synthetic_none,
        substituted_config=substituted_none,
    )

    # Negative test case 1: Real entity validation error must not be suppressed
    err_real = vol.Invalid(
        "Invalid target entity light.living_room",
        path=["actions", 0, "parallel", 0, 0, "sequence", 0, "target"],
    )
    substituted_real: dict[str, object] = {
        "actions": [
            {
                "parallel": [
                    {
                        "sequence": [
                            {
                                "action": "light.turn_on",
                                "target": {"entity_id": "light.living_room"},
                            }
                        ]
                    }
                ]
            }
        ]
    }
    assert not is_dummy_validation_error(
        err_real,
        synthetic,
        substituted_config=substituted_real,
    )

    # Negative test case 2: Unrelated field error must not be suppressed
    err_unrelated = vol.Invalid(
        "extra keys not allowed",
        path=["actions", 0, "parallel", 0, 0, "sequence", 0, "invalid_option"],
    )
    assert not is_dummy_validation_error(
        err_unrelated,
        synthetic,
        substituted_config=substituted_config,
    )


def test_diff_structural_configs_parallel_sublist_actions_not_deprecated() -> None:
    """Test parallel action branches written as sublists of actions are diffed."""
    input_cfg = {
        "actions": [
            {
                "parallel": [
                    [
                        {"service": "light.turn_on", "target": {"entity_id": "light.a"}},
                        {"service": "light.turn_off", "target": {"entity_id": "light.b"}},
                    ],
                    {"action": "tts.speak", "data": {"message": "hi"}},
                ]
            }
        ]
    }
    validated_cfg = {
        "actions": [
            {
                "parallel": [
                    {
                        "sequence": [
                            {"action": "light.turn_on", "target": {"entity_id": ["light.a"]}},
                            {"action": "light.turn_off", "target": {"entity_id": ["light.b"]}},
                        ]
                    },
                    {"sequence": [{"action": "tts.speak", "data": {"message": "hi"}}]},
                ]
            }
        ]
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)
    assert diagnostics.renamed_keys == {"service": "action"}
    assert diagnostics.deprecated_keys == []


def test_diff_structural_configs_options_relocation_scoped_to_triggers_conditions() -> None:
    """Test options relocation is not applied to arbitrary dicts lacking trigger/condition keys."""
    input_cfg = {"name": "Test", "timeout": 30}
    validated_cfg = {"name": "Test", "options": {"timeout": 30}}
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)
    assert "timeout" in diagnostics.deprecated_keys


def test_diff_structural_configs_options_relocation_nested_removal_detected() -> None:
    """Test nested keys inside relocated options are still inspected for removals."""
    input_cfg = {
        "condition": "sun",
        "custom_block": {"subfield": "val", "legacy_subfield": "old"},
    }
    validated_cfg = {
        "condition": "sun",
        "options": {"custom_block": {"subfield": "val"}},
    }
    diagnostics = ValidationDiagnostics()
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)
    assert diagnostics.deprecated_keys == ["legacy_subfield"]


@pytest.fixture
def expected_lingering_timers(request: pytest.FixtureRequest) -> bool:
    """Allow lingering timers only for real network tests."""
    return "real_network" in request.keywords


@pytest.fixture
async def real_world_coordinator(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[BlueprintUpdateCoordinator]:
    """Coordinator fixture backed by a real Home Assistant instance.

    The file-level ``hass`` fixture is a ``MagicMock``, which bypasses
    ``HomeAssistant.__new__`` and therefore never populates the
    ``homeassistant.core._hass`` thread-local.  Schema validators such as
    ``cv.template`` and ``cv.dynamic_template`` call
    ``_async_get_hass_or_none()``, which reads that thread-local; when it
    returns ``None`` they raise
    ``vol.Invalid("Validates schema outside the event loop")`` — a false
    positive in tests.

    Using ``async_test_home_assistant`` constructs a genuine
    ``HomeAssistant`` object (triggering ``__new__`` and populating the
    thread-local) so that all HA validators work exactly as they do at
    runtime.
    """
    # Ensure aiohttp uses ThreadedResolver in tests to avoid loop conflicts
    # and pycares background threads across all HA versions.
    import aiohttp
    from homeassistant.helpers import aiohttp_client

    if hasattr(aiohttp_client, "AsyncResolver"):
        monkeypatch.setattr(aiohttp_client, "AsyncResolver", aiohttp.ThreadedResolver)
    if hasattr(aiohttp_client, "_async_make_resolver"):
        monkeypatch.setattr(
            aiohttp_client,
            "_async_make_resolver",
            lambda _hass: aiohttp.ThreadedResolver(),
        )
    if hasattr(aiohttp_client, "_async_get_or_create_resolver"):
        monkeypatch.setattr(
            aiohttp_client,
            "_async_get_or_create_resolver",
            lambda _hass: aiohttp.ThreadedResolver(),
        )

    async with async_test_home_assistant(load_registries=True) as hass:
        entry = MagicMock()
        entry.options = MappingProxyType({CONF_CHECK_COMPATIBILITY: True})
        entry.data = {}
        entry.entry_id = "real_world_test_entry_id"
        coord = BlueprintUpdateCoordinator(
            hass,
            entry,
            timedelta(hours=24),
        )

        def _mock_set_data(data: dict) -> None:
            """Mock async_set_updated_data."""
            coord.data = data

        monkeypatch.setattr(coord, "async_set_updated_data", MagicMock(side_effect=_mock_set_data))
        monkeypatch.setattr(coord, "async_update_listeners", MagicMock())
        monkeypatch.setattr(coord, "async_request_refresh", AsyncMock())
        monkeypatch.setattr(coord, "async_reconcile_reload_services", AsyncMock())
        coord.setup_complete = True
        coord.last_update_success = True
        monkeypatch.setattr(coord, "_filter_existing_metadata", lambda root, meta: meta)
        monkeypatch.setattr(coord, "_is_safe_path", MagicMock(return_value=True))
        monkeypatch.setattr(coord, "_is_safe_url", AsyncMock(return_value=True))
        hass.data[DOMAIN] = {"coordinators": {entry.entry_id: coord}}
        try:
            yield coord
        finally:
            await hass.async_stop(force=True)


REAL_WORLD_BLUEPRINT_URLS = [
    "https://gist.github.com/Blackshome/6edfec0ff6a25c5da0d07b88dc908238",
    "https://gist.github.com/Blackshome/4010fb83bb8c19b5fa1425526c6ff0e2",
    "https://gist.github.com/Blackshome/42586b567d243d432887cadf54e18906",
    "https://gist.github.com/Blackshome/8e09a8213b834f1be4ab49ba880abed8",
    "https://gist.github.com/Blackshome/e6c8f1bf846bab2fa4431934a0a85770",
    "https://gist.github.com/Blackshome/180ca4a24af81cd5d843acfc039039bc",
    "https://gist.github.com/Blackshome/0a34870755762bcb9fab159d5b94fd25",
    "https://gist.github.com/Blackshome/06f6f28e76299267b813dac48608f549",
    "https://gist.github.com/Blackshome/85d6e7dbfa3390afbcf3e801b8be6294",
    "https://gist.github.com/Blackshome/9f9785d7aa0ba7978fa6515a2d73d192",
    "https://github.com/hvorragend/ha-blueprints/blob/main/blueprints/automation/cover_control_automation.yaml",
    "https://github.com/panhans/HomeAssistant/blob/main/blueprints/automation/panhans/advanced_heating_control.yaml",
    "https://github.com/Blackymas/NSPanel_HA_Blueprint/blob/main/nspanel_blueprint.yaml",
    "https://github.com/SirGoodenough/HA_Blueprints/blob/master/Automations/ZHA-Xiaomi_Cube_Controller.yaml",
    "https://github.com/Skaronator/home-assistant-blueprints/blob/main/automation/ikea-bilresa-dual-button.yaml",
    "https://github.com/edwardtfn/NSPanel-Easy/blob/main/nspanel_easy_blueprint.yaml",
    "https://community.home-assistant.io/t/send-camera-snapshot-notification-on-motion/254565",
]
"""This list features real-world blueprints used to check the compatibility of the update process.

They are popular among home assistant users and showcase a variety of features like triggers,
conditions, actions, and other advanced YAML elements. The authors actively maintain and
update them, making these blueprints a reliable way to test the update process.

Note: These blueprints should not cause any compatibility errors, but they might trigger a
compatibility warning if the HA core or the author updates them in the future.
"""


REPRESENTATIVE_BLUEPRINT_FIXTURE = """
blueprint:
  name: Representative Compatibility Test Automation
  description: Deterministic offline fixture validating HA Core blueprint schema and template rules
  domain: automation
  input:
    motion_sensor:
      name: Motion Sensor
      selector:
        entity:
          domain: binary_sensor
    light_target:
      name: Light
      selector:
        target:
          entity:
            domain: light
    use_override:
      name: Use Override
      default: false
      selector:
        boolean: {}
    delay_seconds:
      name: Delay
      default: 120
      selector:
        number:
          min: 0
          max: 3600
          unit_of_measurement: seconds

trigger:
  - platform: state
    entity_id: !input motion_sensor
    to: "on"

condition:
  - condition: template
    value_template: "{{ trigger.to_state.state == 'on' }}"

action:
  - action: light.turn_on
    target: !input light_target
    data:
      brightness: 255
  - delay: !input delay_seconds
  - choose:
      - conditions:
          - condition: template
            value_template: "{{ not bool(use_override) }}"
        sequence:
          - action: light.turn_off
            target: !input light_target
"""


async def test_representative_blueprint_compatibility_validation(
    real_world_coordinator: BlueprintUpdateCoordinator,
) -> None:
    """Validate compatibility of a representative blueprint fixture deterministically offline."""
    rel_path = "automation/representative_test_blueprint.yaml"
    full_path = f"/config/blueprints/{rel_path}"

    report = await real_world_coordinator.async_validate_local_blueprint_compatibility(
        rel_path, full_path, REPRESENTATIVE_BLUEPRINT_FIXTURE
    )

    assert isinstance(report, CompatibilityReport)
    assert report.errors == []
    assert report.warnings == []


@pytest.mark.parametrize("url", REAL_WORLD_BLUEPRINT_URLS)
async def test_real_world_blueprint_compatibility_validation(
    real_world_coordinator: BlueprintUpdateCoordinator, url: str
) -> None:
    """Validate compatibility of complex real-world blueprints against Home Assistant Core."""
    content = await get_blueprint_content(real_world_coordinator, url)

    assert len(content) > 0
    blueprint_filename = f"{hashlib.sha256(url.encode('utf-8')).hexdigest()[:32]}.yaml"

    # Check the version before asking older Core releases to load newer selectors.
    parsed = yaml_util.parse_yaml(content)
    assert isinstance(parsed, dict)
    metadata = parsed["blueprint"]
    if "homeassistant" in metadata:
        requirements = models.Blueprint(
            {"blueprint": {key: metadata[key] for key in ("name", "domain", "homeassistant")}},
            schema=BLUEPRINT_SCHEMA,
        )
        if errors := requirements.validate():
            pytest.skip("; ".join(errors))

    rel_path = f"automation/{blueprint_filename}"
    full_path = f"/config/blueprints/{rel_path}"

    report = await real_world_coordinator.async_validate_local_blueprint_compatibility(
        rel_path, full_path, content
    )

    # The upstream heating blueprint calls the filter as a global for negative minima.
    if url.endswith("/advanced_heating_control.yaml") and "abs(opening_min)" in content:
        assert len(report.errors) == 1
        assert "variables.positioning" in report.errors[0]
        assert "use '| abs' instead" in report.errors[0]
        assert report.warnings == []
        corrected = content.replace("abs(opening_min)", "(opening_min | abs)")
        report = await real_world_coordinator.async_validate_local_blueprint_compatibility(
            rel_path, full_path, corrected
        )

    assert isinstance(report, CompatibilityReport)
    assert report.errors == []
    assert report.warnings == []


REAL_WORLD_PARITY_BLUEPRINT_URLS = [
    (
        "https://github.com/luuquangvu/demo-blueprints/blob/main/blueprints/"
        "motion_light_blueprint.yaml"
    ),
    ("https://gist.github.com/Blackshome/6edfec0ff6a25c5da0d07b88dc908238"),
    ("https://community.home-assistant.io/t/send-camera-snapshot-notification-on-motion/254565"),
]

REAL_WORLD_SNAPSHOT_UPDATE_URLS = list(
    dict.fromkeys([*REAL_WORLD_BLUEPRINT_URLS, *REAL_WORLD_PARITY_BLUEPRINT_URLS])
)


@pytest.mark.real_network
@pytest.mark.skipif(
    not record_mode_enabled(),
    reason=f"Set {RECORD_ENV}=1 to refresh committed real-world snapshots",
)
@pytest.mark.parametrize("url", REAL_WORLD_SNAPSHOT_UPDATE_URLS)
async def test_update_real_world_blueprint_snapshots(
    real_world_coordinator: BlueprintUpdateCoordinator, url: str
) -> None:
    """Fetch one live blueprint source and persist its committed snapshot."""
    snapshot = await update_snapshot(real_world_coordinator, url)
    assert snapshot.url == url


@pytest.mark.parametrize("url", REAL_WORLD_PARITY_BLUEPRINT_URLS)
async def test_real_world_blueprint_install_parity_with_ha_core(
    real_world_coordinator: BlueprintUpdateCoordinator,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
) -> None:
    """Test full real-world blueprint installation flow parity with HA Core across providers.

    1. Install a real-world blueprint using the HA core importer flow to a temporary file.
    2. Install the same blueprint using this integration's full production entry point
       (async_import_blueprint).
    3. Compare the two files to ensure path, schema, serialization, and hashes match.
    4. Verify that the file with a remote URL does not trigger a ghost update.
    """
    hass = real_world_coordinator.hass
    suffix = uuid.uuid4().hex[:8]

    # 1. Flow 1: Home Assistant Core importer flow.
    # Replay a recorded snapshot by default so the two installers always receive
    # the same bytes, even when the upstream author edits the source mid-test.
    snapshot = await get_snapshot(real_world_coordinator, url)
    assert snapshot.core_suggested_filename
    ha_raw_yaml = snapshot.core_raw_data or snapshot.content
    ha_data = yaml_util.parse_yaml(ha_raw_yaml)
    assert isinstance(ha_data, dict)
    ha_blueprint = models.Blueprint(ha_data, schema=BLUEPRINT_SCHEMA)
    ha_blueprint.update_metadata(source_url=url)
    imported_bp = importer.ImportedBlueprint(
        snapshot.core_suggested_filename,
        ha_raw_yaml,
        ha_blueprint,
    )

    if errors := ha_blueprint.validate():
        pytest.skip("; ".join(errors))

    domain = ha_blueprint.metadata.get("domain", "automation")
    meta_name = ha_blueprint.metadata.get("name")

    clean_suggested_filename = _strip_yaml_extension(imported_bp.suggested_filename)
    suggested_path = Path(clean_suggested_filename)
    author = suggested_path.parts[0] if len(suggested_path.parts) > 1 else "blueprint"
    bp_base_name = _strip_yaml_extension(suggested_path.name) or "blueprint"

    assert snapshot.canonical_url
    assert snapshot.author == author
    assert snapshot.name == bp_base_name
    assert imported_bp.blueprint.metadata.get("domain") == domain
    assert imported_bp.blueprint.metadata.get("source_url") == url

    # Exercise Core's normal suggested-path selection and verify installation paths match
    core_suggested_path = f"{clean_suggested_filename}.yaml"
    ha_core_install_file = Path(hass.config.path("blueprints", domain, core_suggested_path))
    integration_install_file = Path(
        hass.config.path(BLUEPRINTS_DATA_DIR, domain, author, f"{bp_base_name}.yaml")
    )
    assert ha_core_install_file == integration_install_file

    ha_core_rel_path = f"{clean_suggested_filename}_{suffix}.yaml"
    ha_temp_file = Path(hass.config.path("blueprints", domain, ha_core_rel_path))

    integration_filename = f"{bp_base_name}_{suffix}.yaml"
    integration_file = Path(
        hass.config.path(BLUEPRINTS_DATA_DIR, domain, author, integration_filename)
    )
    assert ha_temp_file == integration_file

    try:
        domain_blueprints = models.DomainBlueprints(
            hass,
            domain,
            logging.getLogger(__name__),
            lambda _hass, _path: False,
            AsyncMock(),
            blueprint_schema=BLUEPRINT_SCHEMA,
        )
        await domain_blueprints.async_add_blueprint(
            imported_bp.blueprint,
            ha_core_rel_path,
            allow_override=True,
        )
        assert ha_temp_file.is_file()
        assert ha_temp_file.stat().st_size > 0
        ha_core_content = ha_temp_file.read_text(encoding="utf-8")
        ha_file_hash = hashlib.sha256(ha_temp_file.read_bytes()).hexdigest()
        ha_temp_file.unlink()

        # 2. Flow 2: blueprints-updater full production entry point (async_import_blueprint)
        # Reuse the exact snapshot bytes from the Core flow and add a unique
        # filename suffix so the two flows cannot overwrite each other.
        async def _snapshot_fetch(
            fetch_url: str,
        ) -> tuple[str, str, str, str, httpx.Response]:
            """Return the recorded snapshot with a uniquely suffixed filename."""
            if fetch_url != url:
                raise AssertionError(f"Unexpected fetch URL: {fetch_url!r}")
            response = httpx.Response(
                200,
                headers={"Content-Type": "application/yaml"},
                content=snapshot.content.encode("utf-8"),
                request=httpx.Request("GET", snapshot.canonical_url),
            )
            return (
                snapshot.content,
                snapshot.canonical_url,
                snapshot.author,
                f"{snapshot.name}_{suffix}",
                response,
            )

        monkeypatch.setattr(
            real_world_coordinator,
            "_async_fetch_import_data",
            _snapshot_fetch,
        )

        await real_world_coordinator.async_import_blueprint(url, confirm=True)
        assert integration_file.is_file()
        assert integration_file.stat().st_size == len(ha_core_content.encode("utf-8"))

        # 3. Compare the two files to ensure their hashes and structures match exactly
        integration_content = integration_file.read_text(encoding="utf-8")

        # Verify physical file contents and raw SHA-256 hashes match exactly
        assert ha_core_content == integration_content
        integration_file_hash = hashlib.sha256(integration_file.read_bytes()).hexdigest()
        assert ha_file_hash == integration_file_hash

        # Verify structural parsed YAML matches exactly
        parsed_ha = yaml_util.parse_yaml(ha_core_content)
        parsed_integration = yaml_util.parse_yaml(integration_content)
        assert parsed_ha == parsed_integration
        assert isinstance(parsed_ha, dict)
        assert isinstance(parsed_integration, dict)
        ha_meta = parsed_ha.get("blueprint")
        integration_meta = parsed_integration.get("blueprint")
        assert isinstance(ha_meta, dict)
        assert isinstance(integration_meta, dict)
        assert ha_meta.get("source_url") == url
        assert integration_meta.get("source_url") == url

        # Verify semantic content hashes match each other and match upstream remote hash
        ha_semantic_hash = hash_content(ha_core_content, url, expected_domain=domain)
        integration_semantic_hash = hash_content(integration_content, url, expected_domain=domain)
        remote_hash = hash_content(ha_raw_yaml, url, expected_domain=domain)
        assert ha_semantic_hash == integration_semantic_hash
        assert ha_semantic_hash == remote_hash

        # 4. Verify that the file with a remote URL does not trigger a ghost update
        # Verify local parsing derives identical semantic hash to remote content
        local_data = real_world_coordinator._parse_blueprint_data(
            str(integration_file), integration_content
        )
        assert local_data is not None
        assert local_data["local_hash"] == remote_hash
        assert local_data["domain"] == domain
        assert local_data["source_url"] == url

        # Verify coordinator state after async_import_blueprint has updatable=False
        assert real_world_coordinator.data[str(integration_file)]["updatable"] is False

        # Verify coordinator processing of remote content results in updatable=False
        results_to_notify: list[str] = []
        updated_domains: set[str] = set()

        await real_world_coordinator._process_blueprint_content(
            str(integration_file),
            real_world_coordinator.data[str(integration_file)],
            ha_raw_yaml,
            url,
            results_to_notify,
            updated_domains,
        )

        assert real_world_coordinator.data[str(integration_file)]["updatable"] is False
        assert not results_to_notify
        assert not updated_domains

        # Verify ghost update detection explicitly rejects any false-positive update
        is_updatable, _, _, _ = real_world_coordinator._apply_ghost_update_detection(
            str(integration_file),
            real_world_coordinator.data[str(integration_file)],
            real_world_coordinator.data[str(integration_file)],
        )
        assert is_updatable is False

        # Verify ghost update detection explicitly neutralizes a simulated hash desynchronization
        desynced_state = {
            **real_world_coordinator.data[str(integration_file)],
            "remote_hash": "desynced_phantom_remote_hash_12345",
            "remote_content": ha_raw_yaml,
        }
        is_ghost_updatable, _, _, synced_remote_hash = (
            real_world_coordinator._apply_ghost_update_detection(
                str(integration_file),
                desynced_state,
                desynced_state,
            )
        )
        assert is_ghost_updatable is False
        assert synced_remote_hash == local_data["local_hash"]

        # Verify that genuinely changed remote content with a differing hash remains updatable
        changed_remote_content = (
            ha_raw_yaml + "\ndescription: An updated description for this blueprint.\n"
        )
        changed_remote_hash = hash_content(changed_remote_content, url, expected_domain=domain)
        assert changed_remote_hash != local_data["local_hash"]
        changed_state = {
            **real_world_coordinator.data[str(integration_file)],
            "remote_hash": changed_remote_hash,
            "remote_content": changed_remote_content,
        }
        is_genuine_updatable, _, _, genuine_remote_hash = (
            real_world_coordinator._apply_ghost_update_detection(
                str(integration_file),
                changed_state,
                changed_state,
            )
        )
        assert is_genuine_updatable is True
        assert genuine_remote_hash == changed_remote_hash

        # Verify git diff reports zero changes between disk and remote
        diff_text = read_and_diff(str(integration_file), ha_raw_yaml, url, domain)
        assert not diff_text
        diff_result = await real_world_coordinator.async_get_git_diff(str(integration_file))
        assert diff_result is None or not diff_result.diff_text

        # Verify git diff reports genuine changes when content differs
        genuine_diff_text = read_and_diff(
            str(integration_file), changed_remote_content, url, domain
        )
        assert genuine_diff_text
        assert "+description: An updated description for this blueprint." in genuine_diff_text

        # Verify the HA Core importer created content also produces no ghost update
        ha_local_data = real_world_coordinator._parse_blueprint_data(
            str(integration_file), ha_core_content
        )
        assert ha_local_data is not None
        assert ha_local_data["local_hash"] == remote_hash

        display_name = meta_name or bp_base_name
        real_world_coordinator.data[str(integration_file)] = {
            "name": display_name,
            "domain": domain,
            "source_url": url,
            "local_hash": ha_local_data["local_hash"],
            "remote_content": ha_raw_yaml,
            "relative_path": f"{domain}/{ha_core_rel_path}",
            "updatable": False,
        }
        await real_world_coordinator._process_blueprint_content(
            str(integration_file),
            real_world_coordinator.data[str(integration_file)],
            ha_raw_yaml,
            url,
            results_to_notify,
            updated_domains,
        )
        assert real_world_coordinator.data[str(integration_file)]["updatable"] is False
        assert not results_to_notify
        assert not updated_domains
        ha_diff_text = read_and_diff(str(integration_file), ha_raw_yaml, url, domain)
        assert not ha_diff_text
        ha_diff_result = await real_world_coordinator.async_get_git_diff(str(integration_file))
        assert ha_diff_result is None or not ha_diff_result.diff_text
    finally:
        if integration_file.exists():
            integration_file.unlink()
        if integration_file.parent.exists():
            with suppress(OSError):
                integration_file.parent.rmdir()


async def test_real_world_blueprint_compatibility_validation_skips_when_ha_version_below_min(
    real_world_coordinator: BlueprintUpdateCoordinator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that real-world blueprint validation skips when HA version is below min_version."""
    future_blueprint = """
blueprint:
  name: Future Version Blueprint
  domain: automation
  homeassistant:
    min_version: "2099.1.0"
  input: {}
trigger: []
action: []
"""
    test_url = "https://example.com/test_future_blueprint.yaml"
    monkeypatch.setattr(
        "tests.test_ha_update_compatibility.get_blueprint_content",
        AsyncMock(return_value=future_blueprint),
    )

    with pytest.raises(pytest.skip.Exception):
        await test_real_world_blueprint_compatibility_validation(real_world_coordinator, test_url)


def test_is_invalid_for_input_default_edge_cases() -> None:
    """Test is_invalid_for_input_default with False, None, and empty structures."""
    # False on device selector is invalid/unsafe
    assert is_invalid_for_input_default(False, {"selector": {"device": {}}}) is True
    # False on entity selector is invalid/unsafe
    assert is_invalid_for_input_default(False, {"selector": {"entity": {}}}) is True
    # False on target selector is invalid/unsafe
    assert is_invalid_for_input_default(False, {"selector": {"target": {}}}) is True
    # False on boolean selector is valid
    assert is_invalid_for_input_default(False, {"selector": {"boolean": {}}}) is False
    # Empty dict or list on target/entity is invalid
    assert is_invalid_for_input_default({}, {"selector": {"entity": {}}}) is True
    assert is_invalid_for_input_default([], {"selector": {"target": {}}}) is True
    # None is always invalid
    assert is_invalid_for_input_default(None, {"selector": {"boolean": {}}}) is True


def test_diff_structural_configs_ignores_jinja_template_keys() -> None:
    """Test diff_structural_configs ignores keys containing Jinja templates."""
    diagnostics = ValidationDiagnostics()
    input_cfg = {
        "service": "notify.send_message",
        "data": {
            "{{ nspanel_event.key }}": "{{ nspanel_event.value }}",
            "{% if true %}k{% endif %}": "v",
            "normal_key": "val",
        },
    }
    validated_cfg = {
        "action": "notify.send_message",
        "data": {
            "normal_key": "val",
        },
    }
    diff_structural_configs(input_cfg, validated_cfg, diagnostics)
    # The template keys should not be marked as deprecated
    assert "{{ nspanel_event.key }}" not in diagnostics.deprecated_keys
    assert "{% if true %}k{% endif %}" not in diagnostics.deprecated_keys
    # The renamed action key should be detected
    assert diagnostics.renamed_keys.get("service") == "action"


def test_blueprint_schema_keys_alignment() -> None:
    """Verify expected blueprint keys cover all HA Core BLUEPRINT_SCHEMA keys."""
    from homeassistant.components.blueprint.const import CONF_BLUEPRINT, CONF_SOURCE_URL
    from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA

    bp_schema = BLUEPRINT_SCHEMA.schema[CONF_BLUEPRINT]
    ha_keys: set[str] = {
        str(getattr(k, "schema", k))
        for k in bp_schema.schema
        if isinstance(getattr(k, "schema", k), str)
    }
    expected_keys = {
        "name",
        "description",
        "domain",
        "author",
        "homeassistant",
        "input",
        CONF_SOURCE_URL,
    }
    assert expected_keys.issubset(ha_keys)


async def test_setup_scan_keeps_withdrawn_issue_and_repair_writes_pending(hass, tmp_path) -> None:
    """A real registry issue survives setup/scan and its repair records reload."""
    from unittest.mock import AsyncMock, MagicMock

    from homeassistant import data_entry_flow

    from custom_components.blueprints_updater.repairs import (
        WithdrawnBlueprintRepairFlow,
        async_create_fix_flow,
    )

    bp_file = tmp_path / "blueprint.yaml"
    fresh_entry = MagicMock()
    fresh_entry.entry_id = "test_entry"
    fresh_entry.options = MappingProxyType({})
    fresh_entry.data = {}
    fresh_coordinator = BlueprintUpdateCoordinator(hass, fresh_entry, timedelta(hours=24))
    fresh_coordinator.async_set_updated_data = MagicMock(
        side_effect=lambda data: setattr(fresh_coordinator, "data", data)
    )
    fresh_coordinator.async_update_listeners = MagicMock()
    fresh_coordinator.async_request_refresh = AsyncMock()
    fresh_coordinator.async_reconcile_reload_services = AsyncMock()
    fresh_coordinator._is_safe_path = MagicMock(return_value=True)
    fresh_coordinator._is_safe_url = AsyncMock(return_value=True)
    fresh_coordinator._store.async_load = AsyncMock(
        return_value={
            "metadata": {
                "automation/blueprint.yaml": {"source_url": "https://example.com/bp.yaml"}
            },
            "pending_reload_domains": [],
        }
    )
    hass.data = {DOMAIN: {"coordinators": {"test_entry": fresh_coordinator}}}
    registry = ir.async_get(hass)
    registry.async_schedule_save = MagicMock()
    issue_id = BlueprintUpdateCoordinator.get_withdrawn_issue_id(
        "automation/blueprint.yaml", "automation"
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=True,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="withdrawn_blueprint",
        data={
            "path": str(bp_file),
            "relative_path": "automation/blueprint.yaml",
            "domain": "automation",
            "name": "Test Blueprint",
            "source_url": "https://example.com/bp.yaml",
        },
    )

    await fresh_coordinator.async_setup()
    scanned = await fresh_coordinator.async_scan_all_local_blueprint_files()
    assert str(bp_file) not in scanned
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None

    flow = await async_create_fix_flow(hass, issue_id, issue.data)
    flow.hass = hass
    assert isinstance(flow, WithdrawnBlueprintRepairFlow)
    assert flow.coordinator is fresh_coordinator
    form = await flow.async_step_delete_blueprint(None)
    assert form.get("type") == data_entry_flow.FlowResultType.FORM
    schema = form.get("data_schema")
    assert schema is not None
    selector = next(iter(schema.schema.values()))
    result = await flow.async_step_delete_blueprint(
        {"confirm_delete_in_use": selector.config["options"][0]["value"]}
    )
    assert registry.async_get_issue(DOMAIN, issue_id) is None
    assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    durable_payload = fresh_coordinator._durable_payload
    assert isinstance(durable_payload, dict)
    pending_details = durable_payload["pending_reload_details"]
    assert isinstance(pending_details, dict)
    automation_details = pending_details["automation"]
    assert isinstance(automation_details, dict)
    assert automation_details["paths"] == ["automation/blueprint.yaml"]


async def test_async_save_ha_version_cancelled_compensation_failure_keeps_memory(
    coordinator: BlueprintUpdateCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled save whose rollback write fails keeps previous stamps in memory."""
    import asyncio

    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_integration_version",
        AsyncMock(return_value="3.0.0"),
    )
    coordinator._last_ha_version = "2026.9.0"
    coordinator._last_integration_version = "2.9.0"
    entered = asyncio.Event()
    release = asyncio.Event()
    real_save = coordinator._store.async_save
    saves = {"count": 0}
    accepted: list[dict[str, object]] = []

    async def _save_failing_compensation(data):
        """Land the attempt write; fail the cancelled attempt's rollback."""
        saves["count"] += 1
        if saves["count"] == 1:
            entered.set()
            await release.wait()
            await real_save(data)
            accepted.append(copy.deepcopy(data))
            return
        raise OSError("disk full")

    coordinator._store.async_save = _save_failing_compensation
    task = asyncio.create_task(coordinator.async_save_ha_version("2026.10.0"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        task.cancel()
        for _ in range(10):
            await asyncio.sleep(0)
    except BaseException:
        release.set()
        task.cancel()
        with suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=10)
        raise
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=10)

    # Compensation could not confirm, but memory still carries the
    # previous stamps so the next pass retries instead of skipping.
    assert coordinator._last_ha_version == "2026.9.0"
    assert coordinator._last_integration_version == "2.9.0"
    assert saves["count"] == 2
    await _assert_rejected_stamp_retries_after_restart(coordinator, monkeypatch, accepted[0])
