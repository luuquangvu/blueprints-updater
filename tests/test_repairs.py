"""Unit and integration tests for Blueprints Updater repairs flow and issue management."""

import asyncio
import contextlib
import copy
import hashlib
import os
from datetime import timedelta
from http import HTTPStatus
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, call, patch

import pytest
from homeassistant import data_entry_flow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from custom_components.blueprints_updater.blueprint_validation import (
    diff_blueprint_texts,
    hash_content,
)
from custom_components.blueprints_updater.const import (
    CONF_FILTER_MODE,
    CONF_SELECTED_BLUEPRINTS,
    DOMAIN,
    FilterMode,
    FunctionalDomain,
    RepairAction,
    RepairIssueType,
    RepairRiskAction,
)
from custom_components.blueprints_updater.coordinator import (
    BlueprintInstallProgress,
    BlueprintUpdateCoordinator,
    PreparedBlueprintInstall,
)
from custom_components.blueprints_updater.exceptions import (
    FileReplacementVerificationError,
    FileRevisionMismatchError,
)
from custom_components.blueprints_updater.file_store import (
    BlueprintFileStore,
    FileRevisionPrecondition,
)
from custom_components.blueprints_updater.ha_compat import httpx
from custom_components.blueprints_updater.repairs import (
    IncompatibleBlueprintRepairFlow,
    WithdrawnBlueprintRepairFlow,
    async_create_fix_flow,
)
from custom_components.blueprints_updater.utils import format_diff_block


@pytest.fixture
def hass(_mock_hass):
    """Aliasing _mock_hass to hass for test_repairs."""
    return _mock_hass


@pytest.fixture
def coordinator(hass, monkeypatch) -> BlueprintUpdateCoordinator:
    """Fixture for BlueprintUpdateCoordinator."""
    entry = MagicMock()
    entry.options = MappingProxyType({})
    entry.data = {}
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
    monkeypatch.setattr(coord, "_is_safe_path", MagicMock(return_value=True))
    monkeypatch.setattr(coord, "_is_safe_url", AsyncMock(return_value=True))
    return coord


@pytest.fixture
def mock_repair_flow(coordinator, hass):
    """Fixture for WithdrawnBlueprintRepairFlow."""
    coordinator.config_entry = MagicMock()
    coordinator.config_entry.options = {
        CONF_FILTER_MODE: FilterMode.ALL,
        CONF_SELECTED_BLUEPRINTS: [],
    }
    issue_data = {
        "path": "/config/blueprints/automation/test/blueprint.yaml",
        "relative_path": "automation/test/blueprint.yaml",
        "domain": FunctionalDomain.AUTOMATION,
        "name": "Test Blueprint",
        "source_url": "https://github.com/example/repo/blob/main/test.yaml",
    }
    flow = WithdrawnBlueprintRepairFlow(
        coordinator,
        issue_id="withdrawn_blueprint_12345",
        data=issue_data,
    )
    flow.hass = hass
    return flow


def _delete_submission(flow: WithdrawnBlueprintRepairFlow) -> dict[str, object]:
    """Submit the current choice, including for tests that seed a prior review."""
    if (
        flow._delete_review_token is None
        and flow._delete_precondition is not None
        and flow._delete_reviewed_consumers is not None
    ):
        flow._delete_review_token = "seeded-review"
    return {"confirm_delete_in_use": flow._delete_review_token or "unreviewed"}


def _form_choice(form, field: str) -> dict[str, object]:
    """Submit the first choice the form actually exposes."""
    schema = form["data_schema"].schema
    selector = next(selector for key, selector in schema.items() if key.schema == field)
    return {field: selector.config["options"][0]["value"]}


async def _risk_submission(flow: WithdrawnBlueprintRepairFlow) -> dict[str, object]:
    """Read the current review's proceed choice from its form."""
    return _form_choice(await flow.async_step_confirm_risks(), "risk_action")


@pytest.mark.asyncio
async def test_repair_flow_init_menu(mock_repair_flow):
    """Test initial menu presentation in repair flow."""
    result = await mock_repair_flow.async_step_init()
    assert result.get("type") == data_entry_flow.FlowResultType.MENU
    assert result.get("step_id") == "init"
    assert result.get("menu_options") == [
        RepairAction.CHANGE_URL,
        RepairAction.STOP_TRACKING,
        RepairAction.DELETE_BLUEPRINT,
    ]


@pytest.mark.asyncio
async def test_repair_flow_initialization_validation_and_fallbacks(coordinator, hass):
    """Test repair flow aborts on missing required fields and applies optional defaults."""
    flow_none = WithdrawnBlueprintRepairFlow(coordinator, "issue_none", None)
    result_none = await flow_none.async_step_init()
    assert result_none.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result_none.get("reason") == "missing_issue_data"

    flow_empty = WithdrawnBlueprintRepairFlow(coordinator, "issue_empty", {})
    result_empty = await flow_empty.async_step_init()
    assert result_empty.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result_empty.get("reason") == "missing_issue_data"

    flow_partial = WithdrawnBlueprintRepairFlow(
        coordinator, "issue_partial", {"path": "/config/test.yaml"}
    )
    result_partial = await flow_partial.async_step_init()
    assert result_partial.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result_partial.get("reason") == "missing_issue_data"

    flow_partial2 = WithdrawnBlueprintRepairFlow(
        coordinator, "issue_partial2", {"relative_path": "automation/test.yaml"}
    )
    result_partial2 = await flow_partial2.async_step_init()
    assert result_partial2.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result_partial2.get("reason") == "missing_issue_data"

    # Valid required fields with missing optional fields -> applies defaults
    flow = WithdrawnBlueprintRepairFlow(
        coordinator,
        "issue_valid",
        {
            "path": "/config/blueprints/automation/test.yaml",
            "relative_path": "automation/test.yaml",
        },
    )
    assert flow.path == "/config/blueprints/automation/test.yaml"
    assert flow.relative_path == "automation/test.yaml"
    assert flow.domain == FunctionalDomain.AUTOMATION
    assert flow.blueprint_name == "automation/test.yaml"
    assert flow.source_url == ""


@pytest.mark.asyncio
async def test_stop_tracking_filter_mode_all(mock_repair_flow, hass):
    """Test stop tracking action when current filter mode is ALL."""
    mock_repair_flow.coordinator.config_entry.options = {
        CONF_FILTER_MODE: FilterMode.ALL,
        CONF_SELECTED_BLUEPRINTS: [],
    }
    with patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete:
        result = await mock_repair_flow.async_step_stop_tracking()
        assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
        mock_delete.assert_called_once_with(hass, DOMAIN, "withdrawn_blueprint_12345")

    hass.config_entries.async_update_entry.assert_called_once()
    _call_args = hass.config_entries.async_update_entry.call_args[1]
    assert _call_args["options"][CONF_FILTER_MODE] == FilterMode.BLACKLIST
    assert "automation/test/blueprint.yaml" in _call_args["options"][CONF_SELECTED_BLUEPRINTS]


@pytest.mark.asyncio
async def test_stop_tracking_filter_mode_whitelist(mock_repair_flow, hass):
    """Test stop tracking action when current filter mode is WHITELIST."""
    mock_repair_flow.coordinator.config_entry.options = {
        CONF_FILTER_MODE: FilterMode.WHITELIST,
        CONF_SELECTED_BLUEPRINTS: ["automation/test/blueprint.yaml", "automation/other.yaml"],
    }
    with patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete:
        result = await mock_repair_flow.async_step_stop_tracking()
        assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
        mock_delete.assert_called_once()

    _call_args = hass.config_entries.async_update_entry.call_args[1]
    assert _call_args["options"][CONF_FILTER_MODE] == FilterMode.WHITELIST
    assert "automation/test/blueprint.yaml" not in _call_args["options"][CONF_SELECTED_BLUEPRINTS]
    assert "automation/other.yaml" in _call_args["options"][CONF_SELECTED_BLUEPRINTS]


@pytest.mark.asyncio
async def test_stop_tracking_filter_mode_blacklist(mock_repair_flow, hass):
    """Test stop tracking action when current filter mode is BLACKLIST."""
    mock_repair_flow.coordinator.config_entry.options = {
        CONF_FILTER_MODE: FilterMode.BLACKLIST,
        CONF_SELECTED_BLUEPRINTS: ["automation/other.yaml"],
    }
    with patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete:
        result = await mock_repair_flow.async_step_stop_tracking()
        assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
        mock_delete.assert_called_once()

    _call_args = hass.config_entries.async_update_entry.call_args[1]
    assert _call_args["options"][CONF_FILTER_MODE] == FilterMode.BLACKLIST
    assert "automation/test/blueprint.yaml" in _call_args["options"][CONF_SELECTED_BLUEPRINTS]
    assert "automation/other.yaml" in _call_args["options"][CONF_SELECTED_BLUEPRINTS]


@pytest.mark.asyncio
async def test_stop_tracking_without_config_entry(mock_repair_flow, hass):
    """Test stop tracking handles missing config entry gracefully."""
    mock_repair_flow.coordinator.config_entry = None
    with patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete:
        result = await mock_repair_flow.async_step_stop_tracking()
        assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
        mock_delete.assert_called_once_with(hass, DOMAIN, "withdrawn_blueprint_12345")


@pytest.mark.asyncio
async def test_change_url_validation_failures(mock_repair_flow):
    """Test change_url step handling empty, whitespace, and invalid URLs."""
    # Empty URL
    result = await mock_repair_flow.async_step_change_url({"url": ""})
    assert result.get("type") == data_entry_flow.FlowResultType.FORM
    assert result.get("errors") == {"url": "missing_url"}

    # Whitespace-only URL
    result_ws = await mock_repair_flow.async_step_change_url({"url": "   \n\t   "})
    assert result_ws.get("type") == data_entry_flow.FlowResultType.FORM
    assert result_ws.get("errors") == {"url": "missing_url"}

    # Specific network / validation exceptions convert to invalid_url
    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock(
        side_effect=httpx.ConnectError("Connection refused")
    )
    result_err = await mock_repair_flow.async_step_change_url(
        {"url": "https://invalid.url/test.yaml"}
    )
    assert result_err.get("type") == data_entry_flow.FlowResultType.FORM
    assert result_err.get("errors") == {"url": "invalid_url"}

    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock(
        side_effect=HomeAssistantError("Invalid blueprint YAML")
    )
    result_err_ha = await mock_repair_flow.async_step_change_url(
        {"url": "https://invalid.url/test.yaml"}
    )
    assert result_err_ha.get("type") == data_entry_flow.FlowResultType.FORM
    assert result_err_ha.get("errors") == {"url": "invalid_url"}

    # Unexpected programming error propagates
    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock(
        side_effect=RuntimeError("Unexpected memory crash")
    )
    with pytest.raises(RuntimeError, match="Unexpected memory crash"):
        await mock_repair_flow.async_step_change_url({"url": "https://invalid.url/test.yaml"})


@pytest.mark.asyncio
async def test_change_url_clean_success(mock_repair_flow, hass):
    """Test change_url step with clean URL transitions to review step before install."""
    content = "blueprint:\n  name: New\n"
    canonical_url = "https://canonical.url/test.yaml"
    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock(
        return_value=(content, canonical_url, "author", "name", None)
    )
    mock_repair_flow.coordinator._detect_risks_for_update = AsyncMock(return_value=[])
    mock_repair_flow.coordinator.async_reconcile_reload_services = AsyncMock()
    # A failing immediate refresh is logged but never strands the result.
    mock_repair_flow.coordinator.async_request_refresh = AsyncMock(
        side_effect=RuntimeError("refresh failed")
    )
    mock_repair_flow.coordinator.data = {
        mock_repair_flow.path: {"source_url": "https://old.url/test.yaml"}
    }

    # Step 1: change_url presents review form
    with patch.object(
        BlueprintFileStore,
        "read_revision_snapshot",
        return_value=(
            "blueprint:\n  name: Old\n",
            FileRevisionPrecondition.existing(
                hashlib.sha256(b"blueprint:\n  name: Old\n").hexdigest()
            ),
        ),
    ):
        result = await mock_repair_flow.async_step_change_url(
            {"url": "https://valid.url/test.yaml"}
        )
    assert result.get("type") == data_entry_flow.FlowResultType.FORM
    assert result.get("step_id") == "confirm_risks"
    assert "description_placeholders" in result
    risk_placeholders = result["description_placeholders"]
    assert "risk_report" in risk_placeholders
    assert isinstance(risk_placeholders["risk_report"], str)
    assert risk_placeholders["risk_report"]

    # Step 2: user reviews and proceeds
    with (
        patch.object(
            mock_repair_flow.coordinator,
            "async_install_blueprint",
            new_callable=AsyncMock,
        ) as mock_install,
        patch.object(
            mock_repair_flow.coordinator,
            "async_publish_verified_blueprint_install",
            new_callable=AsyncMock,
        ) as mock_publish,
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete,
    ):

        def _fake_install(*args, **kwargs):
            """Populate progress like a deferred install and return its domain."""
            progress = kwargs.get("install_progress")
            assert isinstance(progress, BlueprintInstallProgress)
            progress.prepared = PreparedBlueprintInstall(
                real_path=mock_repair_flow.path,
                parsed=None,
                blueprint_block=None,
                functional_domain="automation",
                current=None,
                name="New",
                source_url=kwargs.get("source_url"),
                relative_path=mock_repair_flow.relative_path,
                content=content,
            )
            progress.committed = True
            return "automation"

        async def _fake_publish(*args, **kwargs):
            """Publish the new source onto the runtime row."""
            mock_repair_flow.coordinator.data.setdefault(mock_repair_flow.path, {})[
                "source_url"
            ] = "https://valid.url/test.yaml"
            return "automation"

        mock_install.side_effect = _fake_install
        mock_publish.side_effect = _fake_publish
        result2 = await mock_repair_flow.async_step_confirm_risks(
            await _risk_submission(mock_repair_flow)
        )
        assert result2.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
        mock_install.assert_awaited_once_with(
            mock_repair_flow.path,
            content,
            reload_services=False,
            backup=True,
            source_url="https://valid.url/test.yaml",
            file_precondition=FileRevisionPrecondition.existing(
                hashlib.sha256(b"blueprint:\n  name: Old\n").hexdigest()
            ),
            defer_finalization=True,
            prefer_source_url=True,
            install_progress=ANY,
        )
        mock_delete.assert_called_once_with(hass, DOMAIN, "withdrawn_blueprint_12345")
        mock_repair_flow.coordinator.async_request_refresh.assert_awaited_once()
        assert (
            mock_repair_flow.coordinator.data[mock_repair_flow.path]["source_url"]
            == "https://valid.url/test.yaml"
        )


@pytest.mark.asyncio
async def test_change_url_with_risks_and_confirm(mock_repair_flow, hass):
    """Test change_url step detecting breaking risks and user confirming update."""
    content = "blueprint:\n  name: New\n"
    canonical_url = "https://canonical.url/test.yaml"
    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock(
        return_value=(content, canonical_url, "author", "name", None)
    )
    mock_repair_flow.coordinator._detect_risks_for_update = AsyncMock(
        return_value=[{"type": "new_mandatory", "args": {"input": "delay"}}]
    )
    mock_repair_flow.coordinator.async_summarize_risks = AsyncMock(
        return_value="New mandatory input delay"
    )
    mock_repair_flow.coordinator.async_reconcile_reload_services = AsyncMock()
    mock_repair_flow.coordinator.async_request_refresh = AsyncMock()

    # Step transitions to confirm_risks form
    with patch.object(
        BlueprintFileStore,
        "read_revision_snapshot",
        return_value=(
            "blueprint:\n  name: Old\n",
            FileRevisionPrecondition.existing(
                hashlib.sha256(b"blueprint:\n  name: Old\n").hexdigest()
            ),
        ),
    ):
        result = await mock_repair_flow.async_step_change_url(
            {"url": "https://valid.url/test.yaml"}
        )
    assert result.get("type") == data_entry_flow.FlowResultType.FORM
    assert result.get("step_id") == "confirm_risks"

    # User chooses to proceed
    with (
        patch.object(
            mock_repair_flow.coordinator,
            "async_install_blueprint",
            new_callable=AsyncMock,
        ) as mock_install,
        patch.object(
            mock_repair_flow.coordinator,
            "async_publish_verified_blueprint_install",
            new_callable=AsyncMock,
        ) as mock_publish,
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete,
    ):

        def _fake_install(*args, **kwargs):
            """Populate progress like a deferred install and return its domain."""
            progress = kwargs.get("install_progress")
            assert isinstance(progress, BlueprintInstallProgress)
            progress.prepared = PreparedBlueprintInstall(
                real_path=mock_repair_flow.path,
                parsed=None,
                blueprint_block=None,
                functional_domain="automation",
                current=None,
                name="New",
                source_url=kwargs.get("source_url"),
                relative_path=mock_repair_flow.relative_path,
                content=content,
            )
            progress.committed = True
            return "automation"

        async def _fake_publish(*args, **kwargs):
            """Publish the new source onto the runtime row."""
            mock_repair_flow.coordinator.data.setdefault(mock_repair_flow.path, {})[
                "source_url"
            ] = "https://valid.url/test.yaml"
            return "automation"

        mock_install.side_effect = _fake_install
        mock_publish.side_effect = _fake_publish
        result2 = await mock_repair_flow.async_step_confirm_risks(
            await _risk_submission(mock_repair_flow)
        )
        assert result2.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
        mock_install.assert_awaited_once_with(
            mock_repair_flow.path,
            content,
            reload_services=False,
            backup=True,
            source_url="https://valid.url/test.yaml",
            file_precondition=FileRevisionPrecondition.existing(
                hashlib.sha256(b"blueprint:\n  name: Old\n").hexdigest()
            ),
            defer_finalization=True,
            prefer_source_url=True,
            install_progress=ANY,
        )
        mock_delete.assert_called_once_with(hass, DOMAIN, "withdrawn_blueprint_12345")


@pytest.mark.asyncio
async def test_change_url_cancelled_after_publish_still_clears_issue(mock_repair_flow, hass):
    """Cancellation after publication settles bookkeeping before propagating.

    The owned install/publish operation includes reload reconciliation,
    refresh, and issue removal, so a submitter cancelled while the
    publish is in flight does not strand the withdrawn-source repair
    after the new source is already durable.
    """
    content = "blueprint:\n  name: New\n"
    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock(
        return_value=(content, "https://canonical.url/test.yaml", "author", "name", None)
    )
    mock_repair_flow.coordinator._detect_risks_for_update = AsyncMock(return_value=[])

    with patch.object(
        BlueprintFileStore,
        "read_revision_snapshot",
        return_value=(
            "blueprint:\n  name: Old\n",
            FileRevisionPrecondition.existing(
                hashlib.sha256(b"blueprint:\n  name: Old\n").hexdigest()
            ),
        ),
    ):
        result = await mock_repair_flow.async_step_change_url(
            {"url": "https://valid.url/test.yaml"}
        )
    assert result.get("step_id") == "confirm_risks"
    submission = await _risk_submission(mock_repair_flow)

    entered, release = asyncio.Event(), asyncio.Event()

    def _fake_install(*args, **kwargs):
        """Populate progress like a deferred install and return its domain."""
        progress = kwargs.get("install_progress")
        assert isinstance(progress, BlueprintInstallProgress)
        progress.prepared = PreparedBlueprintInstall(
            real_path=mock_repair_flow.path,
            parsed=None,
            blueprint_block=None,
            functional_domain="automation",
            current=None,
            name="New",
            source_url=kwargs.get("source_url"),
            relative_path=mock_repair_flow.relative_path,
            content=content,
        )
        progress.committed = True
        return "automation"

    async def _gated_publish(*_args, **_kwargs):
        """Hold publication open until the test releases it."""
        entered.set()
        await release.wait()
        mock_repair_flow.coordinator.data.setdefault(mock_repair_flow.path, {})["source_url"] = (
            "https://valid.url/test.yaml"
        )
        return "automation"

    with (
        patch.object(
            mock_repair_flow.coordinator,
            "async_install_blueprint",
            new_callable=AsyncMock,
            side_effect=_fake_install,
        ),
        patch.object(
            mock_repair_flow.coordinator,
            "async_publish_verified_blueprint_install",
            new_callable=AsyncMock,
            side_effect=_gated_publish,
        ),
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete,
    ):
        task = asyncio.create_task(mock_repair_flow.async_step_confirm_risks(submission))
        try:
            await asyncio.wait_for(entered.wait(), timeout=10)
            task.cancel("cancel during publication")
            await asyncio.sleep(0)
            assert not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError, match="cancel during publication"):
                await asyncio.wait_for(task, timeout=10)
        finally:
            release.set()
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    mock_repair_flow.coordinator.async_reconcile_reload_services.assert_awaited_once_with(
        {"automation"}
    )
    mock_repair_flow.coordinator.async_request_refresh.assert_awaited_once()
    mock_delete.assert_called_once_with(hass, DOMAIN, "withdrawn_blueprint_12345")


@pytest.mark.asyncio
async def test_change_url_with_risks_branching(mock_repair_flow):
    """Test branching choices on confirm_risks step."""
    mock_repair_flow._pending_url = "https://valid.url/test.yaml"
    mock_repair_flow._detected_risks = [{"type": "system_error"}]
    mock_repair_flow.coordinator.async_summarize_risks = AsyncMock(return_value="Risk summary")

    # None user input renders the form
    result_none = await mock_repair_flow.async_step_confirm_risks(None)
    assert result_none.get("type") == data_entry_flow.FlowResultType.FORM
    assert result_none.get("step_id") == "confirm_risks"

    # Try different URL branch
    result = await mock_repair_flow.async_step_confirm_risks(
        {"risk_action": RepairRiskAction.DIFFERENT_URL}
    )
    assert result.get("type") == data_entry_flow.FlowResultType.FORM
    assert result.get("step_id") == "change_url"

    # Stop tracking branch
    with patch.object(
        mock_repair_flow, "_async_execute_stop_tracking", new_callable=AsyncMock
    ) as mock_stop:
        mock_stop.return_value = {"type": data_entry_flow.FlowResultType.CREATE_ENTRY}
        result2 = await mock_repair_flow.async_step_confirm_risks(
            {"risk_action": RepairRiskAction.STOP_TRACKING}
        )
        assert result2.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
        mock_stop.assert_called_once()

    # Proceed branch with missing pending state returns to change_url with error
    mock_repair_flow._pending_content = None
    mock_repair_flow._pending_canonical_url = None
    result_missing = await mock_repair_flow.async_step_confirm_risks(
        _form_choice(result_none, "risk_action")
    )
    assert result_missing.get("type") == data_entry_flow.FlowResultType.FORM
    assert result_missing.get("step_id") == "change_url"
    assert result_missing.get("errors") == {"url": "invalid_url"}


@pytest.mark.asyncio
async def test_delete_blueprint_unused(mock_repair_flow, tmp_path):
    """Test deleting blueprint when not used by any entities."""
    mock_repair_flow.path = str(tmp_path / "blueprint.yaml")
    mock_repair_flow.coordinator.async_reconcile_reload_services = AsyncMock()
    mock_repair_flow.coordinator.async_request_refresh = AsyncMock()
    # When step is shown for unused blueprint, take_control_tip is empty string
    with patch(
        "custom_components.blueprints_updater.utils.automations_with_blueprint",
        return_value=[],
    ):
        mock_repair_flow.domain = FunctionalDomain.AUTOMATION
        res_unused = await mock_repair_flow.async_step_delete_blueprint(None)
        assert res_unused.get("type") == data_entry_flow.FlowResultType.FORM
        placeholders = res_unused.get("description_placeholders", {})
        assert placeholders.get("usage_count") == "0"
        assert placeholders.get("entities") == "None"
        assert placeholders.get("take_control_tip") == ""


@pytest.mark.parametrize("domain", list(FunctionalDomain))
async def test_reviewed_delete_reconciles_domain(mock_repair_flow, tmp_path, domain):
    """Submit the rendered choice against a real file in each domain."""
    path = tmp_path / "blueprint.yaml"
    path.write_text(f"blueprint:\n  name: Test\n  domain: {domain}\n", encoding="utf-8")
    mock_repair_flow.path = str(path)
    mock_repair_flow.relative_path = f"{domain}/blueprint.yaml"
    mock_repair_flow.domain = domain
    reconcile = AsyncMock()
    mock_repair_flow.coordinator.async_reconcile_reload_services = reconcile
    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            return_value=[],
        ),
        patch("homeassistant.helpers.issue_registry.async_delete_issue"),
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
    assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert not path.exists()
    reconcile.assert_awaited_once_with({domain})


@pytest.mark.asyncio
async def test_delete_blueprint_domains_and_usage_error(coordinator, hass):
    """Test delete blueprint usage checks across script and template domains and error handling."""
    # Test FunctionalDomain.SCRIPT
    flow_script = WithdrawnBlueprintRepairFlow(
        coordinator,
        "issue_script",
        {
            "relative_path": "script/test.yaml",
            "domain": FunctionalDomain.SCRIPT,
            "path": "/config/blueprints/script/test.yaml",
        },
    )
    flow_script.hass = hass
    flow_script.coordinator.async_translate = AsyncMock(return_value="Script Take Control Tip")
    with patch(
        "custom_components.blueprints_updater.utils.scripts_with_blueprint",
        return_value=["script.test_script"],
    ):
        res = await flow_script.async_step_delete_blueprint(None)
        assert res.get("type") == data_entry_flow.FlowResultType.FORM
        assert (schema := res.get("data_schema")) is not None
        assert "confirm_delete_in_use" in schema.schema
        assert isinstance(ph_script := res.get("description_placeholders"), dict)
        assert ph_script.get("take_control_tip") == "\n\nScript Take Control Tip"

    # Test FunctionalDomain.TEMPLATE
    flow_tpl = WithdrawnBlueprintRepairFlow(
        coordinator,
        "issue_tpl",
        {
            "relative_path": "template/test.yaml",
            "domain": FunctionalDomain.TEMPLATE,
            "path": "/config/blueprints/template/test.yaml",
        },
    )
    flow_tpl.hass = hass
    flow_tpl.coordinator.async_translate = AsyncMock(return_value="Template Take Control Tip")
    with patch(
        "custom_components.blueprints_updater.utils.templates_with_blueprint",
        return_value=["template.test_sensor"],
    ):
        res_tpl = await flow_tpl.async_step_delete_blueprint(None)
        assert res_tpl.get("type") == data_entry_flow.FlowResultType.FORM
        assert (schema_tpl := res_tpl.get("data_schema")) is not None
        assert "confirm_delete_in_use" in schema_tpl.schema
        assert isinstance(ph_tpl := res_tpl.get("description_placeholders"), dict)
        assert ph_tpl.get("take_control_tip") == "\n\nTemplate Take Control Tip"

    # Test usage calculation raising unexpected exception
    flow_err = WithdrawnBlueprintRepairFlow(
        coordinator,
        "issue_err",
        {
            "relative_path": "automation/test.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "path": "/config/blueprints/automation/test.yaml",
        },
    )
    flow_err.hass = hass
    with (
        patch(
            "custom_components.blueprints_updater.utils.automations_with_blueprint",
            side_effect=HomeAssistantError("Database error"),
        ),
    ):
        # Usage discovery failure must block deletion and allow a retry.
        res_err = await flow_err.async_step_delete_blueprint({})
        assert res_err.get("type") == data_entry_flow.FlowResultType.FORM
        assert res_err.get("errors") == {"base": "usage_discovery_failed"}
        assert isinstance(ph_err := res_err.get("description_placeholders"), dict)
        assert ph_err.get("take_control_tip") == ""


@pytest.mark.asyncio
async def test_delete_blueprint_removes_exact_backups(mock_repair_flow, tmp_path, hass):
    """Test delete blueprint cleans up exact numbered backup files from disk."""
    bp_file = tmp_path / "test_bp.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    bak1 = tmp_path / "test_bp.yaml.bak.1"
    bak1.write_text("backup 1", encoding="utf-8")
    bak2 = tmp_path / "test_bp.yaml.bak.2"
    bak2.write_text("backup 2", encoding="utf-8")
    other_file = tmp_path / "other.yaml"
    other_file.write_text("keep me", encoding="utf-8")
    other_bak = tmp_path / "test_bp.yaml.bak.tmp"
    other_bak.write_text("keep me too", encoding="utf-8")

    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.coordinator.async_reconcile_reload_services = AsyncMock()
    mock_repair_flow.coordinator.async_request_refresh = AsyncMock()

    with patch("homeassistant.helpers.issue_registry.async_delete_issue"):
        result = await mock_repair_flow._async_execute_delete()
        assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY

    assert not bp_file.exists()
    assert not bak1.exists()
    assert not bak2.exists()
    assert other_file.exists()
    assert other_bak.exists()


@pytest.mark.asyncio
async def test_delete_blueprint_in_use_confirmation(mock_repair_flow, hass, tmp_path):
    """Test deleting blueprint in use requires explicit confirmation and provides placeholders."""
    mock_repair_flow.coordinator.async_reconcile_reload_services = AsyncMock()
    mock_repair_flow.coordinator.async_request_refresh = AsyncMock()

    with patch(
        "custom_components.blueprints_updater.utils.automations_with_blueprint",
        return_value=["automation.living_room_light"],
    ):
        # Point the flow at the real temp file before the first preview so
        # the preview itself captures the deletion precondition.
        bp_file = tmp_path / "blueprint.yaml"
        bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
        mock_repair_flow.path = str(bp_file)
        # Initial form presentation without input
        mock_repair_flow.coordinator.async_translate = AsyncMock(
            return_value="Tip: You can 'Take Control' of dependent automations"
        )
        res_initial = await mock_repair_flow.async_step_delete_blueprint(None)
        assert res_initial.get("type") == data_entry_flow.FlowResultType.FORM
        assert res_initial.get("step_id") == "delete_blueprint"
        assert isinstance(placeholders := res_initial.get("description_placeholders"), dict)
        assert placeholders.get("usage_count") == "1"
        assert placeholders.get("entities") == "automation.living_room_light"
        assert placeholders.get("name") == "Test Blueprint"
        assert placeholders.get("path") == "automation/test/blueprint.yaml"
        assert (
            placeholders.get("take_control_tip")
            == "\n\nTip: You can 'Take Control' of dependent automations"
        )

        # Without confirmation checkbox -> error
        result = await mock_repair_flow.async_step_delete_blueprint(
            {"confirm_delete_in_use": False}
        )
        assert result.get("type") == data_entry_flow.FlowResultType.FORM
        assert result.get("errors") == {"confirm_delete_in_use": "confirmation_required"}

        # Confirm using the choice on the redisplayed form.
        with patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete:
            result2 = await mock_repair_flow.async_step_delete_blueprint(
                _form_choice(result, "confirm_delete_in_use")
            )
            assert result2.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
            assert not bp_file.exists()
            mock_delete.assert_called_once_with(hass, DOMAIN, "withdrawn_blueprint_12345")


@pytest.mark.asyncio
async def test_async_create_fix_flow(coordinator, hass):
    """Test async_create_fix_flow factory function and edge cases."""
    hass.data[DOMAIN] = {"coordinators": {coordinator.config_entry.entry_id: coordinator}}

    # Single coordinator without config_entry_id succeeds
    flow = await async_create_fix_flow(
        hass,
        "withdrawn_blueprint_test",
        {
            "path": "/config/blueprints/automation/test.yaml",
            "relative_path": "automation/test.yaml",
        },
    )
    assert isinstance(flow, WithdrawnBlueprintRepairFlow)
    assert flow.issue_id == "withdrawn_blueprint_test"
    assert flow.coordinator == coordinator

    # Multiple coordinators with config_entry_id selects correct coordinator
    mock_coord2 = MagicMock(spec=BlueprintUpdateCoordinator)
    mock_coord2.config_entry = MagicMock()
    mock_coord2.config_entry.entry_id = "entry_2"
    hass.data[DOMAIN] = {
        "coordinators": {
            coordinator.config_entry.entry_id: coordinator,
            "entry_2": mock_coord2,
        }
    }

    flow2 = await async_create_fix_flow(
        hass,
        "withdrawn_blueprint_test",
        {
            "config_entry_id": "entry_2",
            "path": "/config/blueprints/automation/test.yaml",
            "relative_path": "automation/test.yaml",
        },
    )
    assert isinstance(flow2, WithdrawnBlueprintRepairFlow)
    assert flow2.coordinator == mock_coord2

    # Multiple coordinators without config_entry_id raises UnknownFlow due to ambiguity
    with pytest.raises(data_entry_flow.UnknownFlow, match="either provide config_entry_id"):
        await async_create_fix_flow(
            hass,
            "withdrawn_blueprint_test",
            {
                "path": "/config/blueprints/automation/test.yaml",
                "relative_path": "automation/test.yaml",
            },
        )

    # Specific config_entry_id not found raises UnknownFlow with entry ID
    with pytest.raises(data_entry_flow.UnknownFlow, match="for config entry entry_unknown"):
        await async_create_fix_flow(
            hass,
            "withdrawn_blueprint_test",
            {
                "config_entry_id": "entry_unknown",
                "path": "/config/blueprints/automation/test.yaml",
                "relative_path": "automation/test.yaml",
            },
        )

    # When no coordinator is found in coordinators dict
    hass.data[DOMAIN] = {"coordinators": {}}
    with pytest.raises(data_entry_flow.UnknownFlow, match="No active coordinator found"):
        await async_create_fix_flow(
            hass,
            "withdrawn_blueprint_test",
            {
                "path": "/config/blueprints/automation/test.yaml",
                "relative_path": "automation/test.yaml",
            },
        )

    # When DOMAIN key is missing completely
    hass.data.pop(DOMAIN, None)
    with pytest.raises(data_entry_flow.UnknownFlow, match="No active coordinator found"):
        await async_create_fix_flow(
            hass,
            "withdrawn_blueprint_test",
            {
                "path": "/config/blueprints/automation/test.yaml",
                "relative_path": "automation/test.yaml",
            },
        )

    # When required data fields are missing
    hass.data[DOMAIN] = {"coordinators": {coordinator.config_entry.entry_id: coordinator}}
    with pytest.raises(data_entry_flow.UnknownFlow, match="Missing required issue data"):
        await async_create_fix_flow(hass, "withdrawn_blueprint_test", {})

    with pytest.raises(data_entry_flow.UnknownFlow, match="Missing required issue data"):
        await async_create_fix_flow(hass, "withdrawn_blueprint_test", None)


@pytest.mark.asyncio
async def test_delete_blueprint_handles_os_error(mock_repair_flow, caplog, tmp_path):
    """Test that file deletion logs warnings on OSError instead of raising unhandled exception."""
    target = tmp_path / "test.yaml"
    target.write_bytes(b"blueprint:\n  name: Test\n")
    mock_repair_flow.path = str(target)
    replace = os.replace

    def fail_claim(src, dst):
        """Fail only the active-to-claim rename."""
        if src == str(target) and dst.endswith(".delete"):
            raise PermissionError("Permission denied")
        replace(src, dst)

    with (
        patch.object(os, "replace", side_effect=fail_claim),
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as delete_issue,
    ):
        form = await mock_repair_flow.async_step_delete_blueprint()
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
        assert result.get("reason") == "delete_failed"
        assert target.read_bytes() == b"blueprint:\n  name: Test\n"
        delete_issue.assert_not_called()
        assert "Could not claim blueprint file" in caplog.text


async def test_delete_claimless_retry_preserves_external_deletion(mock_repair_flow, tmp_path):
    """An editor removing the file before a failed probe owns that deletion."""
    target = tmp_path / "test.yaml"
    target.write_bytes(b"reviewed")
    backup = tmp_path / "test.yaml.bak.1"
    backup.write_bytes(b"history")
    mock_repair_flow.path = str(target)
    form = await mock_repair_flow.async_step_delete_blueprint()

    def fail_probe(*_args):
        """Lose the active path without acquiring a claim."""
        target.unlink()
        raise OSError("probe failed")

    with patch.object(BlueprintFileStore, "_ensure_hard_link_support", side_effect=fail_probe):
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
    assert result.get("errors") == {"base": "file_changed"}
    assert not target.exists()
    assert backup.read_bytes() == b"history"


def test_get_withdrawn_issue_id_determinism():
    """Test get_withdrawn_issue_id determinism, domain isolation, and unicode safety."""
    id1 = BlueprintUpdateCoordinator.get_withdrawn_issue_id("automation/test.yaml")
    id2 = BlueprintUpdateCoordinator.get_withdrawn_issue_id("automation/test.yaml")
    assert id1 == id2
    assert id1.startswith(f"{RepairIssueType.WITHDRAWN_BLUEPRINT}_")
    assert len(id1) == len(RepairIssueType.WITHDRAWN_BLUEPRINT) + 1 + 16

    # Test domain distinction for same filename
    id_auto = BlueprintUpdateCoordinator.get_withdrawn_issue_id("test.yaml", domain="automation")
    id_script = BlueprintUpdateCoordinator.get_withdrawn_issue_id("test.yaml", domain="script")
    assert id_auto != id_script
    assert id_auto == BlueprintUpdateCoordinator.get_withdrawn_issue_id("automation/test.yaml")
    assert id_script == BlueprintUpdateCoordinator.get_withdrawn_issue_id("script/test.yaml")

    # Test FunctionalDomain enum support
    id_enum_auto = BlueprintUpdateCoordinator.get_withdrawn_issue_id(
        "test.yaml", domain=FunctionalDomain.AUTOMATION
    )
    assert id_enum_auto == id_auto
    id_enum_script = BlueprintUpdateCoordinator.get_withdrawn_issue_id(
        "test.yaml", domain=FunctionalDomain.SCRIPT
    )
    assert id_enum_script == id_script

    # Test Unicode path
    id_unicode = BlueprintUpdateCoordinator.get_withdrawn_issue_id(
        "automation/tự_động_hóa/đèn_bàn.yaml"
    )
    assert id_unicode.startswith(f"{RepairIssueType.WITHDRAWN_BLUEPRINT}_")


@pytest.mark.asyncio
async def test_coordinator_creates_withdrawn_issue_on_404_and_410(coordinator, hass):
    """Test coordinator creates repair issue on both HTTP 404 and HTTP 410."""
    path = "/config/blueprints/automation/author/test.yaml"
    info = {
        "name": "Test Blueprint",
        "relative_path": "automation/author/test.yaml",
        "source_url": "https://github.com/author/repo/raw/main/test.yaml",
        "domain": FunctionalDomain.AUTOMATION,
    }
    coordinator.data = {path: info.copy()}

    # HTTP 404
    mock_req_404 = httpx.Request("GET", "https://github.com/author/repo/raw/main/test.yaml")
    mock_resp_404 = httpx.Response(status_code=HTTPStatus.NOT_FOUND, request=mock_req_404)
    err_404 = httpx.HTTPStatusError("404", request=mock_req_404, response=mock_resp_404)

    with (
        patch.object(coordinator, "_async_fetch_content", side_effect=err_404),
        patch("homeassistant.helpers.issue_registry.async_create_issue") as mock_create_404,
    ):
        await coordinator._async_update_blueprint_in_place(
            MagicMock(), path, info, results_to_notify=[], updated_domains=set()
        )
        mock_create_404.assert_called_once()
        assert mock_create_404.call_args[1]["translation_placeholders"]["status_code"] == "404"

    # HTTP 410 (Gone)
    mock_req_410 = httpx.Request("GET", "https://github.com/author/repo/raw/main/test.yaml")
    mock_resp_410 = httpx.Response(status_code=HTTPStatus.GONE, request=mock_req_410)
    err_410 = httpx.HTTPStatusError("410", request=mock_req_410, response=mock_resp_410)

    with (
        patch.object(coordinator, "_async_fetch_content", side_effect=err_410),
        patch("homeassistant.helpers.issue_registry.async_create_issue") as mock_create_410,
    ):
        await coordinator._async_update_blueprint_in_place(
            MagicMock(), path, info, results_to_notify=[], updated_domains=set()
        )
        mock_create_410.assert_called_once()
        assert mock_create_410.call_args[1]["translation_placeholders"]["status_code"] == "410"


@pytest.mark.asyncio
async def test_coordinator_no_issue_on_transient_errors(coordinator, hass):
    """Test coordinator does not raise repair issues on transient network or 5xx errors."""
    path = "/config/blueprints/automation/author/test.yaml"
    info = {
        "name": "Test Blueprint",
        "relative_path": "automation/author/test.yaml",
        "source_url": "https://github.com/author/repo/raw/main/test.yaml",
        "domain": FunctionalDomain.AUTOMATION,
    }
    coordinator.data = {path: info.copy()}

    transient_errors = [
        httpx.HTTPStatusError(
            "500",
            request=MagicMock(),
            response=httpx.Response(
                HTTPStatus.INTERNAL_SERVER_ERROR, request=httpx.Request("GET", "https://ex.com")
            ),
        ),
        httpx.HTTPStatusError(
            "503",
            request=MagicMock(),
            response=httpx.Response(
                HTTPStatus.SERVICE_UNAVAILABLE, request=httpx.Request("GET", "https://ex.com")
            ),
        ),
        httpx.HTTPStatusError(
            "429",
            request=MagicMock(),
            response=httpx.Response(
                HTTPStatus.TOO_MANY_REQUESTS, request=httpx.Request("GET", "https://ex.com")
            ),
        ),
        httpx.ConnectTimeout("Timeout"),
        httpx.ConnectError("DNS failure"),
        HomeAssistantError("HA internal error"),
    ]

    for err in transient_errors:
        with (
            patch.object(coordinator, "_async_fetch_content", side_effect=err),
            patch("homeassistant.helpers.issue_registry.async_create_issue") as mock_create,
        ):
            await coordinator._async_update_blueprint_in_place(
                MagicMock(), path, info, results_to_notify=[], updated_domains=set()
            )
            mock_create.assert_not_called()
            assert coordinator.data[path]["last_error"] is not None
            assert coordinator.data[path]["last_error"].startswith("fetch_error")


@pytest.mark.asyncio
async def test_coordinator_deletes_withdrawn_issue_on_recovery(coordinator, hass):
    """Test coordinator deletes repair issue when blueprint fetch recovers."""
    path = "/config/blueprints/automation/author/test.yaml"
    info = {
        "name": "Test Blueprint",
        "relative_path": "automation/author/test.yaml",
        "source_url": "https://github.com/author/repo/raw/main/test.yaml",
        "domain": FunctionalDomain.AUTOMATION,
    }
    coordinator.data = {path: info.copy()}

    # 1. Empty content does NOT delete issue
    with (
        patch.object(coordinator, "_async_fetch_content", return_value=("", "etag1", "mod1")),
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete_issue,
    ):
        await coordinator._async_update_blueprint_in_place(
            MagicMock(), path, info, results_to_notify=[], updated_domains=set()
        )
        mock_delete_issue.assert_not_called()

    # 2. Invalid blueprint content (syntax/schema error) does NOT delete issue
    with (
        patch.object(
            coordinator,
            "_async_fetch_content",
            return_value=("not_a_valid_blueprint: 123", "etag1", "mod1"),
        ),
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete_issue,
    ):
        await coordinator._async_update_blueprint_in_place(
            MagicMock(), path, info, results_to_notify=[], updated_domains=set()
        )
        mock_delete_issue.assert_not_called()

    # 3. Valid blueprint content DOES delete issue
    valid_content = "blueprint:\n  name: Test\n  domain: automation\n"
    with (
        patch.object(
            coordinator, "_async_fetch_content", return_value=(valid_content, "etag1", "mod1")
        ),
        patch.object(coordinator, "_detect_risks_for_update", return_value=[]),
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete_issue,
    ):
        await coordinator._async_update_blueprint_in_place(
            MagicMock(),
            path,
            info,
            results_to_notify=[],
            updated_domains=set(),
        )

        mock_delete_issue.assert_called_with(
            hass,
            DOMAIN,
            coordinator.get_withdrawn_issue_id("automation/author/test.yaml"),
        )


@pytest.mark.asyncio
async def test_coordinator_prune_stale_metadata_cleans_repair_issues(coordinator, hass):
    """Test that pruning stale metadata deletes orphaned repair issues."""
    coordinator._persisted_metadata = {
        "automation/deleted_bp.yaml": {"name": "Deleted"},
        "automation/kept_bp.yaml": {"name": "Kept"},
    }
    coordinator.data = {
        "/config/blueprints/automation/deleted_bp.yaml": {
            "relative_path": "automation/deleted_bp.yaml"
        },
        "/config/blueprints/automation/kept_bp.yaml": {"relative_path": "automation/kept_bp.yaml"},
    }

    with (
        patch(
            "custom_components.blueprints_updater.coordinator.get_blueprint_relative_path",
            side_effect=lambda h, p: "automation/kept_bp.yaml" if "kept_bp" in p else None,
        ),
        patch.object(
            coordinator,
            "_filter_existing_metadata",
            return_value={"automation/kept_bp.yaml": {"name": "Kept"}},
        ),
        patch.object(coordinator, "_async_save_metadata", new_callable=AsyncMock),
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete_issue,
    ):
        await coordinator._async_prune_stale_metadata(
            {"/config/blueprints/automation/kept_bp.yaml"}
        )

        mock_delete_issue.assert_called_with(
            hass,
            DOMAIN,
            coordinator.get_withdrawn_issue_id("automation/deleted_bp.yaml"),
        )


def test_blueprint_file_store_remove_blueprint_and_backups(tmp_path, caplog):
    """Test BlueprintFileStore.remove_blueprint_and_backups removes file and backups."""
    bp_file = tmp_path / "my_bp.yaml"
    bp_file.write_text("content", encoding="utf-8")
    bak1 = tmp_path / "my_bp.yaml.bak.1"
    bak1.write_text("bak 1", encoding="utf-8")
    bak2 = tmp_path / "my_bp.yaml.bak.2"
    bak2.write_text("bak 2", encoding="utf-8")
    other = tmp_path / "other.yaml"
    other.write_text("other", encoding="utf-8")

    BlueprintFileStore.remove_blueprint_and_backups(str(bp_file))
    assert not bp_file.exists()
    assert not bak1.exists()
    assert not bak2.exists()
    assert other.exists()

    # Test removing non-existent path doesn't fail
    BlueprintFileStore.remove_blueprint_and_backups(str(tmp_path / "nonexistent" / "bp.yaml"))


def test_get_coordinator_for_flow_resolution(hass, coordinator):
    """Test BlueprintUpdateCoordinator.get_coordinator_for_flow helper resolution."""
    # When hass.data is empty
    hass.data = {}
    assert BlueprintUpdateCoordinator.get_coordinator_for_flow(hass) is None

    # When coordinators is empty dict
    hass.data = {DOMAIN: {"coordinators": {}}}
    assert BlueprintUpdateCoordinator.get_coordinator_for_flow(hass) is None

    # When single coordinator exists
    entry_id = coordinator.config_entry.entry_id
    hass.data = {DOMAIN: {"coordinators": {entry_id: coordinator}}}
    assert BlueprintUpdateCoordinator.get_coordinator_for_flow(hass) is coordinator
    assert BlueprintUpdateCoordinator.get_coordinator_for_flow(hass, entry_id) is coordinator
    assert BlueprintUpdateCoordinator.get_coordinator_for_flow(hass, "unknown") is None

    # When multiple coordinators exist
    other_coord = MagicMock(spec=BlueprintUpdateCoordinator)
    hass.data = {DOMAIN: {"coordinators": {entry_id: coordinator, "entry_2": other_coord}}}
    assert BlueprintUpdateCoordinator.get_coordinator_for_flow(hass) is None
    assert BlueprintUpdateCoordinator.get_coordinator_for_flow(hass, entry_id) is coordinator
    assert BlueprintUpdateCoordinator.get_coordinator_for_flow(hass, "entry_2") is other_coord

    # When coordinators contain non-coordinator instance
    hass.data = {DOMAIN: {"coordinators": {entry_id: "not_a_coordinator"}}}
    assert BlueprintUpdateCoordinator.get_coordinator_for_flow(hass) is None
    assert BlueprintUpdateCoordinator.get_coordinator_for_flow(hass, entry_id) is None


def test_coordinator_create_issue_unresolvable_relative_path(coordinator, hass):
    """Test _async_create_withdrawn_issue returns safely when relative path cannot be resolved."""
    with (
        patch(
            "custom_components.blueprints_updater.coordinator.get_blueprint_relative_path",
            return_value=None,
        ),
        patch("homeassistant.helpers.issue_registry.async_create_issue") as mock_create,
    ):
        coordinator._async_create_withdrawn_issue("/config/unknown.yaml", {})
        mock_create.assert_not_called()


def test_coordinator_create_and_delete_issue_domain_normalization(coordinator, hass):
    """Test create and delete issue generate matching IDs with normalized domain."""
    path = "/config/blueprints/automation/author/test.yaml"
    info = {
        "name": "Test Blueprint",
        "relative_path": "automation/author/test.yaml",
        "source_url": "https://example.com/test.yaml",
        "domain": "automation",
    }
    coordinator.data = {path: info.copy()}
    created_issue_id = None
    deleted_issue_id = None

    def capture_create(*args, **kwargs):
        nonlocal created_issue_id
        created_issue_id = kwargs.get("issue_id")

    def capture_delete(*args, **kwargs):
        nonlocal deleted_issue_id
        deleted_issue_id = args[2] if len(args) > 2 else kwargs.get("issue_id")

    with (
        patch(
            "homeassistant.helpers.issue_registry.async_create_issue",
            side_effect=capture_create,
        ),
        patch(
            "homeassistant.helpers.issue_registry.async_delete_issue",
            side_effect=capture_delete,
        ),
    ):
        coordinator._async_create_withdrawn_issue(path, info, status_code=404)
        coordinator._async_delete_withdrawn_issue(path)

    assert created_issue_id is not None
    assert created_issue_id == deleted_issue_id


@pytest.mark.asyncio
async def test_change_url_with_git_diff_preview(mock_repair_flow):
    """Test change_url generates git diff and includes formatted preview in confirm_risks."""
    content = "blueprint:\n  name: Updated Blueprint\n"
    canonical_url = "https://canonical.url/test.yaml"
    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock(
        return_value=(content, canonical_url, "author", "name", None)
    )
    mock_repair_flow.coordinator._detect_risks_for_update = AsyncMock(
        return_value=[{"type": "new_mandatory", "args": {"input": "delay"}}]
    )
    mock_repair_flow.coordinator.async_summarize_risks = AsyncMock(
        return_value="New mandatory input delay"
    )
    mock_repair_flow.coordinator.async_translate = AsyncMock(return_value="Code Changes (Git Diff)")

    diff_content = "--- local\n+++ remote\n@@ -1,2 +1,2 @@\n-old\n+new\n"

    with (
        patch.object(
            BlueprintFileStore,
            "read_revision_snapshot",
            return_value=(
                "blueprint:\n  name: Old\n",
                FileRevisionPrecondition.existing(
                    hashlib.sha256(b"blueprint:\n  name: Old\n").hexdigest()
                ),
            ),
        ),
        patch(
            "custom_components.blueprints_updater.repairs.diff_blueprint_texts",
            return_value=diff_content,
        ) as mock_diff,
    ):
        result = await mock_repair_flow.async_step_change_url(
            {"url": "https://valid.url/test.yaml"}
        )

        assert result.get("type") == data_entry_flow.FlowResultType.FORM
        assert result.get("step_id") == "confirm_risks"
        mock_diff.assert_called_once_with(
            "blueprint:\n  name: Old\n",
            mock_repair_flow.path,
            content,
            "https://valid.url/test.yaml",
        )
        assert mock_repair_flow._pending_diff == diff_content

        placeholders = result.get("description_placeholders", {})
        assert "risk_report" in placeholders
        risk_report = placeholders["risk_report"]
        assert "<details>" in risk_report
        assert "<summary>Code Changes (Git Diff)</summary>" in risk_report
        assert "```diff" in risk_report
        assert "+new" in risk_report


@pytest.mark.asyncio
async def test_change_url_with_usage_warning_and_safety_in_preview(mock_repair_flow):
    """Test change_url includes usage warning and safety messages in repair preview."""
    content = "blueprint:\n  name: Updated Blueprint\n"
    canonical_url = "https://canonical.url/test.yaml"
    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock(
        return_value=(content, canonical_url, "author", "name", None)
    )
    mock_repair_flow.coordinator._detect_risks_for_update = AsyncMock(
        return_value=[{"type": "new_mandatory", "args": {"input": "delay"}}]
    )
    mock_repair_flow.coordinator.async_summarize_risks = AsyncMock(
        return_value="New mandatory input delay"
    )

    async def _mock_translate(key: str, **kwargs: object) -> str:
        """Mock translation handler for repair preview strings."""
        if key == "usage_warning":
            cnt = kwargs.get("count")
            dom = kwargs.get("domain")
            url = kwargs.get("usage_url")
            return f"Warning: affects {cnt} {dom}(s) at {url}"
        if key == "update_safety_message":
            return "Safety Tip: enable backups"
        if key == "backup_automatic_notice":
            return "Safety Note: automatic backup will be created"
        if key == "breaking_risks_title":
            return "[WARNING] POTENTIAL BREAKING CHANGES"
        return f"[{key}]"

    mock_repair_flow.coordinator.async_translate = AsyncMock(side_effect=_mock_translate)

    with (
        patch(
            "custom_components.blueprints_updater.coordinator.get_blueprint_usage_entities",
            return_value=["automation.motion_sensor_light", "automation.hallway_light"],
        ),
        patch.object(
            BlueprintFileStore,
            "read_revision_snapshot",
            return_value=(
                "blueprint:\n  name: Old\n",
                FileRevisionPrecondition.existing(
                    hashlib.sha256(b"blueprint:\n  name: Old\n").hexdigest()
                ),
            ),
        ),
        patch(
            "custom_components.blueprints_updater.repairs.diff_blueprint_texts",
            return_value="",
        ),
    ):
        result = await mock_repair_flow.async_step_change_url(
            {"url": "https://valid.url/test.yaml"}
        )

        assert result.get("type") == data_entry_flow.FlowResultType.FORM
        assert result.get("step_id") == "confirm_risks"

        placeholders = result.get("description_placeholders", {})
        risk_report = placeholders.get("risk_report", "")
        expected_url_warning = (
            "Warning: affects 2 automation(s) at "
            "/config/automation/dashboard?blueprint=test%2Fblueprint.yaml"
        )
        assert expected_url_warning in risk_report
        assert "[WARNING] POTENTIAL BREAKING CHANGES" in risk_report
        assert "New mandatory input delay" in risk_report
        assert "Safety Tip: enable backups" not in risk_report
        assert "Safety Note: automatic backup will be created" in risk_report


@pytest.mark.asyncio
async def test_change_url_git_diff_generation_error_handled(mock_repair_flow):
    """Test change_url handles diff generation errors gracefully without breaking flow."""
    content = "blueprint:\n  name: Updated Blueprint\n"
    canonical_url = "https://canonical.url/test.yaml"
    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock(
        return_value=(content, canonical_url, "author", "name", None)
    )
    mock_repair_flow.coordinator._detect_risks_for_update = AsyncMock(
        return_value=[{"type": "system_error"}]
    )
    mock_repair_flow.coordinator.async_summarize_risks = AsyncMock(return_value="System error")

    with (
        patch.object(
            BlueprintFileStore,
            "read_revision_snapshot",
            return_value=(
                "blueprint:\n  name: Old\n",
                FileRevisionPrecondition.existing(
                    hashlib.sha256(b"blueprint:\n  name: Old\n").hexdigest()
                ),
            ),
        ),
        patch(
            "custom_components.blueprints_updater.repairs.diff_blueprint_texts",
            side_effect=OSError("Disk read failure"),
        ),
    ):
        result = await mock_repair_flow.async_step_change_url(
            {"url": "https://valid.url/test.yaml"}
        )

        assert result.get("type") == data_entry_flow.FlowResultType.FORM
        assert result.get("step_id") == "confirm_risks"
        placeholders = result.get("description_placeholders", {})
        assert "risk_report" in placeholders


def test_format_diff_preview_formatting_and_fences():
    """Test format_diff_block handles various diff inputs and backtick fencing."""
    # None and empty strings return empty string
    assert format_diff_block(None, "Diff Title") == ""
    assert format_diff_block("", "Diff Title") == ""
    assert format_diff_block("   \n\t  ", "Diff Title") == ""

    # Standard diff
    formatted = format_diff_block("--- a\n+++ b\n", "Diff Title")
    assert "<summary>Diff Title</summary>" in formatted
    assert "```diff\n--- a\n+++ b\n```" in formatted

    # Diff containing backticks triggers adaptive fencing
    diff_with_backticks = "--- a\n+++ b\n+```\n+code block\n+```\n"
    formatted_fences = format_diff_block(diff_with_backticks, "Diff Title")
    assert "````diff" in formatted_fences
    assert "````\n</details>" in formatted_fences


@pytest.mark.asyncio
async def test_change_url_local_revision_changed_before_proceed_rejected(
    mock_repair_flow, tmp_path
):
    """Test changing local file revision after preview causes PROCEED to reject stale content."""
    bp_file = tmp_path / "blueprint.yaml"
    initial_content = "blueprint:\n  name: Initial Version\n"
    bp_file.write_text(initial_content, encoding="utf-8")

    mock_repair_flow.path = str(bp_file)
    original_source_url = "https://original.source/test.yaml"
    mock_repair_flow.coordinator.data = {mock_repair_flow.path: {"source_url": original_source_url}}
    remote_content = "blueprint:\n  name: Updated Remote Blueprint\n"
    canonical_url = "https://canonical.url/test.yaml"

    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock(
        return_value=(remote_content, canonical_url, "author", "name", None)
    )
    mock_repair_flow.coordinator._detect_risks_for_update = AsyncMock(return_value=[])

    # Step 1: change_url captures precondition of initial file
    result = await mock_repair_flow.async_step_change_url({"url": "https://valid.url/test.yaml"})
    assert result.get("type") == data_entry_flow.FlowResultType.FORM
    assert result.get("step_id") == "confirm_risks"
    assert mock_repair_flow._pending_precondition is not None
    assert mock_repair_flow._pending_precondition.content_hash == BlueprintFileStore._hash_file(
        str(bp_file)
    )

    # Concurrently modify the local blueprint file on disk before user proceeds
    concurrent_content = "blueprint:\n  name: Concurrently Modified Local\n"
    bp_file.write_text(concurrent_content, encoding="utf-8")

    # Step 2: User proceeds; the stale precondition aborts as file_changed
    with patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete:
        result2 = await mock_repair_flow.async_step_confirm_risks(
            await _risk_submission(mock_repair_flow)
        )
    assert result2.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result2.get("reason") == "file_changed"

    # Issue was NOT deleted and file was NOT overwritten with remote content
    mock_delete.assert_not_called()
    assert bp_file.read_text(encoding="utf-8") == concurrent_content
    assert (
        mock_repair_flow.coordinator.data[mock_repair_flow.path]["source_url"]
        == original_source_url
    )


@pytest.mark.asyncio
async def test_change_url_file_modified_during_diff_rejected(mock_repair_flow, tmp_path):
    """Test concurrent local file change during diff generation causes PROCEED rejection."""
    bp_file = tmp_path / "blueprint.yaml"
    initial_content = "blueprint:\n  name: Initial Version\n"
    bp_file.write_text(initial_content, encoding="utf-8")

    mock_repair_flow.path = str(bp_file)
    initial_hash = BlueprintFileStore._hash_file(str(bp_file))
    original_source_url = "https://original.source/test.yaml"
    mock_repair_flow.coordinator.data = {mock_repair_flow.path: {"source_url": original_source_url}}
    remote_content = (
        "blueprint:\n  name: Updated Remote Blueprint\n  input:\n    mode:\n      name: Mode\n"
    )
    canonical_url = "https://canonical.url/test.yaml"

    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock(
        return_value=(remote_content, canonical_url, "author", "name", None)
    )
    # Real risk detection runs against the captured snapshot: the live
    # file gains a mandatory ``mode`` input during diff generation, so
    # only snapshot-bound detection flags it as new in the remote.

    concurrent_content = (
        "blueprint:\n  name: Concurrently Modified During Diff\n"
        "  input:\n    mode:\n      name: Mode\n"
    )

    def _diff_with_concurrent_mutation(
        local_text: str, local_path: str, remote_text: str, source_url: str
    ) -> str:
        """Diff the snapshot bytes, then mutate the file on disk concurrently."""
        diff = diff_blueprint_texts(local_text, local_path, remote_text, source_url)
        bp_file.write_text(concurrent_content, encoding="utf-8")
        return diff

    real_snapshot = BlueprintFileStore.read_revision_snapshot

    def _snapshot_with_concurrent_mutation(snapshot_path, allow_missing):
        """Return the captured snapshot, mutating the file right after capture."""
        snapshot = real_snapshot(snapshot_path, allow_missing)
        bp_file.write_text(concurrent_content, encoding="utf-8")
        return snapshot

    mock_coordinator = mock_repair_flow.coordinator
    mock_coordinator.async_reconcile_reload_services = AsyncMock()
    with (
        patch.object(
            BlueprintFileStore,
            "read_revision_snapshot",
            side_effect=_snapshot_with_concurrent_mutation,
        ),
        patch(
            "custom_components.blueprints_updater.repairs.diff_blueprint_texts",
            side_effect=_diff_with_concurrent_mutation,
        ),
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete,
    ):
        result = await mock_repair_flow.async_step_change_url(
            {"url": "https://valid.url/test.yaml"}
        )

        # The diff is bound to the snapshot bytes: the precondition still
        # hashes the reviewed (initial) revision, not the mutated file.
        assert result.get("type") == data_entry_flow.FlowResultType.FORM
        assert result.get("step_id") == "confirm_risks"
        report = result["description_placeholders"]["risk_report"]
        assert "-  name: Initial Version" in report
        assert "Concurrently Modified During Diff" not in report
        assert mock_repair_flow._pending_precondition is not None
        assert mock_repair_flow._pending_precondition.content_hash == initial_hash
        assert mock_repair_flow._pending_precondition.content_hash != BlueprintFileStore._hash_file(
            str(bp_file)
        )
        # The risk report is bound to the same snapshot: ``mode`` is new
        # relative to the reviewed revision even though the live file
        # gained it after capture.
        assert any(
            risk.get("type") == "new_mandatory" and risk.get("args", {}).get("input") == "mode"
            for risk in mock_repair_flow._detected_risks
        )

        # Proceeding applies the install CAS against that precondition and
        # aborts as file_changed without deleting the issue.
        result2 = await mock_repair_flow.async_step_confirm_risks(
            _form_choice(result, "risk_action")
        )

    assert result2.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result2.get("reason") == "file_changed"
    mock_delete.assert_not_called()
    assert bp_file.read_text(encoding="utf-8") == concurrent_content
    assert (
        mock_repair_flow.coordinator.data[mock_repair_flow.path]["source_url"]
        == original_source_url
    )


@pytest.mark.asyncio
async def test_change_url_capture_precondition_failure_aborts_flow(mock_repair_flow):
    """Test revision snapshot failure during change_url sets revision_capture_failed."""
    content = "blueprint:\n  name: Updated Blueprint\n"
    canonical_url = "https://canonical.url/test.yaml"
    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock(
        return_value=(content, canonical_url, "author", "name", None)
    )

    with patch.object(
        BlueprintFileStore,
        "read_revision_snapshot",
        side_effect=OSError("Symlink or unreadable file"),
    ):
        result = await mock_repair_flow.async_step_change_url(
            {"url": "https://valid.url/test.yaml"}
        )

        assert result.get("type") == data_entry_flow.FlowResultType.FORM
        assert result.get("step_id") == "change_url"
        assert result.get("errors") == {"url": "revision_capture_failed"}
        assert mock_repair_flow._pending_precondition is None


@pytest.mark.asyncio
async def test_confirm_risks_proceed_without_precondition_rejected(mock_repair_flow):
    """Test PROCEED without a valid captured precondition returns to change_url."""
    mock_repair_flow._pending_content = "blueprint:\n  name: New\n"
    mock_repair_flow._pending_canonical_url = "https://canonical.url/test.yaml"
    mock_repair_flow._pending_precondition = None

    with patch.object(mock_repair_flow.coordinator, "async_install_blueprint") as mock_install:
        result = await mock_repair_flow.async_step_confirm_risks(
            await _risk_submission(mock_repair_flow)
        )

        assert result.get("type") == data_entry_flow.FlowResultType.FORM
        assert result.get("step_id") == "change_url"
        assert result.get("errors") == {"url": "invalid_url"}
        mock_install.assert_not_called()


@pytest.mark.asyncio
async def test_change_url_persists_new_url_with_real_install(mock_repair_flow, tmp_path):
    """Real install+publish persists the approved URL and clears staged intent."""
    bp_file = tmp_path / "blueprints" / "automation" / "blueprint.yaml"
    bp_file.parent.mkdir(parents=True)
    mock_repair_flow.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    bp_file.write_text(
        "blueprint:\n  name: Old\n  source_url: https://old.example/test.yaml\n",
        encoding="utf-8",
    )
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow.coordinator.data = {
        str(bp_file): {
            "source_url": "https://old.example/test.yaml",
            "relative_path": "automation/blueprint.yaml",
            "domain": FunctionalDomain.AUTOMATION,
        }
    }
    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock(
        return_value=(
            "blueprint:\n  name: New\n  source_url: https://old.example/test.yaml\n",
            "https://new.example/test.yaml",
            "author",
            "name",
            None,
        )
    )
    mock_repair_flow.coordinator._detect_risks_for_update = AsyncMock(return_value=[])
    mock_repair_flow.coordinator.hass.services.has_service = MagicMock(return_value=False)
    saved_payloads: list[dict[str, object]] = []

    async def _capture_payload(payload):
        """Record every durable payload in order."""
        saved_payloads.append(copy.deepcopy(payload))

    mock_repair_flow.coordinator._store.async_save = AsyncMock(side_effect=_capture_payload)

    result = await mock_repair_flow.async_step_change_url({"url": "https://new.example/test.yaml"})
    assert result.get("step_id") == "confirm_risks"

    with (
        patch("homeassistant.helpers.issue_registry.async_delete_issue"),
        patch.object(mock_repair_flow.coordinator, "_fire_update_event") as fire_event,
    ):
        result2 = await mock_repair_flow.async_step_confirm_risks(
            _form_choice(result, "risk_action")
        )

    assert result2.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    installed = bp_file.read_text(encoding="utf-8")
    assert "https://new.example/test.yaml" in installed
    semantic_hash = hash_content(
        installed, "https://new.example/test.yaml", expected_domain=FunctionalDomain.AUTOMATION
    )
    assert mock_repair_flow.coordinator.data[str(bp_file)]["local_hash"] == semantic_hash
    fire_event.assert_called_once()
    assert fire_event.call_args.kwargs["new_hash"] == semantic_hash
    assert (
        mock_repair_flow.coordinator.data[str(bp_file)]["source_url"]
        == "https://new.example/test.yaml"
    )
    assert mock_repair_flow.coordinator._staged_sources == {}
    assert FunctionalDomain.AUTOMATION in mock_repair_flow.coordinator._pending_reloads
    final_payload = saved_payloads[-1]
    metadata = final_payload["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["automation/blueprint.yaml"]["source_url"] == "https://new.example/test.yaml"
    staged_payload = final_payload.get("staged_metadata") or {}
    assert isinstance(staged_payload, dict)
    assert "automation/blueprint.yaml" not in staged_payload
    coordinator = mock_repair_flow.coordinator
    fresh = BlueprintUpdateCoordinator(
        coordinator.hass, coordinator.config_entry, timedelta(hours=24)
    )
    fresh._store = MagicMock(async_load=AsyncMock(return_value=copy.deepcopy(final_payload)))
    await fresh.async_setup()
    fresh._start_background_refresh = MagicMock()
    rows = await fresh._async_update_data()
    assert rows[str(bp_file)]["source_url"] == "https://new.example/test.yaml"
    assert str(FunctionalDomain.AUTOMATION) in fresh._pending_reloads
    assert fresh._staged_sources == {}


@pytest.mark.asyncio
async def test_change_url_publish_save_failure_keeps_staged_entry(mock_repair_flow, hass, tmp_path):
    """A failed publish save keeps the staged entry and the old published URL."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text(
        "blueprint:\n  name: Old\n  source_url: https://old.example/test.yaml\n",
        encoding="utf-8",
    )
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow.coordinator.data = {
        str(bp_file): {
            "source_url": "https://old.example/test.yaml",
            "relative_path": "automation/blueprint.yaml",
            "domain": FunctionalDomain.AUTOMATION,
        }
    }
    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock(
        return_value=(
            "blueprint:\n  name: New\n  source_url: https://old.example/test.yaml\n",
            "https://new.example/test.yaml",
            "author",
            "name",
            None,
        )
    )
    mock_repair_flow.coordinator._detect_risks_for_update = AsyncMock(return_value=[])
    store = mock_repair_flow.coordinator._store
    real_save = store.async_save
    save_calls = 0

    async def _save_failing_second(payload):
        """Fail every save after the deferred-intent write."""
        nonlocal save_calls
        save_calls += 1
        if save_calls > 1:
            raise OSError("disk full")
        await real_save(payload)

    store.async_save = _save_failing_second

    result = await mock_repair_flow.async_step_change_url({"url": "https://new.example/test.yaml"})
    assert result.get("step_id") == "confirm_risks"

    result2 = await mock_repair_flow.async_step_confirm_risks(_form_choice(result, "risk_action"))

    assert result2.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result2.get("reason") == "finalize_failed"
    staged = mock_repair_flow.coordinator._staged_sources["automation/blueprint.yaml"]
    assert staged["source_url"] == "https://new.example/test.yaml"
    # The durable pre-commit pending reload survives the publication failure.
    assert FunctionalDomain.AUTOMATION in mock_repair_flow.coordinator._pending_reloads
    durable_details = mock_repair_flow.coordinator._durable_payload["pending_reload_details"]
    assert FunctionalDomain.AUTOMATION in durable_details
    assert (
        mock_repair_flow.coordinator.data[str(bp_file)]["source_url"]
        == "https://old.example/test.yaml"
    )

    # Restart leg: a fresh coordinator from the last accepted payload
    # recovers the staged intent and completes the approved switch.
    rel = "automation/blueprint.yaml"
    durable = copy.deepcopy(mock_repair_flow.coordinator._durable_payload)
    assert isinstance(durable, dict)
    fresh_entry = MagicMock()
    fresh_entry.entry_id = "test_entry"
    fresh_entry.options = MappingProxyType({})
    fresh_entry.data = {}
    fresh = BlueprintUpdateCoordinator(hass, fresh_entry, timedelta(hours=24))
    fresh._store.async_load = AsyncMock(return_value=durable)
    # The mocked Store is a shared singleton: restore a succeeding save
    # (the earlier disk-full failure was the simulated outage).
    fresh._store.async_save = AsyncMock(return_value=None)
    fresh._store.last_write_succeeded = True
    fresh.async_set_updated_data = MagicMock(side_effect=lambda data: setattr(fresh, "data", data))
    fresh.async_update_listeners = MagicMock()
    await fresh.async_setup()

    assert fresh._staged_sources[rel]["source_url"] == "https://new.example/test.yaml"
    assert str(FunctionalDomain.AUTOMATION) in fresh._pending_reloads
    staged_hash = fresh._staged_sources[rel]["local_file_hash"]
    assert isinstance(staged_hash, str)
    assert BlueprintFileStore._hash_file(str(bp_file)) == staged_hash

    # Scan reconciliation keeps the deferred intent hidden behind the
    # confirmed source until publication.
    info: dict[str, object] = {
        "relative_path": rel,
        "domain": FunctionalDomain.AUTOMATION,
        "source_url": "https://new.example/test.yaml",
        "local_file_hash": staged_hash,
        "local_hash": "lh",
    }
    prev: dict[str, object] = {
        "relative_path": rel,
        "domain": FunctionalDomain.AUTOMATION,
        "source_url": "https://old.example/test.yaml",
    }
    fresh.data = {str(bp_file): dict(prev)}
    handled = fresh._handle_source_url_change(str(bp_file), info, prev)
    assert handled["source_url"] == "https://old.example/test.yaml"
    assert rel in fresh._staged_sources

    recovered = WithdrawnBlueprintRepairFlow(
        fresh,
        "withdrawn_blueprint_12345",
        {
            "path": str(bp_file),
            "relative_path": rel,
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": "https://old.example/test.yaml",
        },
    )
    recovered.hass = hass
    fresh._is_safe_path = MagicMock(return_value=True)
    fresh._async_fetch_import_data = mock_repair_flow.coordinator._async_fetch_import_data
    fresh._detect_risks_for_update = AsyncMock(return_value=[])
    fresh.async_reconcile_reload_services = AsyncMock()
    fresh.async_request_refresh = AsyncMock()
    review = await recovered.async_step_change_url({"url": "https://new.example/test.yaml"})
    assert review.get("step_id") == "confirm_risks"
    with patch("homeassistant.helpers.issue_registry.async_delete_issue"):
        published = await recovered.async_step_confirm_risks(_form_choice(review, "risk_action"))
    assert published.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert fresh.data[str(bp_file)]["source_url"] == "https://new.example/test.yaml"
    assert rel not in fresh._staged_sources
    assert str(FunctionalDomain.AUTOMATION) in fresh._pending_reloads

    # A new review with an intervening edit still cannot finalize stale bytes.
    fresh._staged_sources[rel] = {
        "source_url": "https://new.example/test.yaml",
        "local_file_hash": staged_hash,
    }
    review = await recovered.async_step_change_url({"url": "https://new.example/test.yaml"})
    assert review.get("step_id") == "confirm_risks"
    edited = b"blueprint:\n  name: User Edit\n  source_url: https://new.example/test.yaml\n"
    bp_file.write_bytes(edited)
    rejected = await recovered.async_step_confirm_risks(_form_choice(review, "risk_action"))
    assert rejected.get("reason") == "file_changed"
    assert bp_file.read_bytes() == edited
    assert rel in fresh._staged_sources


@pytest.mark.asyncio
async def test_delete_file_changed_shows_message_and_requires_resubmission(
    mock_repair_flow, tmp_path
):
    """A changed file refreshes the form with file_changed and needs resubmission."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow.coordinator.hass.services.has_service = MagicMock(return_value=False)

    form = await mock_repair_flow.async_step_delete_blueprint(None)
    assert form.get("type") == data_entry_flow.FlowResultType.FORM

    old_submission = _form_choice(form, "confirm_delete_in_use")
    bp_file.write_text("blueprint:\n  name: Changed\n", encoding="utf-8")
    refreshed = await mock_repair_flow.async_step_delete_blueprint(old_submission)
    assert refreshed.get("type") == data_entry_flow.FlowResultType.FORM
    assert refreshed.get("errors") == {"base": "file_changed"}
    assert _form_choice(refreshed, "confirm_delete_in_use") != old_submission
    assert bp_file.exists()

    # Resubmitting the old form cannot authorize the newly displayed revision.
    stale = await mock_repair_flow.async_step_delete_blueprint(old_submission)
    assert stale.get("type") == data_entry_flow.FlowResultType.FORM
    assert stale.get("errors") == {"confirm_delete_in_use": "confirmation_required"}
    assert bp_file.exists()

    with patch("homeassistant.helpers.issue_registry.async_delete_issue"):
        deleted = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(stale, "confirm_delete_in_use")
        )
    assert deleted.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert not bp_file.exists()


async def test_overlapping_delete_captures_keep_revision_and_bytes_together(mock_repair_flow):
    """A later missing review cannot retain rollback bytes from an overlapping read."""
    first = asyncio.Event()
    second = asyncio.Event()

    async def capture(*_args):
        """Wait for both reads before publishing the existing revision first."""
        if not first.is_set():
            first.set()
            await second.wait()
            return b"reviewed", FileRevisionPrecondition.existing("revision")
        second.set()
        await asyncio.sleep(0)
        return b"", FileRevisionPrecondition.missing()

    mock_repair_flow.hass.async_add_executor_job = capture
    await asyncio.gather(
        mock_repair_flow._async_capture_delete_precondition(),
        mock_repair_flow._async_capture_delete_precondition(),
    )
    assert mock_repair_flow._delete_precondition == FileRevisionPrecondition.missing()
    assert mock_repair_flow._delete_reviewed_bytes is None


@pytest.mark.asyncio
async def test_delete_rerender_freezes_reviewed_revision(mock_repair_flow, tmp_path):
    """A re-render cannot silently rebind an earlier form to newer bytes."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: A\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow.coordinator.hass.services.has_service = MagicMock(return_value=False)

    form = await mock_repair_flow.async_step_delete_blueprint(None)
    assert form.get("type") == data_entry_flow.FlowResultType.FORM
    old_submission = _form_choice(form, "confirm_delete_in_use")
    bp_file.write_text("blueprint:\n  name: B\n", encoding="utf-8")
    rerendered = await mock_repair_flow.async_step_delete_blueprint(None)
    assert rerendered.get("type") == data_entry_flow.FlowResultType.FORM
    assert _form_choice(rerendered, "confirm_delete_in_use") == old_submission

    with patch("homeassistant.helpers.issue_registry.async_delete_issue"):
        stale = await mock_repair_flow.async_step_delete_blueprint(old_submission)
        assert stale.get("type") == data_entry_flow.FlowResultType.FORM
        assert (stale.get("errors") or {}).get("base") == "file_changed"
        assert bp_file.read_text(encoding="utf-8") == "blueprint:\n  name: B\n"
        stale_again = await mock_repair_flow.async_step_delete_blueprint(old_submission)
        assert stale_again.get("type") == data_entry_flow.FlowResultType.FORM
        assert stale_again.get("errors") == {"confirm_delete_in_use": "confirmation_required"}
        assert bp_file.read_text(encoding="utf-8") == "blueprint:\n  name: B\n"
        deleted = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )
    assert deleted.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert not bp_file.exists()


@pytest.mark.asyncio
async def test_delete_recovery_recheck_after_recreate_reports_preserved(mock_repair_flow, tmp_path):
    """A file recreated during the failing recovery save is not 'deleted'."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"

    existence_at_save = []

    async def record_then_recreate(*_args, **_kwargs):
        """Recreate the blueprint, then fail the recovery save."""
        existence_at_save.append(bp_file.exists())
        if len(existence_at_save) == 1:
            return
        if len(existence_at_save) == 2:
            bp_file.write_bytes(b"blueprint:\n  name: Recreated\n")
        raise OSError("disk full")

    mock_repair_flow.coordinator.async_record_pending_reload = AsyncMock(
        side_effect=record_then_recreate
    )
    form = await mock_repair_flow.async_step_delete_blueprint(None)
    assert form.get("type") == data_entry_flow.FlowResultType.FORM

    with patch("homeassistant.helpers.issue_registry.async_delete_issue"):
        result = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )
    assert result.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result.get("reason") == "delete_recovery_failed_preserved"
    assert existence_at_save == [True, False, True]
    assert bp_file.read_bytes() == b"blueprint:\n  name: Recreated\n"


@pytest.mark.asyncio
async def test_delete_guard_held_through_reconcile(mock_repair_flow, tmp_path):
    """The in-progress guard spans reload reconciliation and refresh."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    held: list[bool] = []

    async def reconcile_spy(*_args, **_kwargs):
        """Record the guard state during reconciliation."""
        held.append(mock_repair_flow._delete_in_progress)

    mock_repair_flow.coordinator.async_reconcile_reload_services = AsyncMock(
        side_effect=reconcile_spy
    )
    mock_repair_flow.coordinator.async_request_refresh = AsyncMock(side_effect=reconcile_spy)
    form = await mock_repair_flow.async_step_delete_blueprint(None)
    assert form.get("type") == data_entry_flow.FlowResultType.FORM

    with patch("homeassistant.helpers.issue_registry.async_delete_issue"):
        result = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )
    assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert held == [True, True]
    assert mock_repair_flow._delete_in_progress is False


@pytest.mark.asyncio
async def test_delete_usage_unknown_at_recheck_blocks(mock_repair_flow, tmp_path):
    """Usage becoming unknown at the locked recheck blocks deletion."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    calls = 0

    def usage(*_args):
        """Known-empty at preview/submit lookups; unknown at the locked recheck."""
        nonlocal calls
        calls += 1
        return [] if calls <= 2 else None

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            side_effect=usage,
        ),
        patch.object(BlueprintFileStore, "remove_blueprint_and_backups") as mock_remove,
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        assert form.get("type") == data_entry_flow.FlowResultType.FORM
        refreshed = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )
    # The locked recheck (call 3) ran and blocked before any removal.
    assert calls >= 3
    mock_remove.assert_not_called()
    assert refreshed.get("errors") == {"base": "usage_discovery_failed"}
    assert bp_file.exists()


@pytest.mark.asyncio
async def test_delete_recovery_save_failure_aborts(mock_repair_flow, hass, tmp_path):
    """Failing to persist reload recovery before removal aborts preserved."""
    hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    bp_file = tmp_path / "blueprints" / "automation" / "blueprint.yaml"
    bp_file.parent.mkdir(parents=True)
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    form = await mock_repair_flow.async_step_delete_blueprint(None)
    assert form.get("type") == data_entry_flow.FlowResultType.FORM

    with (
        patch.object(
            mock_repair_flow.coordinator._store,
            "async_save",
            side_effect=[OSError("disk full"), None],
        ),
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete,
    ):
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
    assert result.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result.get("reason") == "delete_recovery_failed_preserved"
    assert not mock_repair_flow.coordinator._pending_reloads
    assert not mock_repair_flow.coordinator._durable_payload["pending_reload_domains"]
    assert bp_file.exists()
    mock_delete.assert_not_called()

    # Reopen via registry data + fix-flow factory, writes restored.
    mock_repair_flow.coordinator.async_record_pending_reload = AsyncMock()
    coordinator_obj = mock_repair_flow.coordinator
    coordinator_obj.config_entry.entry_id = "test_entry"
    hass.data = {DOMAIN: {"coordinators": {"test_entry": coordinator_obj}}}
    registry_store: dict[tuple[str, str], dict[str, object]] = {
        (DOMAIN, "withdrawn_blueprint_12345"): {
            "path": str(bp_file),
            "relative_path": "automation/blueprint.yaml",
            "domain": FunctionalDomain.AUTOMATION.value,
            "name": "Test",
            "source_url": "https://example.com/bp.yaml",
            "config_entry_id": "test_entry",
        }
    }
    fresh_flow = await async_create_fix_flow(
        hass,
        "withdrawn_blueprint_12345",
        registry_store[(DOMAIN, "withdrawn_blueprint_12345")],
    )
    fresh_flow.hass = hass
    assert isinstance(fresh_flow, WithdrawnBlueprintRepairFlow)
    assert fresh_flow.path == str(bp_file)
    form2 = await fresh_flow.async_step_delete_blueprint(None)
    assert form2.get("type") == data_entry_flow.FlowResultType.FORM
    with patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete2:
        result2 = await fresh_flow.async_step_delete_blueprint(
            _form_choice(form2, "confirm_delete_in_use")
        )
    assert result2.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    mock_delete2.assert_called_once()
    mock_repair_flow.coordinator.async_record_pending_reload.assert_awaited()

    # Restart independently from the failed intent save, before any unlink.
    restart_root = tmp_path / "restart"
    hass.config.path.side_effect = lambda *parts: str(restart_root.joinpath(*parts))
    restarted_file = restart_root / "blueprints" / "automation" / "blueprint.yaml"
    restarted_file.parent.mkdir(parents=True)
    restarted_file.write_text(
        "blueprint:\n  name: Test\n  domain: automation\n  source_url: https://example.com/bp.yaml\n",
        encoding="utf-8",
    )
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
    fresh_coordinator._store.async_load = AsyncMock(
        return_value={
            "metadata": {
                "automation/blueprint.yaml": {"source_url": "https://example.com/bp.yaml"}
            },
            "pending_reload_domains": [],
        }
    )
    hass.data = {DOMAIN: {"coordinators": {"test_entry": fresh_coordinator}}}
    # Seed the issue in the registry object the restarted coordinator reads.
    issue_data = {
        **registry_store[(DOMAIN, "withdrawn_blueprint_12345")],
        "path": str(restarted_file),
    }
    issue_id = fresh_coordinator.get_withdrawn_issue_id("automation/blueprint.yaml")
    registry = SimpleNamespace(issues={(DOMAIN, issue_id): SimpleNamespace(data=issue_data)})
    with (
        patch(
            "custom_components.blueprints_updater.coordinator.ir.async_get", return_value=registry
        ),
        patch(
            "homeassistant.helpers.issue_registry.async_delete_issue",
            side_effect=lambda _, domain, key: registry.issues.pop((domain, key), None),
        ),
    ):
        await fresh_coordinator.async_setup()
        fresh_coordinator._start_background_refresh = MagicMock()
        rows = await fresh_coordinator._async_update_data()
        assert str(restarted_file) in rows
        assert (DOMAIN, issue_id) in registry.issues

    restarted_flow = await async_create_fix_flow(
        hass,
        issue_id,
        registry.issues[(DOMAIN, issue_id)].data,
    )
    restarted_flow.hass = hass
    assert isinstance(restarted_flow, WithdrawnBlueprintRepairFlow)
    assert restarted_flow.coordinator is fresh_coordinator
    form3 = await restarted_flow.async_step_delete_blueprint(None)
    assert form3.get("type") == data_entry_flow.FlowResultType.FORM
    with patch("homeassistant.helpers.issue_registry.async_delete_issue"):
        result3 = await restarted_flow.async_step_delete_blueprint(
            _form_choice(form3, "confirm_delete_in_use")
        )
    assert result3.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert not restarted_file.exists()
    durable_payload = fresh_coordinator._durable_payload
    assert isinstance(durable_payload, dict)
    pending_details = durable_payload["pending_reload_details"]
    assert isinstance(pending_details, dict)
    automation_details = pending_details["automation"]
    assert isinstance(automation_details, dict)
    assert automation_details["paths"] == ["automation/blueprint.yaml"]


@pytest.mark.asyncio
@pytest.mark.parametrize("external_edit", [None, b"\xff"])
async def test_change_url_publish_mismatch_aborts_file_changed(
    mock_repair_flow, tmp_path, external_edit
):
    """A publish-time mismatch aborts as file_changed and keeps staged intent."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text(
        "blueprint:\n  name: Old\n  source_url: https://old.example/test.yaml\n",
        encoding="utf-8",
    )
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow.coordinator.data = {
        str(bp_file): {
            "source_url": "https://old.example/test.yaml",
            "relative_path": "automation/blueprint.yaml",
            "domain": FunctionalDomain.AUTOMATION,
        }
    }
    mock_repair_flow._pending_precondition = BlueprintFileStore.capture_precondition(str(bp_file))

    async def reject_publication(*_args, **_kwargs):
        """An external edit can make the declaration unreadable before cleanup."""
        if external_edit is not None:
            await mock_repair_flow.hass.async_add_executor_job(bp_file.write_bytes, external_edit)
        raise FileRevisionMismatchError("changed")

    mock_repair_flow.coordinator.async_publish_verified_blueprint_install = reject_publication
    mock_repair_flow.coordinator.hass.services.has_service = MagicMock(return_value=False)

    result = await mock_repair_flow._async_apply_new_url(
        "blueprint:\n  name: New\n  source_url: https://old.example/test.yaml\n",
        "https://new.example/test.yaml",
    )

    assert result.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result.get("reason") == "file_changed"
    assert (
        mock_repair_flow.coordinator._staged_sources["automation/blueprint.yaml"]["source_url"]
        == "https://new.example/test.yaml"
    )


@pytest.mark.parametrize("file_appears", [False, True])
async def test_change_url_reviews_missing_file_as_addition(
    mock_repair_flow, tmp_path, file_appears
):
    """Review an addition, then only commit if the target is still absent."""
    bp_file = tmp_path / "blueprint.yaml"
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    content = "blueprint:\n  name: Replacement\n  domain: automation\ntriggers: []\nactions: []\n"
    url = "https://example.com/replacement.yaml"
    coordinator = mock_repair_flow.coordinator
    coordinator._async_fetch_import_data = AsyncMock(
        return_value=(content, url, "author", "name", None)
    )
    coordinator._detect_risks_for_update = AsyncMock(return_value=[])
    coordinator.hass.services.has_service = MagicMock(return_value=False)

    review = await mock_repair_flow.async_step_change_url({"url": url})
    assert review.get("step_id") == "confirm_risks"
    assert mock_repair_flow._pending_precondition == FileRevisionPrecondition.missing()
    assert "+  name: Replacement" in (mock_repair_flow._pending_diff or "")
    if file_appears:
        bp_file.write_text("external edit\n", encoding="utf-8")

    with patch("homeassistant.helpers.issue_registry.async_delete_issue") as delete_issue:
        result = await mock_repair_flow.async_step_confirm_risks(
            _form_choice(review, "risk_action")
        )

    if file_appears:
        assert result.get("reason") == "file_changed"
        assert bp_file.read_text(encoding="utf-8") == "external edit\n"
        delete_issue.assert_not_called()
    else:
        assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
        assert "name: Replacement" in bp_file.read_text(encoding="utf-8")
        delete_issue.assert_called_once()


@pytest.mark.asyncio
async def test_change_url_install_failure_aborts_patch_failed(mock_repair_flow, tmp_path):
    """A pre-commit install failure aborts as patch_failed."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow._pending_precondition = BlueprintFileStore.capture_precondition(str(bp_file))
    mock_repair_flow.coordinator.async_install_blueprint = AsyncMock(
        side_effect=HomeAssistantError("boom")
    )
    result = await mock_repair_flow._async_apply_new_url(
        "blueprint:\n  name: New\n", "https://new.example/test.yaml"
    )
    assert result.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result.get("reason") == "patch_failed"


@pytest.mark.asyncio
async def test_delete_refresh_failure_still_creates_entry(mock_repair_flow, tmp_path):
    """A refresh failure after deletion does not resurrect the deleted file."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow.coordinator.hass.services.has_service = MagicMock(return_value=False)
    mock_repair_flow.coordinator.async_request_refresh = AsyncMock(
        side_effect=RuntimeError("refresh boom")
    )
    form = await mock_repair_flow.async_step_delete_blueprint(None)
    assert form.get("type") == data_entry_flow.FlowResultType.FORM
    with patch("homeassistant.helpers.issue_registry.async_delete_issue"):
        result = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )
    assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert not bp_file.exists()
    mock_repair_flow.coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_usage_changed_at_recheck_refreshes_form(mock_repair_flow, tmp_path):
    """Usage appearing at the locked recheck refreshes the form unconfirmed."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "bp.yaml"
    mock_repair_flow.coordinator.hass.services.has_service = MagicMock(return_value=False)
    calls = 0

    def usage(*_args):
        """Empty at preview and submission; present at the locked recheck."""
        nonlocal calls
        calls += 1
        return [] if calls <= 2 else ["automation.late"]

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            side_effect=usage,
        ),
        patch("homeassistant.helpers.issue_registry.async_delete_issue"),
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        assert form.get("type") == data_entry_flow.FlowResultType.FORM
        # Public step: consent covers usage seen at submission (none), so
        # the late consumer at the locked recheck refreshes the form.
        refreshed = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )
        assert refreshed.get("type") == data_entry_flow.FlowResultType.FORM
        placeholders = refreshed.get("description_placeholders", {})
        assert placeholders.get("usage_count") == "1"
        assert placeholders.get("entities") == "automation.late"
        assert bp_file.exists()
        # Confirming again (now with the consumer visible at submission)
        # deletes the unchanged file.
        result2 = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )
    assert result2.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert not bp_file.exists()


@pytest.mark.asyncio
async def test_delete_replaced_consumer_at_recheck_refreshes_form(mock_repair_flow, tmp_path):
    """Replacing automation.a with automation.b before the recheck blocks deletion."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "bp.yaml"
    mock_repair_flow.coordinator.hass.services.has_service = MagicMock(return_value=False)
    calls = 0

    def usage(*_args):
        """Automation.a at preview/submission, automation.b at the locked recheck."""
        nonlocal calls
        calls += 1
        return ["automation.a"] if calls <= 2 else ["automation.b"]

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            side_effect=usage,
        ),
        patch("homeassistant.helpers.issue_registry.async_delete_issue"),
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        assert form.get("type") == data_entry_flow.FlowResultType.FORM
        refreshed = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )
        assert refreshed.get("type") == data_entry_flow.FlowResultType.FORM
        placeholders = refreshed.get("description_placeholders", {})
        assert placeholders.get("entities") == "automation.b"
        assert bp_file.exists()
        # Confirming again with automation.b visible at submission deletes.
        result2 = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )
    assert result2.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert not bp_file.exists()


@pytest.mark.asyncio
async def test_delete_retries_missing_precondition_after_partial(mock_repair_flow, tmp_path):
    """Absent file with leftover backups retries with a missing precondition."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    backup = tmp_path / "blueprint.yaml.bak.1"
    backup.write_bytes(b"backup")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow.coordinator.hass.services.has_service = MagicMock(return_value=False)
    form = await mock_repair_flow.async_step_delete_blueprint(None)
    assert form.get("type") == data_entry_flow.FlowResultType.FORM
    from custom_components.blueprints_updater import file_store

    seen_preconditions: list[object] = []
    real_remove = BlueprintFileStore.remove_blueprint_and_backups
    real_sync = file_store._fsync_dir
    sync_failed = False

    def remove_side_effect(*_args, **_kwargs):
        """Record each revision precondition used by the real removal."""
        if sync_failed:
            assert backup.read_bytes() == b"backup"
        seen_preconditions.append((_args[1], _args[2]))
        return real_remove(*_args, **_kwargs)

    def fail_first_sync(directory):
        """Fail only after the active file is already absent."""
        nonlocal sync_failed
        if not sync_failed and not bp_file.exists():
            sync_failed = True
            raise OSError("directory sync failed after unlink")
        return real_sync(directory)

    with (
        patch.object(
            BlueprintFileStore,
            "remove_blueprint_and_backups",
            side_effect=remove_side_effect,
        ),
        patch.object(file_store, "_fsync_dir", side_effect=fail_first_sync),
        patch("homeassistant.helpers.issue_registry.async_delete_issue"),
    ):
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
    assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    # Partial call, absent-target retry, then the deferred backup cleanup.
    assert sync_failed
    assert not backup.exists()
    assert not BlueprintFileStore.find_backup_claims(str(bp_file))
    assert seen_preconditions[1:] == [
        (FileRevisionPrecondition.missing(), False),
        (FileRevisionPrecondition.missing(), True),
    ]


@pytest.mark.asyncio
async def test_delete_retries_backup_snapshot_scan(mock_repair_flow, tmp_path):
    """A failed backup snapshot scan is retried before cleanup and reload."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    backup_file = tmp_path / "blueprint.yaml.bak.1"
    backup_file.write_text("blueprint:\n  name: Backup\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow.coordinator.hass.services.has_service = MagicMock(return_value=False)
    mock_repair_flow.coordinator.async_record_pending_reload = AsyncMock()
    form = await mock_repair_flow.async_step_delete_blueprint(None)
    assert form.get("type") == data_entry_flow.FlowResultType.FORM
    real_find_backups = BlueprintFileStore._find_backup_files
    scan_calls = 0

    def failing_scan(*args, **kwargs):
        """Fail the first backup scan, then defer to the real scan."""
        nonlocal scan_calls
        scan_calls += 1
        if scan_calls == 1:
            raise OSError("scan unavailable")
        return real_find_backups(*args, **kwargs)

    with (
        patch.object(BlueprintFileStore, "_find_backup_files", side_effect=failing_scan),
        patch.object(
            mock_repair_flow.coordinator, "async_reconcile_reload_services", new_callable=AsyncMock
        ),
        patch("homeassistant.helpers.issue_registry.async_delete_issue"),
    ):
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )

    assert scan_calls == 3  # Failed snapshot, retried snapshot, cleanup scan.
    assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert not bp_file.exists()
    assert not backup_file.exists()
    record_mock = mock_repair_flow.coordinator.async_record_pending_reload
    assert [call.kwargs for call in record_mock.await_args_list] == [
        {"raise_errors": True, "deleting": None, "provisional": True},
        {"raise_errors": True, "deleting": True},
    ]
    assert all(
        call.args == (str(mock_repair_flow.domain), mock_repair_flow.relative_path)
        for call in record_mock.await_args_list
    )


@pytest.mark.asyncio
async def test_delete_late_consumer_restores_reviewed_blueprint(mock_repair_flow, tmp_path):
    """A consumer attaching during removal restores the reviewed bytes."""
    bp_file = tmp_path / "blueprint.yaml"
    reviewed = "blueprint:\n  name: Reviewed\n  domain: automation\n"
    bp_file.write_text(reviewed, encoding="utf-8")
    (tmp_path / "blueprint.yaml.bak.1").write_text(reviewed, encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    attached = {"value": False}

    def usage_lookup(*_args):
        """Report the late consumer only once the removal has run."""
        return ["automation.new"] if attached["value"] else []

    real_remove = BlueprintFileStore.remove_blueprint_and_backups

    def remove_and_attach(*args, **kwargs):
        """Run the real removal, attaching a consumer right after it."""
        result = real_remove(*args, **kwargs)
        attached["value"] = True
        return result

    with patch(
        "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
        side_effect=usage_lookup,
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        assert form.get("type") == data_entry_flow.FlowResultType.FORM
        with (
            patch.object(
                BlueprintFileStore,
                "remove_blueprint_and_backups",
                side_effect=remove_and_attach,
            ),
            patch.object(BlueprintFileStore, "_write_temp", side_effect=OSError("full")) as write,
            patch("homeassistant.helpers.issue_registry.async_delete_issue"),
        ):
            result = await mock_repair_flow.async_step_delete_blueprint(
                _delete_submission(mock_repair_flow)
            )
            # The reviewed bytes were restored for the fresh-consent form.
            write.assert_not_called()
            assert bp_file.read_text(encoding="utf-8") == reviewed
            # Backups survive the redisplay so cancelling there keeps history.
            assert (tmp_path / "blueprint.yaml.bak.1").exists()
            assert str(mock_repair_flow.domain) in mock_repair_flow.coordinator._pending_reloads
            # Fresh consent on the redisplayed form (new consumer listed).
            result2 = await mock_repair_flow.async_step_delete_blueprint(
                _delete_submission(mock_repair_flow)
            )

    assert result.get("type") == data_entry_flow.FlowResultType.FORM
    assert result.get("step_id") == "delete_blueprint"
    assert result2.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert not bp_file.exists()
    # The confirmed deletion still removes the backups.
    assert not (tmp_path / "blueprint.yaml.bak.1").exists()


@pytest.mark.asyncio
async def test_delete_consumers_bind_at_first_usable_render(mock_repair_flow, tmp_path):
    """Usage-failed first render must not leave later consent unbound."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Reviewed\n  domain: automation\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    usage: dict[str, object] = {"value": None}

    def usage_lookup(*_args):
        """Fail discovery first, then report a growing consumer set."""
        return usage["value"]

    with patch(
        "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
        side_effect=usage_lookup,
    ):
        failed = await mock_repair_flow.async_step_delete_blueprint(None)
        assert (failed.get("errors") or {}).get("base") == "usage_discovery_failed"
        usage["value"] = ["automation.x"]
        # Submitting before any usable render bound a consumer list
        # redisplays instead of deleting under the current usage set.
        unbound = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )
        assert unbound.get("type") == data_entry_flow.FlowResultType.FORM
        assert bp_file.exists()
        # A consumer that was never displayed cannot ride this consent.
        usage["value"] = ["automation.x", "automation.y"]
        refused = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(unbound, "confirm_delete_in_use")
        )
        assert refused.get("type") == data_entry_flow.FlowResultType.FORM
        assert refused["description_placeholders"]["entities"] == "automation.x, automation.y"
        assert bp_file.exists()
        # Fresh consent on the redisplayed form (both consumers listed) deletes.
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(refused, "confirm_delete_in_use")
        )

    assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert not bp_file.exists()


@pytest.mark.asyncio
async def test_delete_failed_removal_restores_absent_reviewed(mock_repair_flow, tmp_path):
    """A failed removal that lost the file restores the reviewed bytes."""
    bp_file = tmp_path / "blueprint.yaml"
    reviewed = "blueprint:\n  name: Reviewed\n  domain: automation\n"
    bp_file.write_text(reviewed, encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"

    real_remove = BlueprintFileStore.remove_blueprint_and_backups

    def remove_and_lose(*args, **kwargs):
        """Claim the live file, then report the removal as failed."""
        real_remove(*args, **kwargs)
        return False

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            return_value=[],
        ),
        patch.object(
            BlueprintFileStore, "remove_blueprint_and_backups", side_effect=remove_and_lose
        ),
        patch.object(BlueprintFileStore, "_write_temp", side_effect=OSError("full")) as write,
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        assert form.get("type") == data_entry_flow.FlowResultType.FORM
        result = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )

    write.assert_not_called()
    assert result.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result.get("reason") == "delete_failed"
    assert bp_file.read_text(encoding="utf-8") == reviewed
    assert str(mock_repair_flow.domain) in mock_repair_flow.coordinator._pending_reloads


async def test_delete_retires_rotated_symlink_without_touching_referent(mock_repair_flow, tmp_path):
    """Guarded deletion reviews the link in the rotated slot, not its target."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_bytes(b"reviewed")
    outside = tmp_path / "outside"
    outside.write_bytes(b"external")
    (tmp_path / "blueprint.yaml.bak.1").symlink_to(outside)
    BlueprintFileStore.rotate_backups(str(bp_file), 2)
    rotated = tmp_path / "blueprint.yaml.bak.2"
    assert rotated.is_symlink()
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    with patch("homeassistant.helpers.issue_registry.async_delete_issue"):
        form = await mock_repair_flow.async_step_delete_blueprint()
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
    assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert not rotated.is_symlink()
    assert not BlueprintFileStore.find_backup_claims(str(bp_file))
    assert outside.read_bytes() == b"external"


@pytest.mark.parametrize("during_final_verification", [False, True])
async def test_delete_consumer_attaching_during_cleanup_restores(
    mock_repair_flow, tmp_path, during_final_verification
):
    """Attachment during backup cleanup restores instead of clearing the issue."""
    bp_file = tmp_path / "blueprint.yaml"
    reviewed = "blueprint:\n  name: Reviewed\n  domain: automation\n"
    bp_file.write_text(reviewed, encoding="utf-8")
    backup_content = b"blueprint:\r\n  name: Backup History\n  domain: automation\r\n"
    backup = tmp_path / "blueprint.yaml.bak.1"
    backup.write_bytes(backup_content)
    backup_digest = BlueprintFileStore._hash_file(str(backup))
    link = tmp_path / "blueprint.yaml.bak.2"
    link.symlink_to(backup)
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    attached = {"value": False}

    def usage_lookup(*_args):
        """Report the late consumer only once cleanup has run."""
        return ["automation.new"] if attached["value"] else []

    real_remove = BlueprintFileStore.remove_blueprint_and_backups
    real_hash = BlueprintFileStore.hash_file_if_regular
    real_record = mock_repair_flow.coordinator.async_record_pending_reload
    record = AsyncMock(wraps=real_record)
    mock_repair_flow.coordinator.async_record_pending_reload = record

    def remove_and_attach(*args, **kwargs):
        """Run the real removal; attach during the backups phase only."""
        result = real_remove(*args, **kwargs)
        if kwargs.get("remove_backups") is True or (len(args) > 2 and args[2] is True):
            attached["value"] = True
        return result

    def verify_and_attach(path):
        """Attach during the final verification while the backup is recoverable."""
        if record.await_count == 2 and path.endswith(".delete"):
            assert not backup.exists()
            assert BlueprintFileStore.find_backup_claims(str(bp_file))
            attached["value"] = True
        return real_hash(path)

    with patch(
        "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
        side_effect=usage_lookup,
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        assert form.get("type") == data_entry_flow.FlowResultType.FORM
        with patch.object(
            BlueprintFileStore,
            "hash_file_if_regular" if during_final_verification else "remove_blueprint_and_backups",
            side_effect=verify_and_attach if during_final_verification else remove_and_attach,
        ):
            result = await mock_repair_flow.async_step_delete_blueprint(
                _delete_submission(mock_repair_flow)
            )

    assert result.get("type") == data_entry_flow.FlowResultType.FORM
    assert bp_file.read_text(encoding="utf-8") == reviewed
    # The backup removed by cleanup is restored alongside the live file.
    assert backup.read_bytes() == backup_content
    assert BlueprintFileStore._hash_file(str(backup)) == backup_digest
    assert link.is_symlink()
    assert link.readlink() == backup
    assert str(mock_repair_flow.domain) in mock_repair_flow.coordinator._pending_reloads


async def test_failed_reload_withdrawal_retries_current_state(mock_repair_flow, tmp_path):
    """A rejected withdrawal is visible and its retry preserves a later request."""
    bp = tmp_path / "blueprint.yaml"
    bp.write_bytes(b"reviewed")
    mock_repair_flow.path = str(bp)
    coordinator = mock_repair_flow.coordinator
    save = coordinator._store.async_save

    async def reject_withdrawal(payload):
        """Accept the provisional record but reject its removal."""
        if not payload["pending_reload_domains"]:
            raise OSError("full")
        await save(payload)

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            side_effect=lambda *_: None if coordinator._pending_reloads else [],
        ),
        patch.object(coordinator._store, "async_save", side_effect=reject_withdrawal),
    ):
        form = await mock_repair_flow.async_step_delete_blueprint()
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
        with pytest.raises(HomeAssistantError, match="full"):
            await coordinator._async_retry_pending_reloads()
    assert result.get("reason") == "delete_recovery_failed_preserved"
    assert bp.read_bytes() == b"reviewed"
    assert coordinator._durable_payload["pending_reload_domains"] == ["automation"]
    assert not coordinator._pending_reloads
    async with coordinator._save_lock:
        coordinator._record_pending_reload_locked("automation", "automation/other.yaml")
    await coordinator._async_retry_pending_reloads()
    details = coordinator._durable_payload["pending_reload_details"]
    assert details["automation"]["paths"] == ["automation/other.yaml"]


@pytest.mark.parametrize("usage", [None, ["automation.new"]])
@pytest.mark.parametrize(
    "other_request", ["none", "previous", "concurrent", "disappeared", "during_save", "unknown"]
)
async def test_delete_rechecks_usage_after_initial_reload_record(
    mock_repair_flow, tmp_path, usage, other_request
):
    """A save that yields to a usage change must not be followed by file removal."""
    bp_file = tmp_path / "blueprint.yaml"
    reviewed = "blueprint:\n  name: Reviewed\n"
    bp_file.write_text(reviewed, encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    coordinator = mock_repair_flow.coordinator
    relative = mock_repair_flow.relative_path
    real_record = coordinator.async_record_pending_reload
    if other_request == "previous":
        await real_record("automation", relative)

    async def record_attempt(*args, **kwargs):
        """Let another request supersede the attempt before the usage check."""
        generation = await real_record(*args, **kwargs)
        if other_request == "concurrent":
            await real_record("automation", relative)
        elif other_request == "disappeared":
            bp_file.unlink()
        return generation

    record = AsyncMock(side_effect=record_attempt)
    coordinator.async_record_pending_reload = record
    presence = BlueprintFileStore._path_presence
    checked = False

    def check_presence(path):
        """Ensure withdrawal probes the path only after acquiring the save lock."""
        nonlocal checked
        if path == str(bp_file) and record.await_count and not checked:
            assert coordinator._save_lock.locked()
            checked = True
            if other_request == "unknown":
                return "unknown"
        return presence(path)

    if other_request == "during_save":
        save = coordinator._store.async_save

        async def disappear_during_save(payload):
            """Remove the blueprint during the compensating Store write."""
            if not payload["pending_reload_domains"]:
                bp_file.unlink()
            await save(payload)

        coordinator._store.async_save = AsyncMock(side_effect=disappear_during_save)

    def lookup(*_args):
        """Change usage only after the initial save starts."""
        return usage if record.await_count else []

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            side_effect=lookup,
        ),
        patch.object(BlueprintFileStore, "_path_presence", side_effect=check_presence),
        patch.object(BlueprintFileStore, "remove_blueprint_and_backups") as remove,
    ):
        form = await mock_repair_flow.async_step_delete_blueprint()
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
    remove.assert_not_called()
    assert checked
    expected = [] if other_request == "none" else ["automation"]
    assert list(coordinator._pending_reloads) == expected
    assert coordinator._durable_payload["pending_reload_domains"] == expected
    assert result.get("type") == data_entry_flow.FlowResultType.FORM
    if other_request in ("disappeared", "during_save"):
        assert not bp_file.exists()
        return
    assert bp_file.read_text(encoding="utf-8") == reviewed
    if usage is None:
        assert result.get("errors") == {"base": "usage_discovery_failed"}
    else:
        assert result["description_placeholders"]["entities"] == "automation.new"


@pytest.mark.asyncio
async def test_delete_failed_removal_restore_failure_aborts(mock_repair_flow, tmp_path):
    """A failed removal whose restore also fails aborts as recovery failed."""
    bp_file = tmp_path / "blueprint.yaml"
    reviewed = "blueprint:\n  name: Reviewed\n  domain: automation\n"
    bp_file.write_text(reviewed, encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow.coordinator.async_record_pending_reload = AsyncMock(
        side_effect=[None, OSError("disk full")]
    )

    real_remove = BlueprintFileStore.remove_blueprint_and_backups

    def remove_and_lose(*args, **kwargs):
        """Claim the live file, then report the removal as failed."""
        real_remove(*args, **kwargs)
        return False

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            return_value=[],
        ),
        patch.object(
            BlueprintFileStore, "remove_blueprint_and_backups", side_effect=remove_and_lose
        ),
        patch.object(
            BlueprintFileStore, "recover_deletion_rollback", side_effect=OSError("io error")
        ),
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        assert form.get("type") == data_entry_flow.FlowResultType.FORM
        result = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )

    assert result.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result.get("reason") == "delete_recovery_failed"
    assert not bp_file.exists()


@pytest.mark.asyncio
async def test_delete_cleanup_attach_record_failure_aborts_preserved(mock_repair_flow, tmp_path):
    """Cleanup-time attachment with a failed recovery record aborts preserved."""
    bp_file = tmp_path / "blueprint.yaml"
    reviewed = "blueprint:\n  name: Reviewed\n  domain: automation\n"
    bp_file.write_text(reviewed, encoding="utf-8")
    (tmp_path / "blueprint.yaml.bak.1").write_text(reviewed, encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    attached = {"value": False}

    def usage_lookup(*_args):
        """Report the late consumer only once cleanup has run."""
        return ["automation.new"] if attached["value"] else []

    real_remove = BlueprintFileStore.remove_blueprint_and_backups

    def remove_and_attach(*args, **kwargs):
        """Run the real removal; attach during the backups phase only."""
        result = real_remove(*args, **kwargs)
        if kwargs.get("remove_backups") is True or (len(args) > 2 and args[2] is True):
            attached["value"] = True
        return result

    record_calls = {"count": 0}

    async def record_side_effect(*_args, **_kwargs):
        """Succeed the pre-mutation record, fail every later record."""
        record_calls["count"] += 1
        if record_calls["count"] > 1:
            raise OSError("disk full")

    mock_repair_flow.coordinator.async_record_pending_reload = AsyncMock(
        side_effect=record_side_effect
    )
    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            side_effect=usage_lookup,
        ),
        patch.object(
            BlueprintFileStore, "remove_blueprint_and_backups", side_effect=remove_and_attach
        ),
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        assert form.get("type") == data_entry_flow.FlowResultType.FORM
        result = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )

    assert result.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result.get("reason") == "delete_recovery_failed_preserved"
    assert bp_file.read_text(encoding="utf-8") == reviewed
    # Backups removed by the failed cleanup are restored with the live file.
    assert (tmp_path / "blueprint.yaml.bak.1").read_text(encoding="utf-8") == reviewed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("record_error", "unknown"),
    [(None, False), (OSError("disk full"), False), (None, True)],
)
async def test_restore_failure_absent_aborts_recovery_failed(
    mock_repair_flow, tmp_path, record_error, unknown
):
    """Report absence only when recovery could establish the path is missing."""
    bp_file = tmp_path / "blueprint.yaml"
    reviewed = "blueprint:\n  name: Reviewed\n  domain: automation\n"
    bp_file.write_text(reviewed, encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    removed = {"value": False}

    def usage_lookup(*_args):
        """Report a late consumer only after the removal has run."""
        return ["automation.new"] if removed["value"] else []

    real_remove = BlueprintFileStore.remove_blueprint_and_backups

    def remove_then_attach(*args, **kwargs):
        """Lose the retained claim so rollback must fall back to installation."""
        result = real_remove(*args, **kwargs)
        (claim,) = BlueprintFileStore._find_orphaned_claims(str(bp_file))
        Path(claim).unlink()
        removed["value"] = True
        return result

    mock_repair_flow.coordinator.async_record_pending_reload = AsyncMock(
        side_effect=[None, record_error]
    )

    def fail_restore(*_args):
        """Lose visibility of the path only after the restore conflict."""
        if unknown:
            raise FileRevisionMismatchError("changed")
        raise OSError("io error")

    presence = BlueprintFileStore._path_presence

    def check_presence(path):
        """Simulate an inconclusive stat after a failed restore."""
        return "unknown" if unknown and install.called else presence(path)

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            side_effect=usage_lookup,
        ),
        patch.object(
            BlueprintFileStore, "remove_blueprint_and_backups", side_effect=remove_then_attach
        ),
        patch.object(BlueprintFileStore, "install", side_effect=fail_restore) as install,
        patch.object(BlueprintFileStore, "_path_presence", side_effect=check_presence),
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        assert form.get("type") == data_entry_flow.FlowResultType.FORM
        result = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )

    install.assert_called_once()
    assert result.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result.get("reason") == (
        "delete_recovery_unknown" if unknown else "delete_recovery_failed"
    )
    assert not bp_file.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown", [False, True])
async def test_late_consumer_recovery_save_failure_rechecks_presence(
    mock_repair_flow, tmp_path, monkeypatch, unknown
):
    """A recovery-save failure rechecks presence before reporting.

    Restoration succeeded, but the file disappears again while the
    pending-reload save fails: the abort must say the blueprint is
    missing (``delete_recovery_failed``), not merely that recovery
    could not be recorded for a preserved file.
    """
    bp_file = tmp_path / "blueprint.yaml"
    reviewed = "blueprint:\n  name: Reviewed\n  domain: automation\n"
    bp_file.write_text(reviewed, encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    removed = {"value": False}
    record_calls = 0

    def usage_lookup(*_args):
        """Report a late consumer only after the removal has run."""
        return ["automation.new"] if removed["value"] else []

    real_remove = BlueprintFileStore.remove_blueprint_and_backups

    def remove_then_attach(*args, **kwargs):
        """Run the real removal, then attach a consumer."""
        result = real_remove(*args, **kwargs)
        removed["value"] = True
        return result

    async def record_then_vanish(*_args, **_kwargs):
        """Save once, then lose the restored file and fail the save."""
        nonlocal record_calls
        record_calls += 1
        if record_calls > 1:
            if unknown:
                monkeypatch.setattr(BlueprintFileStore, "_path_presence", lambda _: "unknown")
            else:
                bp_file.unlink(missing_ok=True)
            raise OSError("disk full")

    mock_repair_flow.coordinator.async_record_pending_reload = AsyncMock(
        side_effect=record_then_vanish
    )
    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            side_effect=usage_lookup,
        ),
        patch.object(
            BlueprintFileStore, "remove_blueprint_and_backups", side_effect=remove_then_attach
        ),
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        assert form.get("type") == data_entry_flow.FlowResultType.FORM
        result = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )

    assert result.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result.get("reason") == (
        "delete_recovery_unknown" if unknown else "delete_recovery_failed"
    )
    assert bp_file.exists() == unknown


@pytest.mark.asyncio
async def test_delete_post_removal_usage_unknown_restores_reviewed(mock_repair_flow, tmp_path):
    """Unknown post-removal usage restores instead of claiming success."""
    bp_file = tmp_path / "blueprint.yaml"
    reviewed = "blueprint:\n  name: Reviewed\n  domain: automation\n"
    bp_file.write_text(reviewed, encoding="utf-8")
    (tmp_path / "blueprint.yaml.bak.1").write_text(reviewed, encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    removed = {"value": False}

    def usage_lookup(*_args):
        """Fail discovery only after the removal has run."""
        return None if removed["value"] else []

    real_remove = BlueprintFileStore.remove_blueprint_and_backups

    def remove_then_unknown(*args, **kwargs):
        """Run the real removal, then make discovery fail."""
        result = real_remove(*args, **kwargs)
        removed["value"] = True
        return result

    with patch(
        "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
        side_effect=usage_lookup,
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        assert form.get("type") == data_entry_flow.FlowResultType.FORM
        with patch.object(
            BlueprintFileStore,
            "remove_blueprint_and_backups",
            side_effect=remove_then_unknown,
        ):
            result = await mock_repair_flow.async_step_delete_blueprint(
                _delete_submission(mock_repair_flow)
            )

    assert result.get("type") == data_entry_flow.FlowResultType.FORM
    assert (result.get("errors") or {}).get("base") == "usage_discovery_failed"
    assert bp_file.read_text(encoding="utf-8") == reviewed
    assert (tmp_path / "blueprint.yaml.bak.1").exists()
    assert str(mock_repair_flow.domain) in mock_repair_flow.coordinator._pending_reloads


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reviewed", [b"blueprint:\n  name: Reviewed\n  domain: automation\n", b"\xff\n"]
)
async def test_delete_late_consumer_restores_despite_duplicate_recapture(
    mock_repair_flow, tmp_path, reviewed
):
    """A duplicate recapture mid-delete cannot wipe the original bytes."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_bytes(reviewed)
    (tmp_path / "blueprint.yaml.bak.1").write_bytes(reviewed)
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    await mock_repair_flow._async_capture_delete_precondition()
    assert mock_repair_flow._delete_reviewed_bytes == reviewed
    attached = []
    real_remove = BlueprintFileStore.remove_blueprint_and_backups

    def usage_lookup(*_args):
        """Report the consumer only after the file is removed."""
        return attached

    def remove_then_recapture(*args, **kwargs):
        """Simulate a duplicate recapture and attach a late consumer after removal."""
        result = real_remove(*args, **kwargs)
        assert result
        assert not bp_file.exists()
        mock_repair_flow._delete_reviewed_bytes = None
        attached.append("automation.new")
        return result

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            side_effect=usage_lookup,
        ),
        patch.object(
            BlueprintFileStore, "remove_blueprint_and_backups", side_effect=remove_then_recapture
        ) as remove,
    ):
        result = await mock_repair_flow._async_execute_delete(
            confirmed_in_use=False, reviewed_consumers=frozenset()
        )

    remove.assert_called_once()
    assert result.get("type") == data_entry_flow.FlowResultType.FORM
    assert bp_file.read_bytes() == reviewed
    assert (tmp_path / "blueprint.yaml.bak.1").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("presence", ["missing_at_review", "absent", "unknown"])
async def test_delete_initial_save_failure_with_missing_file(mock_repair_flow, tmp_path, presence):
    """Distinguish a lost reviewed file from an intentional backup-only cleanup."""
    target = tmp_path / "blueprint.yaml"
    backup = tmp_path / "blueprint.yaml.bak.1"
    backup.write_bytes(b"reviewed")
    reviewed_active = presence != "missing_at_review"
    if reviewed_active:
        target.write_bytes(b"active")
    mock_repair_flow.path = str(target)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    form = await mock_repair_flow.async_step_delete_blueprint(None)
    coordinator = mock_repair_flow.coordinator
    save = coordinator._store.async_save

    async def fail_first_write(payload):
        """Allow the compensating save and subsequent recovery to succeed."""
        if coordinator._store.async_save.await_count == 1:
            if presence == "absent":
                target.unlink()
            raise OSError("sync")
        await save(payload)

    coordinator._store.async_save = AsyncMock(side_effect=fail_first_write)
    with patch.object(
        BlueprintFileStore,
        "_path_presence",
        return_value="unknown" if presence == "unknown" else "absent",
    ):
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
    expected_reason = {
        "unknown": "delete_recovery_unknown",
        "absent": "delete_recovery_failed",
        "missing_at_review": "delete_recovery_failed_preserved",
    }[presence]
    assert result.get("reason") == expected_reason
    assert coordinator._durable_payload["pending_reload_domains"] == (
        ["automation"] if reviewed_active else []
    )
    if reviewed_active:
        assert not coordinator._pending_reloads["automation"].provisional_paths
    assert backup.read_bytes() == b"reviewed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("checkpoint", "occurrence", "suffix"),
    [
        ("_confirm_delete_ready", 1, ""),
        ("_confirm_delete_ready", 2, ""),
        ("_confirm_delete_ready", 1, ".bak.1"),
        ("_confirm_delete_ready", 2, ".bak.1"),
        ("confirm_deletion", 1, ""),
        ("refresh", 1, ""),
        ("refresh", 1, ".bak.1"),
    ],
)
async def test_missing_delete_rechecks_after_executor(
    mock_repair_flow, tmp_path, checkpoint, occurrence, suffix
):
    """A new file or backup after an absence check needs new consent."""
    bp = tmp_path / "blueprint.yaml"
    replacement = tmp_path / (bp.name + suffix)
    mock_repair_flow.path = str(bp)
    form = await mock_repair_flow.async_step_delete_blueprint()
    executor = mock_repair_flow.hass.async_add_executor_job
    if checkpoint == "refresh":
        mock_repair_flow.coordinator.async_request_refresh.side_effect = lambda: (
            replacement.write_bytes(b"replacement")
        )

    async def reappear(job, *args):
        """Simulate an editor saving before the executor result is delivered."""
        nonlocal occurrence
        result = await executor(job, *args)
        if getattr(job, "__name__", None) == checkpoint:
            occurrence -= 1
            if occurrence:
                return result
            if checkpoint == "confirm_deletion":
                assert result is True
            replacement.write_bytes(b"replacement")
        return result

    with (
        patch.object(mock_repair_flow.hass, "async_add_executor_job", side_effect=reappear),
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as delete_issue,
    ):
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
    assert result.get("errors") == {"base": "file_changed"}
    assert replacement.read_bytes() == b"replacement"
    delete_issue.assert_not_called()


@pytest.mark.asyncio
async def test_backup_only_delete_rechecks_namespace_after_refresh(mock_repair_flow, tmp_path):
    """A new backup after backup-only deletion requires fresh consent."""
    bp = tmp_path / "blueprint.yaml"
    backup = tmp_path / "blueprint.yaml.bak.1"
    backup.write_bytes(b"backup")
    new_backup = tmp_path / "blueprint.yaml.bak.2"
    mock_repair_flow.path = str(bp)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow.coordinator.async_request_refresh = AsyncMock(
        side_effect=lambda: new_backup.write_bytes(b"replacement")
    )

    form = await mock_repair_flow.async_step_delete_blueprint()
    with patch("homeassistant.helpers.issue_registry.async_delete_issue") as delete_issue:
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
    assert result.get("errors") == {"base": "file_changed"}
    assert new_backup.read_bytes() == b"replacement"
    assert not backup.exists()
    delete_issue.assert_not_called()


@pytest.mark.asyncio
async def test_active_delete_rechecks_namespace_after_refresh(mock_repair_flow, tmp_path):
    """A new backup after active deletion requires fresh consent.

    Submitting through the rendered form captures the deletion
    precondition, so the reviewed claim path runs and the active claim
    is retained during deletion — the case the final namespace recheck
    must not skip.
    """
    bp_file = tmp_path / "test_bp.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    new_backup = tmp_path / "test_bp.yaml.bak.1"
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/test_bp.yaml"
    mock_repair_flow.coordinator.async_reconcile_reload_services = AsyncMock()
    mock_repair_flow.coordinator.async_request_refresh = AsyncMock(
        side_effect=lambda: new_backup.write_bytes(b"replacement")
    )

    form = await mock_repair_flow.async_step_delete_blueprint()
    assert mock_repair_flow._delete_precondition is not None
    with patch("homeassistant.helpers.issue_registry.async_delete_issue") as delete_issue:
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
    assert result.get("errors") == {"base": "file_changed"}
    assert not bp_file.exists()
    assert new_backup.read_bytes() == b"replacement"
    delete_issue.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("presence", ["present", "unknown"])
async def test_delete_restores_issue_when_refresh_prune_deleted_it(
    mock_repair_flow, tmp_path, presence, monkeypatch
):
    """A prune-deleted issue is restored while fresh consent is pending."""
    bp_file = tmp_path / "test_bp.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    new_backup = tmp_path / "test_bp.yaml.bak.1"
    rel = "automation/test_bp.yaml"
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = rel
    coordinator = mock_repair_flow.coordinator
    coordinator.async_reconcile_reload_services = AsyncMock()
    force_unknown = {"active": False}

    async def refresh_and_prune():
        """Simulate the refresh prune deleting the issue, then churn."""
        coordinator._async_delete_withdrawn_issue_by_relative_path(rel, FunctionalDomain.AUTOMATION)
        if presence == "unknown":
            force_unknown["active"] = True
        else:
            new_backup.write_bytes(b"replacement")

    coordinator.async_request_refresh = AsyncMock(side_effect=refresh_and_prune)
    real_namespace_state = BlueprintFileStore._deletion_namespace_state

    def namespace_state(path):
        """Delegate to the real probe unless churn is forced."""
        if force_unknown["active"]:
            return "unknown"
        return real_namespace_state(path)

    monkeypatch.setattr(
        BlueprintFileStore, "_deletion_namespace_state", staticmethod(namespace_state)
    )
    form = await mock_repair_flow.async_step_delete_blueprint()
    assert mock_repair_flow._delete_precondition is not None
    with (
        patch.object(coordinator, "_async_create_withdrawn_issue") as create_issue,
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as delete_issue,
    ):
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
    create_issue.assert_called_once_with(
        str(bp_file),
        {
            "relative_path": rel,
            "name": mock_repair_flow.blueprint_name,
            "source_url": mock_repair_flow.source_url,
            "domain": FunctionalDomain.AUTOMATION,
        },
    )
    # The one deletion is the simulated prune; the flow restores instead
    # of deleting again after the probe.
    delete_issue.assert_called_once()
    assert not bp_file.exists()
    if presence == "present":
        assert result.get("errors") == {"base": "file_changed"}
        assert new_backup.read_bytes() == b"replacement"
    else:
        assert result.get("type") == data_entry_flow.FlowResultType.ABORT
        assert result.get("reason") == "deletion_unconfirmed"


@pytest.fixture
def expected_lingering_timers(request: pytest.FixtureRequest) -> bool:
    """Allow the real issue registry's delayed-write timer in registry tests."""
    return "real_issue_registry" in request.keywords


def _seed_newer_withdrawn_issue(coordinator, bp_file, rel):
    """Seed a newer (B) withdrawn issue through the real creation helper."""
    coordinator._async_create_withdrawn_issue(
        str(bp_file),
        {
            "relative_path": rel,
            "name": "B name",
            "source_url": "https://b.example/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
        },
        status_code=HTTPStatus.GONE,
    )
    issue_id = coordinator.get_withdrawn_issue_id(rel, FunctionalDomain.AUTOMATION)
    return WithdrawnBlueprintRepairFlow(
        coordinator,
        issue_id,
        {
            "path": str(bp_file),
            "relative_path": rel,
            "domain": FunctionalDomain.AUTOMATION,
            "name": "A name",
            "source_url": "https://a.example/bp.yaml",
        },
    )


@pytest.mark.asyncio
@pytest.mark.real_issue_registry
async def test_delete_preserves_newer_registered_issue(mock_repair_flow, tmp_path):
    """A surviving newer issue is left untouched by the post-refresh probe."""
    bp_file = tmp_path / "test_bp.yaml"
    bp_file.write_text("blueprint:\n  name: B name\n", encoding="utf-8")
    new_backup = tmp_path / "test_bp.yaml.bak.1"
    rel = "automation/test_bp.yaml"
    coordinator = mock_repair_flow.coordinator
    hass = mock_repair_flow.hass
    hass.loop = asyncio.get_running_loop()
    issue_id = coordinator.get_withdrawn_issue_id(rel, FunctionalDomain.AUTOMATION)
    flow = _seed_newer_withdrawn_issue(coordinator, bp_file, rel)
    flow.hass = hass
    coordinator.async_reconcile_reload_services = AsyncMock()
    coordinator.async_request_refresh = AsyncMock(
        side_effect=lambda: new_backup.write_bytes(b"replacement")
    )

    form = await flow.async_step_delete_blueprint()
    with patch.object(
        coordinator,
        "_async_create_withdrawn_issue",
        wraps=coordinator._async_create_withdrawn_issue,
    ) as create_issue:
        result = await flow.async_step_delete_blueprint(_form_choice(form, "confirm_delete_in_use"))
    assert result.get("errors") == {"base": "file_changed"}
    create_issue.assert_not_called()
    entry = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert entry is not None
    entry_data = entry.data
    assert entry_data is not None
    assert entry_data["source_url"] == "https://b.example/bp.yaml"
    assert entry_data["name"] == "B name"
    assert entry.translation_placeholders is not None
    assert entry.translation_placeholders["status_code"] == "410"
    assert entry.translation_placeholders["name"] == "B name"


@pytest.mark.asyncio
@pytest.mark.real_issue_registry
@pytest.mark.parametrize("presence", ["present", "unknown"])
async def test_delete_restores_pruned_issue_from_snapshot(
    mock_repair_flow, tmp_path, presence, monkeypatch
):
    """A prune-deleted issue is restored with its registered (newer) data."""
    bp_file = tmp_path / "test_bp.yaml"
    bp_file.write_text("blueprint:\n  name: B name\n", encoding="utf-8")
    new_backup = tmp_path / "test_bp.yaml.bak.1"
    rel = "automation/test_bp.yaml"
    coordinator = mock_repair_flow.coordinator
    hass = mock_repair_flow.hass
    hass.loop = asyncio.get_running_loop()
    issue_id = coordinator.get_withdrawn_issue_id(rel, FunctionalDomain.AUTOMATION)
    flow = _seed_newer_withdrawn_issue(coordinator, bp_file, rel)
    flow.hass = hass
    coordinator.async_reconcile_reload_services = AsyncMock()
    force_unknown = {"active": False}

    async def refresh_and_prune():
        """Delete the registered issue like the prune, then churn."""
        coordinator._async_delete_withdrawn_issue_by_relative_path(rel, FunctionalDomain.AUTOMATION)
        if presence == "unknown":
            force_unknown["active"] = True
        else:
            new_backup.write_bytes(b"replacement")

    coordinator.async_request_refresh = AsyncMock(side_effect=refresh_and_prune)
    real_namespace_state = BlueprintFileStore._deletion_namespace_state

    def namespace_state(path):
        """Delegate to the real probe unless churn is forced."""
        if force_unknown["active"]:
            return "unknown"
        return real_namespace_state(path)

    monkeypatch.setattr(
        BlueprintFileStore, "_deletion_namespace_state", staticmethod(namespace_state)
    )
    registry = ir.async_get(hass)
    form = await flow.async_step_delete_blueprint()
    with patch.object(
        coordinator,
        "_async_create_withdrawn_issue",
        wraps=coordinator._async_create_withdrawn_issue,
    ) as create_issue:
        result = await flow.async_step_delete_blueprint(_form_choice(form, "confirm_delete_in_use"))
    create_issue.assert_called_once()
    assert create_issue.call_args.args[1]["source_url"] == "https://b.example/bp.yaml"
    assert create_issue.call_args.kwargs["status_code"] == HTTPStatus.GONE
    entry = registry.async_get_issue(DOMAIN, issue_id)
    assert entry is not None
    entry_data = entry.data
    assert entry_data is not None
    assert entry_data["source_url"] == "https://b.example/bp.yaml"
    assert entry_data["name"] == "B name"
    assert entry.translation_placeholders is not None
    assert entry.translation_placeholders["status_code"] == "410"
    if presence == "present":
        assert result.get("errors") == {"base": "file_changed"}
    else:
        assert result.get("type") == data_entry_flow.FlowResultType.ABORT
        assert result.get("reason") == "deletion_unconfirmed"


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown_after_sync", [False, True])
async def test_missing_delete_failed_barrier_keeps_recovery(
    mock_repair_flow, tmp_path, unknown_after_sync, monkeypatch
):
    """A failed sync or inconclusive final stat keeps the deletion pending."""
    mock_repair_flow.path = str(tmp_path / "blueprint.yaml")
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    form = await mock_repair_flow.async_step_delete_blueprint()

    def confirm(_path):
        """Lose visibility only after the directory barrier succeeds."""
        if unknown_after_sync:
            monkeypatch.setattr(BlueprintFileStore, "_path_presence", lambda _: "unknown")
        return unknown_after_sync

    with (
        patch.object(BlueprintFileStore, "confirm_deletion", side_effect=confirm),
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as delete_issue,
    ):
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
    assert result.get("reason") == "deletion_unconfirmed"
    payload = mock_repair_flow.coordinator._durable_payload
    assert payload["pending_deletions"] == [mock_repair_flow.relative_path]
    delete_issue.assert_not_called()


@pytest.mark.asyncio
async def test_delete_already_missing_directory(mock_repair_flow, tmp_path):
    """A missing-file review can finish after the author directory disappeared."""
    mock_repair_flow.path = str(tmp_path / "gone" / "blueprint.yaml")
    form = await mock_repair_flow.async_step_delete_blueprint()
    result = await mock_repair_flow.async_step_delete_blueprint(
        _form_choice(form, "confirm_delete_in_use")
    )
    assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY


@pytest.mark.asyncio
async def test_delete_absent_file_reconfirm_cleans_backups(mock_repair_flow, tmp_path):
    """An externally deleted file recaptures missing and cleans up on reconfirm."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    backup_file = tmp_path / "blueprint.yaml.bak.1"
    backup_file.write_text("blueprint:\n  name: Backup\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow.coordinator.hass.services.has_service = MagicMock(return_value=False)

    form = await mock_repair_flow.async_step_delete_blueprint(None)
    assert form.get("type") == data_entry_flow.FlowResultType.FORM
    # The reviewed file disappears before the confirmed submission.
    old_submission = _form_choice(form, "confirm_delete_in_use")
    bp_file.unlink()
    with patch("homeassistant.helpers.issue_registry.async_delete_issue"):
        result = await mock_repair_flow.async_step_delete_blueprint(old_submission)
        assert result.get("type") == data_entry_flow.FlowResultType.FORM
        assert (result.get("errors") or {}).get("base") == "file_changed"
        result2 = await mock_repair_flow.async_step_delete_blueprint(old_submission)
        assert result2.get("type") == data_entry_flow.FlowResultType.FORM
        assert result2.get("errors") == {"confirm_delete_in_use": "confirmation_required"}
        assert backup_file.exists()
        result3 = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(result2, "confirm_delete_in_use")
        )

    assert result3.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert not bp_file.exists()
    assert not backup_file.exists()


@pytest.mark.asyncio
async def test_delete_capture_failure_shows_revision_capture_failed(mock_repair_flow, tmp_path):
    """An unreadable blueprint surfaces revision_capture_failed on render and submit."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow.coordinator.hass.services.has_service = MagicMock(return_value=False)

    with patch.object(
        BlueprintFileStore,
        "read_revision_bytes",
        side_effect=OSError("unreadable"),
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        assert form.get("type") == data_entry_flow.FlowResultType.FORM
        assert form.get("errors") == {"base": "revision_capture_failed"}
        submitted = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )
        assert submitted.get("type") == data_entry_flow.FlowResultType.FORM
        assert submitted.get("errors") == {"base": "revision_capture_failed"}
    assert bp_file.exists()

    # A revision that changed mid-read (mismatch while present) also fails.
    with patch.object(
        BlueprintFileStore,
        "read_revision_bytes",
        side_effect=FileRevisionMismatchError("changed during read"),
    ):
        submitted2 = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )
        assert submitted2.get("type") == data_entry_flow.FlowResultType.FORM
        assert submitted2.get("errors") == {"base": "revision_capture_failed"}
    assert bp_file.exists()


@pytest.mark.asyncio
async def test_delete_new_consumer_at_submission_requires_fresh_consent(mock_repair_flow, tmp_path):
    """A consumer appearing after render blocks the stale-form submission."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    usage_state = {"value": ["automation.a"]}

    def usage_lookup(*_args):
        """Return the mutable usage list."""
        return list(usage_state["value"])

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            side_effect=usage_lookup,
        ),
        patch("homeassistant.helpers.issue_registry.async_delete_issue"),
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        assert form.get("type") == data_entry_flow.FlowResultType.FORM
        # A new consumer appears after the form was rendered.
        usage_state["value"] = ["automation.a", "automation.b"]
        old_submission = _form_choice(form, "confirm_delete_in_use")
        result = await mock_repair_flow.async_step_delete_blueprint(old_submission)
        # The updated form is shown again; nothing was deleted.
        assert result.get("type") == data_entry_flow.FlowResultType.FORM
        assert bp_file.exists()
        placeholders = result.get("description_placeholders") or {}
        assert "automation.b" in str(placeholders.get("entities"))
        fresh_submission = _form_choice(result, "confirm_delete_in_use")
        assert fresh_submission != old_submission
        stale = await mock_repair_flow.async_step_delete_blueprint(
            result["data_schema"](old_submission)
        )
        assert stale.get("errors") == {"confirm_delete_in_use": "confirmation_required"}
        # Fresh consent on the updated form deletes.
        result2 = await mock_repair_flow.async_step_delete_blueprint(fresh_submission)

    assert result2.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert not bp_file.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("during_refresh", [False, True], ids=["after-refresh", "during-refresh"])
async def test_delete_duplicate_submission_during_refresh_cannot_execute(
    mock_repair_flow, tmp_path, during_refresh
):
    """A delayed old-form submission after refresh cannot delete revision B."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: A\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"

    entered_translate = asyncio.Event()
    release_translate = asyncio.Event()
    translate_calls = {"count": 0}

    async def gated_translate(*_args, **_kwargs):
        """Gate only the refresh form's translate call."""
        translate_calls["count"] += 1
        if translate_calls["count"] == 2:
            entered_translate.set()
            await release_translate.wait()
        return "tip"

    real_remove = BlueprintFileStore.remove_blueprint_and_backups
    remove_calls = {"count": 0}

    def counting_remove(*args, **kwargs):
        """Count removal attempts, then delegate to the real removal."""
        remove_calls["count"] += 1
        return real_remove(*args, **kwargs)

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            return_value=["automation.a"],
        ),
        patch.object(mock_repair_flow.coordinator, "async_translate", side_effect=gated_translate),
        patch.object(
            BlueprintFileStore, "remove_blueprint_and_backups", side_effect=counting_remove
        ),
        patch("homeassistant.helpers.issue_registry.async_delete_issue"),
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        assert form.get("type") == data_entry_flow.FlowResultType.FORM
        # The file changes to revision B before the confirmed submission.
        old_submission = _form_choice(form, "confirm_delete_in_use")
        bp_file.write_text("blueprint:\n  name: B\n", encoding="utf-8")
        first = asyncio.create_task(mock_repair_flow.async_step_delete_blueprint(old_submission))
        duplicate = None
        try:
            await asyncio.wait_for(entered_translate.wait(), timeout=10)
            if during_refresh:
                duplicate = await asyncio.wait_for(
                    mock_repair_flow.async_step_delete_blueprint(old_submission), timeout=10
                )
                assert duplicate.get("type") == data_entry_flow.FlowResultType.FORM
                assert duplicate.get("errors") == {"confirm_delete_in_use": "confirmation_required"}
                assert remove_calls["count"] == 1
                assert bp_file.exists()
        except BaseException:
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            raise
        finally:
            release_translate.set()
        refreshed = await asyncio.wait_for(first, timeout=10)
        assert refreshed.get("type") == data_entry_flow.FlowResultType.FORM
        assert bp_file.exists()
        fresh_submission = _form_choice(refreshed, "confirm_delete_in_use")
        if duplicate is not None:
            duplicate_submission = _form_choice(duplicate, "confirm_delete_in_use")
            assert duplicate_submission == fresh_submission
            fresh_submission = duplicate_submission
        for _ in range(2):
            stale = await mock_repair_flow.async_step_delete_blueprint(old_submission)
            assert stale.get("type") == data_entry_flow.FlowResultType.FORM
            assert stale.get("errors") == {"confirm_delete_in_use": "confirmation_required"}
            assert remove_calls["count"] == 1
            assert bp_file.exists()
        result = await mock_repair_flow.async_step_delete_blueprint(fresh_submission)

    assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert not bp_file.exists()


@pytest.mark.asyncio
async def test_delete_failed_when_file_reappears(mock_repair_flow, tmp_path):
    """A remove reporting failure with the file present aborts delete_failed."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    form = await mock_repair_flow.async_step_delete_blueprint(None)
    assert form.get("type") == data_entry_flow.FlowResultType.FORM

    with (
        patch.object(
            BlueprintFileStore,
            "remove_blueprint_and_backups",
            return_value=False,
        ),
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete,
    ):
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
    assert result.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result.get("reason") == "delete_failed"
    assert bp_file.exists()
    mock_delete.assert_not_called()


@pytest.mark.asyncio
async def test_delete_capture_retry_on_resubmission(mock_repair_flow, tmp_path):
    """A first healthy capture redisplays the form; deletion needs a later submit."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow._delete_precondition_failed = True
    mock_repair_flow._delete_precondition = None

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            return_value=[],
        ),
        patch.object(
            mock_repair_flow, "_async_execute_delete", new_callable=AsyncMock
        ) as mock_execute,
    ):
        mock_execute.return_value = {
            "type": data_entry_flow.FlowResultType.ABORT,
            "reason": "delete_failed",
        }
        first = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )
        assert first.get("type") == data_entry_flow.FlowResultType.FORM
        mock_execute.assert_not_awaited()
        assert mock_repair_flow._delete_precondition is not None

        result = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )

    mock_execute.assert_awaited_once()
    assert result.get("reason") == "delete_failed"


@pytest.mark.asyncio
async def test_delete_cleanup_oserror_records_recovery_and_aborts(mock_repair_flow, tmp_path):
    """An OSError escaping cleanup is a partial deletion, not a crash."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow._delete_precondition = BlueprintFileStore.capture_precondition(str(bp_file))
    mock_repair_flow._delete_reviewed_bytes = b"blueprint:\n  name: Old\n"
    mock_repair_flow._delete_reviewed_consumers = frozenset()
    removal_calls = 0
    removals_at_record: list[int] = []

    async def record_reload(*_args, **_kwargs):
        """Capture how many removal attempts preceded this write."""
        removals_at_record.append(removal_calls)

    record_mock = AsyncMock(side_effect=record_reload)
    mock_repair_flow.coordinator.async_record_pending_reload = record_mock

    real_remove = BlueprintFileStore.remove_blueprint_and_backups

    def remove_and_raise(*args, **kwargs):
        """First call claims the original; the absent retry hits an I/O error."""
        nonlocal removal_calls
        removal_calls += 1
        if removal_calls == 1:
            real_remove(*args, **kwargs)
            return False
        raise OSError("io error")

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            return_value=[],
        ),
        patch.object(
            BlueprintFileStore,
            "remove_blueprint_and_backups",
            side_effect=remove_and_raise,
        ),
    ):
        result = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )

    target = (str(mock_repair_flow.domain), mock_repair_flow.relative_path)
    assert record_mock.await_args_list == [
        call(*target, raise_errors=True, deleting=None, provisional=True),
        call(*target, raise_errors=True, deleting=None, provisional=False),
    ]
    assert removals_at_record == [0, 2]
    assert result.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result.get("reason") == "delete_failed"
    # The absent-after-failure path restored the reviewed bytes for real.
    assert bp_file.read_text(encoding="utf-8") == "blueprint:\n  name: Old\n"


@pytest.mark.asyncio
async def test_delete_reconcile_failure_still_completes(mock_repair_flow, tmp_path):
    """A reconcile failure after removal still deletes the issue and returns."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow.coordinator.hass.services.has_service = MagicMock(return_value=False)
    mock_repair_flow.coordinator.async_record_pending_reload = AsyncMock()
    mock_repair_flow.coordinator.async_reconcile_reload_services = AsyncMock(
        side_effect=RuntimeError("reload boom")
    )
    mock_repair_flow.coordinator.async_request_refresh = AsyncMock()
    form = await mock_repair_flow.async_step_delete_blueprint(None)
    assert form.get("type") == data_entry_flow.FlowResultType.FORM

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            return_value=[],
        ),
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete,
    ):
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )

    assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert not bp_file.exists()
    mock_delete.assert_called_once()
    mock_repair_flow.coordinator.async_reconcile_reload_services.assert_awaited_once()
    mock_repair_flow.coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_preserved_replacement_recovery_failure_aborts_distinctly(
    mock_repair_flow, tmp_path
):
    """A preserved replacement whose recovery save fails aborts with its own reason."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow._delete_precondition = BlueprintFileStore.capture_precondition(str(bp_file))
    mock_repair_flow._delete_reviewed_consumers = frozenset()
    record_calls = {"count": 0}

    async def record_side_effect(*_args, **_kwargs):
        """Succeed the pre-mutation record, fail every later record."""
        record_calls["count"] += 1
        if record_calls["count"] > 1:
            raise OSError("disk full")

    mock_repair_flow.coordinator.async_record_pending_reload = AsyncMock(
        side_effect=record_side_effect
    )
    real_remove = BlueprintFileStore.remove_blueprint_and_backups
    removal_calls = {"count": 0}
    replacement = "blueprint:\n  name: Replacement\n"

    def remove_with_replacement(path, precondition=None, remove_backups=True, **kwargs):
        """First call unlinks the original; the absent retry finds a replacement."""
        removal_calls["count"] += 1
        if removal_calls["count"] == 1:
            bp_file.unlink()
            return False
        bp_file.write_text(replacement, encoding="utf-8")
        return real_remove(path, precondition, remove_backups, **kwargs)

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            return_value=[],
        ),
        patch.object(
            BlueprintFileStore,
            "remove_blueprint_and_backups",
            side_effect=remove_with_replacement,
        ),
    ):
        result = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )

    assert result.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result.get("reason") == "delete_recovery_failed_preserved"
    # The distinct replacement bytes remain untouched after the failed save.
    assert bp_file.read_text(encoding="utf-8") == replacement


@pytest.mark.asyncio
async def test_change_url_reconcile_failure_still_completes(mock_repair_flow, hass):
    """A reconcile failure after publication still deletes the issue and returns."""
    content = "blueprint:\n  name: New\n"
    mock_repair_flow._pending_precondition = FileRevisionPrecondition.missing()
    mock_repair_flow.coordinator.async_reconcile_reload_services = AsyncMock(
        side_effect=RuntimeError("reload boom")
    )
    mock_repair_flow.coordinator.async_request_refresh = AsyncMock()
    mock_repair_flow.coordinator.data = {mock_repair_flow.path: {}}

    def _fake_install(*_args, **kwargs):
        """Populate progress like a deferred install."""
        progress = kwargs["install_progress"]
        progress.prepared = PreparedBlueprintInstall(
            real_path=mock_repair_flow.path,
            parsed=None,
            blueprint_block=None,
            functional_domain="automation",
            current=None,
            name="New",
            source_url=kwargs.get("source_url"),
            relative_path=mock_repair_flow.relative_path,
            content=content,
        )
        progress.committed = True
        return "automation"

    with (
        patch.object(
            mock_repair_flow.coordinator,
            "async_install_blueprint",
            new_callable=AsyncMock,
            side_effect=_fake_install,
        ),
        patch.object(
            mock_repair_flow.coordinator,
            "async_publish_verified_blueprint_install",
            new_callable=AsyncMock,
            return_value="automation",
        ),
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as mock_delete,
    ):
        result = await mock_repair_flow._async_apply_new_url(content, "https://valid.url/test.yaml")
    assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    mock_delete.assert_called_once_with(hass, DOMAIN, "withdrawn_blueprint_12345")
    mock_repair_flow.coordinator.async_reconcile_reload_services.assert_awaited_once()
    mock_repair_flow.coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_cleanup_retry_mismatch_records_recovery_and_redisplays(
    mock_repair_flow, tmp_path
):
    """A recreated file during backup cleanup cannot bypass recovery recording."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow._delete_precondition = BlueprintFileStore.capture_precondition(str(bp_file))
    mock_repair_flow._delete_reviewed_consumers = frozenset()
    real_remove = BlueprintFileStore.remove_blueprint_and_backups
    removal_calls = 0
    removals_at_record: list[int] = []

    async def record_reload(*_args, **_kwargs):
        """Capture how many removal attempts preceded this write."""
        removals_at_record.append(removal_calls)

    record_mock = AsyncMock(side_effect=record_reload)
    mock_repair_flow.coordinator.async_record_pending_reload = record_mock

    def remove_with_replacement(path, precondition=None, remove_backups=True, **kwargs):
        """First call deletes the original; the retry finds a replacement."""
        nonlocal removal_calls
        removal_calls += 1
        if removal_calls == 1:
            bp_file.unlink()
            return False
        # The cleanup retry must use an absence precondition, leaving the
        # replacement that lands here completely untouched.
        assert precondition is not None
        assert precondition.must_exist is False
        bp_file.write_text("blueprint:\n  name: Replacement\n", encoding="utf-8")
        return real_remove(path, precondition, remove_backups, **kwargs)

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            return_value=[],
        ),
        patch.object(
            BlueprintFileStore,
            "remove_blueprint_and_backups",
            side_effect=remove_with_replacement,
        ),
    ):
        result = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )

    target = (str(mock_repair_flow.domain), mock_repair_flow.relative_path)
    assert record_mock.await_args_list == [
        call(*target, raise_errors=True, deleting=None, provisional=True),
        call(*target, raise_errors=True, deleting=None, provisional=False),
    ]
    assert removals_at_record == [0, 2]
    assert result.get("type") == data_entry_flow.FlowResultType.FORM
    assert result.get("errors", {}).get("base") == "file_changed"
    # The refreshed form captured the replacement's actual revision and
    # preserved it; confirming again deletes that replacement.
    assert bp_file.read_text(encoding="utf-8") == "blueprint:\n  name: Replacement\n"
    assert mock_repair_flow._delete_precondition is not None
    assert mock_repair_flow._delete_precondition.content_hash == BlueprintFileStore._hash_file(
        str(bp_file)
    )
    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            return_value=[],
        ),
        patch("homeassistant.helpers.issue_registry.async_delete_issue"),
    ):
        result2 = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )
    assert result2.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert not bp_file.exists()


async def test_repairs_distinguish_unverified_replacement(mock_repair_flow):
    """A replacement without verification does not establish an installed file."""
    coordinator = mock_repair_flow.coordinator
    error = HomeAssistantError("Could not verify file")
    error.__cause__ = FileReplacementVerificationError("Destination disappeared")
    coordinator.async_install_blueprint = AsyncMock(side_effect=error)
    url = "https://example.com/new.yaml"
    content = "blueprint:\n  name: Candidate\n  domain: automation\n"
    result = await mock_repair_flow._async_apply_new_url(
        content, url, FileRevisionPrecondition.missing()
    )
    assert result.get("reason") == "replacement_unverified"
    flow = IncompatibleBlueprintRepairFlow(
        coordinator,
        "issue",
        {
            "path": mock_repair_flow.path,
            "relative_path": mock_repair_flow.relative_path,
            "domain": FunctionalDomain.AUTOMATION,
            "candidate_content": content,
        },
    )
    result = await flow._async_execute_auto_fix()
    assert result.get("reason") == "replacement_unverified"
    flow._pending_url = url
    flow._pending_content = content
    flow._pending_precondition = FileRevisionPrecondition.existing("reviewed")
    result = await flow._async_execute_fork_switch()
    assert result.get("reason") == "replacement_unverified"


@pytest.mark.asyncio
async def test_change_url_generic_failure_after_commit_records_recovery(mock_repair_flow, tmp_path):
    """A generic publish failure after commit aborts finalize_failed with recovery."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow._pending_precondition = BlueprintFileStore.capture_precondition(str(bp_file))
    mock_repair_flow.coordinator.async_record_pending_reload = AsyncMock()

    async def fake_install(*_args, **kwargs):
        """Mark the install committed, as the deferred installer would."""
        progress = kwargs["install_progress"]
        progress.committed = True
        progress.prepared = PreparedBlueprintInstall(
            real_path=str(bp_file),
            parsed=None,
            blueprint_block=None,
            functional_domain=FunctionalDomain.AUTOMATION,
            current=None,
            name="New",
            source_url="https://new.example/test.yaml",
            relative_path="automation/blueprint.yaml",
            content="blueprint:\n  name: New\n",
        )
        return FunctionalDomain.AUTOMATION

    mock_repair_flow.coordinator.async_install_blueprint = AsyncMock(side_effect=fake_install)
    mock_repair_flow.coordinator.async_publish_verified_blueprint_install = AsyncMock(
        side_effect=RuntimeError("boom")
    )
    result = await mock_repair_flow._async_apply_new_url(
        "blueprint:\n  name: New\n", "https://new.example/test.yaml"
    )
    assert result.get("type") == data_entry_flow.FlowResultType.ABORT
    assert result.get("reason") == "finalize_failed"
    mock_repair_flow.coordinator.async_record_pending_reload.assert_awaited_once_with(
        str(mock_repair_flow.domain), mock_repair_flow.relative_path, raise_errors=True
    )

    # A generic pre-commit failure aborts as patch_failed instead.
    mock_repair_flow.coordinator.async_install_blueprint = AsyncMock(
        side_effect=RuntimeError("boom")
    )
    result2 = await mock_repair_flow._async_apply_new_url(
        "blueprint:\n  name: New\n", "https://new.example/test.yaml"
    )
    assert result2.get("reason") == "patch_failed"


@pytest.mark.asyncio
async def test_confirm_risks_duplicate_submission_while_applying_shows_form(mock_repair_flow):
    """A second PROCEED while the first apply runs redisplays the form."""
    mock_repair_flow._pending_content = "blueprint:\n  name: New\n"
    mock_repair_flow._pending_canonical_url = "https://canonical.url/test.yaml"
    mock_repair_flow._pending_precondition = FileRevisionPrecondition.missing()
    mock_repair_flow.coordinator.async_format_blueprint_notes = AsyncMock(return_value="report")
    submission = await _risk_submission(mock_repair_flow)

    with patch.object(
        mock_repair_flow, "_async_apply_new_url", new_callable=AsyncMock
    ) as mock_apply:
        mock_repair_flow._apply_in_progress = True
        result = await mock_repair_flow.async_step_confirm_risks(submission)
        mock_apply.assert_not_awaited()
        mock_repair_flow._apply_in_progress = False
        await mock_repair_flow.async_step_confirm_risks(submission)
        mock_apply.assert_awaited_once()

    assert result.get("type") == data_entry_flow.FlowResultType.FORM
    assert result.get("step_id") == "confirm_risks"


@pytest.mark.parametrize(
    "interruption", ["commit", "reload", "edit", "manual", "fork_before", "fork_after", "refresh"]
)
async def test_auto_fix_pin_restart(coordinator, tmp_path, interruption):
    """Restart recovers the reviewed pin without reinstalling or overriding newer decisions."""
    rel = "automation/bp.yaml"
    bp = tmp_path / "blueprints" / rel
    bp.parent.mkdir(parents=True)
    bp.write_bytes(b"original")
    path = str(bp)
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._persisted_metadata[rel] = {"remote_hash": "incompatible"}
    flow = IncompatibleBlueprintRepairFlow(
        coordinator,
        "issue",
        {
            "path": path,
            "relative_path": rel,
            "domain": FunctionalDomain.AUTOMATION,
            "candidate_content": "blueprint:\n  name: Candidate\n  domain: automation\n",
            "candidate_source_file_hash": BlueprintFileStore._hash_file(path),
        },
    )
    writes = []
    save = coordinator._store.async_save

    async def capture(payload):
        """Record the precommit intent and the last write before reload."""
        await save(payload)
        writes.append(copy.deepcopy(payload))

    coordinator._store.async_save = capture
    if interruption == "refresh":

        async def fail_reload(_domains):
            """The repair still owns the pin until it aborts."""
            assert rel not in coordinator._startup_pin_retries
            raise HomeAssistantError("reload failed")

        coordinator.async_reconcile_reload_services.side_effect = fail_reload
        result = await flow._async_execute_auto_fix()
        assert result.get("reason") == "finalize_failed"
        coordinator.async_reconcile_reload_services.side_effect = None
        await coordinator._async_retry_pending_reloads()
        assert coordinator._persisted_metadata[rel]["pinned"]
        assert not coordinator._pending_auto_fix_pins
        assert not coordinator._startup_pin_retries
        return
    coordinator.async_reconcile_reload_services.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await flow._async_execute_auto_fix()
    payload = writes[0] if interruption == "commit" else writes[-1]
    if interruption == "edit":
        bp.write_bytes(b"edited")
    elif interruption == "manual":
        payload["metadata"][rel].update(pinned=True, pinned_reason="manual")
    elif interruption.startswith("fork_"):
        reviewed = bp.read_bytes()
        writes.clear()
        await coordinator.async_install_blueprint(
            path,
            "blueprint:\n  name: Fork\n  domain: automation\n",
            reload_services=False,
            backup=False,
            source_url="https://example.com/fork.yaml",
            prefer_source_url=True,
        )
        # The same pre-worker storage record can survive either side of the link.
        payload = writes[0]
        if interruption == "fork_before":
            bp.write_bytes(reviewed)
    fresh = BlueprintUpdateCoordinator(
        coordinator.hass, coordinator.config_entry, timedelta(hours=24)
    )
    fresh._store.async_load = AsyncMock(return_value=payload)
    await fresh.async_setup()
    row = fresh._persisted_metadata[rel]
    assert fresh._durable_payload is not None
    assert "pending_auto_fix_pins" not in fresh._durable_payload
    if interruption in ("edit", "fork_after"):
        assert not row.get("pinned")
    elif interruption == "manual":
        assert row["pinned_reason"] == "manual"
    else:
        metadata = fresh._durable_payload["metadata"]
        assert isinstance(metadata, dict)
        assert metadata[rel]["pinned"]
        assert row["upstream_incompatible_hash"] == "incompatible"
    assert bp.with_suffix(".yaml.bak.1").read_bytes() == b"original"


@pytest.mark.parametrize("rollback", [True, False])
async def test_startup_pin_retry_waits_for_install(coordinator, tmp_path, rollback):
    """Only a committed install can supersede an interrupted Auto Fix."""
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    rel = "automation/bp.yaml"
    bp = tmp_path / "blueprints" / rel
    bp.parent.mkdir(parents=True)
    bp.write_bytes(b"reviewed")
    marker = {
        "local_file_hash": BlueprintFileStore._hash_file(str(bp)),
        "pin_snapshot": coordinator._current_pin_snapshot(rel),
    }
    coordinator._store.async_load = AsyncMock(return_value={"pending_auto_fix_pins": {rel: marker}})
    with patch.object(BlueprintFileStore, "confirm_file_commit", return_value=False):
        await coordinator.async_setup()
    async with coordinator._file_store.transaction(str(bp)):
        original = coordinator._pending_auto_fix_pins.pop(rel)
        retry = asyncio.create_task(coordinator._async_retry_startup_pins())
        await asyncio.sleep(0)
        if rollback:
            coordinator._pending_auto_fix_pins[rel] = original
    await asyncio.wait_for(retry, timeout=5)
    assert bool(coordinator._persisted_metadata.get(rel, {}).get("pinned")) == rollback
    assert rel not in coordinator._startup_pin_retries


@pytest.mark.parametrize("failure", ["storage", "edit", "sync"])
async def test_auto_fix_pin_recovery_isolates_failures(coordinator, tmp_path, failure):
    """Failed recovery preserves retryable intents and lets later pins complete."""
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    first, second = "automation/first.yaml", "automation/second.yaml"
    root = tmp_path / "blueprints"
    (root / first).parent.mkdir(parents=True)
    pending = {}
    for rel in (first, second):
        (root / rel).write_bytes(b"reviewed")
        pending[rel] = {
            "local_file_hash": BlueprintFileStore._hash_file(str(root / rel)),
            "pin_snapshot": coordinator._current_pin_snapshot(rel),
        }
    coordinator._store.async_load = AsyncMock(return_value={"pending_auto_fix_pins": pending})
    save = coordinator._store.async_save

    async def save_with_failure(payload):
        """Interrupt the first pin between verification and publication."""
        if payload["metadata"].get(first, {}).get("pinned"):
            if failure == "storage":
                raise OSError("storage unavailable")
            (root / first).write_bytes(b"edited")
        await save(payload)

    coordinator._store.async_save = save_with_failure
    if failure == "sync":
        with patch.object(BlueprintFileStore, "confirm_file_commit", side_effect=[False, True]):
            await coordinator.async_setup()
    else:
        await coordinator.async_setup()

    durable = coordinator._durable_payload
    assert durable is not None
    metadata = durable["metadata"]
    assert isinstance(metadata, dict)
    assert metadata[second]["pinned"]
    assert not metadata.get(first, {}).get("pinned")
    assert durable.get("pending_auto_fix_pins", {}) == (
        {} if failure == "edit" else {first: pending[first]}
    )
    coordinator._store.async_save = save
    await coordinator._async_retry_pending_reloads()
    assert bool(coordinator._persisted_metadata.get(first, {}).get("pinned")) == (failure != "edit")
    assert "pending_auto_fix_pins" not in coordinator._durable_payload


@pytest.mark.parametrize(
    ("fork_switch", "failure"),
    [
        (fork, case)
        for fork in (False, True)
        for case in ("storage", "new_install", "new_pin", "edit", "cancel", "rollback", "restart")
    ]
    + [
        (True, "cancel_reload"),
        (False, "cancel_reload"),
        (False, "cancel_storage"),
        (False, "retry_remove"),
        (False, "retry_remove_on_return"),
        (False, "retry_cancel"),
        (False, "retry_unload"),
        (False, "retry_replace"),
        (False, "retry_replace_during_save"),
        (False, "seal_revert"),
        (True, "seal_revert"),
        (True, "schedule_failed"),
        (False, "later_edit"),
        (False, "seal_edit"),
        (True, "seal_edit"),
        (False, "final_edit"),
        (False, "final_rollback"),
        (False, "restart_sync"),
        (False, "seal_failure"),
        (True, "seal_failure"),
    ],
)
async def test_installed_repair_pin_finalization(
    coordinator, tmp_path, monkeypatch, caplog, fork_switch, failure
):
    """Pin changes require ownership through the final confirmed Store write."""
    rel = "automation/bp.yaml"
    bp = tmp_path / "blueprints" / rel
    bp.parent.mkdir(parents=True)
    bp.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp)
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    reviewed = BlueprintFileStore.capture_precondition(path)
    content = "blueprint:\n  name: Candidate\n  domain: automation\n"
    issue = {
        "path": path,
        "relative_path": rel,
        "domain": FunctionalDomain.AUTOMATION,
        "candidate_content": content,
        "candidate_source_file_hash": reviewed.content_hash,
    }
    coordinator._persisted_metadata[rel] = {"pinned": fork_switch}
    # A scanned live row carries the same pin snapshot as persisted metadata.
    coordinator.data = {path: {"pinned": fork_switch}}
    entry_id = coordinator.config_entry.entry_id
    coordinators = {entry_id: coordinator}
    coordinator.hass.data[DOMAIN] = {"coordinators": coordinators}
    flow = IncompatibleBlueprintRepairFlow(coordinator, "issue", issue)
    newer = "https://example.com/newer.yaml"
    save = coordinator._store.async_save
    accepted = []

    async def intervene(payload):
        """Change the file or cancel the submitter during the pin write."""
        if failure in ("rollback", "restart", "restart_sync") and accepted:
            raise OSError("rollback rejected")
        if (failure == "final_rollback" and len(accepted) == 2) or (
            failure == "seal_edit" and len(accepted) == 3
        ):
            raise OSError("rollback rejected")
        if (
            failure == "seal_failure"
            and len(accepted) == 3
            and "pin_retirement_evidence" not in payload
            and bool(payload["metadata"].get(rel, {}).get("pinned")) != fork_switch
        ):
            raise OSError("seal rejected")
        await save(payload)
        accepted.append(copy.deepcopy(payload))
        if (
            (failure in ("seal_edit", "seal_revert") and len(accepted) == 3)
            or failure in ("edit", "rollback")
            or (failure in ("final_edit", "final_rollback") and len(accepted) == 2)
        ):
            bp.write_text(content.replace("Candidate", "Edited"), encoding="utf-8")
        elif failure == "cancel":
            submitter.cancel()

    async def before_pin(_domains):
        """Intervene only after the repair install releases its transaction."""
        if failure in ("cancel_reload", "cancel_storage"):
            submitter.cancel()
        if failure in ("storage", "cancel_storage") or failure.startswith("retry_"):
            monkeypatch.setattr(
                coordinator._store, "async_save", AsyncMock(side_effect=OSError("disk full"))
            )
        elif failure == "new_pin":
            await coordinator.async_pin_blueprint(rel, path, "manual")
        elif failure == "new_install":
            await coordinator.async_install_blueprint(
                path,
                content.replace("Candidate", "Newer"),
                reload_services=False,
                source_url=newer,
                prefer_source_url=True,
            )
        else:
            monkeypatch.setattr(coordinator._store, "async_save", intervene)

    release_reload = asyncio.Event()
    reload_started = asyncio.Event()
    reload_task = None

    async def fork_reload(_domains, *, pending_only):
        """Observe dispatch independently of the repair's return."""
        nonlocal reload_task
        reload_task = asyncio.current_task()
        reload_started.set()
        if failure == "cancel_reload":
            submitter.cancel()
            await release_reload.wait()

    async def check_reload():
        """Require actual reconciliation, not just coroutine creation."""
        await asyncio.wait_for(reload_started.wait(), timeout=5)
        assert reload_task is not None
        await asyncio.wait_for(reload_task, timeout=5)
        coordinator.async_reconcile_reload_services.assert_awaited_once_with(
            ["automation"], pending_only=True
        )

    if fork_switch:
        coordinator.async_reconcile_reload_services.side_effect = fork_reload
    if fork_switch and failure != "cancel_reload":
        finalize = coordinator.async_finalize_repair_pin

        async def intervene_before_unpin(*args, **kwargs):
            """Race the fork decision after installation, before acquiring the pin lock."""
            await before_pin(None)
            await finalize(*args, **kwargs)
            if failure == "schedule_failed":
                monkeypatch.setattr(
                    coordinator.hass,
                    "async_create_background_task",
                    MagicMock(side_effect=RuntimeError("stopped")),
                )

        monkeypatch.setattr(coordinator, "async_finalize_repair_pin", intervene_before_unpin)
    elif not fork_switch:
        coordinator.async_reconcile_reload_services.side_effect = before_pin
    if failure == "retry_remove_on_return":
        show_retry = flow.async_step_retry_pin

        async def remove_on_return():
            """Close the flow after rendering but before returning to the submitter."""
            form = await show_retry()
            flow.async_remove()
            return form

        monkeypatch.setattr(flow, "async_step_retry_pin", remove_on_return)

    with patch("homeassistant.helpers.issue_registry.async_delete_issue") as delete_issue:
        if fork_switch:
            flow._pending_precondition = reviewed
            flow._pending_url = "https://example.com/fork.yaml"
            flow._pending_content = content
            submission = flow._async_execute_fork_switch()
        else:
            form = await flow.async_step_auto_fix()
            submission = flow.async_step_auto_fix(_form_choice(form, "confirm_apply"))
        submitter = asyncio.create_task(submission)
        if failure in ("cancel", "cancel_reload", "cancel_storage"):
            try:
                async with asyncio.timeout(5):
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.shield(submitter)
            finally:
                release_reload.set()
            if failure == "cancel_storage":
                delete_issue.assert_not_called()
                assert not coordinator._persisted_metadata[rel].get("pinned")
                monkeypatch.setattr(coordinator._store, "async_save", save)
                coordinator.async_reconcile_reload_services.side_effect = None
                await coordinator._async_retry_pending_reloads()
                assert coordinator._persisted_metadata[rel]["pinned"]
                assert rel not in coordinator._pending_auto_fix_pins
                return
            delete_issue.assert_called_once()
            assert bool(coordinator._persisted_metadata[rel].get("pinned")) != fork_switch
            if fork_switch:
                await check_reload()
            return
        result = await submitter
        if failure in ("later_edit", "schedule_failed"):
            assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
            delete_issue.assert_called_once()
            if failure == "schedule_failed":
                schedule = coordinator.hass.async_create_background_task
                schedule.assert_called_once_with(ANY, name=f"{DOMAIN}_fork_reload")
                assert any(
                    record.exc_info and record.exc_info[1] is schedule.side_effect
                    for record in caplog.records
                )
                coordinator.async_request_refresh.assert_awaited_once()
                return
            bp.write_text(content.replace("Candidate", "Edited"), encoding="utf-8")
            fresh = BlueprintUpdateCoordinator(
                coordinator.hass, coordinator.config_entry, timedelta(hours=24)
            )
            fresh._store.async_load = AsyncMock(return_value=accepted[-1])
            fresh._store.async_save = save
            await fresh.async_setup()
            assert fresh._persisted_metadata[rel]["pinned"]
            return
        delete_issue.assert_not_called()
        if fork_switch:
            await check_reload()
        if failure.startswith("retry_"):
            assert result.get("step_id") == "retry_pin"
            if failure == "retry_remove_on_return":
                assert flow._pending_pin is None
                assert rel in coordinator._startup_pin_retries
                return
            assert rel not in coordinator._startup_pin_retries
            if failure == "retry_remove":
                flow.async_remove()
            elif failure == "retry_cancel":

                async def cancel_retry(_payload):
                    """Cancel the submitter while the owned save is failing."""
                    retry_task.cancel()
                    raise OSError("disk full")

                monkeypatch.setattr(coordinator._store, "async_save", cancel_retry)
                retry_task = asyncio.create_task(flow.async_step_retry_pin({}))
                with pytest.raises(asyncio.CancelledError):
                    await retry_task
            elif failure == "retry_replace_during_save":

                async def replace_during_save(payload):
                    """Replace the coordinator before issue bookkeeping."""
                    coordinators[entry_id] = MagicMock(spec=BlueprintUpdateCoordinator)
                    await save(payload)

                monkeypatch.setattr(coordinator._store, "async_save", replace_during_save)
                retry = await flow.async_step_retry_pin({})
                assert retry.get("reason") == "finalize_failed"
                delete_issue.assert_not_called()
                return
            else:
                if failure == "retry_unload":
                    coordinators.clear()
                else:
                    coordinators[entry_id] = MagicMock(spec=BlueprintUpdateCoordinator)
                with patch.object(coordinator, "async_finalize_repair_pin") as finalize:
                    retry = await flow.async_step_retry_pin({})
                    assert retry.get("reason") == "finalize_failed"
                    finalize.assert_not_called()
            delete_issue.assert_not_called()
            assert flow._pending_pin is None
            assert coordinator._startup_pin_retries[rel] is coordinator._pending_auto_fix_pins[rel]
            if failure in ("retry_remove", "retry_cancel"):
                monkeypatch.setattr(coordinator._store, "async_save", save)
                coordinator.async_reconcile_reload_services.side_effect = None
                await coordinator._async_retry_pending_reloads()
                assert coordinator._persisted_metadata[rel]["pinned"]
                assert rel not in coordinator._pending_auto_fix_pins
            return
        if failure == "storage" and not fork_switch:
            assert result.get("step_id") == "retry_pin"
            monkeypatch.setattr(coordinator._store, "async_save", save)
            with patch.object(coordinator, "async_install_blueprint") as install:
                retry = await flow.async_step_retry_pin({})
                install.assert_not_called()
            assert retry.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
            assert coordinator._durable_payload["metadata"][rel]["pinned"]
            delete_issue.assert_called_once()
            return

    if failure in ("rollback", "final_rollback", "restart", "restart_sync"):
        assert len(accepted) == (2 if failure == "final_rollback" else 1)
        assert bool(accepted[-1]["metadata"][rel].get("pinned")) != fork_switch
        fresh = BlueprintUpdateCoordinator(
            coordinator.hass, coordinator.config_entry, timedelta(hours=24)
        )
        fresh._store.async_save = save
        fresh._store.async_load = AsyncMock(return_value=accepted[-1])
        if failure == "restart_sync":
            assert rel in accepted[0]["pending_auto_fix_pins"]
            with patch.object(BlueprintFileStore, "confirm_file_commit", return_value=False):
                await fresh.async_setup()
            assert not fresh._persisted_metadata[rel].get("pinned")
            assert rel in fresh._pending_auto_fix_pins
            await fresh._async_retry_pending_reloads()
            assert fresh._durable_payload is not None
            metadata = fresh._durable_payload["metadata"]
            assert isinstance(metadata, dict)
            assert metadata[rel]["pinned"]
            assert "pending_auto_fix_pins" not in fresh._durable_payload
        else:
            await fresh.async_setup()
        expected = fork_switch if failure.endswith("rollback") else not fork_switch
        assert bool(fresh._persisted_metadata[rel].get("pinned")) == expected
    elif failure == "seal_edit":
        assert result.get("reason") == "file_changed"
        assert len(accepted) == 3
        assert bool(coordinator._persisted_metadata[rel].get("pinned")) == fork_switch
        assert bool(coordinator.data[path].get("pinned")) == fork_switch
        fresh = BlueprintUpdateCoordinator(
            coordinator.hass, coordinator.config_entry, timedelta(hours=24)
        )
        fresh._store.async_save = save
        fresh._store.async_load = AsyncMock(return_value=accepted[-1])
        await fresh.async_setup()
        assert fresh._current_pin_snapshot(rel) == coordinator._current_pin_snapshot(rel)
        monkeypatch.setattr(coordinator._store, "async_save", save)
        save.reset_mock()
        await coordinator._async_save_metadata(skip_filter=True)
        save.assert_awaited_once()
        retried = save.call_args.args[0]
        assert "pin_retirement_evidence" not in retried
        assert bool(retried["metadata"][rel].get("pinned")) == fork_switch
    elif failure in ("edit", "final_edit", "seal_revert"):
        assert result.get("reason") == "file_changed"
        assert bool(coordinator._persisted_metadata[rel].get("pinned")) == fork_switch
        assert bool(coordinator._durable_payload["metadata"][rel].get("pinned")) == fork_switch
    elif failure == "seal_failure":
        if fork_switch:
            assert result.get("reason") == "finalize_failed"
            assert "seal rejected" in (result.get("description_placeholders") or {})["error"]
        else:
            assert result.get("step_id") == "retry_pin"
        assert bool(coordinator._persisted_metadata[rel].get("pinned")) == fork_switch
        assert bool(coordinator.data[path].get("pinned")) == fork_switch
        assert len(accepted) == 4
        assert "pin_retirement_evidence" not in accepted[-1]
        assert bool(accepted[-1]["metadata"][rel].get("pinned")) == fork_switch
    elif failure == "storage":
        assert result.get("reason") == "finalize_failed"
        assert "disk full" in (result.get("description_placeholders") or {})["error"]
    elif failure == "new_pin":
        assert result.get("reason") == "finalize_failed"
        assert "pin changed" in (result.get("description_placeholders") or {})["error"]
        assert coordinator._persisted_metadata[rel]["pinned_reason"] == "manual"
    else:
        assert result.get("reason") == "file_changed"
        assert coordinator._persisted_metadata[rel]["source_url"] == newer
        assert coordinator.data[path]["source_url"] == newer
        assert bool(coordinator._persisted_metadata[rel].get("pinned")) == fork_switch


@pytest.mark.asyncio
async def test_change_url_semantic_hash_failure_is_not_semantic_sync(mock_repair_flow, tmp_path):
    """A snapshot-hash failure degrades classification, not the review."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock(
        return_value=(
            "blueprint:\n  name: New\n",
            "https://canonical.url/test.yaml",
            "author",
            "name",
            None,
        )
    )
    mock_repair_flow.coordinator._detect_risks_for_update = AsyncMock(return_value=[])

    with patch(
        "custom_components.blueprints_updater.repairs.hash_content",
        side_effect=ValueError("hash boom"),
    ):
        result = await mock_repair_flow.async_step_change_url(
            {"url": "https://valid.url/test.yaml"}
        )

    assert result.get("step_id") == "confirm_risks"
    assert mock_repair_flow._is_semantic_sync is False


@pytest.mark.asyncio
async def test_await_owned_shielded_reraises_cancellation_after_settle():
    """Caller cancellation is re-raised only after the owned task settles."""
    import asyncio as _asyncio

    from custom_components.blueprints_updater.coordinator import (
        _await_owned_task as await_owned_task,
    )

    release = _asyncio.Event()
    finished: list[str] = []

    async def owned():
        """Complete only when released by the test."""
        await release.wait()
        finished.append("done")
        return "result"

    task = _asyncio.ensure_future(owned())
    caller = _asyncio.ensure_future(await_owned_task(task))
    # Uncancelled callers simply receive the owned result.
    await _asyncio.sleep(0)
    release.set()
    assert await _asyncio.wait_for(caller, timeout=10) == "result"
    assert finished == ["done"]

    release2 = _asyncio.Event()
    started2 = _asyncio.Event()
    finished.clear()

    async def owned2():
        """Complete only when released; records completion."""
        started2.set()
        await release2.wait()
        finished.append("done2")
        return "result2"

    task2 = _asyncio.ensure_future(owned2())
    caller2 = _asyncio.ensure_future(await_owned_task(task2))
    try:
        await _asyncio.wait_for(started2.wait(), timeout=10)
        caller2.cancel("original cancellation")
        await _asyncio.sleep(0)
        assert not caller2.done()
        assert not task2.done()
        release2.set()
        done, _ = await _asyncio.wait({caller2}, timeout=10)
        assert caller2 in done, "Caller did not finish after the owned task settled"
        with pytest.raises(_asyncio.CancelledError, match="original cancellation"):
            await caller2
    finally:
        for pending in (caller2, task2):
            if not pending.done():
                pending.cancel()
        await _asyncio.gather(caller2, task2, return_exceptions=True)
    assert finished == ["done2"]

    # An already-completed task returns its result without awaiting.
    async def _immediate():
        """Return a value without suspending."""
        return "instant"

    task3 = _asyncio.ensure_future(_immediate())
    assert await _asyncio.wait_for(task3, timeout=10) == "instant"
    assert await await_owned_task(task3) == "instant"


@pytest.mark.asyncio
async def test_await_owned_shielded_cancel_and_exception_edges():
    """Cancellation wins over a late task exception; inner cancel propagates."""
    import asyncio as _asyncio

    from custom_components.blueprints_updater.coordinator import (
        _await_owned_task as await_owned_task,
    )

    release = _asyncio.Event()
    started = _asyncio.Event()

    async def failing_owned():
        """Fail only when released by the test."""
        started.set()
        await release.wait()
        raise ValueError("owned failure")

    loop = _asyncio.get_running_loop()
    unretrieved: list[dict] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: unretrieved.append(ctx))
    task: _asyncio.Task[str] | None = _asyncio.ensure_future(failing_owned())
    caller = _asyncio.ensure_future(await_owned_task(task))
    try:
        await _asyncio.wait_for(started.wait(), timeout=10)
        caller.cancel("original cancellation")
        await _asyncio.sleep(0)
        assert not caller.done()
        assert not task.done()
        release.set()
        done, _ = await _asyncio.wait({caller}, timeout=10)
        assert caller in done, "Caller did not finish after the owned task failed"
        with pytest.raises(_asyncio.CancelledError, match="original cancellation"):
            await caller
        # The helper consumed the owned exception: dropping the task
        # must not surface it as unretrieved through the loop handler.
        task = None
        import gc as _gc

        _gc.collect()
        for _ in range(5):
            await _asyncio.sleep(0)
        assert unretrieved == []
    finally:
        remaining = [pending for pending in (caller, task) if pending is not None]
        for pending in remaining:
            if not pending.done():
                pending.cancel()
        await _asyncio.gather(*remaining, return_exceptions=True)
        loop.set_exception_handler(previous_handler)

    never = _asyncio.Event()

    async def hanging_owned():
        """Wait forever unless cancelled externally."""
        await never.wait()
        return "unreachable"

    task2 = _asyncio.ensure_future(hanging_owned())
    outcome: list[str] = []

    async def runner():
        """Record how the inner cancellation is attributed."""
        try:
            await await_owned_task(task2)
        except _asyncio.CancelledError:
            outcome.append("inner-cancelled")
            return
        outcome.append("no-error")

    runner_task = _asyncio.ensure_future(runner())
    await _asyncio.sleep(0)
    task2.cancel()
    await _asyncio.wait_for(runner_task, timeout=10)
    assert outcome == ["inner-cancelled"]


@pytest.mark.parametrize("rollback_fails", [False, True])
@pytest.mark.parametrize("save_fails", [False, True])
async def test_delete_mismatch_recovery_failure_reports_actual_path_state(
    mock_repair_flow, tmp_path, rollback_fails, save_fails
):
    """A confirmed reload record cannot stand in for a successful relink."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow._delete_precondition = BlueprintFileStore.capture_precondition(str(bp_file))
    mock_repair_flow._delete_reviewed_consumers = frozenset()
    mock_repair_flow.coordinator.async_record_pending_reload = AsyncMock(
        side_effect=[None, OSError("disk full") if save_fails else None]
    )

    real_replace = os.replace
    real_link = os.link
    edited = "blueprint:\n  name: Edited before claim\n"

    def edit_before_claim(src, dst):
        """Change the file after the precondition check, before the real rename."""
        if src == str(bp_file):
            bp_file.write_text(edited, encoding="utf-8")
        real_replace(src, dst)

    def relink(src, dst, *args, **kwargs):
        """Optionally fail the claim rollback without losing its bytes."""
        if rollback_fails and dst == str(bp_file):
            raise OSError("could not relink claim")
        return real_link(src, dst, *args, **kwargs)

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            return_value=[],
        ),
        patch.object(os, "replace", side_effect=edit_before_claim),
        patch.object(os, "link", side_effect=relink),
    ):
        result = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )

    if not rollback_fails and not save_fails:
        assert result.get("errors") == {"base": "file_changed"}
        assert bp_file.read_text(encoding="utf-8") == edited
        return
    assert result.get("type") == data_entry_flow.FlowResultType.ABORT
    if rollback_fails:
        assert result.get("reason") == "delete_recovery_failed"
        assert not bp_file.exists()
        (claim,) = tmp_path.glob(".*.delete")
        assert claim.read_text(encoding="utf-8") == edited
    else:
        assert result.get("reason") == "delete_recovery_failed_preserved"
        assert bp_file.read_text(encoding="utf-8") == edited


@pytest.mark.asyncio
async def test_change_url_concurrent_submission_does_not_mispair_review(mock_repair_flow, tmp_path):
    """A second change_url while a review runs cannot pair diff and candidate."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    contents = {
        "https://a.example/test.yaml": "blueprint:\n  name: AAA\n",
        "https://b.example/test.yaml": "blueprint:\n  name: BBB\n",
    }
    started = asyncio.Event()
    release = asyncio.Event()
    fetch_calls = {"count": 0}

    async def gated_fetch(url):
        """Block the first fetch so a second submission overlaps it."""
        fetch_calls["count"] += 1
        if fetch_calls["count"] == 1:
            started.set()
            await release.wait()
        return (contents[url], url, "author", "name", None)

    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock(side_effect=gated_fetch)
    mock_repair_flow.coordinator._detect_risks_for_update = AsyncMock(return_value=[])

    first = asyncio.create_task(
        mock_repair_flow.async_step_change_url({"url": "https://a.example/test.yaml"})
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        second_task = asyncio.create_task(
            mock_repair_flow.async_step_change_url({"url": "https://b.example/test.yaml"})
        )
        second = await asyncio.wait_for(second_task, timeout=10)
        assert second.get("step_id") == "change_url"
        assert fetch_calls["count"] == 1
    finally:
        release.set()
        try:
            first_result = await asyncio.wait_for(first, timeout=10)
        except TimeoutError:
            first.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await first
            raise
    assert first_result.get("step_id") == "confirm_risks"
    assert mock_repair_flow._pending_content == contents["https://a.example/test.yaml"]
    assert mock_repair_flow._pending_canonical_url == "https://a.example/test.yaml"

    third = await mock_repair_flow.async_step_change_url({"url": "https://b.example/test.yaml"})
    assert third.get("step_id") == "confirm_risks"
    assert mock_repair_flow._pending_content == contents["https://b.example/test.yaml"]


@pytest.mark.asyncio
@pytest.mark.parametrize("deleting", [False, True])
async def test_risk_actions_blocked_during_mutation(mock_repair_flow, deleting):
    """No risk action dispatches during apply or delete."""
    mock_repair_flow._apply_in_progress = not deleting
    mock_repair_flow._delete_in_progress = deleting
    mock_repair_flow._pending_content = "blueprint:\n  name: Pending\n"
    mock_repair_flow._pending_canonical_url = "https://example.com/bp.yaml"
    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock()

    blocked_url = await mock_repair_flow.async_step_confirm_risks(
        {"risk_action": RepairRiskAction.DIFFERENT_URL}
    )
    assert blocked_url.get("step_id") == "confirm_risks"

    with patch.object(
        mock_repair_flow, "_async_execute_stop_tracking", new_callable=AsyncMock
    ) as mock_stop:
        blocked_stop = await mock_repair_flow.async_step_confirm_risks(
            {"risk_action": RepairRiskAction.STOP_TRACKING}
        )
        assert blocked_stop.get("step_id") == "confirm_risks"
        mock_stop.assert_not_awaited()
        blocked_step_stop = await mock_repair_flow.async_step_stop_tracking()
        assert blocked_step_stop.get("step_id") == ("init" if deleting else "confirm_risks")
        mock_stop.assert_not_awaited()

    blocked_change = await mock_repair_flow.async_step_change_url(
        {"url": "https://b.example/test.yaml"}
    )
    assert blocked_change.get("step_id") == "change_url"
    mock_repair_flow.coordinator._async_fetch_import_data.assert_not_awaited()

    # Control: with no mutation active, stop-tracking dispatches again.
    mock_repair_flow._apply_in_progress = False
    mock_repair_flow._delete_in_progress = False
    with patch.object(
        mock_repair_flow, "_async_execute_stop_tracking", new_callable=AsyncMock
    ) as mock_stop:
        mock_stop.return_value = {"type": data_entry_flow.FlowResultType.CREATE_ENTRY}
        allowed = await mock_repair_flow.async_step_stop_tracking()
        assert allowed.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
        mock_stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_duplicate_delete_execution_redisplays_form(mock_repair_flow, tmp_path):
    """A second delete execution while one runs cannot delete twice."""
    bp_file = tmp_path / "blueprint.yaml"
    bp_file.write_text("blueprint:\n  name: Test\n", encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    mock_repair_flow._delete_in_progress = True
    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            return_value=[],
        ),
        patch.object(
            BlueprintFileStore, "remove_blueprint_and_backups", return_value=True
        ) as mock_remove,
    ):
        result = await mock_repair_flow._async_execute_delete()
    assert result.get("type") == data_entry_flow.FlowResultType.FORM
    assert result.get("step_id") == "delete_blueprint"
    mock_remove.assert_not_called()
    assert bp_file.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("sync_fails", [False, True])
async def test_delete_failed_cleanup_late_consumer_restores_reviewed(
    mock_repair_flow, tmp_path, sync_fails
):
    """A late consumer at failed cleanup restores instead of delete_failed."""
    bp_file = tmp_path / "blueprint.yaml"
    reviewed = "blueprint:\n  name: Reviewed\n  domain: automation\n"
    bp_file.write_text(reviewed, encoding="utf-8")
    backup_content = "blueprint:\n  name: Backup\n  domain: automation\n"
    (tmp_path / "blueprint.yaml.bak.1").write_text(backup_content, encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    attached = {"value": False}

    def usage_lookup(*_args):
        """Report the late consumer only during the backups phase."""
        return ["automation.new"] if attached["value"] else []

    real_remove = BlueprintFileStore.remove_blueprint_and_backups
    from custom_components.blueprints_updater import file_store

    sync = file_store._fsync_dir

    def sync_restore(directory):
        """Fail only the rollback sync after relinking the active claim."""
        if sync_fails and attached["value"] and bp_file.exists():
            raise OSError("unconfirmed relink")
        return sync(directory)

    def remove_failing_cleanup(*args, **kwargs):
        """Remove live file; fail (attaching a consumer) in backups phase."""
        if kwargs.get("remove_backups") is True or (len(args) > 2 and args[2] is True):
            attached["value"] = True
            return False
        return real_remove(*args, **kwargs)

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            side_effect=usage_lookup,
        ),
        patch.object(
            BlueprintFileStore, "remove_blueprint_and_backups", side_effect=remove_failing_cleanup
        ),
        patch.object(file_store, "_fsync_dir", side_effect=sync_restore),
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        assert form.get("type") == data_entry_flow.FlowResultType.FORM
        result = await mock_repair_flow.async_step_delete_blueprint(
            _delete_submission(mock_repair_flow)
        )

    # The cleanup-failure branch rechecks usage: redisplay, live restored.
    if sync_fails:
        assert result.get("reason") == "delete_recovery_unknown"
        assert BlueprintFileStore._find_orphaned_claims(str(bp_file))
    else:
        assert result.get("type") == data_entry_flow.FlowResultType.FORM
    assert bp_file.read_text(encoding="utf-8") == reviewed
    assert (tmp_path / "blueprint.yaml.bak.1").read_text(encoding="utf-8") == backup_content
    assert str(mock_repair_flow.domain) in mock_repair_flow.coordinator._pending_reloads


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "consumer",
        "consumer_and_failed_save",
        "replacement",
        "new_backup",
        "edited_claim",
        "edited_at_retirement",
        "replacement_at_retirement",
        "replacement_during_active_sync",
        "backup_during_active_sync",
        "backup_before_retirement",
        "active_verification_failure",
        "verification_failure",
        "edited_backup_at_retirement",
        "active_sync_retried",
        "active_sync_unconfirmed",
        "replacement_during_backup_sync",
        "attached_during_unlink",
        "attached_after_backup_retirement",
        "backup_unlink_failed",
        "failed_save",
        "persistent_save_failure",
    ],
)
async def test_delete_change_at_final_record_preserves_backups(mock_repair_flow, tmp_path, change):
    """Changes or a failed final save prevent deletion of the reviewed revision."""
    bp_file = tmp_path / "blueprint.yaml"
    reviewed = "blueprint:\n  name: Reviewed\n  domain: automation\n"
    bp_file.write_text(reviewed, encoding="utf-8")
    backup_content = "blueprint:\n  name: Backup\n  domain: automation\n"
    replacement = "blueprint:\n  name: Replacement\n  domain: automation\n"
    (tmp_path / "blueprint.yaml.bak.1").write_text(backup_content, encoding="utf-8")
    mock_repair_flow.path = str(bp_file)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    attached = {"value": False}
    record_calls = {"count": 0}

    def usage_lookup(*_args):
        """Report the consumer only after the final record attaches it."""
        return ["automation.new"] if attached["value"] else []

    existence_at_save = []
    record = mock_repair_flow.coordinator.async_record_pending_reload
    accepted = []
    if change == "persistent_save_failure":
        store = mock_repair_flow.coordinator._store
        real_save = store.async_save

        async def reject_rollback(payload):
            """Reject all writes after the deletion intent landed."""
            if accepted and accepted[-1].get("pending_deletions"):
                raise OSError("reload intent write still failing")
            await real_save(payload)
            accepted.append(copy.deepcopy(payload))

        store.async_save = AsyncMock(side_effect=reject_rollback)
    backup_revision = BlueprintFileStore.backup_revision
    hash_file = BlueprintFileStore.hash_file_if_regular

    def verify_active(path):
        """Fail the final active claim check independently of backup verification."""
        if (
            change == "active_verification_failure"
            and record_calls["count"] == 2
            and str(path).endswith(".delete")
        ):
            raise OSError("active verification failed")
        return hash_file(path)

    def verify_backup(path):
        """Fail verification only after the deletion record is durable."""
        if change == "verification_failure" and record_calls["count"] == 2:
            raise OSError("backup verification failed")
        return backup_revision(path)

    async def record_side_effect(*_args, **_kwargs):
        """Change the blueprint or its usage during the final durable record."""
        await record(*_args, **_kwargs)
        existence_at_save.append(bp_file.exists())
        record_calls["count"] += 1
        if record_calls["count"] == 2:
            if change == "replacement":
                bp_file.write_text(replacement, encoding="utf-8")
            elif change == "new_backup":
                (tmp_path / "blueprint.yaml.bak.2").write_text(replacement, encoding="utf-8")
            elif change == "edited_claim":
                (claim,) = tmp_path.glob(".blueprint.yaml.????????.delete")
                claim.write_text(replacement, encoding="utf-8")
            elif change.startswith("consumer"):
                attached["value"] = True
            if change in ("consumer_and_failed_save", "failed_save", "persistent_save_failure"):
                raise OSError("final reload intent write failed")

    mock_repair_flow.coordinator.async_record_pending_reload = AsyncMock(
        side_effect=record_side_effect
    )
    retire_claims = BlueprintFileStore.retire_deletion_claims
    first_retirement = True

    def edit_before_retirement(
        file_path,
        claims,
        active_revision=None,
        *,
        backup_hashes=None,
        retained_backups=(),
        rollback_sync_pending=False,
    ):
        """An editor may still have the claimed inode open when retirement starts."""
        nonlocal first_retirement

        def retire_active():
            """Retire only the active claim, leaving this repair's backups intact."""
            return retire_claims(
                file_path,
                claims,
                active_revision,
                retained_backups=retained_backups,
                rollback_sync_pending=rollback_sync_pending,
            )

        if change == "attached_during_unlink" and active_revision is not None:
            remove = os.remove

            def attach_after_remove(path):
                """Attach only once the real active claim has been removed."""
                remove(path)
                if path == claims[file_path]:
                    attached["value"] = True

            with patch.object(os, "remove", side_effect=attach_after_remove):
                return retire_active()
        if active_revision is not None and (
            change == "active_sync_unconfirmed"
            or (change == "active_sync_retried" and first_retirement)
        ):
            first_retirement = False
            with patch(
                "custom_components.blueprints_updater.file_store._fsync_dir", return_value=None
            ):
                return retire_active()
        if change == "replacement_at_retirement" and active_revision is not None:
            bp_file.write_text(replacement, encoding="utf-8")
        if (
            change in ("replacement_during_active_sync", "backup_during_active_sync")
            and active_revision is not None
        ):
            destination = (
                bp_file
                if change == "replacement_during_active_sync"
                else tmp_path / "blueprint.yaml.bak.2"
            )
            with patch(
                "custom_components.blueprints_updater.file_store._sync_required_directory",
                side_effect=lambda _: destination.write_text(replacement, encoding="utf-8"),
            ):
                return retire_active()
        if change == "edited_at_retirement" and active_revision is not None:
            with open(claims[file_path], "w", encoding="utf-8") as claimed:
                claimed.write(replacement)
        if backup_hashes is not None:
            assert not bp_file.exists()
            if change == "attached_after_backup_retirement":
                retire_claims(file_path, claims, backup_hashes=backup_hashes)
                attached["value"] = True
                return None
            if change == "backup_before_retirement":
                (tmp_path / "blueprint.yaml.bak.2").write_text(replacement, encoding="utf-8")
            if change == "replacement_during_backup_sync":
                with patch(
                    "custom_components.blueprints_updater.file_store._sync_required_directory",
                    side_effect=lambda _: bp_file.write_text(replacement, encoding="utf-8"),
                ):
                    return retire_claims(file_path, claims, backup_hashes=backup_hashes)
            if change == "edited_backup_at_retirement":
                (claim,) = claims.values()
                Path(claim).write_text(replacement, encoding="utf-8")
            if change == "backup_unlink_failed":
                with patch.object(os, "remove", side_effect=OSError("backup unlink failed")):
                    return retire_claims(file_path, claims, backup_hashes=backup_hashes)
        return retire_claims(
            file_path,
            claims,
            active_revision,
            backup_hashes=backup_hashes,
            retained_backups=retained_backups,
            rollback_sync_pending=rollback_sync_pending,
        )

    with (
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            side_effect=usage_lookup,
        ),
        patch.object(
            BlueprintFileStore, "retire_deletion_claims", side_effect=edit_before_retirement
        ),
        patch.object(BlueprintFileStore, "backup_revision", side_effect=verify_backup),
        patch.object(BlueprintFileStore, "hash_file_if_regular", side_effect=verify_active),
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as delete_issue,
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        assert form.get("type") == data_entry_flow.FlowResultType.FORM
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )

    assert existence_at_save[:2] == [True, False]
    if change in ("consumer", "consumer_and_failed_save", "failed_save", "active_sync_unconfirmed"):
        payload = mock_repair_flow.coordinator._durable_payload
        assert payload["pending_reload_domains"] == ["automation"]
        assert (mock_repair_flow.relative_path in payload.get("pending_deletions", [])) == (
            change == "active_sync_unconfirmed"
        )
    if change in ("attached_after_backup_retirement", "active_sync_retried"):
        assert result.get("type") == data_entry_flow.FlowResultType.CREATE_ENTRY
        assert not bp_file.exists()
        assert not (tmp_path / "blueprint.yaml.bak.1").exists()
        assert not BlueprintFileStore.find_backup_claims(str(bp_file))
        mock_repair_flow.coordinator.async_reconcile_reload_services.assert_awaited_once()
        mock_repair_flow.coordinator.async_request_refresh.assert_awaited_once()
        delete_issue.assert_called_once()
        return
    if change == "replacement_during_backup_sync":
        assert result.get("reason") == "backup_cleanup_failed"
        assert bp_file.read_text(encoding="utf-8") == replacement
        delete_issue.assert_not_called()
        return
    if change in ("active_sync_unconfirmed", "attached_during_unlink"):
        delete_issue.assert_not_called()
    if change in ("active_sync_unconfirmed", "backup_unlink_failed"):
        assert result.get("type") == data_entry_flow.FlowResultType.ABORT
        assert result.get("reason") == (
            "deletion_unconfirmed"
            if change == "active_sync_unconfirmed"
            else "delete_cleanup_failed"
        )
        assert not bp_file.exists()
        assert not BlueprintFileStore._find_orphaned_claims(str(bp_file))
        (claims,) = BlueprintFileStore.find_backup_claims(str(bp_file)).values()
        (claim,) = claims
        assert Path(claim).read_text(encoding="utf-8") == backup_content
        return
    if change == "verification_failure":
        assert result.get("reason") == "backup_verification_failed"
    elif change == "active_verification_failure":
        assert result.get("reason") == "delete_failed"
    elif change in ("failed_save", "persistent_save_failure"):
        if change == "persistent_save_failure":
            assert accepted[-1]["pending_deletions"] == [mock_repair_flow.relative_path]
            assert accepted[-1] == mock_repair_flow.coordinator._durable_payload
        assert result.get("type") == data_entry_flow.FlowResultType.ABORT
        assert result.get("reason") == (
            "delete_failed" if change == "failed_save" else "delete_recovery_failed_preserved"
        )
    else:
        assert result.get("type") == data_entry_flow.FlowResultType.FORM
    if change in (
        "new_backup",
        "edited_claim",
        "edited_at_retirement",
        "edited_backup_at_retirement",
        "replacement_during_active_sync",
        "backup_during_active_sync",
        "backup_before_retirement",
    ):
        assert result.get("errors") == {"base": "file_changed"}
    if change in ("new_backup", "backup_during_active_sync", "backup_before_retirement"):
        assert (tmp_path / "blueprint.yaml.bak.2").read_text(encoding="utf-8") == replacement
    expected = (
        replacement
        if change
        in (
            "replacement",
            "replacement_at_retirement",
            "replacement_during_active_sync",
            "edited_claim",
            "edited_at_retirement",
        )
        else reviewed
    )
    assert bp_file.read_text(encoding="utf-8") == expected
    if change == "edited_backup_at_retirement":
        delete_issue.assert_not_called()
        backup_content = replacement
    assert (tmp_path / "blueprint.yaml.bak.1").read_text(encoding="utf-8") == backup_content


@pytest.mark.parametrize("replacement", [False, True])
async def test_delete_last_consumer_veto_relinks_without_writing(
    mock_repair_flow, tmp_path, replacement
):
    """A consumer arriving during active retirement can recover without disk space."""
    target = tmp_path / "blueprint.yaml"
    target.write_bytes(b"reviewed")
    original = target.stat()
    mock_repair_flow.path = str(target)
    remove = os.remove
    consumers = []

    def attach_after_unlink(path):
        """Attach after the first real unlink, with no numbered backups."""
        remove(path)
        if str(path).endswith(".delete") and not consumers:
            consumers.append("automation.new")
            (claim,) = BlueprintFileStore._find_orphaned_claims(str(target))
            assert os.path.samestat(original, os.stat(claim))
            if replacement:
                target.write_bytes(b"replacement")

    with (
        patch.object(os, "remove", side_effect=attach_after_unlink),
        patch.object(BlueprintFileStore, "_write_temp", side_effect=OSError("full")) as write,
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            return_value=consumers,
        ),
    ):
        form = await mock_repair_flow.async_step_delete_blueprint()
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
    assert result["description_placeholders"]["entities"] == "automation.new"
    if replacement:
        assert target.read_bytes() == b"replacement"
    else:
        assert os.path.samestat(original, target.stat())
    assert not BlueprintFileStore._find_orphaned_claims(str(target))
    write.assert_not_called()


@pytest.mark.parametrize("active", [True, False])
async def test_delete_store_rejects_deletion_intent(mock_repair_flow, tmp_path, active):
    """A rejected Store write rolls back files and retains only reload intent."""
    blueprint = tmp_path / "blueprint.yaml"
    backup = tmp_path / "blueprint.yaml.bak.1"
    if active:
        blueprint.write_bytes(b"reviewed")
    backup.write_bytes(b"backup")
    mock_repair_flow.path = str(blueprint)
    relative = mock_repair_flow.relative_path = "automation/blueprint.yaml"
    coordinator = mock_repair_flow.coordinator
    accepted = []
    rejected = []

    async def save(payload):
        """Reject deletion before accepting the rollback."""
        if relative in payload.get("pending_deletions", []):
            rejected.append(copy.deepcopy(payload))
            raise OSError("Store rejected deletion")
        accepted.append(copy.deepcopy(payload))

    coordinator._store.async_save = AsyncMock(side_effect=save)
    with patch(
        "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
        return_value=[],
    ):
        form = await mock_repair_flow.async_step_delete_blueprint()
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
    assert result.get("reason") == "delete_failed"
    assert rejected
    assert len(accepted) >= 2
    assert accepted[-1] == coordinator._durable_payload
    assert accepted[-1]["pending_reload_domains"] == ["automation"]
    assert not accepted[-1].get("pending_deletions")
    if active:
        assert blueprint.read_bytes() == b"reviewed"
    else:
        assert not blueprint.exists()
    assert backup.read_bytes() == b"backup"


async def test_partial_backup_retirement_keeps_remaining_claim(mock_repair_flow, tmp_path):
    """Recreation after one unlink is irreversible, not a fresh consent prompt."""
    blueprint = tmp_path / "blueprint.yaml"
    for slot in (1, 2):
        Path(f"{blueprint}.bak.{slot}").write_bytes(b"backup")
    mock_repair_flow.path = str(blueprint)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    remove = os.remove

    def recreate_after_unlink(path):
        """Reoccupy the active path between two backup unlinks."""
        remove(path)
        if ".bak." in str(path) and str(path).endswith((".delete", ".d")):
            blueprint.write_bytes(b"replacement")

    with (
        patch.object(os, "remove", side_effect=recreate_after_unlink),
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as delete_issue,
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            return_value=[],
        ),
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
    assert result.get("reason") == "backup_cleanup_failed"
    assert blueprint.read_bytes() == b"replacement"
    ((claim,),) = BlueprintFileStore.find_backup_claims(str(blueprint)).values()
    assert Path(claim).read_bytes() == b"backup"
    delete_issue.assert_not_called()


@pytest.mark.parametrize("new_name", ["blueprint.yaml", "blueprint.yaml.bak.2"])
async def test_backup_only_retirement_rechecks_namespace(mock_repair_flow, tmp_path, new_name):
    """A recreation in the worker requires fresh consent and restores the backup."""
    blueprint = tmp_path / "blueprint.yaml"
    backup = tmp_path / "blueprint.yaml.bak.1"
    backup.write_bytes(b"backup")
    mock_repair_flow.path = str(blueprint)
    mock_repair_flow.relative_path = "automation/blueprint.yaml"
    retire = BlueprintFileStore.retire_deletion_claims

    def recreate(*args, **kwargs):
        """Recreate after the last event-loop absence check."""
        (tmp_path / new_name).write_bytes(b"replacement")
        retire(*args, **kwargs)

    with (
        patch.object(BlueprintFileStore, "retire_deletion_claims", side_effect=recreate),
        patch("homeassistant.helpers.issue_registry.async_delete_issue") as delete_issue,
        patch(
            "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
            return_value=[],
        ),
    ):
        form = await mock_repair_flow.async_step_delete_blueprint(None)
        result = await mock_repair_flow.async_step_delete_blueprint(
            _form_choice(form, "confirm_delete_in_use")
        )
    assert result.get("errors") == {"base": "file_changed"}
    assert (tmp_path / new_name).read_bytes() == b"replacement"
    assert backup.read_bytes() == b"backup"
    delete_issue.assert_not_called()


async def test_delete_reopens_durable_backup_recovery(mock_repair_flow, tmp_path):
    """A rejected deletion retains backup bytes through a failed restore and reopen."""
    blueprint = tmp_path / "blueprint.yaml"
    blueprint.write_text("blueprint:\n  name: Reviewed\n", encoding="utf-8")
    backup = tmp_path / "blueprint.yaml.bak.1"
    original = b"blueprint:\r\n  name: Backup\r\n"
    backup.write_bytes(original)
    mock_repair_flow.path = str(blueprint)
    usage = []
    record_calls = 0
    real_link = os.link
    record = mock_repair_flow.coordinator.async_record_pending_reload

    async def late_consumer(*args, **kwargs):
        """Attach only after backup cleanup has claimed the original."""
        nonlocal record_calls
        await record(*args, **kwargs)
        record_calls += 1
        if record_calls == 2:
            assert not backup.exists()
            usage.append("automation.late")

    def fail_backup_link(src, dst, *args, **kwargs):
        """Fail relinking this backup, allowing the active file to recover."""
        if dst == str(backup):
            raise OSError("transient backup restoration error")
        return real_link(src, dst, *args, **kwargs)

    mock_repair_flow.coordinator.async_record_pending_reload = AsyncMock(side_effect=late_consumer)
    with patch(
        "custom_components.blueprints_updater.repairs.get_blueprint_usage_entities",
        side_effect=lambda *_: list(usage),
    ):
        form = await mock_repair_flow.async_step_delete_blueprint()
        with patch.object(os, "link", side_effect=fail_backup_link):
            failed = await mock_repair_flow.async_step_delete_blueprint(
                _form_choice(form, "confirm_delete_in_use")
            )
        assert failed.get("errors") == {"base": "backup_recovery_failed"}
        assert not mock_repair_flow.coordinator._durable_payload.get("pending_deletions")
        assert blueprint.exists()
        assert not backup.exists()
        claims = BlueprintFileStore.find_backup_claims(str(blueprint))
        assert len(claims[str(backup)]) == 1

        reopened = WithdrawnBlueprintRepairFlow(
            mock_repair_flow.coordinator,
            mock_repair_flow.issue_id,
            {**mock_repair_flow.issue_data, "path": str(blueprint)},
        )
        reopened.hass = mock_repair_flow.hass
        review = await reopened.async_step_delete_blueprint()
        recovery_choice = _form_choice(review, "confirm_delete_in_use")
        fresh_review = await reopened.async_step_delete_blueprint(recovery_choice)
        assert _form_choice(fresh_review, "confirm_delete_in_use") != recovery_choice
        assert blueprint.exists()
        assert backup.read_bytes() == original
        assert BlueprintFileStore.find_backup_claims(str(blueprint)) == {}


async def test_superseded_url_proceed_choice_cannot_install(mock_repair_flow, tmp_path):
    """Proceed from review A cannot authorize the payload of review B."""
    blueprint = tmp_path / "blueprint.yaml"
    blueprint.write_text("blueprint:\n  name: Reviewed\n", encoding="utf-8")
    mock_repair_flow.path = str(blueprint)
    mock_repair_flow.coordinator._async_fetch_import_data = AsyncMock(
        side_effect=[
            ("blueprint:\n  name: A\n", "url-a", "author", "name", None),
            ("blueprint:\n  name: B\n", "url-b", "author", "name", None),
        ]
    )
    mock_repair_flow.coordinator._detect_risks_for_update = AsyncMock(return_value=[])
    first = await mock_repair_flow.async_step_change_url({"url": "https://a.example/bp.yaml"})
    second = await mock_repair_flow.async_step_change_url({"url": "https://b.example/bp.yaml"})
    old_choice = _form_choice(first, "risk_action")
    current_choice = _form_choice(second, "risk_action")
    assert old_choice != current_choice
    with patch.object(mock_repair_flow, "_async_apply_new_url", new_callable=AsyncMock) as apply:
        shown = await mock_repair_flow.async_step_confirm_risks(second["data_schema"](old_choice))
        assert _form_choice(shown, "risk_action") == current_choice
        apply.assert_not_awaited()
        await mock_repair_flow.async_step_confirm_risks(current_choice)
        apply.assert_awaited_once()
        assert apply.await_args is not None
        assert apply.await_args.args[:2] == ("blueprint:\n  name: B\n", "https://b.example/bp.yaml")
