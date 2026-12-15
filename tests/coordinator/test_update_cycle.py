"""Tests for coordinator update cycle, scanning, and refresh logic."""

import asyncio
import contextlib
import copy
import hashlib
import logging
import os
import threading
from datetime import timedelta
from http import HTTPStatus
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import Context, CoreState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_component import EntityComponent

from custom_components.blueprints_updater.blueprint_validation import (
    ensure_source_url,
    get_blueprint_block,
    hash_content,
)
from custom_components.blueprints_updater.const import (
    ALLOWED_RELOAD_DOMAINS,
    DOMAIN,
    ERROR_SEPARATOR,
    EVENT_BLUEPRINTS_UPDATER_UPDATED,
    MAX_CONCURRENT_REQUESTS,
    REQUEST_TIMEOUT,
    RISK_TYPE_TRANSLATIONS,
    STORAGE_KEY_STAGED_METADATA,
    BlueprintBlockingReason,
    BlueprintRiskType,
    FilterMode,
    FunctionalDomain,
)
from custom_components.blueprints_updater.coordinator import (
    BlueprintInstallProgress,
    BlueprintUpdateCoordinator,
    BlueprintUpdateEventPayload,
    PreparedBlueprintInstall,
    RefreshWorkItem,
)
from custom_components.blueprints_updater.exceptions import (
    BlueprintRefreshObsoleteError,
    FileRevisionMismatchError,
)
from custom_components.blueprints_updater.file_store import (
    BlueprintFileStore,
    FileRevisionPrecondition,
)
from custom_components.blueprints_updater.ha_compat import httpx
from custom_components.blueprints_updater.utils import get_ha_version

from .utils import make_real_executor, merge_previous_rows


def _confirm_reloads(hass) -> None:
    """Make mocked reload service calls fire the Core confirmation event."""
    listeners = {}

    def _listen(event_type, listener):
        """Capture the confirmation listener."""
        listeners[event_type] = listener
        return lambda: None

    async def _call(domain, service, blocking=False, context=None):
        """Fire the matching reloaded event for this call context."""
        if service != "reload" or context is None:
            return
        event_type = (
            "event_template_reloaded" if str(domain) == "template" else "automation_reloaded"
        )
        listener = listeners.get(event_type)
        if listener is not None:
            listener(SimpleNamespace(data={}, context=context))

    hass.bus.async_listen = MagicMock(side_effect=_listen)
    hass.services.async_call = AsyncMock(side_effect=_call)


@pytest.mark.asyncio
async def test_scan_blueprints(coordinator, tmp_path):
    """Test scanning for blueprints across all valid domains and ignoring invalid ones."""
    base_path = str(tmp_path / "blueprints")
    auto_path = os.path.join(base_path, FunctionalDomain.AUTOMATION)
    script_path = os.path.join(base_path, FunctionalDomain.SCRIPT)
    temp_path = os.path.join(base_path, FunctionalDomain.TEMPLATE)
    invalid_path = os.path.join(base_path, "not_a_domain")

    for directory, filename, name in (
        (auto_path, "test.YAML", "Auto YAML"),
        (auto_path, "test.yml", "Auto YML"),
        (script_path, "script1.yaml", "Script"),
        (temp_path, "temp.yaml", "Temp"),
        (invalid_path, "ignored.yaml", "Ignored"),
    ):
        path = Path(directory) / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"blueprint:\n  name: {name}\n  domain: {path.parent.name}\n"
            f"  source_url: https://example.com/{filename}\n",
            encoding="utf-8",
        )

    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    blueprints = BlueprintUpdateCoordinator.scan_blueprints(coordinator.hass, FilterMode.ALL, [])

    path_yaml = os.path.normpath(os.path.join(auto_path, "test.YAML"))
    path_yml = os.path.normpath(os.path.join(auto_path, "test.yml"))
    path_script = os.path.normpath(os.path.join(script_path, "script1.yaml"))
    path_temp = os.path.normpath(os.path.join(temp_path, "temp.yaml"))
    path_ignored = os.path.normpath(os.path.join(invalid_path, "ignored.yaml"))

    assert len(blueprints) == 4
    assert path_yaml in blueprints
    assert path_yml in blueprints
    assert path_script in blueprints
    assert path_temp in blueprints
    assert path_ignored not in blueprints
    assert blueprints[path_yaml]["name"] == "Auto YAML"
    assert blueprints[path_yml]["name"] == "Auto YML"
    assert blueprints[path_script]["name"] == "Script"
    assert blueprints[path_temp]["name"] == "Temp"


async def test_restart_reuses_only_unchanged_blueprint_metadata(coordinator, tmp_path):
    """Detect offline edits even when size and mtime match the cached revision."""
    hass = coordinator.hass
    hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    root = tmp_path / "blueprints" / "automation"
    root.mkdir(parents=True)
    content = (
        "blueprint:\n  name: Test\n  domain: automation\n"
        "  source_url: https://example.com/test.yaml\n"
        "triggers: []\nactions: []\nmode: single\n"
    )
    edited = root / "edited.yaml"
    edited.write_text(content, encoding="utf-8")
    unchanged = root / "unchanged.yaml"
    unchanged.write_text(content, encoding="utf-8")
    module = "custom_components.blueprints_updater.coordinator"
    coordinator._store = MagicMock(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock(), last_write_succeeded=True
    )
    with (
        patch(f"{module}.get_integration_version", return_value="1.0"),
        patch.object(BlueprintUpdateCoordinator, "_start_background_refresh"),
    ):
        await coordinator.async_setup()
        before = await coordinator._async_update_data()
        await coordinator._async_save_metadata()
        stored = coordinator._store.async_save.call_args.args[0]
        stat = edited.stat()
        edited.write_text(
            content.replace("single", "queued").replace("Test", "Edit"), encoding="utf-8"
        )
        os.utime(edited, ns=(stat.st_atime_ns, stat.st_mtime_ns))

        restarted = BlueprintUpdateCoordinator(hass, coordinator.config_entry, timedelta(hours=24))
        restarted._store = MagicMock(async_load=AsyncMock(return_value=stored))
        await restarted.async_setup()
        with (
            patch(f"{module}.hash_content", wraps=hash_content) as compute,
            patch(f"{module}.get_blueprint_block", wraps=get_blueprint_block) as parse,
        ):
            after = await restarted._async_update_data()
        parse.assert_called_once_with(str(edited), edited.read_text(encoding="utf-8"))
        assert compute.call_count == 1
        assert after[str(edited)]["name"] == "Edit"
        for key in ("name", "source_url", "domain", "local_hash", "local_file_hash"):
            assert after[str(unchanged)][key] == before[str(unchanged)][key]
        assert after[str(edited)]["local_hash"] != before[str(edited)]["local_hash"]
        assert len(after) == 2

        hass.config.version = "different"
        upgraded = BlueprintUpdateCoordinator(hass, coordinator.config_entry, timedelta(hours=24))
        upgraded._store = MagicMock(async_load=AsyncMock(return_value=stored))
        await upgraded.async_setup()
        with patch(f"{module}.hash_content", wraps=hash_content) as compute:
            await upgraded._async_update_data()
        assert compute.call_count == 2


async def test_scan_cache_rejects_corrupt_metadata_and_external_inputs(coordinator, tmp_path):
    """A damaged cache cannot redirect a source or hide changes to external inputs."""
    hass = coordinator.hass
    hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    root = tmp_path / "blueprints" / "automation"
    root.mkdir(parents=True)
    content = (
        "blueprint:\n  name: Test\n  domain: automation\n"
        "  source_url: https://example.com/test.yaml\ntriggers: []\nactions: []\n"
    )
    for filename in ("damaged.yaml", "invalid.yaml", "external.yaml"):
        suffix = "# !include extra.yaml\n" if filename == "external.yaml" else ""
        (root / filename).write_text(content + suffix, encoding="utf-8")
    module = "custom_components.blueprints_updater.coordinator"
    coordinator._store = MagicMock(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock(), last_write_succeeded=True
    )
    with (
        patch(f"{module}.get_integration_version", return_value="1.0"),
        patch.object(BlueprintUpdateCoordinator, "_start_background_refresh"),
    ):
        await coordinator.async_setup()
        await coordinator._async_update_data()
        await coordinator._async_save_metadata()
        stored = copy.deepcopy(coordinator._store.async_save.call_args.args[0])
        cache = stored["scan_cache"]
        assert "automation/external.yaml" not in cache
        cache["automation/damaged.yaml"]["source_url"] = "https://example.org/other.yaml"
        cache["automation/invalid.yaml"]["name"] = None
        restarted = BlueprintUpdateCoordinator(hass, coordinator.config_entry, timedelta(hours=24))
        restarted._store = MagicMock(async_load=AsyncMock(return_value=stored))
        await restarted.async_setup()
        after = await restarted._async_update_data()
        assert len(after) == 3
        assert all(row["source_url"] == "https://example.com/test.yaml" for row in after.values())
        assert all(row["name"] == "Test" for row in after.values())


def test_scan_blueprints_skips_non_utf8_file(hass, tmp_path):
    """One invalidly encoded YAML file does not hide valid blueprints."""
    blueprint_root = tmp_path / "blueprints"
    automation_root = blueprint_root / "automation"
    automation_root.mkdir(parents=True)
    valid_path = automation_root / "valid.yaml"
    valid_path.write_text(
        "blueprint:\n  name: Valid\n  domain: automation\n"
        "  source_url: https://example.com/valid.yaml\n",
        encoding="utf-8",
    )
    (automation_root / "invalid.yaml").write_bytes(
        b"blueprint:\n  name: \xff\n  source_url: https://example.com/invalid.yaml\n"
    )
    hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))

    blueprints = BlueprintUpdateCoordinator.scan_blueprints(hass, FilterMode.ALL, [])

    assert list(blueprints) == [str(valid_path)]


def test_scan_blueprints_rejects_in_root_symlink_alias(hass, tmp_path, caplog):
    """One physical blueprint cannot be queued twice through a symlink alias."""
    automation_root = tmp_path / "blueprints" / "automation"
    automation_root.mkdir(parents=True)
    target = automation_root / "target.yaml"
    target.write_text(
        "blueprint:\n  name: Valid\n  domain: automation\n"
        "  source_url: https://example.com/valid.yaml\n",
        encoding="utf-8",
    )
    alias = automation_root / "alias.yaml"
    alias.symlink_to(target)
    hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))

    with caplog.at_level(logging.DEBUG):
        blueprints = BlueprintUpdateCoordinator.scan_blueprints(hass, FilterMode.ALL, [])

    assert list(blueprints) == [str(target)]
    assert [
        record.levelno
        for record in caplog.records
        if record.getMessage() == f"Skipping blueprint symlink: {alias}"
    ] == [logging.DEBUG]


def test_scans_accept_uppercase_regular_yaml_and_skip_pipes(hass, tmp_path, monkeypatch):
    """Neither scanner blocks on a named pipe with a YAML extension."""
    directory = tmp_path / "blueprints" / "automation"
    directory.mkdir(parents=True)
    regular = directory / "valid.YAML"
    regular.write_text(
        "blueprint:\n  name: Valid\n  domain: automation\n"
        "  source_url: https://example.com/valid.yaml\n",
        encoding="utf-8",
    )
    pipe = directory / "not-a-blueprint.YAML"
    os.mkfifo(pipe)
    hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    real_open = os.open

    def guarded_open(path, flags, *args, **kwargs):
        """Fail promptly if a regression attempts a blocking descriptor open."""
        if os.fsdecode(path) == str(pipe):
            assert flags & os.O_NONBLOCK
        return real_open(path, flags, *args, **kwargs)

    def reject_legacy_open(path, *_args, **_kwargs):
        """Reject the old blocking read before attempting to open the pipe."""
        pytest.fail(f"Unexpected path-based open during scan: {path}")

    with monkeypatch.context() as guards:
        guards.setattr(os, "open", guarded_open)
        guards.setattr(
            "custom_components.blueprints_updater.coordinator.open",
            reject_legacy_open,
            raising=False,
        )
        guards.setattr(
            "custom_components.blueprints_updater.file_store.open",
            reject_legacy_open,
            raising=False,
        )
        assert list(BlueprintUpdateCoordinator.scan_blueprints(hass, FilterMode.ALL, [])) == [
            str(regular)
        ]
        assert list(BlueprintUpdateCoordinator._scan_all_local_blueprint_files_sync(hass)) == [
            str(regular)
        ]


@pytest.mark.asyncio
async def test_scan_blueprints_domain_extraction(coordinator, tmp_path):
    """Test that domain is extracted correctly from folder structure during scan."""
    base_path = str(tmp_path / "blueprints")
    auto_path = os.path.join(base_path, FunctionalDomain.AUTOMATION)
    script_path = os.path.join(base_path, FunctionalDomain.SCRIPT)
    sub_auto_path = os.path.join(base_path, FunctionalDomain.AUTOMATION, "luuquangvu")

    for directory, filename in (
        (auto_path, "a.yaml"),
        (script_path, "s.yaml"),
        (sub_auto_path, "d.yaml"),
    ):
        path = Path(directory) / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"blueprint:\n  name: Test\n  source_url: https://example.com/{filename}\n",
            encoding="utf-8",
        )

    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    blueprints = BlueprintUpdateCoordinator.scan_blueprints(coordinator.hass, FilterMode.ALL, [])

    path_a = os.path.normpath(os.path.join(auto_path, "a.yaml"))
    path_s = os.path.normpath(os.path.join(script_path, "s.yaml"))
    path_d = os.path.normpath(os.path.join(sub_auto_path, "d.yaml"))

    assert blueprints[path_a]["domain"] == FunctionalDomain.AUTOMATION
    assert blueprints[path_s]["domain"] == FunctionalDomain.SCRIPT
    assert blueprints[path_d]["domain"] == FunctionalDomain.AUTOMATION


@pytest.mark.asyncio
async def test_async_fetch_blueprint_force(coordinator, mock_makedirs):
    """Test fetching a single blueprint with force=True."""
    path = "/config/blueprints/automation/test.yaml"
    url = "https://example.com/blueprint.yaml"
    coordinator.data = {
        path: {
            "name": "Test",
            "relative_path": "automation/test.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": url,
            "local_hash": "old_hash",
            "etag": "old_etag",
        }
    }

    mock_session = MagicMock(spec=httpx.AsyncClient)
    mock_response = MagicMock(spec=httpx.Response)
    mock_response.status_code = HTTPStatus.OK
    mock_response.text = f"blueprint:\n  name: New\n  domain: automation\n  source_url: {url}\n"
    mock_response.headers = httpx.Headers({"ETag": "new_etag", "Content-Type": "text/yaml"})
    mock_response.raise_for_status = MagicMock()

    with (
        patch(
            "custom_components.blueprints_updater.coordinator.get_guarded_async_client",
            return_value=mock_session,
        ),
        patch.object(coordinator, "_execute_with_redirect_guard", return_value=mock_response),
    ):
        await coordinator.async_fetch_blueprint(path, force=True)

    assert coordinator.data[path]["etag"] == "new_etag"
    assert coordinator.data[path]["remote_hash"] is not None


@pytest.mark.asyncio
async def test_async_update_data_partial_failure(coordinator, mock_makedirs):
    """Test that partial failures don't stop the entire update."""
    path1 = "/config/blueprints/automation/ok.yaml"
    path2 = "/config/blueprints/automation/fail.yaml"
    url1 = "https://example.com/blueprint1.yaml"
    url2 = "https://example.com/blueprint2.yaml"

    blueprints = {
        path1: {
            "name": "OK",
            "relative_path": "automation/ok.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": url1,
            "local_hash": "h1",
        },
        path2: {
            "name": "Fail",
            "relative_path": "automation/fail.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": url2,
            "local_hash": "h2",
        },
    }

    def mock_fetch(session, url, etag=None, last_modified=None, force=False):
        """Mock fetch content helper."""
        if url == url1:
            return (
                f"blueprint:\n  name: OK\n  domain: automation\n  source_url: {url1}\n",
                "e1",
                None,
            )
        if url == url2:
            raise httpx.RequestError("Failed")
        return None, None, None

    coordinator._async_fetch_content = AsyncMock(side_effect=mock_fetch)

    with (
        patch.object(BlueprintUpdateCoordinator, "scan_blueprints", return_value=blueprints),
        patch.object(coordinator, "_start_background_refresh"),
    ):
        await coordinator._async_update_data()
        await coordinator._async_background_refresh(blueprints)
        results = coordinator.data

    assert results[path1]["last_error"] is None
    assert results[path2]["last_error"] is not None


@pytest.mark.asyncio
async def test_async_background_refresh_503_resilience(coordinator, mock_makedirs):
    """Test resilience to 503 errors during background refresh."""
    path = "automation/test.yaml"
    coordinator.data = {
        path: {"source_url": "https://example.com/blueprint.yaml", "local_hash": "h"}
    }

    coordinator._async_fetch_content = AsyncMock(
        side_effect=httpx.HTTPStatusError(
            "Service Unavailable",
            request=MagicMock(),
            response=MagicMock(status_code=HTTPStatus.SERVICE_UNAVAILABLE),
        )
    )

    with patch("custom_components.blueprints_updater.coordinator._LOGGER.warning") as mock_warn:
        await coordinator._async_update_blueprint_in_place(
            MagicMock(), path, coordinator.data[path], [], set()
        )
        any_warn_match = any(
            any("Service Unavailable" in str(a) for a in (*call.args, *call.kwargs.values()))
            for call in mock_warn.call_args_list
        )
        assert any_warn_match, "Expected warning containing 'Service Unavailable' was not logged"


@pytest.mark.asyncio
@patch.object(BlueprintUpdateCoordinator, "async_translate", return_value="Mocked Translation")
async def test_async_update_data_auto_update(mock_translate, coordinator, mock_makedirs):
    """Test automatic update logic."""
    path = "/config/blueprints/automation/test.yaml"
    url = "https://example.com/blueprint.yaml"
    coordinator.config_entry.options = {"auto_update": True}
    content = f"blueprint:\n  name: New\n  domain: automation\n  source_url: {url}\n"
    coordinator.data = {
        path: {
            "name": "Test",
            "relative_path": "automation/test.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": url,
            "local_hash": "old",
            "remote_hash": "new",
            "remote_content": content,
            "updatable": True,
        }
    }

    coordinator.async_install_blueprint = AsyncMock()
    coordinator._async_fetch_content = AsyncMock(return_value=(content, "new_etag", None))

    with (
        patch.object(
            BlueprintUpdateCoordinator,
            "scan_blueprints",
            side_effect=lambda *args: coordinator.data,
        ),
        patch.object(coordinator, "_start_background_refresh"),
    ):
        await coordinator._async_update_data()
        await coordinator._async_background_refresh(coordinator.data)

    expected_content = content
    coordinator.async_install_blueprint.assert_awaited_once_with(
        path,
        expected_content,
        reload_services=False,
        backup=True,
        remote_hash=ANY,
        etag="new_etag",
        last_modified=None,
        is_auto_update=True,
        source_url=url,
        file_precondition=FileRevisionPrecondition.existing("old"),
        refresh_work=ANY,
        install_progress=ANY,
    )


@pytest.mark.asyncio
async def test_process_blueprint_content_preserves_raw_content_for_auto_update(coordinator):
    """Auto-update installs the raw fetch so core-parity serialization survives."""
    path = "/config/blueprints/automation/test.yaml"
    url = "https://example.com/blueprint.yaml"
    raw_content = (
        "blueprint:\n"
        "  name: Empty Selector\n"
        "  domain: automation\n"
        "  input:\n"
        "    custom_text:\n"
        "      name: Custom Text\n"
        "      selector:\n"
        "        text:\n"
        "trigger: []\n"
        "action: []\n"
    )
    coordinator.config_entry.options = {"auto_update": True}
    info = {
        "name": "Empty Selector",
        "relative_path": "automation/test.yaml",
        "domain": FunctionalDomain.AUTOMATION,
        "source_url": url,
        "local_hash": "old",
        "local_file_hash": "local-file-hash",
        "updatable": True,
    }
    coordinator.data = {path: info}
    coordinator.async_install_blueprint = AsyncMock()
    coordinator._detect_risks_for_update = AsyncMock(return_value=[])

    await coordinator._process_blueprint_content(
        path,
        info,
        raw_content,
        url,
        [],
        set(),
        new_etag="new_etag",
    )

    coordinator.async_install_blueprint.assert_awaited_once()
    assert coordinator.async_install_blueprint.await_args is not None
    assert coordinator.async_install_blueprint.await_args.args[1] == raw_content


@pytest.mark.asyncio
@patch.object(BlueprintUpdateCoordinator, "async_translate", return_value="Mocked Translation")
async def test_async_update_data_auto_update_multiple_sorted(
    mock_translate, coordinator, mock_makedirs
):
    """Test auto-update installs all queued blueprints (concurrent order not guaranteed)."""
    coordinator.config_entry.options = {"auto_update": True}
    u1 = "https://example.com/blueprint1.yaml"
    u2 = "https://example.com/blueprint2.yaml"
    c1 = f"blueprint:\n  name: A\n  domain: automation\n  source_url: {u1}\n"
    c2 = f"blueprint:\n  name: B\n  domain: automation\n  source_url: {u2}\n"
    coordinator.data = {
        "path1": {
            "name": "A",
            "relative_path": "automation/a.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": u1,
            "updatable": True,
            "remote_content": c1,
            "remote_hash": "h1",
            "local_hash": "l1",
        },
        "path2": {
            "name": "B",
            "relative_path": "automation/b.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": u2,
            "updatable": True,
            "remote_content": c2,
            "remote_hash": "h2",
            "local_hash": "l2",
        },
    }

    def mock_fetch(session, url, etag=None, last_modified=None, force=False):
        """Mock fetch content helper for multiple files."""
        if url == u1:
            return (c1, "e1", None)
        return (c2, "e2", None) if url == u2 else (None, None, None)

    coordinator.async_install_blueprint = AsyncMock()
    coordinator._async_fetch_content = AsyncMock(side_effect=mock_fetch)

    with (
        patch.object(
            BlueprintUpdateCoordinator,
            "scan_blueprints",
            side_effect=lambda *args: coordinator.data,
        ),
        patch.object(coordinator, "_start_background_refresh"),
    ):
        await coordinator._async_update_data()
        await coordinator._async_background_refresh(coordinator.data)

    call_paths = [call.args[0] for call in coordinator.async_install_blueprint.call_args_list]
    assert set(call_paths) == {"path1", "path2"}
    assert len(call_paths) == 2


@pytest.mark.asyncio
async def test_obsolete_generation_cannot_auto_install(coordinator):
    """Work from a removed scan generation cannot reach the install boundary."""
    path = "/config/blueprints/automation/stale.yaml"
    info = {
        "name": "Stale",
        "relative_path": "automation/stale.yaml",
        "domain": FunctionalDomain.AUTOMATION,
        "source_url": "https://example.com/stale.yaml",
        "local_hash": "local",
        "local_file_hash": "raw-local",
    }
    coordinator._refresh_generation = 2
    coordinator.data = {}
    coordinator.async_install_blueprint = AsyncMock()

    handled = await coordinator._handle_auto_update_step(
        path,
        info,
        "blueprint:\n  name: Remote\n",
        [],
        [],
        set(),
        remote_hash="remote",
        source_url=info["source_url"],
        refresh_work=RefreshWorkItem.capture(1, path, info),
    )

    assert handled is True
    coordinator.async_install_blueprint.assert_not_awaited()


@pytest.mark.asyncio
async def test_install_raises_dedicated_obsolete_refresh_error(coordinator):
    """The transaction ownership check exposes a distinguishable cancellation."""
    path = "/config/blueprints/automation/stale-install.yaml"
    info = {
        "source_url": "https://example.com/stale-install.yaml",
        "local_hash": "local",
        "local_file_hash": "raw-local",
        "relative_path": "automation/stale-install.yaml",
    }
    coordinator._refresh_generation = 2

    with pytest.raises(BlueprintRefreshObsoleteError):
        await coordinator.async_install_blueprint(
            path,
            "blueprint:\n  name: Stale\n",
            reload_services=False,
            backup=False,
            refresh_work=RefreshWorkItem.capture(1, path, info),
        )


def test_refresh_work_item_invalidates_on_revision_change(coordinator) -> None:
    """One ownership token centralizes every field that makes work current."""
    path = "/config/blueprints/automation/current.yaml"
    info = {
        "source_url": "https://example.com/current.yaml",
        "local_hash": "semantic-local",
        "local_file_hash": "raw-local",
        "relative_path": "automation/current.yaml",
    }
    coordinator._refresh_generation = 3
    coordinator.data = {path: dict(info)}
    work_item = RefreshWorkItem.capture(3, path, info)

    assert coordinator._is_current_refresh_item(work_item) is True

    coordinator.data[path]["local_file_hash"] = "externally-changed"

    assert coordinator._is_current_refresh_item(work_item) is False


@pytest.mark.asyncio
async def test_background_refresh_broadcasts_once_per_generation(coordinator):
    """A completed batch emits one coordinator broadcast, not one per blueprint."""
    blueprints = {
        f"path-{index}": {
            "name": f"Blueprint {index}",
            "relative_path": f"automation/{index}.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": f"https://example.com/{index}.yaml",
            "local_hash": f"hash-{index}",
        }
        for index in range(7)
    }
    coordinator.data = {path: dict(info) for path, info in blueprints.items()}
    coordinator._async_update_blueprint_in_place = AsyncMock()
    coordinator.async_set_updated_data = MagicMock()

    with patch(
        "custom_components.blueprints_updater.coordinator.get_guarded_async_client",
        return_value=MagicMock(spec=httpx.AsyncClient),
    ):
        await coordinator._async_background_refresh(blueprints)

    coordinator.async_set_updated_data.assert_called_once_with(coordinator.data)


@pytest.mark.asyncio
async def test_background_refresh_retries_pending_reloads_before_remote_work(coordinator):
    """Background startup recovery precedes remote blueprint processing."""
    path = "automation/test.yaml"
    blueprints = {
        path: {
            "name": "Test",
            "relative_path": path,
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": "https://example.com/test.yaml",
            "local_hash": "local_hash",
        }
    }
    coordinator.data = {path: dict(blueprints[path])}
    call_order: list[str] = []

    async def retry_pending() -> None:
        """Record pending reload recovery."""
        call_order.append("reload")

    async def update_blueprint(*_args: Any, **_kwargs: Any) -> None:
        """Record remote blueprint processing."""
        call_order.append("remote")

    coordinator._async_retry_pending_reloads = AsyncMock(side_effect=retry_pending)
    coordinator._async_update_blueprint_in_place = AsyncMock(side_effect=update_blueprint)

    with patch(
        "custom_components.blueprints_updater.coordinator.get_guarded_async_client",
        return_value=MagicMock(spec=httpx.AsyncClient),
    ):
        await coordinator._async_background_refresh(blueprints)

    assert call_order == ["reload", "remote"]


@pytest.mark.asyncio
async def test_background_refresh_continues_after_failed_withdrawal_save(coordinator):
    """A failed withdrawal checkpoint defers reloads but not remote checks."""
    path = "automation/test.yaml"
    coordinator.data = {path: {"relative_path": path, "source_url": "https://example.com/bp.yaml"}}
    withdrawal = ("automation", "automation/removed.yaml", 1)
    coordinator._unconfirmed_withdrawals.add(withdrawal)
    async with coordinator._save_lock:
        coordinator._record_pending_reload_locked("automation", path)
    coordinator.async_reconcile_reload_services = AsyncMock()
    coordinator._async_update_blueprint_in_place = AsyncMock()

    with (
        patch.object(coordinator._store, "async_save", side_effect=OSError("disk full")),
        patch("custom_components.blueprints_updater.coordinator.get_guarded_async_client"),
    ):
        await coordinator._async_background_refresh(coordinator.data)

    coordinator.async_reconcile_reload_services.assert_not_awaited()
    assert withdrawal in coordinator._unconfirmed_withdrawals
    coordinator._async_update_blueprint_in_place.assert_awaited_once()
    coordinator.async_set_updated_data.assert_called_once_with(coordinator.data)


@pytest.mark.asyncio
async def test_background_refresh_stops_during_withdrawal_save(coordinator):
    """Shutdown during a failed checkpoint must not start remote work."""
    withdrawal = ("automation", "automation/removed.yaml", 1)
    coordinator._unconfirmed_withdrawals.add(withdrawal)
    coordinator.hass.state = CoreState.running

    async def stop_during_save(_payload):
        """Simulate shutdown while storage is writing the withdrawal."""
        coordinator.hass.state = CoreState.stopping
        raise OSError("storage closed")

    with (
        patch.object(coordinator._store, "async_save", side_effect=stop_during_save) as save,
        patch("custom_components.blueprints_updater.coordinator.get_guarded_async_client") as get,
    ):
        await coordinator._async_background_refresh({"automation/test.yaml": {}})

    save.assert_awaited_once()
    assert withdrawal in coordinator._unconfirmed_withdrawals
    get.assert_not_called()
    coordinator.async_set_updated_data.assert_not_called()


@pytest.mark.asyncio
async def test_obsolete_generation_stops_after_pending_reload_recovery(coordinator):
    """A superseded refresh cannot start remote work after reload recovery."""
    path = "automation/test.yaml"
    blueprints = {
        path: {
            "name": "Test",
            "relative_path": path,
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": "https://example.com/test.yaml",
            "local_hash": "local_hash",
        }
    }
    coordinator.data = {path: dict(blueprints[path])}
    coordinator._refresh_generation = 1
    retry_started = asyncio.Event()
    finish_retry = asyncio.Event()

    async def retry_pending() -> None:
        """Pause recovery while a newer refresh supersedes this one."""
        retry_started.set()
        await finish_retry.wait()

    coordinator._async_retry_pending_reloads = AsyncMock(side_effect=retry_pending)
    coordinator._async_update_blueprint_in_place = AsyncMock()

    refresh = asyncio.create_task(coordinator._async_background_refresh(blueprints, generation=1))
    await retry_started.wait()
    coordinator._refresh_generation = 2
    finish_retry.set()
    await refresh

    coordinator._async_update_blueprint_in_place.assert_not_awaited()


@pytest.mark.asyncio
async def test_background_refresh_cancellation_during_pending_reload_recovery(coordinator):
    """Cancellation during recovery releases the refresh lock and stops remote work."""
    retry_started = asyncio.Event()

    async def retry_pending() -> None:
        """Block recovery until the owning background task is cancelled."""
        retry_started.set()
        await asyncio.Event().wait()

    coordinator._async_retry_pending_reloads = AsyncMock(side_effect=retry_pending)
    coordinator._async_update_blueprint_in_place = AsyncMock()

    refresh = asyncio.create_task(coordinator._async_background_refresh({}))
    await retry_started.wait()
    refresh.cancel()
    with pytest.raises(asyncio.CancelledError):
        await refresh

    assert coordinator._refresh_lock.locked() is False
    coordinator._async_update_blueprint_in_place.assert_not_awaited()


@pytest.mark.asyncio
async def test_async_update_blueprint_unsafe_url_invalidates_cache(coordinator, mock_makedirs):
    """Test that switching to an unsafe URL invalidates previous cache."""
    path = "automation/test.yaml"
    coordinator.data[path] = {
        "source_url": "https://unsafe.com/bp.yaml",
        "etag": "old_etag",
        "remote_hash": "old_hash",
        "updatable": True,
        "relative_path": "automation/test.yaml",
    }

    coordinator._is_safe_url = AsyncMock(return_value=False)

    await coordinator._async_update_blueprint_in_place(
        MagicMock(), path, coordinator.data[path], [], set()
    )

    assert coordinator.data[path]["etag"] is None
    assert coordinator.data[path]["remote_hash"] is None
    assert coordinator.data[path]["updatable"] is False
    assert coordinator.data[path]["last_error"].startswith(f"unsafe_url{ERROR_SEPARATOR}")


@pytest.mark.asyncio
async def test_async_background_refresh_concurrency_and_cancellation(
    hass, coordinator, mock_makedirs
):
    """Test that background refresh respects concurrency limits and handles cancellation."""
    num_blueprints = MAX_CONCURRENT_REQUESTS * 2
    paths = [f"path{i}" for i in range(num_blueprints)]
    for p in paths:
        coordinator.data[p] = {"source_url": "https://example.com", "local_hash": "h"}

    active_workers = 0
    max_observed_concurrency = 0
    processed_count = 0

    block_event = asyncio.Event()

    workers_ready = asyncio.Condition()

    async def mock_update_in_place(*args, **kwargs):
        """Mock update in place helper."""
        nonlocal active_workers, max_observed_concurrency, processed_count
        async with workers_ready:
            active_workers += 1
            max_observed_concurrency = max(max_observed_concurrency, active_workers)
            workers_ready.notify_all()

        try:
            await block_event.wait()
            processed_count += 1
        finally:
            async with workers_ready:
                active_workers -= 1
                workers_ready.notify_all()

    coordinator._async_update_blueprint_in_place = AsyncMock(side_effect=mock_update_in_place)

    refresh_task = asyncio.create_task(coordinator._async_background_refresh(coordinator.data))

    async with workers_ready:
        await asyncio.wait_for(
            workers_ready.wait_for(lambda: active_workers == MAX_CONCURRENT_REQUESTS), timeout=2.0
        )

    assert max_observed_concurrency <= MAX_CONCURRENT_REQUESTS
    assert active_workers == MAX_CONCURRENT_REQUESTS

    refresh_task.cancel()

    with contextlib.suppress(asyncio.CancelledError):
        await refresh_task
    block_event.set()

    async with workers_ready:
        await asyncio.wait_for(workers_ready.wait_for(lambda: active_workers == 0), timeout=2.0)

    assert processed_count < num_blueprints
    assert active_workers == 0


@pytest.mark.asyncio
async def test_async_fetch_blueprint_regression_key_error_hash(coordinator, mock_makedirs):
    """Regression test for KeyError when updating a blueprint not in coordinator.data."""
    path = "/config/blueprints/automation/new.yaml"
    url = "https://example.com/new_blueprint.yaml"
    content = f"blueprint:\n  name: New\n  domain: automation\n  source_url: {url}\n"

    mock_session = MagicMock(spec=httpx.AsyncClient)
    mock_response = MagicMock(spec=httpx.Response)
    mock_response.status_code = HTTPStatus.OK
    mock_response.text = content
    mock_response.headers = httpx.Headers({"ETag": "etag", "Content-Type": "text/yaml"})
    mock_response.raise_for_status = MagicMock()

    with (
        patch(
            "custom_components.blueprints_updater.coordinator.get_guarded_async_client",
            return_value=mock_session,
        ),
        patch.object(coordinator, "_execute_with_redirect_guard", return_value=mock_response),
        patch.object(
            BlueprintUpdateCoordinator,
            "scan_blueprints",
            return_value={
                path: {
                    "local_hash": "h",
                    "name": "N",
                    "relative_path": "P",
                    "domain": FunctionalDomain.AUTOMATION,
                    "source_url": url,
                }
            },
        ),
        patch.object(coordinator, "_start_background_refresh"),
    ):
        await coordinator._async_update_data()
        await coordinator.async_fetch_blueprint(path)

    assert path in coordinator.data
    assert coordinator.data[path]["remote_hash"] is not None


@pytest.mark.asyncio
async def test_ghost_update_prevention(coordinator, mock_makedirs):
    """Test that updates are rejected if remote content matches local file but not remote_hash."""
    path = "/config/blueprints/automation/test.yaml"
    url = "https://github.com/user/repo/blob/main/test.yaml"
    content = (
        f"blueprint:\n  name: Test\n  domain: automation\n  source_url: {url}\n  input: {{}}\n"
    )
    normalized_content = ensure_source_url(content, url)
    local_hash = hash_content(normalized_content, url)

    raw_hash = hash_content(content, url)
    assert raw_hash == local_hash

    coordinator.data[path] = {
        "local_hash": local_hash,
        "remote_hash": "different_hash",
        "updatable": True,
        "relative_path": "automation/test.yaml",
    }

    results_to_notify = []
    updated_domains = set()

    with (
        patch("custom_components.blueprints_updater.coordinator._LOGGER.debug"),
        patch.object(coordinator, "_async_save_metadata"),
    ):
        await coordinator._process_blueprint_content(
            path,
            coordinator.data[path],
            content,
            url,
            results_to_notify,
            updated_domains,
            new_etag="new_etag",
        )

        assert coordinator.data[path]["updatable"] is False
        assert coordinator.data[path]["remote_hash"] == local_hash
        assert coordinator.data[path]["etag"] == "new_etag"


@pytest.mark.asyncio
async def test_yaml_normalization_ignores_comments(coordinator, mock_makedirs):
    """Test that adding/changing comments does NOT trigger an update."""
    path = "/config/blueprints/automation/test.yaml"
    url = "https://github.com/user/repo/blob/main/test.yaml"
    content = f"blueprint:\n  name: Test\n  domain: automation\n  source_url: {url}\n"
    normalized_content = ensure_source_url(content, url)
    local_hash = hash_content(normalized_content, url)

    coordinator.data[path] = {
        "local_hash": local_hash,
        "remote_hash": local_hash,
        "updatable": False,
    }

    new_content = f"{content}# new comment line\n"
    await coordinator._process_blueprint_content(
        path, coordinator.data[path], new_content, url, [], set(), new_etag="e"
    )
    assert coordinator.data[path]["updatable"] is False
    assert coordinator.data[path]["remote_hash"] == local_hash


@pytest.mark.asyncio
async def test_handle_source_url_change_clears_metadata(coordinator, mock_makedirs):
    """Test that changing source_url clears old ETags and remote hashes."""
    path = "automation/test.yaml"
    coordinator._persisted_metadata = {
        path: {
            "etag": "old_etag",
            "remote_hash": "old_hash",
            "source_url": "https://example.com/old.yaml",
        }
    }
    coordinator.data = {
        path: {
            "relative_path": path,
            "source_url": "https://example.com/old.yaml",
            "etag": "old_etag",
            "remote_hash": "old_hash",
        }
    }

    new_info = {"source_url": "https://example.com/new_blueprint.yaml", "local_hash": "h"}
    result = coordinator._handle_source_url_change(path, new_info, coordinator.data[path])

    assert result.get("etag") is None
    assert result.get("remote_hash") is None
    assert path not in coordinator._persisted_metadata


@pytest.mark.asyncio
async def test_handle_source_url_change_with_none_prev(coordinator, mock_makedirs):
    """Test that handle_source_url_change handles prev being None safely."""
    path = "automation/test.yaml"
    info = {"source_url": "https://example.com/new.yaml", "local_hash": "h"}

    # prev is None and no prev_url -> returns info safely
    result = coordinator._handle_source_url_change(path, info, None)
    assert result == info

    # prev is None and prev_url differs -> invalidates and returns dict
    result = coordinator._handle_source_url_change(
        path, info, None, prev_url="https://example.com/old.yaml"
    )
    assert result.get("etag") is None
    assert result.get("remote_hash") is None


@pytest.mark.asyncio
async def test_process_blueprint_content_yaml_error(coordinator, mock_makedirs):
    """Test handling of YAML syntax errors during content processing."""
    path = "automation/error.yaml"
    info = {"relative_path": "automation/error.yaml", "name": "Error", "local_hash": "h"}
    coordinator.data[path] = info

    await coordinator._process_blueprint_content(
        path,
        info,
        "invalid: yaml: [data",
        "https://example.com/blueprint.yaml",
        [],
        set(),
        new_etag="etag",
    )

    assert coordinator.data[path]["last_error"].startswith(f"yaml_syntax_error{ERROR_SEPARATOR}")


@pytest.mark.asyncio
async def test_process_blueprint_content_unhandled_error(coordinator, mock_makedirs):
    """Test handling of unexpected errors during content processing."""
    path = "automation/error.yaml"
    info = {"relative_path": "automation/error.yaml", "name": "Error", "local_hash": "h"}
    coordinator.data[path] = info

    with patch(
        "custom_components.blueprints_updater.coordinator.ensure_source_url",
        side_effect=RuntimeError("Boom"),
    ):
        await coordinator._process_blueprint_content(
            path,
            info,
            "blueprint: { name: Test }",
            "https://example.com/blueprint.yaml",
            [],
            set(),
            new_etag="etag",
        )

    assert coordinator.data[path]["last_error"] == f"processing_error{ERROR_SEPARATOR}Boom"


@pytest.mark.asyncio
async def test_detect_risks_system_error_on_exception(coordinator, mock_makedirs):
    """Test that exceptions during risk detection result in a system_error risk."""
    path = "/config/blueprints/automation/test.yaml"
    relative_path = "automation/test.yaml"
    info = {"relative_path": relative_path, "name": "Test Blueprint"}
    coordinator.data = {path: info}

    remote_content = "blueprint:\n  name: New\n  domain: automation\n  source_url: https://example.com/new_blueprint.yaml\n"

    with (
        patch("custom_components.blueprints_updater.coordinator.os.path.isfile", return_value=True),
        patch(
            "builtins.open",
            side_effect=Exception("Test Exception"),
        ),
    ):
        risks = await coordinator._detect_risks_for_update(path, info, remote_content, None)

    assert len(risks) == 1
    assert risks[0]["type"] == "system_error"
    assert risks[0]["args"]["error"] == "Test Exception"
    assert risks[0]["args"]["path"] == relative_path


@pytest.mark.asyncio
async def test_detect_risks_missing_relative_path(coordinator, mock_makedirs):
    """Test that missing relative_path results in a system_error risk."""
    path = "/config/blueprints/automation/test.yaml"
    info = {"name": "Test Blueprint"}
    coordinator.data = {path: info}

    risks = await coordinator._detect_risks_for_update(path, info, "content", None)

    assert len(risks) == 1
    assert risks[0]["type"] == "system_error"
    assert risks[0]["args"]["error"] == "missing_path"
    assert risks[0]["args"]["path"] == "test.yaml"


@pytest.mark.asyncio
async def test_detect_risks_uses_nested_consumer_inputs(coordinator):
    """Pass inputs from HA's use_blueprint wrapper to schema risk checks."""
    path = "/config/blueprints/automation/test.yaml"
    info = {"relative_path": "automation/test.yaml", "name": "Test Blueprint"}
    coordinator.data = {path: info}
    full_configs = {
        "automation.consumer": {
            "id": "consumer",
            "use_blueprint": {
                "path": "test.yaml",
                "input": {"target_boolean": "input_boolean.target"},
            },
        }
    }

    with (
        patch.object(
            coordinator,
            "_get_blueprint_consumers",
            return_value=["automation.consumer"],
        ),
        patch.object(coordinator, "_get_entities_configs", return_value=full_configs),
        patch.object(
            coordinator.hass,
            "async_add_executor_job",
            new=AsyncMock(return_value="old blueprint"),
        ),
        patch.object(
            coordinator,
            "_detect_breaking_changes",
            return_value=[],
        ) as detect_breaking_changes,
        patch.object(
            coordinator,
            "_async_validate_blueprint_consumers",
            new=AsyncMock(return_value=[]),
        ),
    ):
        await coordinator._detect_risks_for_update(path, info, "new blueprint")

    detect_breaking_changes.assert_called_once_with(
        "old blueprint",
        "new blueprint",
        {"automation.consumer": {"target_boolean": "input_boolean.target"}},
    )


@pytest.mark.asyncio
async def test_async_install_blueprint(hass, coordinator, tmp_path):
    """Test installing a blueprint and reloading services."""
    path = str(tmp_path / "automation" / "test.yaml")
    remote_content = "blueprint:\n  name: Test\n  domain: automation\n"

    hass.services.has_service = MagicMock(
        side_effect=lambda domain, service: (
            domain in ALLOWED_RELOAD_DOMAINS if service == "reload" else False
        )
    )
    _confirm_reloads(hass)

    await coordinator.async_install_blueprint(path, remote_content)

    # The real worker committed bytes that verification and reload observe.
    assert coordinator.data[path]["local_file_hash"] == BlueprintFileStore._hash_file(path)
    hass.services.async_call.assert_awaited_once_with(
        FunctionalDomain.AUTOMATION, "reload", blocking=True, context=ANY
    )


@pytest.mark.asyncio
async def test_async_install_blueprint_backup(hass, coordinator, tmp_path):
    """Test installing a blueprint with backup enabled."""
    path = str(tmp_path / "test.yaml")
    remote_content = "blueprint:\n  name: Test"
    (tmp_path / "test.yaml").write_text("original", encoding="utf-8")

    coordinator.config_entry = MagicMock()
    coordinator.config_entry.options = MappingProxyType({"max_backups": 3})
    hass.services.has_service = MagicMock(return_value=True)
    hass.services.async_call = AsyncMock()

    await coordinator.async_install_blueprint(path, remote_content, backup=True)

    assert (tmp_path / "test.yaml.bak.1").read_text(encoding="utf-8") == "original"
    assert "name: Test" in (tmp_path / "test.yaml").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_committed_install_records_and_retries_pending_reload(hass, coordinator, tmp_path):
    """A reload failure cannot erase commit state and is retried durably."""
    path = tmp_path / "test.yaml"
    original = "blueprint:\n  name: Original\n  domain: automation\n"
    replacement = "blueprint:\n  name: Replacement\n  domain: automation\n"
    path.write_text(original, encoding="utf-8")
    coordinator.data[str(path)] = {
        "name": "Original",
        "relative_path": "automation/test.yaml",
        "domain": FunctionalDomain.AUTOMATION,
        "source_url": None,
        "local_hash": hash_content(original),
        "local_file_hash": hash_content(original),
    }
    hass.services.has_service = MagicMock(return_value=True)
    hass.services.async_call = AsyncMock(side_effect=HomeAssistantError("reload failed"))

    await coordinator.async_install_blueprint(
        str(path),
        replacement,
        reload_services=True,
        backup=False,
    )

    assert path.read_text(encoding="utf-8") == replacement
    assert coordinator.data[str(path)]["updatable"] is False
    assert coordinator.data[str(path)]["reload_pending"] is True
    assert set(coordinator._pending_reloads) == {FunctionalDomain.AUTOMATION}

    coordinator._async_reload_with_confirmation = AsyncMock(return_value=True)
    await coordinator._async_retry_pending_reloads()

    assert not coordinator._pending_reloads
    assert coordinator.data[str(path)]["reload_pending"] is False


@pytest.mark.asyncio
async def test_reconcile_keeps_unavailable_reload_service_pending(coordinator):
    """A missing reload service remains pending for a later retry."""
    path = "/config/blueprints/automation/test.yaml"
    coordinator.data = {path: {"domain": FunctionalDomain.AUTOMATION}}
    coordinator.hass.services.has_service = MagicMock(return_value=False)
    coordinator.hass.services.async_call = AsyncMock()

    unreloaded = await coordinator.async_reconcile_reload_services([FunctionalDomain.AUTOMATION])

    assert unreloaded == {FunctionalDomain.AUTOMATION}
    assert set(coordinator._pending_reloads) == {FunctionalDomain.AUTOMATION}
    assert coordinator._durable_payload["pending_reload_domains"] == ["automation"]
    assert coordinator.data[path]["reload_pending"] is True
    coordinator.hass.services.async_call.assert_not_awaited()
    assert coordinator._store.async_save.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_only", [False, True])
async def test_concurrent_reload_reconciliation_preserves_later_failure(coordinator, pending_only):
    """Concurrent reload attempts serialize so a later failure remains pending."""
    path = "/config/blueprints/automation/test.yaml"
    coordinator.data = {path: {"domain": FunctionalDomain.AUTOMATION}}
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    reload_calls = 0

    async def reload_services(_domains: list[str] | None) -> set[str]:
        """Succeed once, then simulate a conflicting later reload failure."""
        nonlocal reload_calls
        reload_calls += 1
        if reload_calls == 1:
            first_started.set()
            await release_first.wait()
            return {FunctionalDomain.AUTOMATION}
        raise HomeAssistantError("later reload failed")

    coordinator.async_reload_services = AsyncMock(side_effect=reload_services)
    coordinator._async_save_metadata_locked = AsyncMock()

    first = asyncio.create_task(
        coordinator.async_reconcile_reload_services([FunctionalDomain.AUTOMATION])
    )
    await first_started.wait()
    second = asyncio.create_task(
        coordinator.async_reconcile_reload_services(
            [FunctionalDomain.AUTOMATION], pending_only=pending_only
        )
    )
    await asyncio.sleep(0)
    assert reload_calls == 1

    release_first.set()
    first_result, second_result = await asyncio.gather(first, second)

    assert first_result == set()
    if pending_only:
        assert second_result == set()
        assert reload_calls == 1
        assert not coordinator._pending_reloads
        return
    assert second_result == {FunctionalDomain.AUTOMATION}
    assert set(coordinator._pending_reloads) == {FunctionalDomain.AUTOMATION}
    assert coordinator.data[path]["reload_pending"] is True


@pytest.mark.asyncio
async def test_retry_skips_reload_retired_during_claim_discovery(coordinator):
    """A periodic snapshot must not recreate a request that another dispatch settled."""
    await coordinator.async_record_pending_reload(FunctionalDomain.AUTOMATION)
    coordinator._async_reload_with_confirmation = AsyncMock(return_value=True)

    async def settle(domain):
        """Complete the outstanding request before returning the scan result."""
        coordinator._async_pending_reload_claims = AsyncMock(return_value=set())
        await coordinator.async_reconcile_reload_services([domain])
        return set()

    coordinator._async_pending_reload_claims = settle
    await coordinator._async_retry_pending_reloads()
    coordinator._async_reload_with_confirmation.assert_awaited_once()
    assert not coordinator._pending_reloads


@pytest.mark.asyncio
async def test_reconcile_retains_pending_reload_while_mutation_inflight(coordinator, tmp_path):
    """Pre-worker pending reload survives until the mutation finalizes."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: T\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    coordinator.data = {
        path: {
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
        }
    }
    async with coordinator._save_lock:
        coordinator._record_pending_reload_locked(FunctionalDomain.AUTOMATION, "automation/bp.yaml")
    coordinator._mark_pending_reload_state()
    coordinator.async_reload_services = AsyncMock(return_value={FunctionalDomain.AUTOMATION})
    coordinator._inflight_counts[os.path.realpath(path)] = 1

    unreloaded = await coordinator.async_reconcile_reload_services([FunctionalDomain.AUTOMATION])

    assert unreloaded == {FunctionalDomain.AUTOMATION}
    coordinator.async_reload_services.assert_not_awaited()
    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads

    coordinator._inflight_counts.clear()
    unreloaded2 = await coordinator.async_reconcile_reload_services(
        [FunctionalDomain.AUTOMATION], pending_only=True
    )

    assert unreloaded2 == set()
    coordinator.async_reload_services.assert_awaited_once()
    assert FunctionalDomain.AUTOMATION not in coordinator._pending_reloads


@pytest.mark.parametrize("domain", [FunctionalDomain.AUTOMATION, FunctionalDomain.SCRIPT])
async def test_install_waits_while_core_reads_during_reload(coordinator, tmp_path, domain):
    """Neither install nor claim removal can cross Core's reload read window."""
    relative = f"{domain}/bp.yaml"
    bp = tmp_path / "blueprints" / relative
    bp.parent.mkdir(parents=True)
    original = f"blueprint:\n  name: Old\n  domain: {domain}\n"
    bp.write_text(original, encoding="utf-8")
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator.hass.services.has_service = MagicMock(return_value=True)
    entered, release = asyncio.Event(), asyncio.Event()
    core_finished, acquiring = asyncio.Event(), asyncio.Event()
    _confirm_reloads(coordinator.hass)
    confirm = coordinator.hass.services.async_call.side_effect

    async def reload(*args, **kwargs):
        """Pause the Core service before its read."""
        entered.set()
        await release.wait()
        assert bp.read_text(encoding="utf-8") == original
        await confirm(*args, **kwargs)
        core_finished.set()

    coordinator.hass.services.async_call.side_effect = reload
    await coordinator.async_record_pending_reload(domain, relative, raise_errors=True)
    pending = asyncio.create_task(coordinator.async_reconcile_reload_services([domain]))
    install = None
    dispatch_lock = coordinator._reload_dispatch_lock
    acquire = dispatch_lock.acquire
    real_install = BlueprintFileStore.install

    async def observe_acquire():
        """Signal when installation tries to acquire the actual dispatch lock."""
        assert dispatch_lock.locked()
        acquiring.set()
        return await acquire()

    def check_worker(*args, **kwargs):
        """Check mutation ordering when the real file worker starts."""
        assert core_finished.is_set()
        assert not dispatch_lock.locked()
        return real_install(*args, **kwargs)

    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        path = str(bp)
        expected = BlueprintFileStore.capture_precondition(path)
        with (
            patch.object(dispatch_lock, "acquire", side_effect=observe_acquire),
            patch.object(BlueprintFileStore, "install", side_effect=check_worker) as worker,
        ):
            install = asyncio.create_task(
                coordinator.async_install_blueprint(
                    path,
                    original.replace("Old", "New"),
                    reload_services=False,
                    backup=False,
                    file_precondition=expected,
                )
            )
            await asyncio.wait_for(acquiring.wait(), timeout=10)
            assert path not in coordinator._inflight_counts
            worker.assert_not_called()
            release.set()
            await asyncio.wait_for(install, timeout=10)
            worker.assert_called_once()
    finally:
        release.set()
        await asyncio.wait_for(pending, timeout=10)
        if install is not None:
            await asyncio.wait_for(install, timeout=10)
    assert "name: New" in bp.read_text(encoding="utf-8")
    assert domain in coordinator._pending_reloads


async def test_path_scoped_reload_waits_for_sibling_mutation(coordinator, tmp_path):
    """Core reloads the entire domain even when recovery confirms only one path."""
    domain = FunctionalDomain.AUTOMATION
    rel = "automation/a.yaml"
    sibling = tmp_path / "blueprints" / "automation" / "b.yaml"
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator.hass.services.has_service.return_value = True
    _confirm_reloads(coordinator.hass)
    await coordinator.async_record_pending_reload(domain, rel, raise_errors=True)

    async with coordinator._async_inflight_registration(str(sibling)):
        assert await coordinator.async_reload_services([domain]) == set()
        coordinator.hass.services.async_call.assert_not_awaited()
        assert coordinator._pending_reload_relative_paths(domain) == {rel}

    assert await coordinator.async_reconcile_reload_services([domain]) == set()
    coordinator.hass.services.async_call.assert_awaited_once()
    assert domain not in coordinator._pending_reloads


async def test_automation_reload_rejects_targeted_child_event(coordinator):
    """Core's targeted reload event has no id in its data, only its call context."""
    hass = coordinator.hass
    hass.services.has_service.return_value = True
    hass.bus.async_listen.return_value = lambda: None
    delivered = False

    async def targeted_completion(_domain, _service, *, blocking, context):
        """Emit a child service's completion instead of the full reload's."""
        nonlocal delivered
        listener = hass.bus.async_listen.call_args.args[1]
        listener(SimpleNamespace(data={}, context=Context(parent_id=context.id)))
        delivered = True

    hass.services.async_call = AsyncMock(side_effect=targeted_completion)
    assert await coordinator.async_reconcile_reload_services(["automation"]) == {"automation"}
    assert delivered
    assert "automation" in coordinator._pending_reloads


async def test_template_pending_intent_keeps_precommit_consumer_after_restart(
    coordinator, tmp_path
):
    """A consumer that never instantiates after restart still blocks retirement."""
    relative = "template/bp.yaml"
    bp = tmp_path / "blueprints" / relative
    bp.parent.mkdir(parents=True)
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._get_blueprint_consumers = MagicMock(return_value=["sensor.consumer"])
    coordinator._registered_consumer_snapshot = MagicMock(return_value=frozenset())
    coordinator.hass.services.has_service = MagicMock(return_value=True)
    await coordinator.async_install_blueprint(
        str(bp),
        "blueprint:\n  name: New\n  domain: template\n",
        reload_services=False,
        backup=False,
    )
    accepted = copy.deepcopy(coordinator._durable_payload)
    fresh = BlueprintUpdateCoordinator(
        coordinator.hass, coordinator.config_entry, timedelta(hours=24)
    )
    fresh._store.async_load = AsyncMock(return_value=accepted)
    fresh._get_blueprint_consumers = MagicMock(return_value=[])
    fresh._registered_consumer_snapshot = MagicMock(return_value=frozenset())
    _confirm_reloads(fresh.hass)
    await fresh.async_setup()
    assert fresh._pending_reloads["template"].consumer_ids[relative] == {"sensor.consumer"}
    await fresh._async_retry_pending_reloads()
    assert "template" in fresh._pending_reloads
    coordinator.hass.services.async_call.assert_awaited_once_with(
        "template", "reload", blocking=True, context=ANY
    )


@pytest.mark.parametrize("unpin", [False, True])
async def test_scan_uses_current_pin_after_waiting_for_publish_lock(coordinator, tmp_path, unpin):
    """A detached row can't restore a pin cleared before the merge."""
    relative = "automation/bp.yaml"
    bp = tmp_path / "blueprints" / relative
    bp.parent.mkdir(parents=True)
    bp.write_text(
        "blueprint:\n  name: T\n  domain: automation\n  source_url: https://example.com/bp.yaml\n",
        encoding="utf-8",
    )
    path = str(bp)
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._start_background_refresh = MagicMock()
    coordinator.data = {path: {"relative_path": relative, "domain": "automation", "pinned": True}}
    coordinator._persisted_metadata = {relative: {"pinned": True, "pinned_reason": "manual"}}
    initialize = coordinator._async_initialize_results

    async def snapshot_then_mutate(blueprints):
        """Capture the old pin, then run the real unpin before reconciliation."""
        detached = await initialize(blueprints)
        assert detached[path]["pinned"] is True
        if unpin:
            await coordinator.async_unpin_blueprint(relative, path)
        return detached

    coordinator._async_initialize_results = AsyncMock(side_effect=snapshot_then_mutate)
    rows = await coordinator._async_update_data()
    assert bool(rows[path]["pinned"]) is not unpin
    assert rows[path]["pinned_reason"] == (None if unpin else "manual")


@pytest.mark.asyncio
async def test_reconcile_retirement_cancel_settles_save(coordinator):
    """Cancellation settles the retirement save; only unconfirmed restores."""
    path = "/config/blueprints/automation/test.yaml"
    coordinator.data = {path: {"domain": FunctionalDomain.AUTOMATION}}
    coordinator.async_reload_services = AsyncMock(return_value={FunctionalDomain.AUTOMATION})
    real_locked_save = coordinator._async_save_metadata_locked

    async def _run_scenario(*, fail_retirement: bool) -> None:
        """Run one cancelled reconcile with a gated retirement save."""
        async with coordinator._save_lock:
            coordinator._record_pending_reload_locked(
                FunctionalDomain.AUTOMATION, "automation/test.yaml"
            )
        coordinator._mark_pending_reload_state()
        entered = asyncio.Event()
        release = asyncio.Event()
        saves = {"count": 0}

        async def gated_locked_save(*args, **kwargs):
            """Gate only the retirement save (the second locked save)."""
            saves["count"] += 1
            if saves["count"] == 2:
                entered.set()
                await release.wait()
                if fail_retirement:
                    raise HomeAssistantError("retirement save failed")
            return await real_locked_save(*args, **kwargs)

        coordinator._async_save_metadata_locked = gated_locked_save
        task = asyncio.create_task(
            coordinator.async_reconcile_reload_services([FunctionalDomain.AUTOMATION])
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=10)
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), timeout=10)
            assert task.cancelled()
        finally:
            release.set()
            if not task.done():
                task.cancel()
            try:
                await asyncio.gather(task, return_exceptions=True)
            finally:
                coordinator._async_save_metadata_locked = real_locked_save

    await _run_scenario(fail_retirement=True)
    # Unconfirmed: popped pendings restored, durable intent retained.
    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads
    assert coordinator._durable_payload["pending_reload_domains"] == ["automation"]

    await _run_scenario(fail_retirement=False)
    # Confirmed: retirement stands despite the delivered cancellation.
    assert FunctionalDomain.AUTOMATION not in coordinator._pending_reloads
    assert coordinator._durable_payload["pending_reload_domains"] == []


@pytest.mark.asyncio
async def test_reconcile_replacement_after_capture_reports_unreloaded(coordinator):
    """A pending recorded after retirement capture stays reported unreloaded."""
    coordinator.data = {
        "/config/blueprints/automation/test.yaml": {"domain": FunctionalDomain.AUTOMATION},
        "/config/blueprints/script/test.yaml": {"domain": FunctionalDomain.SCRIPT},
    }
    async with coordinator._save_lock:
        coordinator._record_pending_reload_locked(
            FunctionalDomain.AUTOMATION, "automation/test.yaml"
        )
        coordinator._record_pending_reload_locked(FunctionalDomain.SCRIPT, "script/test.yaml")
    coordinator._mark_pending_reload_state()
    original_automation = coordinator._pending_reloads[FunctionalDomain.AUTOMATION]

    async def reload_services(domains):
        """Succeed; record a newer automation pending during script dispatch."""
        if domains[0] == FunctionalDomain.SCRIPT:
            async with coordinator._save_lock:
                coordinator._record_pending_reload_locked(
                    FunctionalDomain.AUTOMATION, "automation/newer.yaml"
                )
        return {domains[0]}

    coordinator.async_reload_services = AsyncMock(side_effect=reload_services)

    unreloaded = await coordinator.async_reconcile_reload_services(
        [FunctionalDomain.AUTOMATION, FunctionalDomain.SCRIPT]
    )

    assert unreloaded == {FunctionalDomain.AUTOMATION}
    assert coordinator._pending_reloads[FunctionalDomain.AUTOMATION] is not original_automation
    assert FunctionalDomain.SCRIPT not in coordinator._pending_reloads
    assert coordinator._durable_payload["pending_reload_domains"] == ["automation"]


@pytest.mark.asyncio
async def test_reconcile_removed_pending_after_capture_not_reported(coordinator):
    """A pending removed under the save lock after capture is not unreloaded."""
    coordinator.data = {
        "/config/blueprints/automation/test.yaml": {"domain": FunctionalDomain.AUTOMATION},
        "/config/blueprints/script/test.yaml": {"domain": FunctionalDomain.SCRIPT},
    }
    async with coordinator._save_lock:
        coordinator._record_pending_reload_locked(
            FunctionalDomain.AUTOMATION, "automation/test.yaml"
        )
        coordinator._record_pending_reload_locked(FunctionalDomain.SCRIPT, "script/test.yaml")
    coordinator._mark_pending_reload_state()

    async def reload_services(domains):
        """Succeed; remove the automation pending during script dispatch."""
        if domains[0] == FunctionalDomain.SCRIPT:
            async with coordinator._save_lock:
                coordinator._pending_reloads.pop(FunctionalDomain.AUTOMATION, None)
        return {domains[0]}

    coordinator.async_reload_services = AsyncMock(side_effect=reload_services)

    unreloaded = await coordinator.async_reconcile_reload_services(
        [FunctionalDomain.AUTOMATION, FunctionalDomain.SCRIPT]
    )

    assert unreloaded == set()
    assert FunctionalDomain.AUTOMATION not in coordinator._pending_reloads
    assert FunctionalDomain.SCRIPT not in coordinator._pending_reloads


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("relative_path", "domain_line"),
    [
        pytest.param("script/test.yaml", "  domain: script\n", id="declared"),
        pytest.param("script/test.yaml", "", id="missing"),
        pytest.param("script/test.yaml", "  domain: ''\n", id="empty"),
        pytest.param("script/test.yaml", "  domain: unknown_domain\n", id="invalid"),
        pytest.param("plain/test.yaml", "  domain: '  script  '\n", id="padded"),
    ],
)
async def test_async_install_blueprint_domain_normalization(
    hass, coordinator, tmp_path, caplog, relative_path, domain_line
):
    """Resolve the reload domain without cached metadata from a prior install."""
    hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    path = tmp_path / "blueprints" / relative_path
    hass.services.has_service = MagicMock(return_value=True)
    hass.services.async_call = AsyncMock()

    await coordinator.async_install_blueprint(str(path), f"blueprint:\n  name: Test\n{domain_line}")

    assert path.is_file()
    hass.services.async_call.assert_awaited_once_with(
        FunctionalDomain.SCRIPT, "reload", blocking=True
    )
    if "unknown_domain" in domain_line:
        assert "has declared domain 'unknown_domain'" in caplog.text


@pytest.mark.asyncio
async def test_async_install_blueprint_domain_mismatch(hass, coordinator, caplog, tmp_path):
    """Test that directory domain takes precedence and logs a warning."""
    path = str(tmp_path / "blueprints" / "automation" / "test.yaml")
    remote_content = "blueprint:\n  name: Test automation as script\n  domain: script\n"
    hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))

    hass.services.has_service = MagicMock(return_value=True)
    _confirm_reloads(hass)

    with caplog.at_level(logging.WARNING):
        await coordinator.async_install_blueprint(path, remote_content)

    hass.services.async_call.assert_awaited_once_with(
        FunctionalDomain.AUTOMATION, "reload", blocking=True, context=ANY
    )

    assert any(
        FunctionalDomain.AUTOMATION in record.getMessage()
        and FunctionalDomain.SCRIPT in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_async_install_blueprint_error(hass, coordinator, tmp_path):
    """A low-level write failure surfaces as HomeAssistantError with no event."""
    hass.bus.async_fire = MagicMock()
    path = str(tmp_path / "automation" / "test.yaml")
    with (
        patch.object(BlueprintFileStore, "_write_temp", side_effect=OSError("Write failed")),
        pytest.raises(HomeAssistantError, match="Write failed"),
    ):
        await coordinator.async_install_blueprint(
            path, "blueprint:\n  name: Test\n  domain: automation\n"
        )

    assert not hass.bus.async_fire.called


@pytest.mark.asyncio
async def test_async_install_blueprint_reload_fallback(hass, coordinator, tmp_path):
    """Test that reload fallback works when blueprint block is missing or malformed."""
    path = str(tmp_path / "automation" / "test.yaml")
    content = "invalid: yaml"
    hass.services.has_service = MagicMock(return_value=True)
    _confirm_reloads(hass)
    await coordinator.async_install_blueprint(path, content)
    hass.services.async_call.assert_awaited_once_with(
        FunctionalDomain.AUTOMATION, "reload", blocking=True, context=ANY
    )

    coordinator.async_reload_services = AsyncMock(return_value={FunctionalDomain.AUTOMATION})
    coordinator._async_save_metadata_locked = AsyncMock()
    await coordinator.async_install_blueprint(path, content, reload_services=True)
    coordinator.async_reload_services.assert_awaited_once_with([FunctionalDomain.AUTOMATION])
    assert coordinator._async_save_metadata_locked.await_count >= 2

    coordinator.async_reload_services.reset_mock()
    coordinator._async_save_metadata_locked.reset_mock()
    coordinator.data = {path: {"domain": FunctionalDomain.SCRIPT, "name": "Test"}}
    await coordinator.async_install_blueprint(path, content, reload_services=True)
    coordinator.async_reload_services.assert_awaited_once_with([FunctionalDomain.SCRIPT])


@pytest.mark.asyncio
async def test_async_install_blueprint_missing_cache_fallback(hass, coordinator, tmp_path):
    """Test fallback to blueprint defaults when path is missing from cache."""
    path = str(tmp_path / "blueprints" / "automation" / "new_bp.yaml")
    content = "blueprint:\n  name: New BP\n  domain: automation\n  source_url: https://example.com/new.yaml\n"
    hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))

    if coordinator.data:
        coordinator.data.pop(path, None)

    hass.services.has_service = MagicMock(return_value=True)
    hass.services.async_call = AsyncMock()

    with patch.object(hass.bus, "async_fire") as mock_fire:
        await coordinator.async_install_blueprint(
            path, content, is_auto_update=True, source_url=None
        )

        assert mock_fire.called
        event_name, event_data = mock_fire.call_args[0]
        assert event_name == EVENT_BLUEPRINTS_UPDATER_UPDATED
        payload: BlueprintUpdateEventPayload = event_data
        assert payload["blueprint_name"] == "New BP"
        assert payload["domain"] == FunctionalDomain.AUTOMATION
        assert payload["relative_path"] == "automation/new_bp.yaml"
        assert payload["source_url"] == "https://example.com/new.yaml"
        assert payload["previous_hash"] is None
        assert isinstance(payload["new_hash"], str)
        assert payload["is_auto_update"] is True
        assert payload["had_breaking_risks"] is False


@pytest.mark.asyncio
async def test_async_install_blueprint_manual_install_preserves_url(hass, coordinator, tmp_path):
    """Test that manual install preserves the cached source_url."""
    path = str(tmp_path / "blueprints" / "automation" / "override.yaml")
    content = "blueprint:\n  name: Manual Preserve\n  domain: automation\n"
    cached_url = "https://example.com/cached.yaml"
    explicit_url = "https://example.com/explicit.yaml"
    hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))

    coordinator.data[path] = {
        "name": "Cached Name",
        "source_url": cached_url,
        "relative_path": "automation/override.yaml",
    }

    hass.services.has_service = MagicMock(return_value=True)
    hass.services.async_call = AsyncMock()

    with patch.object(hass.bus, "async_fire") as mock_fire:
        await coordinator.async_install_blueprint(
            path, content, is_auto_update=False, source_url=explicit_url
        )

        assert mock_fire.called
        event_name, event_data = mock_fire.call_args[0]
        assert event_name == EVENT_BLUEPRINTS_UPDATER_UPDATED
        payload: BlueprintUpdateEventPayload = event_data
        assert payload["blueprint_name"] == "Manual Preserve"
        assert payload["domain"] == FunctionalDomain.AUTOMATION
        assert payload["relative_path"] == "automation/override.yaml"
        assert payload["source_url"] == cached_url
        assert payload["is_auto_update"] is False
        assert payload["had_breaking_risks"] is False


@pytest.mark.asyncio
async def test_async_install_blueprint_state_sync_fix(coordinator, tmp_path):
    """Test that async_install_blueprint syncs hashes and triggers UI update."""
    bp_file = tmp_path / "automation" / "test.yaml"
    path = str(bp_file)
    raw_remote = "blueprint:\r\n  name: New\r\n"
    coordinator.data = {
        path: {
            "local_hash": "old",
            "remote_hash": "new",
            "invalid_remote_hash": "bad",
            "last_error": "error",
            "remote_content": "old_remote",
            "updatable": True,
            "relative_path": "automation/test.yaml",
            "source_url": "https://github.com/user/repo/blob/main/test.yaml",
        }
    }

    with patch.object(coordinator, "async_reload_services", new_callable=AsyncMock):
        await coordinator.async_install_blueprint(path, raw_remote)

    # Both _hash_content and _ensure_source_url now normalize blob URLs to
    # their raw.githubusercontent.com equivalent before canonicalizing, so the
    # blob and raw URL forms produce the same hash.  The blob URL here is the
    # value stored in coordinator.data["source_url"] and exercises that path.
    expected_hash = hash_content(raw_remote, "https://github.com/user/repo/blob/main/test.yaml")
    assert coordinator.data[path]["local_hash"] == expected_hash
    assert coordinator.data[path]["remote_hash"] == expected_hash
    assert coordinator.data[path]["local_hash"] == coordinator.data[path]["remote_hash"]
    assert not coordinator.data[path]["updatable"]
    assert coordinator.data[path]["last_error"] is None
    assert coordinator.data[path]["invalid_remote_hash"] is None
    assert coordinator.data[path]["remote_content"] is None
    coordinator.async_set_updated_data.assert_called_with(coordinator.data)

    assert "name: New" in bp_file.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_async_install_blueprint_state_synchronization(coordinator, tmp_path):
    """Test that self.data is updated immediately after async_install_blueprint."""
    path = str(tmp_path / "automation" / "test.yaml")
    url = "https://url"
    remote_content = f"blueprint:\n  name: New Version\n  source_url: {url}\n"
    new_hash = hash_content(remote_content, url)

    coordinator.data = {
        path: {
            "name": "Old",
            "relative_path": "automation/test.yaml",
            "local_hash": "old_hash",
            "remote_hash": new_hash,
            "updatable": True,
            "source_url": url,
        }
    }

    with patch.object(coordinator, "async_reload_services", new_callable=AsyncMock):
        await coordinator.async_install_blueprint(
            path, remote_content, reload_services=False, backup=False
        )

    assert coordinator.data[path]["local_hash"] == new_hash
    assert coordinator.data[path]["updatable"] is False
    assert coordinator.data[path]["last_error"] is None


@pytest.mark.asyncio
async def test_async_install_blueprint_targeted_reload(coordinator, tmp_path):
    """Test that installing a blueprint with a specific domain only reloads that domain."""
    path = str(tmp_path / "script" / "script.yaml")
    content = "blueprint:\n  name: Test Script\n  domain: script"

    coordinator.hass.services.has_service = MagicMock(return_value=True)
    coordinator.hass.services.async_call = AsyncMock()

    await coordinator.async_install_blueprint(path, content)

    coordinator.hass.services.async_call.assert_awaited_once_with(
        FunctionalDomain.SCRIPT, "reload", blocking=True
    )


@pytest.mark.asyncio
async def test_async_install_blueprint_unsafe_path(coordinator, mock_makedirs):
    """Test that installing to an unsafe path is blocked."""
    coordinator._is_safe_path = BlueprintUpdateCoordinator._is_safe_path.__get__(coordinator)
    with (
        patch(
            "custom_components.blueprints_updater.coordinator.os.path.realpath",
            side_effect=os.path.normpath,
        ),
        patch("custom_components.blueprints_updater.coordinator._LOGGER") as mock_logger,
    ):
        with pytest.raises(
            HomeAssistantError,
            match=r"Security violation: Attempted to install to an unsafe location",
        ):
            await coordinator.async_install_blueprint("/config/secrets.yaml", "content")
        mock_logger.error.assert_called_with(
            "Security violation: Attempted to install to unsafe path: %s",
            os.path.normpath("/config/secrets.yaml"),
        )


@pytest.mark.asyncio
async def test_async_install_blueprint_yaml_error_logging(coordinator, tmp_path):
    """Test that YAML errors during install reload are logged as warnings."""
    path = str(tmp_path / "automation" / "test.yaml")
    content = "invalid yaml"

    with (
        patch(
            "custom_components.blueprints_updater.coordinator.yaml_util.parse_yaml",
            side_effect=HomeAssistantError("Parsing failed"),
        ),
        patch("custom_components.blueprints_updater.coordinator._LOGGER") as mock_logger,
    ):
        await coordinator.async_install_blueprint(path, content, reload_services=True)

    mock_logger.warning.assert_called_with("Failed to parse blueprint at %s", path)


@pytest.mark.asyncio
async def test_async_update_blueprint(coordinator, mock_makedirs):
    """Test the full update flow for a single blueprint."""
    path = "/config/blueprints/automation/test.yaml"
    info = {
        "name": "Test",
        "relative_path": "automation/test.yaml",
        "source_url": "https://github.com/user/repo/blob/main/test.yaml",
        "domain": FunctionalDomain.AUTOMATION,
        "local_hash": "old_hash",
    }
    results: dict[str, Any] = {path: {"last_error": None, "local_hash": "old_hash"}}

    mock_response = MagicMock(spec=httpx.Response)
    mock_response.status_code = HTTPStatus.OK
    mock_response.headers = {"ETag": "new_etag", "Content-Type": "text/yaml"}
    mock_response.raise_for_status = MagicMock()
    mock_response.text = "blueprint:\n  name: Test"

    mock_session = MagicMock(spec=httpx.AsyncClient)
    mock_session.get = AsyncMock(return_value=mock_response)

    with (
        patch("custom_components.blueprints_updater.coordinator.hashlib.sha256") as mock_hash,
        patch.object(coordinator, "_validate_blueprint", return_value=None),
    ):
        mock_hash.return_value.hexdigest.return_value = "new_hash"
        coordinator.data = results
        results_to_notify = []
        updated_domains = set()
        await coordinator._async_update_blueprint_in_place(
            mock_session, path, info, results_to_notify, updated_domains
        )

    assert path in results
    assert results[path]["updatable"] is True
    assert results[path]["remote_hash"] == "new_hash"
    assert results[path]["etag"] == "new_etag"
    assert "source_url" in results[path]["remote_content"]

    kwargs = mock_session.get.call_args.kwargs
    assert kwargs["timeout"] == REQUEST_TIMEOUT


@pytest.mark.asyncio
async def test_async_update_blueprint_304_auto_update(coordinator, mock_makedirs):
    """Test that auto-update works even if the fetch returns 304."""
    path = "/config/blueprints/automation/test.yaml"
    source_url = "https://url/test.yaml"

    coordinator.config_entry.options = MappingProxyType({"auto_update": True})

    coordinator.data = {
        path: {
            "name": "Test",
            "relative_path": "automation/test.yaml",
            "source_url": source_url,
            "local_hash": "old_hash",
            "local_file_hash": "old_file_hash",
            "updatable": True,
            "remote_hash": "new_hash",
            "etag": "stored_etag",
            "remote_content": None,
        }
    }

    mock_response_304 = MagicMock(spec=httpx.Response)
    mock_response_304.status_code = HTTPStatus.NOT_MODIFIED
    mock_response_304.headers = {"ETag": "stored_etag"}
    mock_response_304.url = httpx.URL(source_url)

    mock_response_200 = MagicMock(spec=httpx.Response)
    mock_response_200.status_code = HTTPStatus.OK
    mock_response_200.headers = {"ETag": "stored_etag", "Content-Type": "text/yaml"}
    mock_response_200.text = "blueprint:\n  name: Test\n  source_url: https://url/test.yaml"
    mock_response_200.url = httpx.URL(source_url)
    mock_response_200.raise_for_status = MagicMock()

    mock_session = MagicMock(spec=httpx.AsyncClient)
    mock_session.get = AsyncMock(side_effect=[mock_response_304, mock_response_200])

    with (
        patch.object(
            coordinator, "async_install_blueprint", new_callable=AsyncMock
        ) as mock_install,
        patch.object(coordinator, "_validate_blueprint", return_value=None),
        patch.object(coordinator, "_is_safe_url", AsyncMock(return_value=True)),
        patch("custom_components.blueprints_updater.coordinator.hashlib.sha256") as mock_hash,
    ):
        mock_hash.return_value.hexdigest.return_value = "new_hash"

        info = coordinator.data[path]
        results_to_notify = []
        updated_domains = set()

        await coordinator._async_update_blueprint_in_place(
            mock_session, path, info, results_to_notify, updated_domains
        )

        mock_install.assert_awaited_once()
        assert mock_session.get.call_count == 2


@pytest.mark.asyncio
async def test_async_update_blueprint_304_last_modified(coordinator, mock_makedirs):
    """Test that auto-update works with 304 based on Last-Modified."""
    path = "/config/blueprints/automation/test.yaml"
    source_url = "https://url/test.yaml"

    coordinator.config_entry.options = MappingProxyType({"auto_update": True})

    coordinator.data = {
        path: {
            "name": "Test",
            "relative_path": "automation/test.yaml",
            "source_url": source_url,
            "local_hash": "old_hash",
            "local_file_hash": "old_file_hash",
            "updatable": True,
            "remote_hash": "new_hash",
            "last_modified": "stored_mod",
            "remote_content": None,
        }
    }

    mock_response_304 = MagicMock(spec=httpx.Response)
    mock_response_304.status_code = HTTPStatus.NOT_MODIFIED
    mock_response_304.headers = {"Last-Modified": "stored_mod"}
    mock_response_304.url = httpx.URL(source_url)

    mock_response_200 = MagicMock(spec=httpx.Response)
    mock_response_200.status_code = HTTPStatus.OK
    mock_response_200.headers = {"Last-Modified": "stored_mod", "Content-Type": "text/yaml"}
    mock_response_200.text = "blueprint:\n  name: Test\n  source_url: https://url/test.yaml"
    mock_response_200.url = httpx.URL(source_url)
    mock_response_200.raise_for_status = MagicMock()

    mock_session = MagicMock(spec=httpx.AsyncClient)
    mock_session.get = AsyncMock(side_effect=[mock_response_304, mock_response_200])

    with (
        patch.object(
            coordinator, "async_install_blueprint", new_callable=AsyncMock
        ) as mock_install,
        patch.object(coordinator, "_validate_blueprint", return_value=None),
        patch.object(coordinator, "_is_safe_url", AsyncMock(return_value=True)),
        patch("custom_components.blueprints_updater.coordinator.hashlib.sha256") as mock_hash,
    ):
        mock_hash.return_value.hexdigest.return_value = "new_hash"

        info = coordinator.data[path]
        results_to_notify = []
        updated_domains = set()

        await coordinator._async_update_blueprint_in_place(
            mock_session, path, info, results_to_notify, updated_domains
        )

        mock_install.assert_awaited_once()
        _, kwargs = mock_install.call_args
        assert kwargs["last_modified"] == "stored_mod"
        assert mock_session.get.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_case", ["unsafe_url", "fetch_error", "empty_content", "processing_error"]
)
async def test_async_update_blueprint_failure_paths(coordinator, error_case):
    """Test that _async_update_blueprint_in_place handles failure paths correctly."""
    path = f"test_{error_case}.yaml"
    info = {
        "source_url": "https://raw.githubusercontent.com/u/r/b/p.yaml",
        "name": f"Error {error_case}",
    }
    coordinator.data[path] = {
        "remote_hash": "old",
        "etag": "old-etag",
        "invalid_remote_hash": "stale",
    }

    if error_case == "unsafe_url":
        info["source_url"] = "https://malicious.com/exploit.yaml"
        coordinator._is_safe_url = AsyncMock(return_value=False)
    elif error_case == "fetch_error":
        coordinator._async_fetch_content = AsyncMock(side_effect=httpx.HTTPError("Network down"))
    elif error_case == "empty_content":
        coordinator._async_fetch_content = AsyncMock(return_value=("", "new-etag", None))
    elif error_case == "processing_error":
        coordinator._async_fetch_content = AsyncMock(
            return_value=("valid content", "new-etag", None)
        )
        coordinator._process_blueprint_content = AsyncMock(
            side_effect=ValueError("Invalid structure")
        )

    await coordinator._async_update_blueprint_in_place(
        MagicMock(spec=httpx.AsyncClient), path, info, [], set()
    )

    entry = coordinator.data[path]
    assert entry["last_error"].startswith(f"{error_case}{ERROR_SEPARATOR}")
    assert entry["updatable"] is False
    assert entry["remote_hash"] is None
    assert entry["remote_content"] is None

    if error_case == "fetch_error":
        assert entry["etag"] == "old-etag"
    else:
        assert entry["etag"] is None

    assert entry["invalid_remote_hash"] is None


@pytest.mark.asyncio
async def test_async_handle_auto_update_blocked(coordinator, mock_makedirs):
    """Test handling of blocked auto-updates."""
    blueprint_path = "automation/test.yaml"
    risks = [{"type": BlueprintRiskType.COMPATIBILITY, "args": {"desc": "Bad"}}]

    coordinator.hass.config.language = "en"
    coordinator._translations = {
        ("en", "common"): {
            "component.blueprints_updater.common.auto_update_blocked_by_breaking_change": (
                "Blocked {name}"
            ),
            "component.blueprints_updater.common.breaking_risks_report": (
                "Update for {name} blocked: {risks}"
            ),
        }
    }
    coordinator.setup_complete = True

    with patch.object(coordinator, "_async_send_auto_update_notification") as mock_notify:
        await coordinator._async_handle_auto_update_blocked(
            blueprint_path,
            {"name": "Test", "relative_path": blueprint_path},
            "hash",
            "content",
            risks,
            False,
            new_etag="etag",
        )
        mock_notify.assert_called_once()
        args, _ = mock_notify.call_args
        assert "Test" in args[1]
        assert RISK_TYPE_TRANSLATIONS[BlueprintRiskType.COMPATIBILITY] in args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_type", "response_text", "side_effect", "expected_error"),
    [
        ("empty_content", "", None, f"empty_content{ERROR_SEPARATOR}"),
        ("yaml_syntax_error", "}invalid yaml: {\n", None, "yaml_syntax_error"),
        (
            "invalid_blueprint",
            "other_key: value\nsource_url: https://url",
            None,
            "invalid_blueprint",
        ),
        ("fetch_error", None, httpx.ConnectError("Connection Failed"), "fetch_error"),
        ("invalid_url", None, httpx.InvalidURL("Invalid URL"), "fetch_error"),
    ],
)
async def test_async_update_blueprint_in_place_errors_isolated(
    coordinator, error_type, response_text, side_effect, expected_error
):
    """Test various error conditions in _async_update_blueprint_in_place in isolation."""
    path = "/config/blueprints/automation/test.yaml"
    info = {"name": "Test", "source_url": "https://url", "local_hash": "hash"}
    coordinator.data = {
        path: {
            "last_error": None,
            "local_hash": "hash",
            "name": "Test",
            "source_url": "https://url",
        }
    }

    mock_session = MagicMock(spec=httpx.AsyncClient)
    if side_effect:
        mock_session.get = AsyncMock(side_effect=side_effect)
    else:
        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.status_code = HTTPStatus.OK
        mock_resp.url = httpx.URL("https://url")
        mock_resp.headers = {"Content-Type": "text/yaml"}
        mock_resp.raise_for_status = MagicMock()
        mock_resp.text = response_text
        mock_session.get = AsyncMock(return_value=mock_resp)

    results_to_notify = []
    updated_domains = set()

    await coordinator._async_update_blueprint_in_place(
        mock_session, path, info, results_to_notify, updated_domains
    )

    assert expected_error in str(coordinator.data[path]["last_error"])
    if error_type == "empty_content":
        assert coordinator.data[path]["remote_hash"] is None
        assert coordinator.data[path]["remote_content"] is None
        assert coordinator.data[path]["updatable"] is False
        assert coordinator.data[path]["invalid_remote_hash"] is None

    elif error_type == "fetch_error":
        assert "Connection Failed" in str(coordinator.data[path]["last_error"])


@pytest.mark.asyncio
async def test_async_update_blueprint_in_place_unsafe_url(coordinator, mock_makedirs):
    """Test that updating from an unsafe URL is blocked."""
    coordinator._is_safe_url = BlueprintUpdateCoordinator._is_safe_url.__get__(coordinator)
    path = "/config/blueprints/automation/test.yaml"
    info = {"source_url": "http://192.168.1.1/exploit", "domain": FunctionalDomain.AUTOMATION}

    coordinator.data = {path: info}
    with patch("custom_components.blueprints_updater.coordinator._LOGGER") as mock_logger:
        await coordinator._async_update_blueprint_in_place(AsyncMock(), path, info, [], set())
        mock_logger.warning.assert_called()
        args = mock_logger.warning.call_args.args
        assert "Blocking update from untrusted URL" in args[0]
        logged_url = str(args[1])
        assert "192.168.1.1" in logged_url
        assert "/exploit" in logged_url


@pytest.mark.asyncio
async def test_async_update_blueprint_not_modified(coordinator, mock_makedirs):
    """Test the update flow when server returns 304 Not Modified."""
    path = "/config/blueprints/automation/test.yaml"
    info = {
        "name": "Test",
        "relative_path": "automation/test.yaml",
        "source_url": "https://url",
        "domain": FunctionalDomain.AUTOMATION,
        "local_hash": "old_hash",
    }
    coordinator.data = {
        path: {
            "name": "Test",
            "relative_path": "automation/test.yaml",
            "source_url": "https://url",
            "local_hash": "old_hash",
            "updatable": False,
            "remote_hash": "old_hash",
            "etag": "old_etag",
        }
    }

    mock_response = MagicMock(spec=httpx.Response)
    mock_response.status_code = HTTPStatus.NOT_MODIFIED
    mock_response.headers = {"ETag": "old_etag", "Content-Type": "text/yaml"}
    mock_response.raise_for_status = MagicMock()

    mock_session = MagicMock(spec=httpx.AsyncClient)
    mock_session.get = AsyncMock(return_value=mock_response)

    results_to_notify = []
    updated_domains = set()
    await coordinator._async_update_blueprint_in_place(
        mock_session, path, info, results_to_notify, updated_domains
    )

    assert coordinator.data[path]["etag"] == "old_etag"
    assert coordinator.data[path]["updatable"] is False
    assert coordinator.data[path].get("remote_content") is None


@pytest.mark.asyncio
async def test_async_update_data_uses_current_options(coordinator, mock_makedirs):
    """Test that _async_update_data uses the latest options from config_entry."""
    coordinator.config_entry.options = {
        "filter_mode": "whitelist",
        "selected_blueprints": ["test.yaml"],
    }

    with (
        patch.object(coordinator, "scan_blueprints", return_value={}) as mock_scan,
        patch.object(coordinator, "_start_background_refresh"),
        patch.object(coordinator, "_async_save_metadata"),
    ):
        await coordinator._async_update_data()
        mock_scan.assert_called_once_with(ANY, "whitelist", ["test.yaml"], ANY, {})


@pytest.mark.asyncio
async def test_async_handle_notifications_multiple_domains(coordinator, mock_makedirs):
    """Test that multiple domains are reloaded during auto-update notification."""
    coordinator.hass.services.has_service = MagicMock(return_value=True)
    _confirm_reloads(coordinator.hass)

    with (
        patch.object(coordinator, "async_translate", side_effect=lambda x, **_kw: x),
    ):
        await coordinator._async_handle_notifications(
            ["BP1", "BP2"], domains=ALLOWED_RELOAD_DOMAINS
        )

    coordinator.hass.services.async_call.assert_any_await(
        FunctionalDomain.AUTOMATION, "reload", blocking=True, context=ANY
    )
    coordinator.hass.services.async_call.assert_any_await(
        FunctionalDomain.SCRIPT, "reload", blocking=True
    )
    coordinator.hass.services.async_call.assert_any_await(
        FunctionalDomain.TEMPLATE, "reload", blocking=True, context=ANY
    )
    assert not coordinator._pending_reloads
    coordinator.hass.services.async_call.assert_any_await(
        "persistent_notification",
        "create",
        {
            "title": "auto_update_title",
            "message": "auto_update_message",
            "notification_id": f"{DOMAIN}_auto_update",
        },
    )


@pytest.mark.parametrize("domains", [[], set()], ids=["list", "set"])
@pytest.mark.asyncio
async def test_reconcile_empty_domains_is_noop(coordinator, domains):
    """An explicit empty domain collection never means reload every domain."""
    from custom_components.blueprints_updater.coordinator import _PendingReload

    coord = coordinator
    pending = _PendingReload(frozenset({"script/test.yaml"}), 1)
    coord._pending_reloads = {FunctionalDomain.SCRIPT: pending}
    coord.data = {
        "script/test.yaml": {
            "domain": FunctionalDomain.SCRIPT,
            "reload_pending": False,
        }
    }
    coord.async_reload_services = AsyncMock()
    coord._async_save_metadata_locked = AsyncMock()

    result = await coord.async_reconcile_reload_services(domains)

    assert result == set()
    assert coord._pending_reloads == {FunctionalDomain.SCRIPT: pending}
    assert coord.data["script/test.yaml"]["reload_pending"] is False
    coord.async_reload_services.assert_not_awaited()
    coord._async_save_metadata_locked.assert_not_awaited()


@pytest.mark.asyncio
async def test_async_install_blueprint_fires_event(hass, coordinator, tmp_path):
    """Test that async_install_blueprint fires the expected event."""
    path = str(tmp_path / "automation" / "test.yaml")
    remote_content = "blueprint:\n  name: Test\n  domain: automation\n"

    coordinator.data = {
        path: {
            "name": "Test Blueprint",
            "relative_path": "automation/test.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": "https://example.com/source.yaml",
            "local_hash": "old_hash",
            "breaking_risks": [{"type": "risk_type", "args": {}}],
        }
    }

    hass.bus.async_fire = MagicMock()

    await coordinator.async_install_blueprint(path, remote_content, is_auto_update=True)

    assert hass.bus.async_fire.called
    args, _kwargs = hass.bus.async_fire.call_args
    assert args[0] == EVENT_BLUEPRINTS_UPDATER_UPDATED

    payload = args[1]
    assert payload["blueprint_name"] == "Test"
    assert payload["domain"] == FunctionalDomain.AUTOMATION
    assert payload["relative_path"] == "automation/test.yaml"
    assert payload["source_url"] == "https://example.com/source.yaml"
    assert payload["is_auto_update"] is True
    assert payload["had_breaking_risks"] is True
    assert payload["previous_hash"] == "old_hash"
    assert payload["new_hash"] is not None
    assert payload["new_hash"] != payload["previous_hash"]


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "http://test.home.arpa/blueprints/script/script.yaml",
        "http://TEST.HOME.ARPA/blueprints/script/script.yaml",
        "http://test.home.arpa./blueprints/script/script.yaml",
    ],
)
@pytest.mark.asyncio
async def test_async_update_blueprint_blocks_special_use_tld_home_arpa(coordinator, unsafe_url):
    """Ensure updates from special-use TLDs like home.arpa are blocked and logged."""
    path = "/config/blueprints/script/script.yaml"

    info = {
        "name": "Unsafe BP",
        "relative_path": "script/script.yaml",
        "domain": FunctionalDomain.SCRIPT,
        "source_url": unsafe_url,
    }

    coordinator.data = {path: info}

    with patch("custom_components.blueprints_updater.coordinator._LOGGER") as mock_logger:
        coordinator._is_safe_url = BlueprintUpdateCoordinator._is_safe_url.__get__(
            coordinator, BlueprintUpdateCoordinator
        )
        await coordinator._async_update_blueprint_in_place(AsyncMock(), path, info, [], set())

        last_error = coordinator.data[path].get("last_error")
        assert last_error
        assert last_error.startswith(f"unsafe_url{ERROR_SEPARATOR}")

        mock_logger.warning.assert_called()
        warning_args = mock_logger.warning.call_args.args
        assert any("Blocking update from untrusted URL" in str(arg) for arg in warning_args)


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "http://test.local/blueprints/automation/automation.yaml",
        "http://TEST.LOCAL/blueprints/automation/automation.yaml",
        "http://test.local./blueprints/automation/automation.yaml",
    ],
)
@pytest.mark.asyncio
async def test_async_update_blueprint_blocks_special_use_tld_local(coordinator, unsafe_url):
    """Ensure updates from special-use TLDs like .local are blocked and logged."""
    path = "/config/blueprints/automation/automation.yaml"

    info = {
        "name": "Unsafe BP Local",
        "relative_path": "automation/automation.yaml",
        "domain": FunctionalDomain.AUTOMATION,
        "source_url": unsafe_url,
    }

    coordinator.data = {path: info}

    with patch("custom_components.blueprints_updater.coordinator._LOGGER") as mock_logger:
        coordinator._is_safe_url = BlueprintUpdateCoordinator._is_safe_url.__get__(
            coordinator, BlueprintUpdateCoordinator
        )
        await coordinator._async_update_blueprint_in_place(AsyncMock(), path, info, [], set())

        last_error = coordinator.data[path].get("last_error")
        assert last_error
        assert last_error.startswith(f"unsafe_url{ERROR_SEPARATOR}")

        mock_logger.warning.assert_called()
        warning_args = mock_logger.warning.call_args.args
        assert any("Blocking update from untrusted URL" in str(arg) for arg in warning_args)


@pytest.mark.asyncio
async def test_async_fetch_blueprint_returns_without_data_or_source_url(coordinator):
    """Verify fetch exits before networking when path data or source_url is missing."""
    coord: Any = coordinator

    with patch(
        "custom_components.blueprints_updater.coordinator.get_guarded_async_client"
    ) as mock_client:
        await coord.async_fetch_blueprint("/missing.yaml", force=True)
        mock_client.assert_not_called()

    path = "/config/blueprints/automation/no_source.yaml"
    coord.data = {path: {"name": "No Source"}}

    with patch(
        "custom_components.blueprints_updater.coordinator.get_guarded_async_client"
    ) as mock_client:
        await coord.async_fetch_blueprint(path, force=True)
        mock_client.assert_not_called()


@pytest.mark.asyncio
async def test_handle_not_modified_updates_conditionals_and_skips_without_remote_hash(coordinator):
    """Verify 304 handling updates validators but does not fetch without a remote hash."""
    coord: Any = coordinator
    path = "/config/blueprints/automation/not_modified.yaml"
    coord.data = {
        path: {
            "name": "Not Modified",
            "local_hash": "local",
            "remote_hash": None,
            "updatable": True,
        }
    }

    result = await coord._handle_not_modified_case(
        MagicMock(),
        path,
        coord.data[path],
        "https://example.com/not_modified.yaml",
        new_etag="etag-new",
        new_last_modified="Wed, 20 May 2026 00:00:00 GMT",
    )

    assert result == (None, "etag-new", "Wed, 20 May 2026 00:00:00 GMT")
    assert coord.data[path]["etag"] == "etag-new"
    assert coord.data[path]["last_modified"] == "Wed, 20 May 2026 00:00:00 GMT"
    assert coord.data[path]["updatable"] is True


@pytest.mark.asyncio
async def test_handle_not_modified_returns_without_data(coordinator):
    """Verify 304 handling is inert when coordinator data no longer contains the path."""
    coord: Any = coordinator
    coord.data = {}

    result = await coord._handle_not_modified_case(
        MagicMock(),
        "/missing.yaml",
        {"name": "Missing", "local_hash": "local"},
        "https://example.com/missing.yaml",
        new_etag="etag",
        new_last_modified="last-modified",
    )

    assert result == (None, "etag", "last-modified")


@pytest.mark.asyncio
async def test_async_fetch_diff_content_rejects_invalid_remote_yaml(coordinator):
    """Verify invalid remote diff content is not cached for installation."""
    coord: Any = coordinator
    path = "/config/blueprints/automation/diff.yaml"
    coord.data = {
        path: {
            "name": "Diff",
            "relative_path": "automation/diff.yaml",
            "source_url": "https://example.com/diff.yaml",
            "local_hash": "local",
            "remote_hash": "remote",
            "updatable": True,
        }
    }
    coord._async_fetch_content = AsyncMock(return_value=("invalid: yaml: [", None, None))

    with (
        patch(
            "custom_components.blueprints_updater.coordinator.get_guarded_async_client",
            return_value=MagicMock(),
        ),
        patch.object(coord, "_is_safe_url", AsyncMock(return_value=True)),
    ):
        result = await coord.async_fetch_diff_content(path)

    assert result is None
    assert coord.data[path].get("remote_content") is None
    last_error = coord.data[path]["last_error"]
    assert isinstance(last_error, str)
    assert last_error.startswith(f"yaml_syntax_error{ERROR_SEPARATOR}")


@pytest.mark.asyncio
async def test_async_get_git_diff_returns_none_on_diff_io_error(coordinator):
    """Verify diff generation I/O errors do not surface stale diff data."""
    coord: Any = coordinator
    path = "/config/blueprints/automation/diff_io.yaml"
    coord.data = {
        path: {
            "source_url": "https://example.com/diff_io.yaml",
            "local_hash": "local",
            "remote_hash": "remote",
            "remote_content": "blueprint:\n  name: Remote\n  domain: automation\n",
            "updatable": True,
        }
    }
    coord.hass.async_add_executor_job = AsyncMock(side_effect=OSError("disk unavailable"))

    result = await coord.async_get_git_diff(path)

    assert result is None


@pytest.mark.asyncio
async def test_handle_auto_update_step_rejects_missing_remote_hash(coordinator):
    """Verify auto-update refuses to install when remote_hash is unexpectedly missing."""
    coord: Any = coordinator
    coord.async_install_blueprint = AsyncMock()

    result = await coord._handle_auto_update_step(
        "/config/blueprints/automation/auto.yaml",
        {"name": "Auto", "relative_path": "automation/auto.yaml"},
        "remote content",
        [],
        [],
        set(),
        remote_hash=None,
    )

    assert result is False
    coord.async_install_blueprint.assert_not_called()


@pytest.mark.asyncio
async def test_handle_auto_update_step_preserves_failure_state(coordinator):
    """Verify failed auto-update records blocking state and keeps remote content."""
    coord: Any = coordinator
    path = "/config/blueprints/automation/auto_fail.yaml"
    coord.data = {path: {}}
    coord.async_install_blueprint = AsyncMock(side_effect=RuntimeError("install exploded"))
    results_to_notify: list[str] = []
    updated_domains: set[str] = set()

    result = await coord._handle_auto_update_step(
        path,
        {
            "name": "Auto Fail",
            "relative_path": "automation/auto_fail.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": "local-file-hash",
        },
        "remote content",
        [],
        results_to_notify,
        updated_domains,
        remote_hash="remote-hash",
        new_etag="etag-new",
        new_last_modified="Wed, 20 May 2026 00:00:00 GMT",
        source_url="https://example.com/auto_fail.yaml",
    )

    assert result is False
    assert not results_to_notify
    assert not updated_domains
    assert coord.data[path]["updatable"] is True
    assert coord.data[path]["remote_hash"] == "remote-hash"
    assert coord.data[path]["remote_content"] == "remote content"
    assert coord.data[path]["update_blocking_reason"] == BlueprintBlockingReason.SYSTEM_ERROR
    assert coord.data[path]["auto_update_last_error"] == "install exploded"


@pytest.mark.asyncio
async def test_handle_auto_update_step_ignores_obsolete_install(coordinator):
    """Ownership loss during installation does not become an auto-update failure."""
    coord: Any = coordinator
    path = "/config/blueprints/automation/obsolete.yaml"
    existing_state = {
        "update_blocking_reason": None,
        "auto_update_last_error": "previous error",
    }
    coord.data = {path: dict(existing_state)}
    coord.async_install_blueprint = AsyncMock(side_effect=BlueprintRefreshObsoleteError)
    results_to_notify: list[str] = []
    updated_domains: set[str] = set()

    result = await coord._handle_auto_update_step(
        path,
        {
            "name": "Obsolete",
            "relative_path": "automation/obsolete.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": "local-file-hash",
        },
        "remote content",
        [],
        results_to_notify,
        updated_domains,
        remote_hash="remote-hash",
    )

    assert result is True
    assert coord.data[path] == existing_state
    assert not results_to_notify
    assert not updated_domains


@pytest.mark.asyncio
async def test_pending_reload_wide_scope_survives_path_addition(coordinator):
    """Adding a known path never narrows domain-wide recovery."""
    coordinator._record_pending_reload_locked(FunctionalDomain.AUTOMATION)
    coordinator._record_pending_reload_locked(FunctionalDomain.AUTOMATION, "automation/b.yaml")
    pending = coordinator._pending_reloads[FunctionalDomain.AUTOMATION]
    assert pending.paths is None
    assert pending.generation == 2

    coordinator.data = {
        "/config/blueprints/automation/a.yaml": {
            "domain": FunctionalDomain.AUTOMATION,
            "relative_path": "automation/a.yaml",
        },
        "/config/blueprints/automation/b.yaml": {
            "domain": FunctionalDomain.AUTOMATION,
            "relative_path": "automation/b.yaml",
        },
    }
    coordinator._get_blueprint_consumers = MagicMock(
        side_effect=lambda rel: ["automation.x"] if rel.endswith("a.yaml") else ["automation.y"]
    )
    coordinator.hass = SimpleNamespace(
        config=SimpleNamespace(path=MagicMock(side_effect=Exception("no config"))),
        states=SimpleNamespace(
            get=lambda eid: (
                SimpleNamespace(state="unavailable")
                if eid == "automation.x"
                else SimpleNamespace(state="on")
            )
        ),
    )
    assert await coordinator._has_unavailable_reload_consumers(FunctionalDomain.AUTOMATION) is True


@pytest.mark.asyncio
async def test_unknown_consumer_lookup_keeps_recovery_pending(coordinator):
    """A None consumer lookup is unconfirmed, unlike a proven empty list."""
    coordinator._record_pending_reload_locked(FunctionalDomain.AUTOMATION, "automation/a.yaml")
    coordinator._get_blueprint_consumers = MagicMock(return_value=None)
    assert await coordinator._has_unavailable_consumers_for_path("automation/a.yaml") is True
    coordinator._get_blueprint_consumers = MagicMock(return_value=[])
    assert await coordinator._has_unavailable_consumers_for_path("automation/a.yaml") is False
    # A consumer known before the reload that vanished from the lookup
    # while the file remains keeps recovery pending.
    assert (
        await coordinator._has_unavailable_consumers_for_path(
            "automation/a.yaml", previously_known_consumers=["automation.x"]
        )
        is True
    )


@pytest.mark.asyncio
async def test_deferred_install_publish_and_discard(coordinator, tmp_path):
    """Deferred publish promotes staged intent; discard retries keep markers."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text(
        "blueprint:\n  name: Old\n  source_url: https://old.example/bp.yaml\n",
        encoding="utf-8",
    )
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://old.example/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": BlueprintFileStore._hash_file(path),
        }
    }
    coordinator._persisted_metadata = {
        "automation/bp.yaml": {"source_url": "https://old.example/bp.yaml"}
    }
    progress = BlueprintInstallProgress()
    new_content = "blueprint:\n  name: New\n  source_url: https://old.example/bp.yaml\n"
    precondition = BlueprintFileStore.capture_precondition(path)
    await coordinator.async_install_blueprint(
        path,
        new_content,
        reload_services=False,
        backup=False,
        source_url="https://new.example/bp.yaml",
        file_precondition=precondition,
        defer_finalization=True,
        prefer_source_url=True,
        install_progress=progress,
    )
    assert progress.committed is True
    assert coordinator._staged_sources["automation/bp.yaml"]["source_url"] == (
        "https://new.example/bp.yaml"
    )
    assert "https://new.example/bp.yaml" in bp_file.read_text(encoding="utf-8")

    assert progress.file_result is not None
    expected_hash = progress.file_result.content_hash
    # External edit to a different source after commit: publish must reject.
    bp_file.write_text(
        "blueprint:\n  name: Other\n  source_url: https://other.example/bp.yaml\n",
        encoding="utf-8",
    )
    with pytest.raises(FileRevisionMismatchError):
        await coordinator.async_publish_verified_blueprint_install(
            path, "automation/bp.yaml", "https://new.example/bp.yaml", expected_hash
        )
    # Staged marker survives the failed publish; discard now confirms the
    # file declares a different source, so the marker is retired.
    assert "automation/bp.yaml" in coordinator._staged_sources
    await coordinator.async_discard_rejected_staged_source(
        path, "automation/bp.yaml", "https://new.example/bp.yaml", progress.revision
    )
    assert "automation/bp.yaml" not in coordinator._staged_sources
    row = coordinator.data[path]
    assert row["source_url"] == "https://other.example/bp.yaml"
    assert row["local_file_hash"] == BlueprintFileStore._hash_file(path)
    assert row["etag"] is row["remote_hash"] is None
    assert not row["updatable"]


@pytest.mark.asyncio
async def test_install_save_failure_withholds_event_and_keeps_pending(coordinator, tmp_path):
    """A failed metadata save after replace is committed-but-unfinalized."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://example.com/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": BlueprintFileStore._hash_file(path),
        }
    }
    coordinator.hass.bus.async_fire = MagicMock()
    save_calls = 0

    async def _fail_after_intent_save(_payload):
        """Confirm the intent save, then fail every later save."""
        nonlocal save_calls
        save_calls += 1
        if save_calls == 1:
            coordinator._store.last_write_succeeded = True
            return
        raise OSError("disk full")

    coordinator._store.async_save = AsyncMock(side_effect=_fail_after_intent_save)

    with pytest.raises(HomeAssistantError, match="Failed to save blueprint metadata"):
        await coordinator.async_install_blueprint(
            path,
            "blueprint:\n  name: New\n  domain: automation\n",
            reload_services=False,
            backup=False,
        )

    assert "name: New" in bp_file.read_text(encoding="utf-8")
    coordinator.hass.bus.async_fire.assert_not_called()
    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads


@pytest.mark.asyncio
async def test_install_rollback_incomplete_is_not_committed(coordinator, tmp_path):
    """A failed rollback restores intent without marking the install committed."""
    from custom_components.blueprints_updater.exceptions import (
        FileClaimRollbackIncompleteError,
    )

    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    old_hash = BlueprintFileStore._hash_file(path)
    coordinator.data = {
        path: {
            "source_url": "https://example.com/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": old_hash,
        }
    }
    previous_staged = {
        "source_url": "https://old.example/bp.yaml",
        "local_file_hash": old_hash,
    }
    coordinator._staged_sources = {"automation/bp.yaml": dict(previous_staged)}
    coordinator.hass.bus.async_fire = MagicMock()
    progress = BlueprintInstallProgress()

    with (
        patch.object(
            BlueprintFileStore,
            "install",
            side_effect=FileClaimRollbackIncompleteError("rollback incomplete"),
        ),
        pytest.raises(HomeAssistantError, match="rollback was incomplete"),
    ):
        await coordinator.async_install_blueprint(
            path,
            "blueprint:\n  name: New\n  domain: automation\n",
            reload_services=False,
            backup=False,
            install_progress=progress,
        )

    # Nothing landed: no committed marking, prior staged intent restored,
    # and a pending reload retained for the preserved claim's recovery.
    assert progress.committed is False
    assert coordinator._staged_sources["automation/bp.yaml"] == previous_staged
    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads
    coordinator.hass.bus.async_fire.assert_not_called()


@pytest.mark.asyncio
async def test_install_cancel_settle_rollback_incomplete_not_committed(coordinator, tmp_path):
    """Cancellation settling on a failed rollback restores intent, uncommitted."""
    from custom_components.blueprints_updater.exceptions import (
        FileClaimRollbackIncompleteError,
    )

    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    old_hash = BlueprintFileStore._hash_file(path)
    coordinator.data = {
        path: {
            "source_url": "https://example.com/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": old_hash,
        }
    }
    previous_staged = {
        "source_url": "https://old.example/bp.yaml",
        "local_file_hash": old_hash,
    }
    coordinator._staged_sources = {"automation/bp.yaml": dict(previous_staged)}
    coordinator.hass.bus.async_fire = MagicMock()
    progress = BlueprintInstallProgress()
    entered = threading.Event()
    release = threading.Event()

    def blocking_install(*_args, **_kwargs):
        """Block, then report the claim rollback could not restore the target."""
        entered.set()
        assert release.wait(timeout=10)
        raise FileClaimRollbackIncompleteError("rollback incomplete")

    coordinator.hass.async_add_executor_job = make_real_executor(asyncio.get_running_loop())
    with patch.object(BlueprintFileStore, "install", staticmethod(blocking_install)):
        task = asyncio.create_task(
            coordinator.async_install_blueprint(
                path,
                "blueprint:\n  name: New\n  domain: automation\n",
                reload_services=False,
                backup=False,
                install_progress=progress,
            )
        )
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            for _ in range(10):
                await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    with pytest.raises(asyncio.CancelledError):
        await task

    assert progress.committed is False
    assert coordinator._staged_sources["automation/bp.yaml"] == previous_staged
    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads
    coordinator.hass.bus.async_fire.assert_not_called()


@pytest.mark.asyncio
async def test_install_verification_error_marks_progress_committed(coordinator, tmp_path):
    """A post-commit verification error marks progress committed with intent kept."""
    from custom_components.blueprints_updater.exceptions import (
        FileReplacementVerificationError,
    )

    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://example.com/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": BlueprintFileStore._hash_file(path),
        }
    }
    progress = BlueprintInstallProgress()

    with (
        patch.object(
            BlueprintFileStore,
            "install",
            side_effect=FileReplacementVerificationError("committed but unverified"),
        ),
        pytest.raises(HomeAssistantError, match="committed but could not be verified"),
    ):
        await coordinator.async_install_blueprint(
            path,
            "blueprint:\n  name: New\n  domain: automation\n",
            reload_services=False,
            backup=False,
            install_progress=progress,
        )

    assert progress.committed is True
    assert progress.revision is not None
    staged = coordinator._staged_sources["automation/bp.yaml"]
    assert staged.get("unverified") is True

    # Without install progress the same outcome is recorded on the marker.
    coordinator._staged_sources = {}
    with (
        patch.object(
            BlueprintFileStore,
            "install",
            side_effect=FileReplacementVerificationError("committed but unverified"),
        ),
        pytest.raises(HomeAssistantError, match="committed but could not be verified"),
    ):
        await coordinator.async_install_blueprint(
            path,
            "blueprint:\n  name: New\n  domain: automation\n",
            reload_services=False,
            backup=False,
        )
    assert coordinator._staged_sources["automation/bp.yaml"].get("unverified") is True


@pytest.mark.asyncio
async def test_install_rollback_incomplete_without_staged_intent(coordinator, tmp_path):
    """Without a recorded intent the rollback handler only records reload recovery."""
    from custom_components.blueprints_updater.exceptions import (
        FileClaimRollbackIncompleteError,
    )

    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://example.com/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": BlueprintFileStore._hash_file(path),
        }
    }

    with (
        patch(
            "custom_components.blueprints_updater.coordinator.get_blueprint_relative_path",
            return_value="",
        ),
        patch.object(
            BlueprintFileStore,
            "install",
            side_effect=FileClaimRollbackIncompleteError("rollback incomplete"),
        ),
        pytest.raises(HomeAssistantError, match="rollback was incomplete"),
    ):
        await coordinator.async_install_blueprint(
            path,
            "blueprint:\n  name: New\n  domain: automation\n",
            reload_services=False,
            backup=False,
        )

    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads
    assert coordinator._staged_sources == {}


@pytest.mark.asyncio
async def test_periodic_reload_recovers_failed_install_claim(coordinator, tmp_path, monkeypatch):
    """Reload retry first relinks the previous revision after both links failed."""
    relative = "automation/bp.yaml"
    blueprint = tmp_path / "blueprints" / relative
    blueprint.parent.mkdir(parents=True)
    original = (
        "blueprint:\n  name: Old\n  domain: automation\n  source_url: https://example.com/bp.yaml\n"
    )
    blueprint.write_text(original, encoding="utf-8")
    path = str(blueprint)
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator.data[path] = {
        "relative_path": relative,
        "domain": FunctionalDomain.AUTOMATION,
        "local_file_hash": BlueprintFileStore._hash_file(path),
    }
    original_link = os.link

    def fail_active_links(source, destination, *args, **kwargs):
        """Allow capability probes but fail the commit and its rollback."""
        if destination == path:
            raise OSError("transient link failure")
        return original_link(source, destination, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(os, "link", fail_active_links)
        with pytest.raises(HomeAssistantError, match="rollback was incomplete"):
            await coordinator.async_install_blueprint(
                path,
                original.replace("Old", "New"),
                reload_services=False,
                backup=False,
                file_precondition=BlueprintFileStore.capture_precondition(path),
            )
    assert not blueprint.exists()
    assert BlueprintFileStore._find_orphaned_claims(path)

    async def reload_services(domains):
        """Core sees the recovered prior revision at dispatch."""
        assert blueprint.read_text(encoding="utf-8") == original
        return set(domains)

    reload = AsyncMock(side_effect=reload_services)
    monkeypatch.setattr(coordinator, "async_reload_services", reload)
    assert await coordinator.async_reconcile_reload_services([FunctionalDomain.AUTOMATION]) == {
        FunctionalDomain.AUTOMATION
    }
    reload.assert_not_awaited()
    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads
    initialize = coordinator._async_initialize_results
    coordinator._start_background_refresh = MagicMock()
    assert path in await coordinator._async_update_data()
    assert coordinator._start_background_refresh.call_args.args[0] == {}

    async def recover_after_listing(blueprints):
        """Recover between the scan's directory listing and its publication."""
        assert path not in blueprints
        await coordinator._async_retry_pending_reloads()
        return await initialize(blueprints)

    with patch.object(coordinator, "_async_initialize_results", side_effect=recover_after_listing):
        assert path in await coordinator._async_update_data()
    assert (await coordinator._async_update_data())[path]["name"] == "Old"
    reload.assert_awaited_once_with([FunctionalDomain.AUTOMATION])
    assert BlueprintFileStore._find_orphaned_claims(path) == []
    assert FunctionalDomain.AUTOMATION not in coordinator._pending_reloads


@pytest.mark.asyncio
async def test_install_oserror_restores_previous_staged(coordinator, tmp_path):
    """A plain filesystem failure mid-install restores the prior staged marker."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    old_hash = BlueprintFileStore._hash_file(path)
    coordinator.data = {
        path: {
            "source_url": "https://example.com/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": old_hash,
        }
    }
    previous_staged = {
        "source_url": "https://old.example/bp.yaml",
        "local_file_hash": old_hash,
    }
    coordinator._staged_sources = {"automation/bp.yaml": dict(previous_staged)}

    with (
        patch.object(BlueprintFileStore, "install", side_effect=OSError("io error")),
        pytest.raises(HomeAssistantError, match="io error"),
    ):
        await coordinator.async_install_blueprint(
            path,
            "blueprint:\n  name: New\n  domain: automation\n",
            reload_services=False,
            backup=False,
        )

    assert coordinator._staged_sources["automation/bp.yaml"] == previous_staged


@pytest.mark.asyncio
async def test_install_cancel_settle_generic_failure_restores_staged(coordinator, tmp_path):
    """Cancellation settling on a plain worker failure restores prior intent."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    old_hash = BlueprintFileStore._hash_file(path)
    coordinator.data = {
        path: {
            "source_url": "https://example.com/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": old_hash,
        }
    }
    previous_staged = {
        "source_url": "https://old.example/bp.yaml",
        "local_file_hash": old_hash,
    }
    coordinator._staged_sources = {"automation/bp.yaml": dict(previous_staged)}
    entered = threading.Event()
    release = threading.Event()

    def blocking_install(*_args, **_kwargs):
        """Block, then fail with a plain filesystem error."""
        entered.set()
        assert release.wait(timeout=10)
        raise OSError("io error")

    coordinator.hass.async_add_executor_job = make_real_executor(asyncio.get_running_loop())
    with patch.object(BlueprintFileStore, "install", staticmethod(blocking_install)):
        task = asyncio.create_task(
            coordinator.async_install_blueprint(
                path,
                "blueprint:\n  name: New\n  domain: automation\n",
                reload_services=False,
                backup=False,
            )
        )
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            for _ in range(10):
                await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    with pytest.raises(asyncio.CancelledError):
        await task

    assert coordinator._staged_sources["automation/bp.yaml"] == previous_staged


@pytest.mark.asyncio
async def test_restore_cancellation_settles_before_propagating(coordinator, tmp_path):
    """Cancelling a restore settles the executor inside the transaction."""
    bp_file = tmp_path / "bp.yaml"
    source_url = "https://example.com/bp.yaml"
    current = f"blueprint:\n  name: Current\n  domain: automation\n  source_url: {source_url}\n"
    backup = current.replace("Current", "Backup")
    bp_file.write_text(current, encoding="utf-8")
    (tmp_path / "bp.yaml.bak.1").write_text(backup, encoding="utf-8")
    path = str(bp_file)
    coordinator.data = {path: {"source_url": source_url, "domain": FunctionalDomain.AUTOMATION}}
    coordinator._persisted_metadata = {"automation/bp.yaml": {"source_url": source_url}}
    real_execute = BlueprintUpdateCoordinator._execute_restore_file
    entered = threading.Event()
    release = threading.Event()

    def blocking_execute(*args, **kwargs):
        """Block inside the executor until the test releases it."""
        entered.set()
        assert release.wait(timeout=10)
        return real_execute(*args, **kwargs)

    loop = asyncio.get_running_loop()

    _real_executor = make_real_executor(loop)

    coordinator.hass.async_add_executor_job = _real_executor
    with patch.object(
        BlueprintUpdateCoordinator, "_execute_restore_file", staticmethod(blocking_execute)
    ):
        task = asyncio.create_task(coordinator.async_restore_blueprint(path))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            for _ in range(10):
                await asyncio.sleep(0)
            assert not task.done()
            task.cancel()
            for _ in range(10):
                await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        with pytest.raises(asyncio.CancelledError):
            await task

    assert bp_file.read_text(encoding="utf-8") == backup
    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads


@pytest.mark.asyncio
async def test_restore_rollback_incomplete_keeps_intent(coordinator, tmp_path):
    """Incomplete claim rollback keeps staged intent for claim recovery."""
    bp_file = tmp_path / "blueprints" / "automation" / "bp.yaml"
    bp_file.parent.mkdir(parents=True)
    source_url = "https://example.com/bp.yaml"
    current = f"blueprint:\n  name: Current\n  domain: automation\n  source_url: {source_url}\n"
    backup = current.replace("Current", "Backup")
    bp_file.write_text(current, encoding="utf-8")
    (bp_file.parent / "bp.yaml.bak.1").write_text(backup, encoding="utf-8")
    path = str(bp_file)
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator.data = {path: {"source_url": source_url, "domain": FunctionalDomain.AUTOMATION}}
    coordinator._persisted_metadata = {"automation/bp.yaml": {"source_url": source_url}}

    with patch.object(
        BlueprintUpdateCoordinator,
        "_execute_restore_file",
        staticmethod(lambda *_a, **_k: (False, "rollback_incomplete", 0)),
    ):
        result = await coordinator.async_restore_blueprint(path)

    assert result["success"] is False
    assert "rollback was incomplete" in result["translation_kwargs"]["error"]
    staged = coordinator._staged_sources["automation/bp.yaml"]
    assert staged.get("finalize_on_match") is True
    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads


@pytest.mark.asyncio
async def test_restore_cancel_settle_rollback_incomplete_keeps_intent(coordinator, tmp_path):
    """A cancelled settle on rollback-incomplete keeps the restore intent."""
    bp_file = tmp_path / "blueprints" / "automation" / "bp.yaml"
    bp_file.parent.mkdir(parents=True)
    source_url = "https://example.com/bp.yaml"
    current = f"blueprint:\n  name: Current\n  domain: automation\n  source_url: {source_url}\n"
    backup = current.replace("Current", "Backup")
    bp_file.write_text(current, encoding="utf-8")
    (bp_file.parent / "bp.yaml.bak.1").write_text(backup, encoding="utf-8")
    path = str(bp_file)
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator.data = {path: {"source_url": source_url, "domain": FunctionalDomain.AUTOMATION}}
    coordinator._persisted_metadata = {"automation/bp.yaml": {"source_url": source_url}}
    entered = threading.Event()
    release = threading.Event()

    def blocking_execute(*_args, **_kwargs):
        """Block, then report an incomplete claim rollback."""
        entered.set()
        assert release.wait(timeout=10)
        return False, "rollback_incomplete", 0

    loop = asyncio.get_running_loop()

    _real_executor = make_real_executor(loop)

    coordinator.hass.async_add_executor_job = _real_executor
    with patch.object(
        BlueprintUpdateCoordinator, "_execute_restore_file", staticmethod(blocking_execute)
    ):
        task = asyncio.create_task(coordinator.async_restore_blueprint(path))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            for _ in range(10):
                await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    with pytest.raises(asyncio.CancelledError):
        await task

    staged = coordinator._staged_sources["automation/bp.yaml"]
    assert staged.get("finalize_on_match") is True


@pytest.mark.asyncio
async def test_merge_existing_row_hides_staged_source(coordinator):
    """Existing-row merge honors the reconciled confirmed source, not declared B."""
    rel = "automation/bp.yaml"
    path = f"/config/blueprints/{rel}"
    coordinator._persisted_metadata = {
        rel: {
            "source_url": "https://old.example/bp.yaml",
            "local_file_hash": "h1",
            "remote_hash": "remote-old",
        }
    }
    coordinator._staged_sources = {
        rel: {"source_url": "https://new.example/bp.yaml", "local_file_hash": "h2"}
    }
    coordinator.data = {
        path: {
            "relative_path": rel,
            "source_url": "https://new.example/bp.yaml",
            "remote_hash": "remote-old",
            "local_hash": "h2",
        }
    }
    info: dict[str, object] = {
        "relative_path": rel,
        "source_url": "https://new.example/bp.yaml",
        "local_hash": "h2",
        "local_file_hash": "h2",
        "remote_hash": None,
        "etag": None,
        "last_modified": None,
    }
    results = {path: info}
    merge_previous_rows(coordinator, results)
    assert info["source_url"] == "https://old.example/bp.yaml"
    assert info["updatable"] is False


@pytest.mark.asyncio
async def test_restore_committed_unverified_records_pending_reload(coordinator, tmp_path):
    """A committed-but-unverified restore records recovery without publishing."""
    bp_file = tmp_path / "bp.yaml"
    source_url = "https://example.com/bp.yaml"
    current = f"blueprint:\n  name: Current\n  domain: automation\n  source_url: {source_url}\n"
    backup = current.replace("Current", "Backup")
    bp_file.write_text(current, encoding="utf-8")
    (tmp_path / "bp.yaml.bak.1").write_text(backup, encoding="utf-8")
    path = str(bp_file)
    current_hash = BlueprintFileStore._hash_file(path)
    coordinator.data = {
        path: {
            "source_url": source_url,
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": current_hash,
        }
    }
    coordinator._persisted_metadata = {
        "automation/bp.yaml": {"source_url": source_url, "local_file_hash": current_hash}
    }
    original_hash = BlueprintFileStore.hash_file_if_regular

    def corrupt_after_commit(file_path):
        """Return a wrong digest once backup content is in place."""
        if file_path == path and bp_file.read_text(encoding="utf-8") == backup:
            return "0" * 64
        return original_hash(file_path)

    with patch.object(
        BlueprintFileStore, "hash_file_if_regular", staticmethod(corrupt_after_commit)
    ):
        result = await coordinator.async_restore_blueprint(path)

    assert result["success"] is False
    assert result["verification_pending"] is True
    assert result["translation_key"] == "restore_verification_pending"
    assert bp_file.read_text(encoding="utf-8") == backup
    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads
    assert coordinator._persisted_metadata["automation/bp.yaml"]["source_url"] == source_url
    # Verification failure publishes nothing: the current file's hash stays.
    assert coordinator._persisted_metadata["automation/bp.yaml"]["local_file_hash"] == current_hash
    assert coordinator.data[path]["local_file_hash"] == current_hash


@pytest.mark.asyncio
async def test_dismissal_clear_reverifies_file_hash(coordinator, tmp_path):
    """Dismissal clear keeps the dismissal when the file hash moved."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: T\n", encoding="utf-8")
    path = str(bp_file)
    coordinator._persisted_metadata = {
        "automation/bp.yaml": {
            "source_url": "https://example.com/bp.yaml",
            "dismissed_warning": {"dismissed_at_hash": "h1"},
        }
    }
    coordinator.data = {
        path: {
            "relative_path": "automation/bp.yaml",
            "source_url": "https://example.com/bp.yaml",
            "dismissed_warning": {"dismissed_at_hash": "h1"},
        }
    }
    kept = await coordinator.async_set_dismissed_warning(
        "automation/bp.yaml",
        path,
        expected_dismissal={"dismissed_at_hash": "h1"},
        expected_file_hash="0" * 64,
    )
    assert kept == {"dismissed_at_hash": "h1"}
    assert "dismissed_warning" in coordinator._persisted_metadata["automation/bp.yaml"]

    current_hash = BlueprintFileStore._hash_file(path)
    cleared = await coordinator.async_set_dismissed_warning(
        "automation/bp.yaml",
        path,
        expected_dismissal={"dismissed_at_hash": "h1"},
        expected_file_hash=current_hash,
    )
    assert cleared is None
    assert "dismissed_warning" not in coordinator._persisted_metadata["automation/bp.yaml"]


@pytest.mark.asyncio
async def test_scan_checkpoint_drops_path_changed_during_scan(coordinator, tmp_path):
    """A revision bump during scan prevents publishing the stale row."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: T\n", encoding="utf-8")
    path = str(bp_file)
    blueprints = {
        path: {
            "name": "T",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": "https://example.com/bp.yaml",
            "local_hash": "h",
            "local_file_hash": BlueprintFileStore._hash_file(path),
        }
    }

    def bump_during_scan(*_args, **_kwargs):
        """Simulate a concurrent commit landing during the disk scan."""
        coordinator._bump_file_revision(os.path.realpath(path))
        return blueprints

    with (
        patch.object(coordinator, "scan_blueprints", side_effect=bump_during_scan),
        patch.object(coordinator, "_start_background_refresh") as start_background,
    ):
        results = await coordinator._async_update_data()

    assert path not in results
    assert start_background.call_args.args[0] == {}


@pytest.mark.asyncio
async def test_handle_source_url_change_staged_and_hash_branches(coordinator, mock_makedirs):
    """Staged markers hide until publish; hash drift clears validators."""
    rel = "automation/test.yaml"
    path = f"/config/blueprints/{rel}"
    coordinator._persisted_metadata = {
        rel: {
            "source_url": "https://old.example/bp.yaml",
            "local_file_hash": "h1",
            "etag": "e1",
            "remote_hash": "r1",
        }
    }
    coordinator._staged_sources = {
        rel: {"source_url": "https://new.example/bp.yaml", "local_file_hash": "h2"}
    }
    prev = {"relative_path": rel, "source_url": "https://old.example/bp.yaml", "etag": "e1"}

    # Staged matches file: confirmed source stays published, marker kept.
    info = {
        "relative_path": rel,
        "source_url": "https://new.example/bp.yaml",
        "local_file_hash": "h2",
    }
    result = coordinator._handle_source_url_change(path, info, prev)
    assert result["source_url"] == "https://old.example/bp.yaml"
    assert result["updatable"] is False
    assert rel in coordinator._staged_sources

    # File declares a third source with a digest distinct from the staged
    # digest (a real edit): marker retired and validators cleared.
    info_other = {
        "relative_path": rel,
        "source_url": "https://other.example/bp.yaml",
        "local_file_hash": "h3",
    }
    result = coordinator._handle_source_url_change(path, info_other, prev)
    assert result["etag"] is None
    assert rel not in coordinator._staged_sources

    # Hash drift with same source clears validators, keeps confirmed source.
    coordinator._persisted_metadata = {
        rel: {
            "source_url": "https://old.example/bp.yaml",
            "local_file_hash": "h1",
            "etag": "e1",
            "remote_hash": "r1",
        }
    }
    info_drift = {
        "relative_path": rel,
        "source_url": "https://old.example/bp.yaml",
        "local_file_hash": "h9",
    }
    result = coordinator._handle_source_url_change(path, info_drift, prev)
    assert result["source_url"] == "https://old.example/bp.yaml"
    assert result["etag"] is None
    entry = coordinator._persisted_metadata[rel]
    assert "etag" not in entry
    assert "local_file_hash" not in entry

    # Source-less persisted row: hash drift still clears validators.
    coordinator._persisted_metadata = {
        rel: {"local_file_hash": "h1", "etag": "e1", "remote_hash": "r1"}
    }
    info_new = {
        "relative_path": rel,
        "source_url": "https://new.example/bp.yaml",
        "local_file_hash": "h9",
    }
    result = coordinator._handle_source_url_change(path, info_new, {"relative_path": rel})
    assert result["source_url"] == "https://new.example/bp.yaml"
    assert "etag" not in coordinator._persisted_metadata[rel]


@pytest.mark.asyncio
async def test_install_verification_failure_records_pending(coordinator, tmp_path):
    """Post-commit verification failure commits file but withholds metadata."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://example.com/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": BlueprintFileStore._hash_file(path),
        }
    }
    coordinator.hass.bus.async_fire = MagicMock()
    original_hash = BlueprintFileStore.hash_file_if_regular
    new_content = "blueprint:\n  name: New\n  domain: automation\n"

    def corrupt_after_commit(file_path):
        """Return a wrong digest once new content is in place."""
        if file_path == os.path.realpath(path) and "name: New" in bp_file.read_text(
            encoding="utf-8"
        ):
            return "0" * 64
        return original_hash(file_path)

    with (
        patch.object(
            BlueprintFileStore, "hash_file_if_regular", staticmethod(corrupt_after_commit)
        ),
        pytest.raises(HomeAssistantError, match="committed but could not be verified"),
    ):
        await coordinator.async_install_blueprint(
            path, new_content, reload_services=False, backup=False
        )

    assert "name: New" in bp_file.read_text(encoding="utf-8")
    coordinator.hass.bus.async_fire.assert_not_called()
    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads
    assert coordinator._staged_sources["automation/bp.yaml"]["source_url"] == (
        "https://example.com/bp.yaml"
    )


@pytest.mark.asyncio
async def test_deferred_install_mismatch_cleans_staged(coordinator, tmp_path):
    """A pre-commit mismatch removes the deferred staged intent."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://old.example/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
        }
    }
    stale = FileRevisionPrecondition.existing("0" * 64)
    with pytest.raises(HomeAssistantError, match="Local blueprint changed"):
        await coordinator.async_install_blueprint(
            path,
            "blueprint:\n  name: New\n  domain: automation\n",
            reload_services=False,
            backup=False,
            source_url="https://new.example/bp.yaml",
            file_precondition=stale,
            defer_finalization=True,
            prefer_source_url=True,
        )
    assert coordinator._staged_sources == {}
    assert "name: Old" in bp_file.read_text(encoding="utf-8")


@pytest.fixture
async def deferred_source_install(coordinator, tmp_path):
    """Install a source change without publishing it."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text(
        "blueprint:\n  name: Old\n  source_url: https://old.example/bp.yaml\n",
        encoding="utf-8",
    )
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://old.example/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
        }
    }
    coordinator._persisted_metadata = {
        "automation/bp.yaml": {"source_url": "https://old.example/bp.yaml"}
    }
    progress = BlueprintInstallProgress()
    await coordinator.async_install_blueprint(
        path,
        "blueprint:\n  name: New\n  source_url: https://old.example/bp.yaml\n",
        reload_services=False,
        backup=False,
        source_url="https://new.example/bp.yaml",
        file_precondition=BlueprintFileStore.capture_precondition(path),
        defer_finalization=True,
        prefer_source_url=True,
        install_progress=progress,
    )
    assert progress.file_result is not None
    return path, progress.file_result.content_hash


@pytest.mark.asyncio
async def test_publish_verify_after_save_rolls_back(coordinator, deferred_source_install):
    """A change detected after the publish save restores entry and staged intent."""
    path, file_hash = deferred_source_install
    original_hash = BlueprintFileStore.hash_file_if_regular
    calls = 0

    def corrupt_third(file_path):
        """Delegate the pre-publish hash, corrupt the post-save verify."""
        nonlocal calls
        if file_path == os.path.realpath(path):
            calls += 1
            if calls >= 2:
                return "0" * 64
        return original_hash(file_path)

    confirmed_payloads: list[dict[str, object]] = []
    real_save = coordinator._store.async_save

    async def _capturing_save(payload):
        """Record only writes accepted by the Store."""
        await real_save(payload)
        if coordinator._store.last_write_succeeded is True:
            confirmed_payloads.append(copy.deepcopy(payload))

    coordinator._store.async_save = _capturing_save
    with (
        patch.object(BlueprintFileStore, "hash_file_if_regular", staticmethod(corrupt_third)),
        pytest.raises(FileRevisionMismatchError),
    ):
        await coordinator.async_publish_verified_blueprint_install(
            path,
            "automation/bp.yaml",
            "https://new.example/bp.yaml",
            file_hash,
        )
    # The bad digest fires only after the Store accepted the new source;
    # the subsequent save restores the old source and the staged marker.
    assert len(confirmed_payloads) >= 2
    first_metadata = confirmed_payloads[0].get("metadata")
    assert isinstance(first_metadata, dict)
    first_entry = first_metadata["automation/bp.yaml"]
    assert isinstance(first_entry, dict)
    assert first_entry["source_url"] == "https://new.example/bp.yaml"
    rollback_metadata = confirmed_payloads[-1].get("metadata")
    assert isinstance(rollback_metadata, dict)
    rollback_entry = rollback_metadata["automation/bp.yaml"]
    assert isinstance(rollback_entry, dict)
    assert rollback_entry["source_url"] == "https://old.example/bp.yaml"
    rollback_staged = confirmed_payloads[-1].get(STORAGE_KEY_STAGED_METADATA)
    assert isinstance(rollback_staged, dict)
    staged_entry = rollback_staged["automation/bp.yaml"]
    assert isinstance(staged_entry, dict)
    assert staged_entry["source_url"] == "https://new.example/bp.yaml"
    assert coordinator._persisted_metadata["automation/bp.yaml"]["source_url"] == (
        "https://old.example/bp.yaml"
    )
    assert coordinator._staged_sources["automation/bp.yaml"]["source_url"] == (
        "https://new.example/bp.yaml"
    )
    assert coordinator.data[path]["source_url"] == "https://old.example/bp.yaml"


@pytest.mark.asyncio
async def test_discard_keeps_marker_when_file_declares_staged_source(coordinator, tmp_path):
    """Discard is a no-op while the file still declares the staged source."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text(
        "blueprint:\n  name: T\n  source_url: https://new.example/bp.yaml\n",
        encoding="utf-8",
    )
    path = str(bp_file)
    coordinator._staged_sources = {
        "automation/bp.yaml": {"source_url": "https://new.example/bp.yaml"}
    }
    coordinator.data = {path: {"source_url": "https://old.example/bp.yaml"}}
    revision = coordinator._bump_file_revision(os.path.realpath(path))
    await coordinator.async_discard_rejected_staged_source(
        path, "automation/bp.yaml", "https://new.example/bp.yaml", revision
    )
    assert "automation/bp.yaml" in coordinator._staged_sources
    assert path in coordinator.data
    # The file now declares a third source, so only the revision guards
    # (not the declaration guard) can keep the staged marker.
    bp_file.write_text(
        "blueprint:\n  name: T\n  source_url: https://third.example/bp.yaml\n",
        encoding="utf-8",
    )
    # Wrong revision: also a no-op.
    await coordinator.async_discard_rejected_staged_source(
        path, "automation/bp.yaml", "https://new.example/bp.yaml", revision + 99
    )
    assert "automation/bp.yaml" in coordinator._staged_sources
    await coordinator.async_discard_rejected_staged_source(
        path, "automation/bp.yaml", "https://new.example/bp.yaml", None
    )
    assert "automation/bp.yaml" in coordinator._staged_sources
    snapshot = BlueprintFileStore.read_revision_snapshot

    def revert_after_read(file_path):
        """An editor restores the staged declaration without bumping the revision."""
        content, revision = snapshot(file_path)
        bp_file.write_text(content.replace("third.example", "new.example"), encoding="utf-8")
        return content, revision

    third = bp_file.read_bytes()
    with patch.object(BlueprintFileStore, "read_revision_snapshot", side_effect=revert_after_read):
        await coordinator.async_discard_rejected_staged_source(
            path, "automation/bp.yaml", "https://new.example/bp.yaml", revision
        )
    assert "automation/bp.yaml" in coordinator._staged_sources
    assert path in coordinator.data
    bp_file.write_bytes(third)
    # The current revision discards even though the declaration differs.
    await coordinator.async_discard_rejected_staged_source(
        path, "automation/bp.yaml", "https://new.example/bp.yaml", revision
    )
    assert "automation/bp.yaml" not in coordinator._staged_sources


@pytest.mark.asyncio
async def test_install_rejects_serialized_source_mismatch(coordinator, tmp_path):
    """Install aborts when serialization does not declare the resolved source."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n", encoding="utf-8")
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://old.example/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
        }
    }
    content = "blueprint:\n  name: New\n  source_url: https://old.example/bp.yaml\n"
    with (
        patch(
            "custom_components.blueprints_updater.coordinator.ensure_source_url",
            return_value=content,
        ),
        pytest.raises(HomeAssistantError, match="does not declare"),
    ):
        await coordinator.async_install_blueprint(
            path,
            content,
            reload_services=False,
            backup=False,
            source_url="https://new.example/bp.yaml",
            prefer_source_url=True,
        )
    assert "name: Old" in bp_file.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_pin_with_runtime_row_and_upstream_hash(coordinator, tmp_path):
    """Pinning updates both persisted and runtime rows under the save lock."""
    bp_file = tmp_path / "bp.yaml"
    path = str(bp_file)
    coordinator.data = {path: {"relative_path": "automation/bp.yaml"}}
    await coordinator.async_pin_blueprint(
        "automation/bp.yaml", path, "incompatibility", upstream_incompatible_hash="bad1"
    )
    entry = coordinator._persisted_metadata["automation/bp.yaml"]
    assert entry["pinned"] is True
    assert entry["upstream_incompatible_hash"] == "bad1"
    assert coordinator.data[path]["pinned"] is True
    assert coordinator.data[path]["upstream_incompatible_hash"] == "bad1"
    # Re-pin without upstream hash keeps the recorded hash on the row.
    await coordinator.async_pin_blueprint("automation/bp.yaml", path, "manual")
    assert coordinator.data[path]["upstream_incompatible_hash"] == "bad1"


@pytest.mark.asyncio
async def test_validate_metadata_entry_variants(coordinator):
    """Metadata validation accepts legacy rows and rejects malformed fields."""
    validate = BlueprintUpdateCoordinator._validate_metadata_entry
    assert validate("not-a-dict") is None
    assert validate({}) == {}
    assert validate({"etag": "e"}) == {"etag": "e"}
    assert validate({"local_file_hash": "h"}) == {"local_file_hash": "h"}
    assert validate({"pinned": "yes"}) is None
    assert validate({"pinned_at": ["bad"]}) is None
    assert validate({"dismissed_warning": "bad"}) is None
    assert validate({"etag": 123}) is None


@pytest.mark.asyncio
async def test_async_setup_tolerates_malformed_storage(coordinator):
    """Malformed stored shapes fall back to empty state without raising."""
    coordinator._store.async_load = AsyncMock(
        return_value={
            "metadata": "not-a-dict",
            "pending_reload_domains": "not-a-list",
            "last_ha_version": 123,
            "last_integration_version": 456,
        }
    )
    await coordinator.async_setup()
    assert coordinator._persisted_metadata == {}
    assert coordinator._last_ha_version == "123"
    assert coordinator._last_integration_version == "456"


def test_build_staged_entry_minimal(coordinator):
    """A staged entry without source or validators carries only the hash."""
    prepared = PreparedBlueprintInstall(
        real_path="/tmp/bp.yaml",
        parsed=None,
        blueprint_block=None,
        functional_domain=FunctionalDomain.AUTOMATION,
        current=None,
        name="T",
        source_url=None,
        relative_path="automation/bp.yaml",
        content="blueprint:\n  name: T\n",
    )
    entry = coordinator._build_staged_source_entry(prepared, None, None)
    assert set(entry) == {"local_file_hash"}


def test_build_installed_metadata_drops_validators_on_source_change(coordinator):
    """Old-source ETag/Last-Modified never carry onto a different source."""
    from custom_components.blueprints_updater.file_store import FileTransactionResult

    def _prepared(source_url, current):
        """Build a minimal prepared install for metadata assertions."""
        return PreparedBlueprintInstall(
            real_path="/tmp/bp.yaml",
            parsed=None,
            blueprint_block=None,
            functional_domain=FunctionalDomain.AUTOMATION,
            current=current,
            name="T",
            source_url=source_url,
            relative_path="automation/bp.yaml",
            content="blueprint:\n  name: T\n",
        )

    result = FileTransactionResult(content_hash="h2", backups_count=0)
    current = {
        "source_url": "https://old.example/bp.yaml",
        "etag": "old-etag",
        "last_modified": "old-lm",
    }
    changed = coordinator._build_installed_blueprint_metadata(
        _prepared("https://new.example/bp.yaml", current), result, None, None
    )
    assert changed["etag"] is None
    assert changed["last_modified"] is None

    same = coordinator._build_installed_blueprint_metadata(
        _prepared("https://old.example/bp.yaml", current), result, None, None
    )
    assert same["etag"] == "old-etag"
    assert same["last_modified"] == "old-lm"

    fresh = coordinator._build_installed_blueprint_metadata(
        _prepared("https://new.example/bp.yaml", current), result, "new-etag", None
    )
    assert fresh["etag"] == "new-etag"
    assert fresh["last_modified"] is None


def test_execute_restore_file_claim_rollback_is_distinct_outcome() -> None:
    """An incomplete claim rollback is not flattened into a generic error."""
    from custom_components.blueprints_updater.exceptions import (
        FileClaimRollbackIncompleteError,
    )

    with patch.object(
        BlueprintFileStore,
        "install",
        side_effect=FileClaimRollbackIncompleteError("rollback incomplete"),
    ):
        result = BlueprintUpdateCoordinator._execute_restore_file(
            "/tmp/bp.yaml", 1, 5, "blueprint:\n  name: T\n"
        )
    assert result == (False, "rollback_incomplete", 0)


@pytest.mark.asyncio
async def test_missing_backup_restore_invalidates_overlapping_scan(coordinator, tmp_path):
    """Claim recovery changes the scan even if restore stops before installation."""
    relative = "automation/bp.yaml"
    target = tmp_path / "blueprints" / relative
    target.parent.mkdir(parents=True)
    path = str(target)
    claim = target.with_name(".bp.yaml.Ab3dEf7H.delete")
    claim.write_text(
        "blueprint:\n  name: Recovered\n  domain: automation\n"
        "  source_url: https://example.com/bp.yaml\n",
        encoding="utf-8",
    )
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator.data = {path: {"relative_path": relative, "name": "Previous"}}
    coordinator._start_background_refresh = MagicMock()
    initialize = coordinator._async_initialize_results

    async def restore_after_listing(blueprints):
        """Attempt restore after the scan missed the claimed path."""
        assert path not in blueprints
        result = await coordinator.async_restore_blueprint(path)
        assert result["translation_key"] == "missing_backup"
        assert target.exists()
        return await initialize(blueprints)

    with patch.object(coordinator, "_async_initialize_results", side_effect=restore_after_listing):
        assert (await coordinator._async_update_data())[path]["name"] == "Previous"
    assert (await coordinator._async_update_data())[path]["name"] == "Recovered"


@pytest.mark.asyncio
async def test_restore_retry_does_not_select_renumbered_backup(coordinator, tmp_path):
    """A retry finishes the interrupted rotation without undoing the landed restore."""
    from custom_components.blueprints_updater.exceptions import FileReplacementVerificationError

    target = tmp_path / "bp.yaml"
    backup = tmp_path / "bp.yaml.bak.1"
    original = b"blueprint:\n  name: Original\n  domain: automation\n"
    restored = original.replace(b"Original", b"Restored")
    target.write_bytes(original)
    backup.write_bytes(restored)
    with (
        patch.object(BlueprintFileStore, "rotate_backups", side_effect=OSError("interrupted")),
        pytest.raises(FileReplacementVerificationError),
    ):
        BlueprintFileStore.install(str(target), restored, 1, True, restoring=True)
    assert backup.read_bytes() == target.read_bytes() == restored
    coordinator.async_request_refresh = AsyncMock()
    with patch.object(BlueprintFileStore, "read_backup") as read_backup:
        result = await coordinator.async_restore_blueprint(str(target))
        read_backup.assert_not_called()
    assert result["success"] is False
    assert result["translation_key"] == "previous_restore_recovered"
    assert result["finalization_pending"]
    coordinator.async_request_refresh.assert_awaited_once()
    assert backup.read_bytes() == original
    assert target.read_bytes() == restored


@pytest.mark.asyncio
async def test_restore_retry_recovers_claim_before_precondition(coordinator, tmp_path):
    """A retry lands the preserved claim before capturing its precondition."""
    bp_file = tmp_path / "bp.yaml"
    source_url = "https://example.com/bp.yaml"
    current = f"blueprint:\n  name: Current\n  domain: automation\n  source_url: {source_url}\n"
    backup = current.replace("Current", "Backup")
    (tmp_path / "bp.yaml.bak.1").write_text(backup, encoding="utf-8")
    # Active file absent; the only copy of the current revision is a claim.
    claim = tmp_path / ".bp.yaml.Ab3dEf7H.delete"
    claim.write_text(current, encoding="utf-8")
    path = str(bp_file)
    current_hash = BlueprintFileStore._hash_file(str(claim))
    coordinator.data = {
        path: {
            "source_url": source_url,
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": current_hash,
        }
    }
    coordinator._persisted_metadata = {
        "automation/bp.yaml": {"source_url": source_url, "local_file_hash": current_hash}
    }

    result = await coordinator.async_restore_blueprint(path)

    assert result["success"] is True
    assert bp_file.read_text(encoding="utf-8") == backup
    assert not claim.exists()


@pytest.mark.asyncio
async def test_record_pending_reload_raise_errors_propagates(coordinator):
    """Strict pending-reload recording raises on save failure but keeps state."""
    coordinator._store.async_save = AsyncMock(side_effect=OSError("disk full"))
    with pytest.raises(HomeAssistantError, match="Failed to save blueprint metadata"):
        await coordinator.async_record_pending_reload(
            FunctionalDomain.AUTOMATION, "automation/bp.yaml", raise_errors=True
        )
    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads


@pytest.mark.asyncio
async def test_discard_save_failure_still_pops_marker(coordinator, tmp_path):
    """Discard pops the marker in memory even when its save fails."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text(
        "blueprint:\n  name: T\n  source_url: https://other.example/bp.yaml\n",
        encoding="utf-8",
    )
    path = str(bp_file)
    coordinator._staged_sources = {
        "automation/bp.yaml": {"source_url": "https://new.example/bp.yaml"}
    }
    coordinator.data = {path: {"source_url": "https://old.example/bp.yaml"}}
    coordinator._persisted_metadata = {
        "automation/bp.yaml": {"source_url": "https://old.example/bp.yaml", "etag": "e"}
    }
    revision = coordinator._bump_file_revision(os.path.realpath(path))
    coordinator._async_save_metadata_locked = AsyncMock(side_effect=OSError("disk full"))
    await coordinator.async_discard_rejected_staged_source(
        path, "automation/bp.yaml", "https://new.example/bp.yaml", revision
    )
    assert "automation/bp.yaml" not in coordinator._staged_sources
    assert coordinator.data[path]["source_url"] == "https://other.example/bp.yaml"
    assert "source_url" not in coordinator._persisted_metadata.get("automation/bp.yaml", {})


@pytest.mark.asyncio
async def test_publish_uses_staged_validators_and_remote_hash(coordinator, tmp_path):
    """Publish applies staged etag/last_modified plus the supplied remote hash."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text(
        "blueprint:\n  name: Old\n  source_url: https://old.example/bp.yaml\n",
        encoding="utf-8",
    )
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://old.example/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
        }
    }
    coordinator._persisted_metadata = {
        "automation/bp.yaml": {"source_url": "https://old.example/bp.yaml"}
    }
    progress = BlueprintInstallProgress()
    await coordinator.async_install_blueprint(
        path,
        "blueprint:\n  name: New\n  source_url: https://old.example/bp.yaml\n",
        reload_services=False,
        backup=False,
        source_url="https://new.example/bp.yaml",
        etag="etag-1",
        last_modified="lm-1",
        file_precondition=BlueprintFileStore.capture_precondition(path),
        defer_finalization=True,
        prefer_source_url=True,
        install_progress=progress,
    )
    assert progress.file_result is not None
    async with coordinator._file_store.transaction(os.path.realpath(path)):
        domain = await coordinator._async_publish_source_locked(
            path,
            "automation/bp.yaml",
            "https://new.example/bp.yaml",
            progress.file_result.content_hash,
            remote_hash="remote-1",
        )
    assert domain == FunctionalDomain.AUTOMATION
    entry = coordinator._persisted_metadata["automation/bp.yaml"]
    assert entry["etag"] == "etag-1"
    assert entry["last_modified"] == "lm-1"
    assert entry["remote_hash"] == "remote-1"


@pytest.mark.asyncio
async def test_record_committed_unverified_raises_when_not_best_effort(coordinator, tmp_path):
    """Non-best-effort recovery recording propagates save failures."""
    prepared = PreparedBlueprintInstall(
        real_path=str(tmp_path / "bp.yaml"),
        parsed=None,
        blueprint_block=None,
        functional_domain=FunctionalDomain.AUTOMATION,
        current=None,
        name="T",
        source_url="https://example.com/bp.yaml",
        relative_path="automation/bp.yaml",
        content="blueprint:\n  name: T\n",
    )
    coordinator._store.async_save = AsyncMock(side_effect=OSError("disk full"))
    with pytest.raises(HomeAssistantError, match="Failed to save blueprint metadata"):
        await coordinator._async_record_committed_unverified(prepared, best_effort=False)
    # Best-effort recording swallows the same failure after logging.
    await coordinator._async_record_committed_unverified(prepared, best_effort=True)


@pytest.mark.asyncio
async def test_reconcile_keeps_pending_when_new_commit_lands_during_reload(coordinator):
    """A generation bump during reload prevents clearing the new pending state."""
    coordinator.data = {}
    coordinator._async_save_metadata_locked = AsyncMock()

    async def reload_and_record(domains):
        """Record a newer commit during reload, then report success."""
        coordinator._record_pending_reload_locked(FunctionalDomain.AUTOMATION)
        return {FunctionalDomain.AUTOMATION}

    coordinator.async_reload_services = AsyncMock(side_effect=reload_and_record)
    unreloaded = await coordinator.async_reconcile_reload_services([FunctionalDomain.AUTOMATION])
    assert unreloaded == {FunctionalDomain.AUTOMATION}
    assert coordinator._pending_reloads[FunctionalDomain.AUTOMATION].generation == 2


@pytest.mark.asyncio
async def test_is_blueprint_pinned_sources(coordinator):
    """Pin checks consult persisted state and runtime rows independently."""
    assert await coordinator._async_is_blueprint_pinned("automation/a.yaml") is False
    coordinator._persisted_metadata = {"automation/a.yaml": {"pinned": True}}
    assert await coordinator._async_is_blueprint_pinned("automation/a.yaml") is True
    coordinator._persisted_metadata = {}
    coordinator.data = {
        "/config/blueprints/automation/b.yaml": {
            "relative_path": "automation/b.yaml",
            "pinned": True,
        }
    }
    assert await coordinator._async_is_blueprint_pinned("automation/b.yaml") is True


@pytest.mark.asyncio
async def test_publish_indeterminate_file_keeps_staged(coordinator, tmp_path):
    """A missing file at publish is indeterminate: staged intent is kept."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n", encoding="utf-8")
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://old.example/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
        }
    }
    progress = BlueprintInstallProgress()
    await coordinator.async_install_blueprint(
        path,
        "blueprint:\n  name: New\n",
        reload_services=False,
        backup=False,
        source_url="https://new.example/bp.yaml",
        file_precondition=BlueprintFileStore.capture_precondition(path),
        defer_finalization=True,
        prefer_source_url=True,
        install_progress=progress,
    )
    assert progress.file_result is not None
    bp_file.unlink()
    with pytest.raises(HomeAssistantError, match="could not be verified"):
        await coordinator.async_publish_verified_blueprint_install(
            path,
            "automation/bp.yaml",
            "https://new.example/bp.yaml",
            progress.file_result.content_hash,
        )
    assert "automation/bp.yaml" in coordinator._staged_sources


@pytest.mark.asyncio
async def test_discard_keeps_marker_when_file_unreadable(coordinator, tmp_path):
    """Discard without a readable declared source never drops the marker."""
    bp_file = tmp_path / "bp.yaml"
    path = str(bp_file)
    coordinator._staged_sources = {
        "automation/bp.yaml": {"source_url": "https://new.example/bp.yaml"}
    }
    coordinator.data = {path: {"source_url": "https://old.example/bp.yaml"}}
    revision = coordinator._bump_file_revision(os.path.realpath(path))
    await coordinator.async_discard_rejected_staged_source(
        path, "automation/bp.yaml", "https://new.example/bp.yaml", revision
    )
    assert "automation/bp.yaml" in coordinator._staged_sources
    assert path in coordinator.data


@pytest.fixture
def cancellable_install(coordinator, tmp_path):
    """Set up an existing blueprint and gate the real install worker."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://example.com/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": BlueprintFileStore._hash_file(path),
        }
    }
    real_install = BlueprintFileStore.install
    entered = threading.Event()
    release = threading.Event()

    def blocking_install(*args, **kwargs):
        """Block inside the executor until the test releases it."""
        entered.set()
        assert release.wait(timeout=10)
        return real_install(*args, **kwargs)

    return bp_file, entered, release, blocking_install


@pytest.mark.asyncio
async def test_install_cancellation_settles_and_records_recovery(coordinator, cancellable_install):
    """Cancelling during the executor install records committed recovery."""
    bp_file, entered, release, blocking_install = cancellable_install
    path = str(bp_file)
    progress = BlueprintInstallProgress()
    coordinator.hass.async_add_executor_job = make_real_executor(asyncio.get_running_loop())
    with patch.object(BlueprintFileStore, "install", staticmethod(blocking_install)):
        task = asyncio.create_task(
            coordinator.async_install_blueprint(
                path,
                "blueprint:\n  name: New\n  domain: automation\n",
                reload_services=False,
                backup=False,
                install_progress=progress,
            )
        )
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            for _ in range(20):
                await asyncio.sleep(0)
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert progress.committed is True
    assert "name: New" in bp_file.read_text(encoding="utf-8")
    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads
    # A verified settle keeps the promotable pre-worker intent, not unverified.
    staged = coordinator._staged_sources["automation/bp.yaml"]
    assert staged.get("finalize_on_match") is True
    assert staged.get("unverified") is not True
    durable_staged = coordinator._durable_payload[STORAGE_KEY_STAGED_METADATA]["automation/bp.yaml"]
    assert durable_staged.get("finalize_on_match") is True
    assert durable_staged.get("unverified") is not True


@pytest.mark.asyncio
async def test_install_double_cancellation_still_settles_in_transaction(
    coordinator, cancellable_install, monkeypatch
):
    """Repeated cancellation cannot release the lock before the executor settles."""
    bp_file, entered, release, blocking_install = cancellable_install
    path = str(bp_file)
    progress = BlueprintInstallProgress()
    coordinator.hass.async_add_executor_job = make_real_executor(asyncio.get_running_loop())
    with patch.object(BlueprintFileStore, "install", staticmethod(blocking_install)):
        task = asyncio.create_task(
            coordinator.async_install_blueprint(
                path,
                "blueprint:\n  name: New\n  domain: automation\n",
                reload_services=False,
                backup=False,
                install_progress=progress,
            )
        )
        acquired_second = asyncio.Event()
        attempting_second = asyncio.Event()

        async def _second_acquisition() -> None:
            """Try to take the same path transaction after the worker."""
            attempting_second.set()
            async with coordinator._file_store.transaction(os.path.realpath(path)):
                acquired_second.set()

        second_task: asyncio.Task[None] | None = None
        settling = asyncio.Event()
        wait = asyncio.wait

        async def observe_wait(*args, **kwargs):
            """Signal each time the cancelled installer rejoins the worker."""
            if asyncio.current_task() is task:
                settling.set()
            return await wait(*args, **kwargs)

        monkeypatch.setattr(asyncio, "wait", observe_wait)
        task.add_done_callback(lambda _: settling.set())
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            await asyncio.wait_for(settling.wait(), timeout=5)
            assert not task.done()
            # The transaction must stay locked while the cancelled worker
            # settles, not merely look unfinished from the outside.
            second_task = asyncio.create_task(_second_acquisition())
            await asyncio.wait_for(attempting_second.wait(), timeout=10)
            assert not acquired_second.is_set()
            settling.clear()
            task.cancel()
            await asyncio.wait_for(settling.wait(), timeout=5)
            assert not task.done()
            assert not acquired_second.is_set()
        finally:
            release.set()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        with pytest.raises(asyncio.CancelledError):
            await task
        assert second_task is not None
        await asyncio.wait_for(second_task, timeout=10)
        assert acquired_second.is_set()

    assert progress.committed is True
    assert "name: New" in bp_file.read_text(encoding="utf-8")
    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads


@pytest.mark.asyncio
async def test_pending_reload_pathless_request_widens_scope(coordinator):
    """A path-less pending-reload request widens to domain-wide scope."""
    rel = "automation/bp.yaml"
    coordinator._record_pending_reload_locked(FunctionalDomain.AUTOMATION, rel)
    pending = coordinator._pending_reloads[FunctionalDomain.AUTOMATION]
    assert pending.paths == frozenset({rel})

    coordinator._record_pending_reload_locked(FunctionalDomain.AUTOMATION)
    pending = coordinator._pending_reloads[FunctionalDomain.AUTOMATION]
    assert pending.paths is None

    # Later path-specific requests keep the widened scope.
    coordinator._record_pending_reload_locked(FunctionalDomain.AUTOMATION, "automation/other.yaml")
    assert coordinator._pending_reloads[FunctionalDomain.AUTOMATION].paths is None


@pytest.mark.asyncio
async def test_publish_clears_old_remote_hash_on_source_change(coordinator, tmp_path):
    """Staged-source publish without a new remote hash drops the old one."""
    bp_file = tmp_path / "bp.yaml"
    content = "blueprint:\n  name: New\n  source_url: https://new.example/bp.yaml\n"
    bp_file.write_text(content, encoding="utf-8")
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://old.example/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "remote_hash": "old-remote",
            "etag": "old-etag",
        }
    }
    coordinator._persisted_metadata = {
        "automation/bp.yaml": {
            "source_url": "https://old.example/bp.yaml",
            "remote_hash": "old-remote",
            "etag": "old-etag",
        }
    }
    file_hash = BlueprintFileStore._hash_file(path)
    coordinator._staged_sources = {
        "automation/bp.yaml": {
            "source_url": "https://new.example/bp.yaml",
            "etag": "new-etag",
            "local_file_hash": file_hash,
        }
    }
    async with coordinator._file_store.transaction(os.path.realpath(path)):
        await coordinator._async_publish_source_locked(
            path, "automation/bp.yaml", "https://new.example/bp.yaml", file_hash
        )
    entry = coordinator._persisted_metadata["automation/bp.yaml"]
    assert entry["source_url"] == "https://new.example/bp.yaml"
    assert entry["etag"] == "new-etag"
    assert entry.get("remote_hash") is None
    assert coordinator.data[path].get("remote_hash") is None


@pytest.fixture
def gated_source_publication(coordinator, tmp_path):
    """Stage a source change and pause its second verification."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text(
        "blueprint:\n  name: New\n  source_url: https://new.example/bp.yaml\n",
        encoding="utf-8",
    )
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://old.example/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
        }
    }
    coordinator._persisted_metadata = {
        "automation/bp.yaml": {"source_url": "https://old.example/bp.yaml"}
    }
    coordinator._staged_sources = {
        "automation/bp.yaml": {"source_url": "https://new.example/bp.yaml"}
    }
    file_hash = BlueprintFileStore._hash_file(path)
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def _executor(target, *args, **kwargs):
        """First hash runs for real; the second blocks until released."""
        nonlocal calls
        loop = asyncio.get_running_loop()
        calls += 1
        if calls == 1:
            return await loop.run_in_executor(None, lambda: target(*args, **kwargs))
        entered.set()
        await release.wait()
        return await loop.run_in_executor(None, lambda: target(*args, **kwargs))

    coordinator.hass.async_add_executor_job = _executor

    async def _publish() -> None:
        """Publish the staged source under the per-path transaction."""
        async with coordinator._file_store.transaction(os.path.realpath(path)):
            await coordinator._async_publish_source_locked(
                path, "automation/bp.yaml", "https://new.example/bp.yaml", file_hash
            )

    return path, entered, release, _publish


@pytest.mark.asyncio
async def test_publish_cancellation_during_second_hash_rolls_back(
    coordinator, gated_source_publication
):
    """Cancelling the second verification rolls back the candidate, then propagates."""
    _path, entered, release, publish = gated_source_publication
    task = asyncio.create_task(publish())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
    finally:
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    entry = coordinator._persisted_metadata["automation/bp.yaml"]
    assert entry["source_url"] == "https://old.example/bp.yaml"
    assert coordinator._staged_sources["automation/bp.yaml"]["source_url"] == (
        "https://new.example/bp.yaml"
    )
    payload = coordinator._durable_payload
    assert payload["metadata"]["automation/bp.yaml"]["source_url"] == entry["source_url"]
    assert payload[STORAGE_KEY_STAGED_METADATA] == coordinator._staged_sources


@pytest.mark.asyncio
async def test_publish_rollback_preserves_dismissal_made_during_verification(coordinator, tmp_path):
    """A dismissal written through the save lock during verification survives rollback."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text(
        "blueprint:\n  name: Old\n  source_url: https://old.example/bp.yaml\n",
        encoding="utf-8",
    )
    path = str(bp_file)
    relative = "automation/bp.yaml"
    old_source = "https://old.example/bp.yaml"
    new_source = "https://new.example/bp.yaml"
    coordinator.data = {
        path: {
            "source_url": old_source,
            "relative_path": relative,
            "domain": FunctionalDomain.AUTOMATION,
        }
    }
    coordinator._persisted_metadata = {relative: {"source_url": old_source}}
    progress = BlueprintInstallProgress()
    await coordinator.async_install_blueprint(
        path,
        "blueprint:\n  name: New\n  source_url: https://old.example/bp.yaml\n",
        reload_services=False,
        backup=False,
        source_url=new_source,
        file_precondition=BlueprintFileStore.capture_precondition(path),
        defer_finalization=True,
        prefer_source_url=True,
        install_progress=progress,
    )
    assert progress.file_result is not None
    dismissal = {
        "dismissed_at_hash": progress.file_result.content_hash,
        "dismissed_at_ha_version": "2026.12.0",
        "issue_id": "issue-1",
    }
    real_executor = coordinator.hass.async_add_executor_job
    verifying, release = asyncio.Event(), asyncio.Event()
    hash_calls = 0

    async def gated_verify(fn, *args, **kwargs):
        """Return a mismatch from the post-save hash only after dismissal completes."""
        nonlocal hash_calls
        if fn is BlueprintFileStore.hash_file_if_regular:
            hash_calls += 1
            if hash_calls == 2:
                verifying.set()
                await release.wait()
                return "0" * 64
        return await real_executor(fn, *args, **kwargs)

    coordinator.hass.async_add_executor_job = gated_verify
    publication = asyncio.create_task(
        coordinator.async_publish_verified_blueprint_install(
            path, relative, new_source, progress.file_result.content_hash
        )
    )
    try:
        await asyncio.wait_for(verifying.wait(), timeout=10)
        assert coordinator._durable_payload["metadata"][relative]["source_url"] == new_source
        result = await asyncio.wait_for(
            coordinator.async_set_dismissed_warning(relative, path, dismissal), timeout=10
        )
        assert result == dismissal
        assert coordinator._durable_payload["metadata"][relative]["dismissed_warning"] == dismissal
    finally:
        release.set()
        with pytest.raises(FileRevisionMismatchError, match="changed while its source"):
            await asyncio.wait_for(publication, timeout=10)

    entry = coordinator._persisted_metadata[relative]
    assert entry["source_url"] == old_source
    assert entry["dismissed_warning"] == dismissal
    assert coordinator.data[path]["dismissed_warning"] == dismissal
    assert coordinator._staged_sources[relative]["source_url"] == new_source
    durable_entry = coordinator._durable_payload["metadata"][relative]
    assert durable_entry["source_url"] == old_source
    assert durable_entry["dismissed_warning"] == dismissal


@pytest.mark.asyncio
async def test_pin_serializes_behind_publication(
    coordinator, gated_source_publication, monkeypatch
):
    """The real pin API waits for the publication transaction, then applies."""
    path, entered, release, publish = gated_source_publication
    publish_task = asyncio.create_task(publish())
    pin_task: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        acquiring = asyncio.Event()
        lock = BlueprintFileStore._path_locks[os.path.realpath(path)]
        acquire = lock.acquire

        async def observe_acquire():
            """Signal when pinning reaches the publication's path lock."""
            acquiring.set()
            return await acquire()

        monkeypatch.setattr(lock, "acquire", observe_acquire)
        pin_task = asyncio.create_task(
            coordinator.async_pin_blueprint("automation/bp.yaml", path, "manual")
        )
        await asyncio.wait_for(acquiring.wait(), timeout=5)
        assert not pin_task.done()
        assert "pinned" not in coordinator._persisted_metadata["automation/bp.yaml"]
        release.set()
        assert pin_task is not None
        await asyncio.wait_for(asyncio.gather(publish_task, pin_task), timeout=10)
    finally:
        release.set()
        pending = {
            task for task in (publish_task, pin_task) if task is not None and not task.done()
        }
        for pending_task in pending:
            pending_task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    entry = coordinator._persisted_metadata["automation/bp.yaml"]
    assert entry["source_url"] == "https://new.example/bp.yaml"
    assert entry["pinned"] is True
    assert entry["pinned_reason"] == "manual"


@pytest.mark.asyncio
async def test_publish_hash_read_error_triggers_rollback(coordinator, deferred_source_install):
    """A hash-read exception during verification rolls back like a mismatch."""
    path, file_hash = deferred_source_install
    original_hash = BlueprintFileStore.hash_file_if_regular
    accepted = []
    save = coordinator._store.async_save

    async def capture_source(payload):
        """Observe only sources accepted by the store."""
        await save(payload)
        accepted.append(payload["metadata"]["automation/bp.yaml"]["source_url"])

    coordinator._store.async_save = capture_source

    def raising_hash(file_path):
        """Raise a revision mismatch on the post-save verification read."""
        if file_path == os.path.realpath(path) and "https://new.example/bp.yaml" in accepted:
            raise FileRevisionMismatchError("changed while hashing")
        return original_hash(file_path)

    with (
        patch.object(BlueprintFileStore, "hash_file_if_regular", staticmethod(raising_hash)),
        pytest.raises(FileRevisionMismatchError),
    ):
        await coordinator.async_publish_verified_blueprint_install(
            path,
            "automation/bp.yaml",
            "https://new.example/bp.yaml",
            file_hash,
        )
    assert "https://new.example/bp.yaml" in accepted[:-1]
    assert accepted[-1] == "https://old.example/bp.yaml"
    assert coordinator._persisted_metadata["automation/bp.yaml"]["source_url"] == (
        "https://old.example/bp.yaml"
    )
    assert coordinator._staged_sources["automation/bp.yaml"]["source_url"] == (
        "https://new.example/bp.yaml"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [False, True])
async def test_auto_update_install_rechecks_pin_inside_transaction(coordinator, tmp_path, pending):
    """Manual pins and unresolved Auto Fix pins protect the installed revision."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n", encoding="utf-8")
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://example.com/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": BlueprintFileStore._hash_file(path),
        }
    }
    if pending:
        coordinator._pending_auto_fix_pins["automation/bp.yaml"] = {
            "local_file_hash": BlueprintFileStore._hash_file(path)
        }
    else:
        coordinator._persisted_metadata = {
            "automation/bp.yaml": {"pinned": True, "pinned_reason": "manual"}
        }
    with pytest.raises(BlueprintRefreshObsoleteError):
        await coordinator.async_install_blueprint(
            path,
            "blueprint:\n  name: New\n",
            reload_services=False,
            backup=False,
            is_auto_update=True,
            source_url="https://example.com/bp.yaml",
        )
    assert "name: Old" in bp_file.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_scan_checkpoint_preserves_path_changed_during_scan(coordinator, tmp_path):
    """A row installed during the scan survives the wholesale publish."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: New\n", encoding="utf-8")
    path = str(bp_file)
    coordinator.data = {
        path: {
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": "https://new.example/bp.yaml",
        }
    }

    def _scan_with_concurrent_install(_hass, *_args):
        """Simulate an install landing while the executor scan runs."""
        coordinator._bump_file_revision(os.path.realpath(path))
        return {}

    coordinator._start_background_refresh = MagicMock()
    with patch.object(coordinator, "scan_blueprints", side_effect=_scan_with_concurrent_install):
        results = await coordinator._async_update_data()
    assert results[path]["source_url"] == "https://new.example/bp.yaml"
    coordinator._start_background_refresh.assert_called_with(
        {}, coordinator._refresh_generation, file_revisions_snapshot=ANY
    )


@pytest.mark.asyncio
async def test_scan_preserves_row_after_overlapping_install_rolls_back(coordinator, tmp_path):
    """An absence observed mid-install must not prune a restored file."""
    bp_file = tmp_path / "bp.yaml"
    original = "blueprint:\n  name: Old\n  domain: automation\n"
    bp_file.write_text(original, encoding="utf-8")
    path = str(bp_file)
    row = {
        "relative_path": "automation/bp.yaml",
        "domain": FunctionalDomain.AUTOMATION,
        "source_url": "https://example.com/bp.yaml",
        "local_file_hash": BlueprintFileStore._hash_file(path),
    }
    coordinator.data = {path: row}
    scan_started = asyncio.Event()
    worker_finished = asyncio.Event()
    coordinator._start_background_refresh = MagicMock()

    async def scan_executor(target, *args):
        """Hold the scan result until the failed write transaction has exited."""
        if target == coordinator.scan_blueprints:
            scan_started.set()
            await worker_finished.wait()
            return {}
        return target(*args)

    coordinator.hass.async_add_executor_job = scan_executor
    scan = asyncio.create_task(coordinator._async_update_data())
    try:
        await asyncio.wait_for(scan_started.wait(), 5)
        with (
            patch.object(BlueprintFileStore, "install", side_effect=OSError("rolled back")),
            pytest.raises(HomeAssistantError, match="rolled back"),
        ):
            await coordinator.async_install_blueprint(
                path, original.replace("Old", "New"), reload_services=False, backup=False
            )
    finally:
        worker_finished.set()
        results = await asyncio.wait_for(scan, 5)
    assert not coordinator._inflight_counts
    assert not coordinator._file_revisions
    assert bp_file.read_text(encoding="utf-8") == original
    assert results[path] is row


@pytest.mark.asyncio
async def test_options_enable_transition_uses_cached_previous_setting(coordinator):
    """HA mutates options before listeners: the cached value drives force."""
    from datetime import timedelta

    from custom_components.blueprints_updater import async_update_options
    from custom_components.blueprints_updater.const import (
        CONF_CHECK_COMPATIBILITY,
        DOMAIN,
    )

    # A real coordinator loaded with checks disabled seeds the cache False.
    entry = MagicMock()
    entry.options = {CONF_CHECK_COMPATIBILITY: False}
    entry.data = {}
    coordinator = BlueprintUpdateCoordinator(coordinator.hass, entry, timedelta(hours=24))
    assert coordinator._check_compatibility_cached is False
    coordinator.hass.data[DOMAIN] = {"coordinators": {entry.entry_id: coordinator}}
    coordinator.async_request_refresh = AsyncMock()
    coordinator.async_schedule_post_update_compatibility_guard = MagicMock()
    coordinator.async_cancel_post_update_compatibility_guard = AsyncMock()

    # Simulate Core: mutate the shared entry's options, then fire listener.
    entry.options[CONF_CHECK_COMPATIBILITY] = True
    await async_update_options(coordinator.hass, entry)

    coordinator.async_schedule_post_update_compatibility_guard.assert_called_once_with(force=True)
    assert coordinator._check_compatibility_cached is True
    coordinator.async_cancel_post_update_compatibility_guard.assert_not_awaited()


@pytest.mark.asyncio
async def test_options_superseded_enable_does_not_schedule_forced_guard(coordinator):
    """Only the latest enable transition schedules the forced pass."""
    from custom_components.blueprints_updater import async_update_options
    from custom_components.blueprints_updater.const import (
        CONF_CHECK_COMPATIBILITY,
        DOMAIN,
    )

    entry = coordinator.config_entry
    entry.options = {CONF_CHECK_COMPATIBILITY: False}
    entry.data = {}
    coordinator._check_compatibility_cached = coordinator.check_compatibility
    coordinator.hass.data[DOMAIN] = {"coordinators": {entry.entry_id: coordinator}}
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()
    refresh_calls = 0

    async def _gated_refresh():
        """Block only the first (superseded enable) refresh until released."""
        nonlocal refresh_calls
        refresh_calls += 1
        if refresh_calls == 1:
            refresh_started.set()
            await release_refresh.wait()

    coordinator.async_request_refresh = AsyncMock(side_effect=_gated_refresh)
    coordinator.async_schedule_post_update_compatibility_guard = MagicMock()
    coordinator.async_cancel_post_update_compatibility_guard = AsyncMock()
    coordinator.async_clear_incompatibility_issues = MagicMock()

    entry.options[CONF_CHECK_COMPATIBILITY] = True
    superseded = asyncio.create_task(async_update_options(coordinator.hass, entry))
    try:
        await asyncio.wait_for(refresh_started.wait(), timeout=10)
        # Disable, then a fresh enable whose own transition must schedule.
        entry.options[CONF_CHECK_COMPATIBILITY] = False
        await async_update_options(coordinator.hass, entry)
        entry.options[CONF_CHECK_COMPATIBILITY] = True
        await async_update_options(coordinator.hass, entry)
        coordinator.async_schedule_post_update_compatibility_guard.assert_called_once_with(
            force=True
        )
    finally:
        release_refresh.set()
        try:
            await asyncio.wait_for(superseded, timeout=10)
        except TimeoutError:
            superseded.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await superseded
            raise
    assert coordinator.async_schedule_post_update_compatibility_guard.call_count == 1


@pytest.mark.asyncio
async def test_publish_cancellation_during_candidate_save_rolls_back(coordinator, tmp_path):
    """Cancelling the candidate save settles it, rolls back, then propagates."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text(
        "blueprint:\n  name: New\n  source_url: https://new.example/bp.yaml\n",
        encoding="utf-8",
    )
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://old.example/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
        }
    }
    coordinator._persisted_metadata = {
        "automation/bp.yaml": {"source_url": "https://old.example/bp.yaml"}
    }
    file_hash = BlueprintFileStore._hash_file(path)
    coordinator._staged_sources = {
        "automation/bp.yaml": {
            "source_url": "https://new.example/bp.yaml",
            "local_file_hash": file_hash,
        }
    }
    entered = asyncio.Event()
    release = asyncio.Event()
    payloads: list[dict] = []

    async def _gated_save(payload):
        """Block the candidate save until released; later saves pass."""
        if not payloads:
            entered.set()
            await release.wait()
        payloads.append(copy.deepcopy(payload))

    coordinator._store.async_save = AsyncMock(side_effect=_gated_save)
    task = asyncio.create_task(
        coordinator.async_publish_verified_blueprint_install(
            path, "automation/bp.yaml", "https://new.example/bp.yaml", file_hash
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        for _ in range(10):
            await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    with pytest.raises(asyncio.CancelledError):
        await task
    rel = "automation/bp.yaml"
    assert payloads[0]["metadata"][rel]["source_url"] == "https://new.example/bp.yaml"
    assert payloads[-1]["metadata"][rel]["source_url"] == "https://old.example/bp.yaml"
    assert payloads[-1][STORAGE_KEY_STAGED_METADATA][rel] == {
        "source_url": "https://new.example/bp.yaml",
        "local_file_hash": file_hash,
    }
    entry = coordinator._persisted_metadata["automation/bp.yaml"]
    assert entry["source_url"] == "https://old.example/bp.yaml"
    assert coordinator.data[path]["source_url"] == "https://old.example/bp.yaml"
    assert coordinator._staged_sources["automation/bp.yaml"]["source_url"] == (
        "https://new.example/bp.yaml"
    )


@pytest.mark.asyncio
async def test_defer_install_cancellation_during_precommit_save_restores_state(
    coordinator, tmp_path
):
    """Cancelling the pre-commit save restores prior staged/pending state."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://old.example/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": BlueprintFileStore._hash_file(path),
        }
    }
    entered = asyncio.Event()
    release = asyncio.Event()
    save_calls = 0

    async def _gated_save(_payload):
        """Block the pre-commit save until released; later saves pass."""
        nonlocal save_calls
        save_calls += 1
        if save_calls == 1:
            entered.set()
            await release.wait()

    coordinator._store.async_save = AsyncMock(side_effect=_gated_save)
    task = asyncio.create_task(
        coordinator.async_install_blueprint(
            path,
            "blueprint:\n  name: New\n  domain: automation\n",
            reload_services=False,
            backup=False,
            source_url="https://new.example/bp.yaml",
            file_precondition=BlueprintFileStore.capture_precondition(path),
            defer_finalization=True,
            prefer_source_url=True,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        for _ in range(10):
            await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    with pytest.raises(asyncio.CancelledError):
        await task
    assert bp_file.read_text(encoding="utf-8") == "blueprint:\n  name: Old\n  domain: automation\n"
    assert "automation/bp.yaml" not in coordinator._staged_sources
    assert FunctionalDomain.AUTOMATION not in coordinator._pending_reloads


@pytest.mark.asyncio
async def test_install_cancellation_with_verification_error_records_recovery(coordinator, tmp_path):
    """A verification error during caller cancellation records recovery, then cancels."""
    from custom_components.blueprints_updater.exceptions import (
        FileReplacementVerificationError,
    )

    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://example.com/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": BlueprintFileStore._hash_file(path),
        }
    }
    entered = threading.Event()
    release = threading.Event()

    def blocking_install(*_args, **_kwargs):
        """Block, then report a committed-but-unverified replacement."""
        entered.set()
        assert release.wait(timeout=10)
        raise FileReplacementVerificationError("committed but unverified")

    progress = BlueprintInstallProgress()
    loop = asyncio.get_running_loop()

    _real_executor = make_real_executor(loop)

    coordinator.hass.async_add_executor_job = _real_executor
    with patch.object(BlueprintFileStore, "install", staticmethod(blocking_install)):
        task = asyncio.create_task(
            coordinator.async_install_blueprint(
                path,
                "blueprint:\n  name: New\n  domain: automation\n",
                reload_services=False,
                backup=False,
                install_progress=progress,
            )
        )
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            for _ in range(10):
                await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    with pytest.raises(asyncio.CancelledError):
        await task
    assert progress.committed is True
    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads
    # A verification failure keeps the explicit unverified marker.
    staged = coordinator._staged_sources["automation/bp.yaml"]
    assert staged.get("unverified") is True
    assert staged.get("finalize_on_match") is not True


@pytest.mark.asyncio
async def test_deferred_install_cancellation_verified_preserves_deferred_marker(
    coordinator, cancellable_install
):
    """A verified cancelled deferred install keeps an intent recovery can finalize."""
    bp_file, entered, release, blocking_install = cancellable_install
    path = str(bp_file)
    progress = BlueprintInstallProgress()
    coordinator.hass.async_add_executor_job = make_real_executor(asyncio.get_running_loop())
    with patch.object(BlueprintFileStore, "install", staticmethod(blocking_install)):
        task = asyncio.create_task(
            coordinator.async_install_blueprint(
                path,
                "blueprint:\n  name: New\n  domain: automation\n",
                reload_services=False,
                backup=False,
                source_url="https://new.example/bp.yaml",
                file_precondition=BlueprintFileStore.capture_precondition(path),
                defer_finalization=True,
                prefer_source_url=True,
                install_progress=progress,
            )
        )
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            for _ in range(10):
                await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert progress.committed is True
    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads
    staged = coordinator._staged_sources["automation/bp.yaml"]
    assert staged.get("finalize_on_match") is True
    assert staged.get("unverified") is not True
    assert staged.get("source_url") == "https://new.example/bp.yaml"


@pytest.mark.asyncio
async def test_finalize_on_match_intent_promotes_and_discards(coordinator):
    """Pre-worker intent promotes on exact match and discards when unchanged."""
    rel = "automation/bp.yaml"
    path = f"/config/blueprints/{rel}"
    coordinator._persisted_metadata = {
        rel: {"source_url": "https://old.example/bp.yaml", "local_file_hash": "h1", "etag": "e1"}
    }
    coordinator._staged_sources = {
        rel: {
            "source_url": "https://new.example/bp.yaml",
            "local_file_hash": "h2",
            "finalize_on_match": True,
        }
    }
    info = {
        "relative_path": rel,
        "source_url": "https://new.example/bp.yaml",
        "local_hash": "lh2",
        "local_file_hash": "h2",
    }
    blocked = coordinator._handle_source_url_change(path, info, info)
    assert blocked["source_url"] == "https://old.example/bp.yaml"
    assert rel in coordinator._staged_sources
    result = coordinator._handle_source_url_change(path, info, info, staged_verified=True)
    assert result["source_url"] == "https://new.example/bp.yaml"
    assert coordinator._persisted_metadata[rel]["source_url"] == "https://new.example/bp.yaml"
    assert coordinator._persisted_metadata[rel]["local_file_hash"] == "h2"
    assert "etag" not in coordinator._persisted_metadata[rel]
    assert rel not in coordinator._staged_sources

    # Worker never changed the file: the intent is discarded, not retained.
    coordinator._persisted_metadata = {
        rel: {"source_url": "https://old.example/bp.yaml", "local_file_hash": "h1"}
    }
    coordinator._staged_sources = {
        rel: {
            "source_url": "https://new.example/bp.yaml",
            "local_file_hash": "h2",
            "finalize_on_match": True,
        }
    }
    info2 = {
        "relative_path": rel,
        "source_url": "https://old.example/bp.yaml",
        "local_hash": "lh1",
        "local_file_hash": "h1",
    }
    result2 = coordinator._handle_source_url_change(path, info2, info2)
    assert result2["source_url"] == "https://old.example/bp.yaml"
    assert rel not in coordinator._staged_sources
    assert coordinator._persisted_metadata[rel]["source_url"] == "https://old.example/bp.yaml"


async def test_scan_rechecks_staged_commits_before_publication(coordinator, tmp_path):
    """An edit during staged verification keeps the earlier path out of the queue."""
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._start_background_refresh = MagicMock()
    directory = tmp_path / "blueprints" / "automation"
    directory.mkdir(parents=True)
    old_url = "https://old.example/bp.yaml"
    new_url = "https://new.example/bp.yaml"
    for name in ("a", "b"):
        full_path = directory / f"{name}.yaml"
        full_path.write_text(
            f"blueprint:\n  name: {name}\n  domain: automation\n  source_url: {new_url}\n",
            encoding="utf-8",
        )
        relative = f"automation/{name}.yaml"
        coordinator._persisted_metadata[relative] = {"source_url": old_url}
        coordinator._staged_sources[relative] = {
            "source_url": new_url,
            "local_file_hash": BlueprintFileStore._hash_file(str(full_path)),
            "finalize_on_match": True,
        }

    confirmed = []
    real_confirm = BlueprintFileStore.confirm_file_commit

    async def executor(target, *args, **kwargs):
        """Simulate an edit to the first path during the second check."""
        if target is real_confirm:
            if confirmed:
                first_path = Path(confirmed[0])
                first_relative = f"automation/{first_path.name}"
                assert first_relative in coordinator._staged_sources
                assert coordinator._persisted_metadata[first_relative]["source_url"] == old_url
                first_path.write_text(
                    first_path.read_text(encoding="utf-8").replace(new_url, old_url),
                    encoding="utf-8",
                )
            confirmed.append(args[0])
        return target(*args, **kwargs)

    coordinator.hass.async_add_executor_job = executor
    rows = await coordinator._async_update_data()
    assert len(confirmed) == 2
    assert confirmed[0] not in rows
    assert set(coordinator._start_background_refresh.call_args.args[0]) == {confirmed[1]}
    assert set(coordinator._staged_sources) == {f"automation/{Path(confirmed[0]).name}"}
    rescan = await coordinator._async_update_data()
    assert rescan[confirmed[0]]["source_url"] == old_url


async def test_scan_revision_conflict_keeps_row_without_refreshing_it(coordinator, tmp_path):
    """An unstable read is not a deletion and a later stable scan queues it."""
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._start_background_refresh = MagicMock()
    directory = tmp_path / "blueprints" / "automation"
    directory.mkdir(parents=True)
    path = directory / "bp.yaml"
    path.write_text(
        "blueprint:\n  name: Test\n  domain: automation\n  source_url: https://example.com/bp.yaml\n",
        encoding="utf-8",
    )
    previous = (await coordinator._async_update_data())[str(path)]
    with patch.object(
        BlueprintFileStore,
        "read_revision_snapshot",
        side_effect=FileRevisionMismatchError("changed during read"),
    ):
        rows = await coordinator._async_update_data()
    assert rows[str(path)] is previous
    assert coordinator._start_background_refresh.call_args.args[0] == {}
    with (
        patch.object(
            coordinator, "_get_scan_config", return_value=("blacklist", ["automation/bp.yaml"])
        ),
        patch.object(
            BlueprintFileStore,
            "read_revision_snapshot",
            side_effect=FileRevisionMismatchError("changed"),
        ),
    ):
        assert str(path) not in await coordinator._async_update_data()
    await coordinator._async_update_data()
    assert str(path) in coordinator._start_background_refresh.call_args.args[0]

    real_open = os.open

    def swap_for_pipe(file_path, flags, *args, **kwargs):
        """Swap the file immediately before the real descriptor open."""
        if os.fsdecode(file_path) == str(path):
            path.unlink()
            os.mkfifo(path)
            assert flags & os.O_NONBLOCK
        return real_open(file_path, flags, *args, **kwargs)

    with patch.object(os, "open", side_effect=swap_for_pipe):
        assert str(path) in await coordinator._async_update_data()
        assert path.is_fifo()
        assert coordinator._start_background_refresh.call_args.args[0] == {}
        assert str(path) not in await coordinator._async_update_data()
    path.unlink()
    assert str(path) not in await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_detect_risks_without_live_row_uses_snapshot(coordinator):
    """Snapshot-bound risk detection runs even with no live data row."""
    coordinator.data = {}
    old_content = "blueprint:\n  name: Old\n"
    remote_content = "blueprint:\n  name: New\n  input:\n    mode:\n      name: Mode\n"
    risks = await coordinator._detect_risks_for_update(
        "/config/blueprints/automation/bp.yaml",
        {"relative_path": "automation/bp.yaml", "domain": "automation", "name": "Old"},
        remote_content,
        local_content=old_content,
    )
    assert any(
        risk.get("type") == "new_mandatory" and risk.get("args", {}).get("input") == "mode"
        for risk in risks
    )


@pytest.mark.asyncio
async def test_publish_staged_validators_require_matching_hash(coordinator, tmp_path):
    """Staged validators from a different hash are cleared, never reused."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text(
        "blueprint:\n  name: New\n  source_url: https://new.example/bp.yaml\n",
        encoding="utf-8",
    )
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://new.example/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "etag": "old-etag",
        }
    }
    coordinator._persisted_metadata = {
        "automation/bp.yaml": {
            "source_url": "https://new.example/bp.yaml",
            "etag": "old-etag",
            "remote_hash": "old-remote",
        }
    }
    coordinator._staged_sources = {
        "automation/bp.yaml": {
            "source_url": "https://new.example/bp.yaml",
            "etag": "stale-etag",
            "local_file_hash": "stale-hash-not-expected",
        }
    }
    file_hash = BlueprintFileStore._hash_file(path)
    async with coordinator._file_store.transaction(os.path.realpath(path)):
        await coordinator._async_publish_source_locked(
            path, "automation/bp.yaml", "https://new.example/bp.yaml", file_hash
        )
    entry = coordinator._persisted_metadata["automation/bp.yaml"]
    assert entry.get("etag") is None
    assert entry.get("remote_hash") is None


def test_recover_startup_claims_skips_paths_outside_root(tmp_path):
    """Startup recovery never links claims into paths outside the root."""
    root = tmp_path / "blueprints"
    domain_dir = root / "automation"
    domain_dir.mkdir(parents=True)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    claim = outside_dir / ".evil.yaml.deadbeef.delete"
    claim.write_text("evil\n", encoding="utf-8")
    inside_claim = domain_dir / ".bp.yaml.deadbeef.delete"
    inside_claim.write_text("inside\n", encoding="utf-8")

    BlueprintUpdateCoordinator._recover_startup_claims(
        [str(outside_dir / "evil.yaml"), str(domain_dir / "bp.yaml")],
        str(root),
    )

    assert not (outside_dir / "evil.yaml").exists()
    assert (domain_dir / "bp.yaml").read_text(encoding="utf-8") == "inside\n"


async def test_template_availability_does_not_require_reload(coordinator, tmp_path):
    """A live template sensor can report unavailable even after successful reload."""
    rel = "template/a.yaml"
    path = tmp_path / "blueprints" / rel
    path.parent.mkdir(parents=True)
    path.write_text("blueprint: {}")
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._get_blueprint_consumers = MagicMock(return_value=["sensor.live"])
    coordinator.hass.states = MagicMock()
    coordinator.hass.states.get.return_value = SimpleNamespace(state="unavailable")
    assert not await coordinator._has_unavailable_consumers_for_path(rel)
    coordinator.hass.states.get.return_value = None
    assert await coordinator._has_unavailable_consumers_for_path(rel)


async def test_rollback_preserves_domain_wide_baseline(coordinator):
    """An implicit path may already have a baseline before its first explicit request."""
    rel = "template/a.yaml"
    coordinator._registered_consumer_snapshot = frozenset
    await coordinator.async_record_pending_reload("template")
    await coordinator._async_merge_reload_consumer_baseline("template", {rel: ["sensor.old"]})
    coordinator._get_blueprint_consumers = MagicMock(return_value=["sensor.new"])
    generation = await coordinator.async_record_pending_reload("template", rel, provisional=True)
    await coordinator.async_discard_reload_attempt("template", rel, generation)
    pending = coordinator._pending_reloads["template"]
    assert pending.paths is None
    assert not pending.explicit_paths
    assert pending.consumer_ids == pending.registered_consumer_ids == {rel: {"sensor.old"}}


async def test_withdraw_template_reload_restores_consumer_baseline(coordinator):
    """Discard only the temporary template consumers, retaining earlier requests."""
    rel = "template/a.yaml"
    coordinator._get_blueprint_consumers = MagicMock(
        side_effect=[["sensor.old"], ["sensor.old", "sensor.new"], ["sensor.other"]]
    )
    coordinator._registered_consumer_snapshot = frozenset
    await coordinator.async_record_pending_reload("template", rel)
    generation = await coordinator.async_record_pending_reload("template", rel, provisional=True)
    await coordinator.async_record_pending_reload("template", "template/b.yaml")
    await coordinator.async_discard_reload_attempt("template", rel, generation)
    pending = coordinator._pending_reloads["template"]
    expected = {rel: {"sensor.old"}, "template/b.yaml": {"sensor.other"}}
    assert pending.consumer_ids == pending.registered_consumer_ids == expected
    assert coordinator._durable_payload["pending_reload_details"]["template"]["consumers"] == {
        rel: ["sensor.old"],
        "template/b.yaml": ["sensor.other"],
    }


@pytest.mark.parametrize("new_request", [None, "automation/a.yaml", "automation/c.yaml"])
async def test_overlapping_reload_rollbacks(coordinator, new_request):
    """Rolling back B must not resurrect failed A or erase independent requests."""
    domain = "automation"
    async with coordinator._save_lock:
        coordinator._record_pending_reload_locked(domain, "automation/a.yaml", provisional=True)
        first = coordinator._pending_reloads[domain].generation
        coordinator._record_pending_reload_locked(domain, "automation/b.yaml", provisional=True)
        second = coordinator._pending_reloads[domain].generation
        if new_request:
            coordinator._record_pending_reload_locked(domain, new_request)
        coordinator._discard_reload_attempt_locked(domain, "automation/a.yaml", first)
        coordinator._discard_reload_attempt_locked(domain, "automation/b.yaml", second)
    if new_request:
        assert coordinator._pending_reloads[domain].paths == {new_request}
    else:
        assert domain not in coordinator._pending_reloads


@pytest.mark.parametrize("sync_failure", ["before_rotation", "after_retirement", None])
async def test_restore_committed_before_confirmation_failure(coordinator, tmp_path, sync_failure):
    """Retry publication from the committed file without rotating the backup again."""
    rel = "automation/bp.yaml"
    target = tmp_path / "blueprints" / rel
    target.parent.mkdir(parents=True)
    backup = target.with_suffix(".yaml.bak.1")
    source = "https://example.com/bp.yaml"
    original = f"blueprint:\n  name: Original\n  domain: automation\n  source_url: {source}\n"
    restored = original.replace("Original", "Restored")
    target.write_text(original, encoding="utf-8")
    backup.write_text(restored, encoding="utf-8")
    path = str(target)
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator.data = {path: {"relative_path": rel, "domain": "automation", "source_url": source}}
    coordinator._start_background_refresh = MagicMock()
    coordinator.async_reconcile_reload_services = AsyncMock()
    coordinator.async_request_refresh = AsyncMock()
    if sync_failure:
        from custom_components.blueprints_updater import file_store

        sync = file_store._fsync_dir

        def fail_restore_sync(directory):
            """Interrupt either before rotation or after retiring the claim."""
            if (
                target.exists()
                and target.read_text(encoding="utf-8") == restored
                and (
                    sync_failure == "before_rotation"
                    or not BlueprintFileStore._find_orphaned_claims(path)
                )
            ):
                raise OSError("sync failed")
            return sync(directory)

        with patch.object(file_store, "_fsync_dir", side_effect=fail_restore_sync):
            result = await coordinator.async_restore_blueprint(path)
        assert result["success"] is False
        assert result["verification_pending"] is True
        assert result["translation_key"] == "restore_verification_pending"
        coordinator.async_request_refresh.assert_awaited_once()
        coordinator.async_reconcile_reload_services.assert_not_awaited()
        if sync_failure == "before_rotation":
            await coordinator._async_update_data()
            assert coordinator._start_background_refresh.call_args.args[0] == {}
            assert rel in coordinator._staged_sources
            assert backup.read_text(encoding="utf-8") == restored
            await coordinator._async_retry_pending_reloads()
        assert not BlueprintFileStore._find_orphaned_claims(path)
        assert await coordinator._async_pending_reload_has_claims("automation")
        with patch.object(BlueprintFileStore, "read_backup") as read_backup:
            retry = await coordinator.async_restore_blueprint(path)
        read_backup.assert_not_called()
        assert retry["translation_key"] == "restore_verification_pending"
    else:
        coordinator._store.async_save = AsyncMock(side_effect=[None, OSError("disk full"), None])
        result = await coordinator.async_restore_blueprint(path)
        assert result["success"] is result["finalization_pending"] is True
        assert result["translation_key"] == "restore_finalization_pending"
    assert coordinator._staged_sources[rel]["local_file_hash"] == BlueprintFileStore._hash_file(
        path
    )
    coordinator._store.async_save = AsyncMock()
    if sync_failure:
        mode = FilterMode.BLACKLIST if sync_failure == "before_rotation" else FilterMode.WHITELIST
        selected = [rel] if mode == FilterMode.BLACKLIST else []
        with patch.object(coordinator, "_get_scan_config", return_value=(mode, selected)):
            assert path not in await coordinator._async_update_data()
        assert coordinator._start_background_refresh.call_args.args[0] == {}
    else:
        await coordinator._async_update_data()
    assert rel not in coordinator._staged_sources
    assert not await coordinator._async_pending_reload_has_claims("automation")
    assert target.read_text(encoding="utf-8") == restored
    assert backup.read_text(encoding="utf-8") == original


@pytest.mark.asyncio
async def test_restore_worker_failure_discards_intent(coordinator, tmp_path, monkeypatch):
    """A failed restore worker discards its pre-worker intent and pending state."""
    bp_dir = tmp_path / "blueprints" / "automation"
    bp_dir.mkdir(parents=True)
    bp_file = bp_dir / "bp.yaml"
    source_url = "https://example.com/bp.yaml"
    current = f"blueprint:\n  name: Current\n  domain: automation\n  source_url: {source_url}\n"
    bp_file.write_text(current, encoding="utf-8")
    (bp_dir / "bp.yaml.bak.1").write_text(current.replace("Current", "Backup"), encoding="utf-8")
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": source_url,
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": BlueprintFileStore._hash_file(path),
        }
    }
    monkeypatch.setattr(
        coordinator.hass.config,
        "path",
        lambda *parts: os.path.join(str(tmp_path), *parts),
    )

    seen_at_worker: dict[str, object] = {}

    def failing_execute(*_args, **_kwargs):
        """Simulate a pre-commit restore worker failure."""
        seen_at_worker["staged"] = copy.deepcopy(coordinator._staged_sources)
        seen_at_worker["pending"] = dict(coordinator._pending_reloads)
        seen_at_worker["durable"] = copy.deepcopy(coordinator._durable_payload)
        return (False, "system_error", 0)

    with patch.object(
        BlueprintUpdateCoordinator, "_execute_restore_file", staticmethod(failing_execute)
    ):
        result = await coordinator.async_restore_blueprint(path)

    # The intent (and its pending reload) existed before the worker ran.
    staged_seen = seen_at_worker.get("staged")
    assert isinstance(staged_seen, dict)
    assert staged_seen["automation/bp.yaml"]["finalize_on_match"] is True
    assert seen_at_worker.get("pending")
    durable = seen_at_worker["durable"]
    assert isinstance(durable, dict)
    assert durable[STORAGE_KEY_STAGED_METADATA] == staged_seen
    assert durable["pending_reload_domains"] == ["automation"]
    assert result["success"] is False
    assert "automation/bp.yaml" not in coordinator._staged_sources
    assert FunctionalDomain.AUTOMATION not in coordinator._pending_reloads
    assert "automation/bp.yaml" not in coordinator._durable_payload.get(
        STORAGE_KEY_STAGED_METADATA, {}
    )
    assert coordinator._durable_payload["pending_reload_domains"] == []
    assert "automation" not in coordinator._durable_payload.get("pending_reload_details", {})
    assert bp_file.read_text(encoding="utf-8") == current


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["success", "save_failed", "deferred", "superseded", "seal_edit"]
)
async def test_auto_update_committed_failure_retries_finalization(coordinator, tmp_path, outcome):
    """Retry the actual committed revision and notify only after a confirmed write."""
    rel = "automation/bp.yaml"
    bp_file = tmp_path / "blueprints" / rel
    bp_file.parent.mkdir(parents=True)
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._start_background_refresh = MagicMock()
    coordinator._fire_update_event = MagicMock()
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    original = BlueprintFileStore._hash_file(path)
    info: dict[str, object] = {
        "name": "Old",
        "domain": FunctionalDomain.AUTOMATION,
        "relative_path": rel,
        "source_url": "https://example.com/bp.yaml",
        "local_file_hash": original,
        "updatable": True,
    }
    coordinator.data = {path: info}
    attempts = 0

    async def save(payload):
        """Reject the first publishing write after the worker has committed."""
        nonlocal attempts
        if payload.get(STORAGE_KEY_STAGED_METADATA, {}).get(rel, {}).get("publishing"):
            attempts += 1
            if outcome == "seal_edit":
                return
            if attempts == 1 or outcome in ("save_failed", "deferred"):
                raise OSError("disk full")
        elif (
            outcome == "seal_edit"
            and attempts
            and STORAGE_KEY_STAGED_METADATA not in payload
            and "source_retirement_evidence" not in payload
        ):
            bp_file.write_text(content.replace("New", "Edited"), encoding="utf-8")

    executor = coordinator.hass.async_add_executor_job
    overlapped = False

    async def overlap_retry(target, *args, **kwargs):
        """Run competing work at the retry's active-file verification boundary."""
        nonlocal overlapped
        if attempts and not overlapped and target is BlueprintFileStore.hash_file_if_regular:
            overlapped = True
            if outcome == "superseded":
                coordinator._bump_file_revision(os.path.realpath(path))
                info["local_file_hash"] = "newest-hash"
                info["remote_hash"] = "newest-remote-hash"
            else:
                await coordinator._async_update_data()
                assert rel in coordinator._staged_sources
                assert path not in coordinator._start_background_refresh.call_args.args[0]
        return await executor(target, *args, **kwargs)

    if outcome != "seal_edit":
        coordinator.hass.async_add_executor_job = overlap_retry
    coordinator._store.async_save = AsyncMock(side_effect=save)
    results_to_notify: list[str] = []
    updated_domains: set[str] = set()
    content = "blueprint:\n  name: New\n  domain: automation\n"
    remote_hash = hash_content(content, "https://example.com/bp.yaml")

    handled = await coordinator._handle_auto_update_step(
        path,
        info,
        content,
        [],
        results_to_notify,
        updated_domains,
        remote_hash=remote_hash,
        new_etag="new-etag",
        source_url="https://example.com/bp.yaml",
    )

    assert handled is True
    if outcome == "seal_edit":
        assert bp_file.read_text(encoding="utf-8") == content.replace("New", "Edited")
        assert not results_to_notify
        assert not updated_domains
        coordinator._fire_update_event.assert_not_called()
        assert not info.get("local_file_hash")
        assert info["updatable"] is False
        assert info["update_blocking_reason"] == BlueprintBlockingReason.SYSTEM_ERROR
        assert info["auto_update_last_error"]
        return
    assert overlapped
    assert attempts == (1 if outcome == "superseded" else 2)
    if outcome == "success":
        coordinator._fire_update_event.assert_called_once()
        assert info["updatable"] is False
        assert info["local_file_hash"] == BlueprintFileStore._hash_file(path)
        assert info["remote_hash"] == remote_hash
        assert info["remote_content"] is None
        assert results_to_notify == ["New"]
        assert FunctionalDomain.AUTOMATION in updated_domains
        return
    coordinator._fire_update_event.assert_not_called()
    if outcome == "superseded":
        assert info["local_file_hash"] == "newest-hash"
        assert info["remote_hash"] == "newest-remote-hash"
    else:
        assert info["updatable"] is True
        assert info["update_blocking_reason"] == BlueprintBlockingReason.SYSTEM_ERROR
        assert info["local_file_hash"] == original
    assert results_to_notify == []
    assert updated_domains == set()
    if outcome in ("save_failed", "deferred"):
        coordinator._store.async_save = AsyncMock()
        notified = asyncio.Event()
        coordinator._async_notify_auto_updates = AsyncMock(side_effect=lambda _: notified.set())
        if outcome == "deferred":

            async def defer_during_seal(payload):
                """Register an install waiting on the save lock, before any file mutation."""
                if STORAGE_KEY_STAGED_METADATA not in payload:
                    coordinator._inflight_counts[os.path.realpath(path)] = 1

            coordinator._store.async_save.side_effect = defer_during_seal
            await coordinator._async_update_data()
            coordinator._inflight_counts.pop(os.path.realpath(path))
            coordinator._store.async_save.side_effect = None
            coordinator._fire_update_event.assert_not_called()
            coordinator._async_notify_auto_updates.assert_not_called()
        await coordinator._async_update_data()
        await asyncio.wait_for(notified.wait(), timeout=5)
        await coordinator._async_update_data()
        coordinator._fire_update_event.assert_called_once()
        assert coordinator._fire_update_event.call_args.kwargs["is_auto_update"] is True
        coordinator._async_notify_auto_updates.assert_called_once_with(["New"])
        coordinator._async_notify_auto_updates.assert_awaited_once_with(["New"])


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_remote_hash", [None, "original-remote-hash"])
async def test_auto_update_committed_unverified_is_not_success(
    coordinator, tmp_path, prior_remote_hash
):
    """Committed without a verified result keeps recovery, stamps nothing."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    info: dict[str, object] = {
        "name": "Old",
        "domain": FunctionalDomain.AUTOMATION,
        "relative_path": "automation/bp.yaml",
        "source_url": "https://example.com/bp.yaml",
        "local_file_hash": "old-hash",
        "remote_hash": prior_remote_hash,
        "updatable": True,
    }
    coordinator.data = {path: info}

    def committed_unverified(*_args, **kwargs):
        """Mark commit without verification, then fail like the worker."""
        progress = kwargs["install_progress"]
        progress.committed = True
        progress.file_result = None
        raise HomeAssistantError("Blueprint replacement committed but could not be verified")

    coordinator.async_install_blueprint = AsyncMock(side_effect=committed_unverified)
    coordinator.async_reconcile_reload_services = AsyncMock(return_value=set())
    results_to_notify: list[str] = []
    updated_domains: set[str] = set()

    handled = await coordinator._handle_auto_update_step(
        path,
        info,
        "blueprint:\n  name: New\n  domain: automation\n",
        [],
        results_to_notify,
        updated_domains,
        remote_hash="candidate-remote-hash",
        new_etag="new-etag",
        source_url="https://example.com/bp.yaml",
    )

    assert handled is True
    coordinator.async_reconcile_reload_services.assert_awaited_once()
    assert info["updatable"] is False
    assert info["update_blocking_reason"] == BlueprintBlockingReason.SYSTEM_ERROR
    assert info["auto_update_last_error"]
    assert info["remote_hash"] == prior_remote_hash
    assert info["local_file_hash"] == "old-hash"
    assert results_to_notify == []
    assert updated_domains == set()


@pytest.mark.asyncio
async def test_pending_reload_generation_not_reused_after_rollback(coordinator):
    """Rollback cannot make a later request reuse a captured generation."""
    domain = str(FunctionalDomain.AUTOMATION)
    async with coordinator._save_lock:
        coordinator._record_pending_reload_locked(domain, "automation/a.yaml", provisional=True)
        first_generation = coordinator._pending_reloads[domain].generation
        assert coordinator._discard_reload_attempt_locked(
            domain, "automation/a.yaml", first_generation
        )
        assert domain not in coordinator._pending_reloads
    async with coordinator._save_lock:
        coordinator._record_pending_reload_locked(domain, "automation/b.yaml")
        second_generation = coordinator._pending_reloads[domain].generation
    assert second_generation > first_generation


@pytest.mark.asyncio
async def test_pending_consumer_baseline_survives_empty_resnapshot(coordinator):
    """A stored consumer baseline keeps recovery pending while lookup is empty."""
    from custom_components.blueprints_updater.coordinator import _PendingReload

    domain = str(FunctionalDomain.AUTOMATION)
    coordinator._pending_reloads[domain] = _PendingReload(
        frozenset({"automation/a.yaml"}),
        3,
        frozenset({"automation/a.yaml"}),
        {"automation/a.yaml": frozenset({"template.x"})},
    )
    coordinator._get_blueprint_consumers = MagicMock(return_value=[])
    assert await coordinator._has_unavailable_reload_consumers(FunctionalDomain.AUTOMATION) is True
    # An explicit empty snapshot (script path) must not clear the baseline.
    assert (
        await coordinator._has_unavailable_reload_consumers(
            FunctionalDomain.AUTOMATION, {"automation/a.yaml": ()}
        )
        is True
    )
    from types import SimpleNamespace

    coordinator.hass.states = MagicMock(get=MagicMock(return_value=SimpleNamespace(state="on")))
    coordinator._get_blueprint_consumers = MagicMock(return_value=["template.x"])
    assert await coordinator._has_unavailable_reload_consumers(FunctionalDomain.AUTOMATION) is False
    # A different consumer set that drops the baseline consumer still counts.
    coordinator._get_blueprint_consumers = MagicMock(return_value=["template.y"])
    assert await coordinator._has_unavailable_reload_consumers(FunctionalDomain.AUTOMATION) is True


@pytest.mark.asyncio
async def test_promotion_clears_stale_remote_fields_from_row(coordinator):
    """Promoted rows drop old-source validators and keep scanned local hashes."""
    rel = "automation/bp.yaml"
    path = f"/config/blueprints/{rel}"
    coordinator._persisted_metadata = {
        rel: {"source_url": "https://old.example/bp.yaml", "local_file_hash": "h1", "etag": "e1"}
    }
    coordinator._staged_sources = {
        rel: {
            "source_url": "https://new.example/bp.yaml",
            "local_file_hash": "h2",
            "etag": "staged-etag",
            "finalize_on_match": True,
        }
    }
    prev = {
        "relative_path": rel,
        "domain": "automation",
        "source_url": "https://old.example/bp.yaml",
        "local_hash": "lh1",
        "local_file_hash": "h1",
        "etag": "old-etag",
        "remote_hash": "old-remote",
        "remote_content": "cached-old",
        "invalid_remote_hash": "bad",
    }
    info = {
        "relative_path": rel,
        "domain": "automation",
        "source_url": "https://new.example/bp.yaml",
        "local_hash": "lh2",
        "local_file_hash": "h2",
    }
    result = coordinator._handle_source_url_change(path, info, prev, staged_verified=True)
    assert result["source_url"] == "https://new.example/bp.yaml"
    for field_name in (
        "remote_hash",
        "etag",
        "last_modified",
        "remote_content",
        "invalid_remote_hash",
        "last_error",
    ):
        assert result[field_name] is None
    assert result["local_hash"] == "lh2"
    assert result["local_file_hash"] == "h2"
    assert coordinator._pending_reloads["automation"].paths is not None


def _scan_reconcile_setup(coordinator, scans):
    """Reset persisted/staged state for one scan-reconciliation case."""
    coordinator._persisted_metadata = {
        "automation/bp.yaml": {"source_url": "https://old.example/bp.yaml", "local_file_hash": "h1"}
    }
    coordinator._staged_sources = scans


@pytest.mark.asyncio
async def test_staged_drift_declaring_staged_source_reconciles(coordinator):
    """A drifted revision declaring the staged source is not held forever."""
    rel = "automation/bp.yaml"
    _scan_reconcile_setup(
        coordinator,
        {rel: {"source_url": "https://new.example/bp.yaml", "local_file_hash": "h2"}},
    )
    prev = {
        "relative_path": rel,
        "domain": "automation",
        "source_url": "https://old.example/bp.yaml",
        "local_hash": "lh1",
        "local_file_hash": "h1",
    }
    info = {
        "relative_path": rel,
        "domain": "automation",
        "source_url": "https://new.example/bp.yaml",
        "local_hash": "lh3",
        "local_file_hash": "h3",
    }
    result = coordinator._handle_source_url_change(f"/config/blueprints/{rel}", info, prev)
    assert rel not in coordinator._staged_sources
    assert result["source_url"] == "https://new.example/bp.yaml"
    assert result["updatable"] is False
    # Validators from the confirmed entry are cleared by the drift path.
    assert coordinator._persisted_metadata.get(rel, {}).get("local_file_hash") != "h1"


@pytest.mark.parametrize("publishing", [True, False])
async def test_scan_waits_for_recovery_save(coordinator, tmp_path, publishing):
    """A verified file alone cannot release the staged source for refresh."""
    rel = "automation/bp.yaml"
    target = tmp_path / "blueprints" / rel
    target.parent.mkdir(parents=True)
    old = "https://old.example/bp.yaml"
    new = "https://new.example/bp.yaml"
    target.write_text(
        f"blueprint:\n  name: Test\n  domain: automation\n  source_url: {new}\n",
        encoding="utf-8",
    )
    path = str(target)
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._start_background_refresh = MagicMock()
    coordinator._fire_update_event = MagicMock()
    coordinator._async_notify_auto_updates = AsyncMock()
    persisted = {"source_url": new if publishing else old, "etag": "stale", "remote_hash": "stale"}
    marker = {
        "source_url": new,
        "local_file_hash": BlueprintFileStore._hash_file(path),
        "finalize_on_match": True,
        "is_auto_update": True,
        "publishing": publishing,
        "previous_source_url": old,
    }
    coordinator._persisted_metadata[rel] = dict(persisted)
    coordinator._staged_sources[rel] = dict(marker)
    with patch.object(BlueprintFileStore, "confirm_file_commit", return_value=False):
        rows = await coordinator._async_update_data()
    assert rows[path]["source_url"] == old
    assert rows[path]["etag"] is rows[path]["remote_hash"] is None
    coordinator._store.async_save = AsyncMock(side_effect=OSError("disk full"))
    rows = await coordinator._async_update_data()
    assert rows[path]["source_url"] == old
    assert coordinator._persisted_metadata[rel] == persisted
    assert coordinator._staged_sources[rel] == marker
    assert not coordinator._pending_reloads
    assert path not in coordinator._start_background_refresh.call_args.args[0]

    coordinator._store.async_save = AsyncMock(side_effect=[None, OSError("seal failed")])
    rows = await coordinator._async_update_data()
    assert rows[path]["source_url"] == old
    assert coordinator._durable_payload[STORAGE_KEY_STAGED_METADATA][rel]["publishing"]
    assert path not in coordinator._start_background_refresh.call_args.args[0]

    coordinator._store.async_save = AsyncMock()
    rows = await coordinator._async_update_data()
    assert rows[path]["source_url"] == new
    assert coordinator._store.async_save.call_args.args[0]["metadata"][rel]["source_url"] == new
    assert rel not in coordinator._durable_payload.get(STORAGE_KEY_STAGED_METADATA, {})
    assert rel not in coordinator._staged_sources
    assert rel in coordinator._pending_reloads["automation"].paths
    assert path in coordinator._start_background_refresh.call_args.args[0]
    # Matching bytes and a saved intent alone do not identify the writer.
    coordinator._fire_update_event.assert_not_called()
    coordinator._async_notify_auto_updates.assert_not_called()


@pytest.mark.parametrize("worker_receipt", [True, False])
async def test_scan_announces_only_a_worker_installed_recovery(
    coordinator, tmp_path, worker_receipt
):
    """A durable receipt announces a worker install lost before recording it."""
    rel = "automation/bp.yaml"
    target = tmp_path / "blueprints" / rel
    target.parent.mkdir(parents=True)
    old = "https://old.example/bp.yaml"
    new = "https://new.example/bp.yaml"
    target.write_text(
        f"blueprint:\n  name: Test\n  domain: automation\n  source_url: {old}\n",
        encoding="utf-8",
    )
    path = str(target)
    new_content = f"blueprint:\n  name: Test\n  domain: automation\n  source_url: {new}\n"
    token = "c" * 32
    if worker_receipt:
        precondition = BlueprintFileStore.capture_precondition(path)

        def install_with_token():
            """Commit through the same worker boundary as an auto-update."""
            return BlueprintFileStore.install(
                path, new_content, 1, True, precondition, commit_token=token
            )

        await coordinator.hass.async_add_executor_job(install_with_token)
    else:
        target.write_text(new_content, encoding="utf-8")
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._start_background_refresh = MagicMock()
    coordinator._fire_update_event = MagicMock()
    notified = asyncio.Event()
    coordinator._async_notify_auto_updates = AsyncMock(side_effect=lambda _: notified.set())
    coordinator._persisted_metadata[rel] = {"source_url": old, "local_file_hash": "old"}
    coordinator._staged_sources[rel] = {
        "source_url": new,
        "local_file_hash": BlueprintFileStore.hash_file_if_regular(path),
        "finalize_on_match": True,
        "is_auto_update": True,
        "previous_hash": "previous-local",
        "had_breaking_risks": False,
        "commit_token": token,
    }

    rows = await coordinator._async_update_data()

    assert rows[path]["source_url"] == new
    receipt = target.parent / ".bp.yaml.rcpt"
    if worker_receipt:
        await asyncio.wait_for(notified.wait(), timeout=5)
        coordinator._fire_update_event.assert_called_once()
        assert coordinator._fire_update_event.call_args.kwargs["is_auto_update"] is True
        coordinator._async_notify_auto_updates.assert_awaited_once_with(["Test"])
        assert not receipt.exists()
    else:
        coordinator._fire_update_event.assert_not_called()
        coordinator._async_notify_auto_updates.assert_not_awaited()
    await coordinator._async_update_data()
    assert coordinator._fire_update_event.call_count == (1 if worker_receipt else 0)


async def _receipt_recovery_setup(
    coordinator, tmp_path, *, rel="automation/bp.yaml", name="Test", token="c" * 32
):
    """Install reviewed bytes with a worker receipt and stage the marker."""
    target = tmp_path / "blueprints" / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    old = f"https://old.example/{Path(rel).name}"
    new = f"https://new.example/{Path(rel).name}"
    target.write_text(
        f"blueprint:\n  name: {name}\n  domain: automation\n  source_url: {old}\n",
        encoding="utf-8",
    )
    path = str(target)
    new_content = f"blueprint:\n  name: {name}\n  domain: automation\n  source_url: {new}\n"
    precondition = BlueprintFileStore.capture_precondition(path)

    def install_with_token():
        """Commit through the same worker boundary as an auto-update."""
        return BlueprintFileStore.install(
            path, new_content, 1, True, precondition, commit_token=token
        )

    await coordinator.hass.async_add_executor_job(install_with_token)
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._start_background_refresh = MagicMock()
    coordinator._fire_update_event = MagicMock()
    notified = asyncio.Event()
    coordinator._async_notify_auto_updates = AsyncMock(side_effect=lambda _: notified.set())
    coordinator._persisted_metadata[rel] = {"source_url": old, "local_file_hash": "old"}
    coordinator._staged_sources[rel] = {
        "source_url": new,
        "local_file_hash": BlueprintFileStore.hash_file_if_regular(path),
        "finalize_on_match": True,
        "is_auto_update": True,
        "previous_hash": "previous-local",
        "had_breaking_risks": False,
        "commit_token": token,
    }
    return SimpleNamespace(
        rel=rel,
        target=target,
        path=path,
        new=new,
        new_content=new_content,
        installed_stat=target.stat(),
        notified=notified,
        receipt=target.parent / f".{target.name}.rcpt",
    )


def _replace_same_bytes(target: Path, content: str, installed_stat) -> None:
    """Replace the target with identical bytes on a new inode at the same time."""
    replacement = target.parent / "replacement"
    replacement.write_text(content, encoding="utf-8")
    os.utime(replacement, ns=(installed_stat.st_atime_ns, installed_stat.st_mtime_ns))
    assert replacement.stat().st_ino != installed_stat.st_ino
    replacement.replace(target)


@pytest.mark.parametrize("intervene_at", ["seal", "boundary"])
async def test_scan_skips_announcement_for_replacement_inode(coordinator, tmp_path, intervene_at):
    """Identical bytes on a new inode after receipt proof must not announce."""
    ctx = await _receipt_recovery_setup(coordinator, tmp_path)
    if intervene_at == "seal":
        real_save = coordinator._store.async_save
        replaced = {"done": False}

        async def save_and_replace(payload):
            """Land the replacement right after the sealed write."""
            await real_save(payload)
            if not replaced["done"] and "pending_recovered_announcements" in payload:
                replaced["done"] = True
                _replace_same_bytes(ctx.target, ctx.new_content, ctx.installed_stat)

        coordinator._store.async_save = AsyncMock(side_effect=save_and_replace)
        rows = await coordinator._async_update_data()
    else:
        real_merge = coordinator._merge_previous_row

        def merge_and_replace(path_arg, info_arg, *, staged_verified=False):
            """Replace the file after its row is merged, before dispatch."""
            real_merge(path_arg, info_arg, staged_verified=staged_verified)
            if path_arg == ctx.path:
                _replace_same_bytes(ctx.target, ctx.new_content, ctx.installed_stat)

        coordinator._merge_previous_row = merge_and_replace
        rows = await coordinator._async_update_data()
    # Metadata recovery is independent of the skipped announcement.
    assert rows[ctx.path]["source_url"] == ctx.new
    coordinator._fire_update_event.assert_not_called()
    coordinator._async_notify_auto_updates.assert_not_awaited()
    assert ctx.rel not in coordinator._pending_recovered_announcements
    assert not ctx.receipt.exists()


async def test_scan_retries_pending_announcement_after_stop(coordinator, tmp_path):
    """A stop before dispatch leaves a durable pending announcement to retry."""
    ctx = await _receipt_recovery_setup(coordinator, tmp_path)
    real_save = coordinator._store.async_save
    with (
        patch.object(
            BlueprintFileStore, "discard_commit_receipt", side_effect=RuntimeError("stopped")
        ),
        pytest.raises(RuntimeError, match="stopped"),
    ):
        await coordinator._async_update_data()
    coordinator._fire_update_event.assert_not_called()
    payload = coordinator._durable_payload
    assert payload is not None
    assert ctx.rel in payload["pending_recovered_announcements"]
    assert ctx.receipt.exists()

    fresh = BlueprintUpdateCoordinator(
        coordinator.hass, coordinator.config_entry, timedelta(hours=24)
    )
    fresh._store.async_load = AsyncMock(return_value=payload)
    fresh._store.async_save = real_save
    await fresh.async_setup()
    fresh._start_background_refresh = MagicMock()
    fresh._fire_update_event = MagicMock()
    notified = asyncio.Event()
    fresh._async_notify_auto_updates = AsyncMock(side_effect=lambda _: notified.set())

    rows = await fresh._async_update_data()

    assert rows[ctx.path]["source_url"] == ctx.new
    await asyncio.wait_for(notified.wait(), timeout=5)
    fresh._fire_update_event.assert_called_once()
    assert not ctx.receipt.exists()
    assert fresh._durable_payload is not None
    assert "pending_recovered_announcements" not in fresh._durable_payload
    await fresh._async_update_data()
    fresh._fire_update_event.assert_called_once()


async def test_scan_keeps_pending_until_notification_dispatched(coordinator, tmp_path):
    """A concurrent save during dispatch cannot drop an unnotified record.

    The first blueprint's event fires before the second blueprint's receipt
    cleanup awaits. Its pending record must still be present then, so any
    save interleaved at that point persists it for the next scan instead of
    durably losing the notification.
    """
    ctx_a = await _receipt_recovery_setup(coordinator, tmp_path)
    ctx_b = await _receipt_recovery_setup(
        coordinator, tmp_path, rel="automation/bp2.yaml", name="Test2", token="d" * 32
    )
    snapshots: list[tuple[str, set[str]]] = []
    real_discard = BlueprintFileStore.discard_commit_receipt

    def discard_and_snapshot(file_path):
        """Record pending announcements when each receipt cleanup runs."""
        snapshots.append((file_path, set(coordinator._pending_recovered_announcements)))
        return real_discard(file_path)

    with patch.object(
        BlueprintFileStore, "discard_commit_receipt", side_effect=discard_and_snapshot
    ):
        await coordinator._async_update_data()

    await asyncio.wait_for(ctx_b.notified.wait(), timeout=5)
    assert coordinator._fire_update_event.call_count == 2
    assert set(coordinator._async_notify_auto_updates.call_args.args[0]) == {"Test", "Test2"}
    discard_paths = [path for path, _pending in snapshots if path in {ctx_a.path, ctx_b.path}]
    assert len(discard_paths) == 2
    first_rel = ctx_a.rel if discard_paths[0] == ctx_a.path else ctx_b.rel
    assert first_rel in snapshots[1][1]
    assert not coordinator._pending_recovered_announcements
    payload = coordinator._durable_payload
    assert payload is not None
    assert "pending_recovered_announcements" not in payload
    assert not ctx_a.receipt.exists()
    assert not ctx_b.receipt.exists()


async def test_scan_keeps_pending_when_notification_dispatch_fails(coordinator, tmp_path):
    """Failed notification dispatch keeps the record without refiring the event."""
    ctx = await _receipt_recovery_setup(coordinator, tmp_path)
    coordinator._async_notify_auto_updates = AsyncMock(return_value=False)

    await coordinator._async_update_data()

    coordinator._fire_update_event.assert_called_once()
    coordinator._async_notify_auto_updates.assert_awaited_once_with(["Test"])
    assert coordinator._pending_recovered_announcements[ctx.rel]["event_fired"] is True
    payload = coordinator._durable_payload
    assert payload is not None
    assert payload["pending_recovered_announcements"][ctx.rel]["event_fired"] is True

    # A fresh coordinator reloads the flag: the retry notifies again
    # without firing the update event a second time.
    fresh = BlueprintUpdateCoordinator(
        coordinator.hass, coordinator.config_entry, timedelta(hours=24)
    )
    fresh._store.async_load = AsyncMock(return_value=payload)
    fresh._store.async_save = coordinator._store.async_save
    await fresh.async_setup()
    assert fresh._pending_recovered_announcements[ctx.rel]["event_fired"] is True
    fresh._start_background_refresh = MagicMock()
    fresh._fire_update_event = MagicMock()
    fresh._async_notify_auto_updates = AsyncMock(return_value=True)

    rows = await fresh._async_update_data()

    assert rows[ctx.path]["source_url"] == ctx.new
    fresh._fire_update_event.assert_not_called()
    fresh._async_notify_auto_updates.assert_awaited_once_with(["Test"])
    assert ctx.rel not in fresh._pending_recovered_announcements
    assert "pending_recovered_announcements" not in (fresh._durable_payload or {})


async def test_scan_retries_unconfirmed_event_fired_checkpoint(coordinator, tmp_path):
    """A failed checkpoint save is retried even when the flag did not change."""
    ctx = await _receipt_recovery_setup(coordinator, tmp_path)
    coordinator._async_notify_auto_updates = AsyncMock(return_value=False)
    real_save = coordinator._store.async_save
    checkpoint_attempts: list[dict] = []
    failed = {"done": False}

    async def save(payload):
        """Fail only the first checkpoint carrying the fired flag."""
        record = (payload.get("pending_recovered_announcements") or {}).get(ctx.rel, {})
        if isinstance(record, dict) and record.get("event_fired") is True:
            checkpoint_attempts.append(copy.deepcopy(payload))
            if not failed["done"]:
                failed["done"] = True
                raise OSError("disk full")
        await real_save(payload)

    coordinator._store.async_save = AsyncMock(side_effect=save)

    await coordinator._async_update_data()
    coordinator._fire_update_event.assert_called_once()
    assert coordinator._pending_recovered_announcements[ctx.rel]["event_fired"] is True
    durable = coordinator._durable_payload
    assert durable is not None
    durable_record = durable["pending_recovered_announcements"][ctx.rel]
    assert durable_record["event_fired"] is False
    assert len(checkpoint_attempts) == 1

    # Storage recovered but notification still fails: the checkpoint is
    # retried from the confirmed-payload comparison, without refiring.
    await coordinator._async_update_data()

    coordinator._fire_update_event.assert_called_once()
    assert len(checkpoint_attempts) == 2
    durable = coordinator._durable_payload
    assert durable is not None
    durable_record = durable["pending_recovered_announcements"][ctx.rel]
    assert durable_record["event_fired"] is True

    # Already durable: no further checkpoint write.
    await coordinator._async_update_data()

    coordinator._fire_update_event.assert_called_once()
    assert len(checkpoint_attempts) == 2


async def test_scan_retries_checkpoint_when_scan_conflicts(coordinator, tmp_path):
    """An unconfirmed fired flag checkpoints even if the scan conflicts."""
    ctx = await _receipt_recovery_setup(coordinator, tmp_path)
    coordinator._async_notify_auto_updates = AsyncMock(return_value=False)
    real_save = coordinator._store.async_save
    checkpoint_attempts: list[dict] = []
    failed = {"done": False}

    async def save(payload):
        """Fail only the first checkpoint carrying the fired flag."""
        record = (payload.get("pending_recovered_announcements") or {}).get(ctx.rel, {})
        if isinstance(record, dict) and record.get("event_fired") is True:
            checkpoint_attempts.append(copy.deepcopy(payload))
            if not failed["done"]:
                failed["done"] = True
                raise OSError("disk full")
        await real_save(payload)

    coordinator._store.async_save = AsyncMock(side_effect=save)
    real_scan = coordinator.scan_blueprints
    bump = {"active": False}

    def scan_with_bump(*args, **kwargs):
        """Bump the file revision mid-scan while active, like a conflict."""
        if bump["active"]:
            coordinator._bump_file_revision(os.path.realpath(ctx.path))
        return real_scan(*args, **kwargs)

    with patch.object(coordinator, "scan_blueprints", side_effect=scan_with_bump):
        await coordinator._async_update_data()
        coordinator._fire_update_event.assert_called_once()
        assert coordinator._pending_recovered_announcements[ctx.rel]["event_fired"] is True
        durable = coordinator._durable_payload
        assert durable is not None
        assert durable["pending_recovered_announcements"][ctx.rel]["event_fired"] is False
        assert len(checkpoint_attempts) == 1

        # The blueprint changed during the next scans, so it stays out of
        # dispatch entirely; the checkpoint still retries and confirms.
        bump["active"] = True
        await coordinator._async_update_data()

        coordinator._fire_update_event.assert_called_once()
        coordinator._async_notify_auto_updates.assert_awaited_once_with(["Test"])
        assert ctx.rel in coordinator._pending_recovered_announcements
        assert len(checkpoint_attempts) == 2
        durable = coordinator._durable_payload
        assert durable is not None
        assert durable["pending_recovered_announcements"][ctx.rel]["event_fired"] is True

        # Already durable: a conflicted scan writes nothing more.
        await coordinator._async_update_data()

        coordinator._fire_update_event.assert_called_once()
        assert len(checkpoint_attempts) == 2

        # A healthy scan retires the record without refiring the event.
        bump["active"] = False
        coordinator._async_notify_auto_updates = AsyncMock(return_value=True)
        await coordinator._async_update_data()

        coordinator._fire_update_event.assert_called_once()
        coordinator._async_notify_auto_updates.assert_awaited_once_with(["Test"])
        assert ctx.rel not in coordinator._pending_recovered_announcements


async def test_scan_retries_failed_announcement_retirement(coordinator, tmp_path):
    """A failed retirement write is retried even with no live record left."""
    ctx = await _receipt_recovery_setup(coordinator, tmp_path)
    real_save = coordinator._store.async_save
    retirement_attempts: list[dict] = []
    failed = {"done": False}

    async def save(payload):
        """Fail only the first retirement save after dispatch."""
        pending = payload.get("pending_recovered_announcements") or {}
        if ctx.rel not in pending and coordinator._fire_update_event.called:
            retirement_attempts.append(copy.deepcopy(payload))
            if not failed["done"]:
                failed["done"] = True
                raise OSError("disk full")
        await real_save(payload)

    coordinator._store.async_save = AsyncMock(side_effect=save)

    await coordinator._async_update_data()

    coordinator._fire_update_event.assert_called_once()
    coordinator._async_notify_auto_updates.assert_awaited_once_with(["Test"])
    assert ctx.rel not in coordinator._pending_recovered_announcements
    durable = coordinator._durable_payload
    assert durable is not None
    assert ctx.rel in (durable.get("pending_recovered_announcements") or {})
    assert len(retirement_attempts) == 1

    # Storage recovered: the next scan confirms the removal without
    # firing the event or dispatching the notification again.
    await coordinator._async_update_data()

    coordinator._fire_update_event.assert_called_once()
    coordinator._async_notify_auto_updates.assert_awaited_once_with(["Test"])
    assert len(retirement_attempts) == 2
    durable = coordinator._durable_payload
    assert durable is not None
    assert ctx.rel not in (durable.get("pending_recovered_announcements") or {})

    # Removal confirmed: no further retirement write.
    await coordinator._async_update_data()

    coordinator._fire_update_event.assert_called_once()
    assert len(retirement_attempts) == 2


async def test_scan_skips_checkpoint_after_shutdown_under_lock(coordinator, tmp_path):
    """Shutdown landing before the checkpoint lock blocks the write."""
    ctx = await _receipt_recovery_setup(coordinator, tmp_path)
    post_fire_saves: list[dict] = []
    real_save = coordinator._store.async_save

    async def save(payload):
        """Record every save attempted after the event fired."""
        if coordinator._fire_update_event.called:
            post_fire_saves.append(copy.deepcopy(payload))
        await real_save(payload)

    async def notify_and_shutdown(_names):
        """Complete unload between dispatch and the checkpoint lock."""
        coordinator._shutdown_requested = True
        coordinator.setup_complete = False
        return True

    coordinator._store.async_save = AsyncMock(side_effect=save)
    coordinator._async_notify_auto_updates = AsyncMock(side_effect=notify_and_shutdown)

    await coordinator._async_update_data()

    coordinator._fire_update_event.assert_called_once()
    assert ctx.rel not in coordinator._pending_recovered_announcements
    assert post_fire_saves == []
    durable = coordinator._durable_payload
    assert durable is not None
    assert ctx.rel in (durable.get("pending_recovered_announcements") or {})


async def test_scan_worker_committed_token_still_requires_receipt(coordinator, tmp_path):
    """Observed worker success must not attribute a replacement to the worker."""
    ctx = await _receipt_recovery_setup(coordinator, tmp_path)
    coordinator._staged_sources[ctx.rel]["worker_committed"] = True
    _replace_same_bytes(ctx.target, ctx.new_content, ctx.installed_stat)

    rows = await coordinator._async_update_data()

    # Metadata recovery still seals the matching bytes.
    assert rows[ctx.path]["source_url"] == ctx.new
    coordinator._fire_update_event.assert_not_called()
    coordinator._async_notify_auto_updates.assert_not_awaited()
    assert ctx.rel not in coordinator._pending_recovered_announcements
    assert not ctx.receipt.exists()


async def test_scan_keeps_pending_after_temporary_identity_failure(coordinator, tmp_path):
    """A temporary confirmation failure retries instead of retiring pending."""
    ctx = await _receipt_recovery_setup(coordinator, tmp_path)
    with patch.object(
        BlueprintFileStore,
        "confirm_file_commit_identity",
        side_effect=OSError("fsync failed"),
    ):
        await coordinator._async_update_data()
    coordinator._fire_update_event.assert_not_called()
    assert ctx.rel in coordinator._pending_recovered_announcements
    payload = coordinator._durable_payload
    assert payload is not None
    assert ctx.rel in payload["pending_recovered_announcements"]

    rows = await coordinator._async_update_data()

    assert rows[ctx.path]["source_url"] == ctx.new
    await asyncio.wait_for(ctx.notified.wait(), timeout=5)
    coordinator._fire_update_event.assert_called_once()
    assert ctx.rel not in coordinator._pending_recovered_announcements
    assert not ctx.receipt.exists()


@pytest.mark.parametrize("with_claim", [False, True])
async def test_scan_retires_pending_announcement_for_deleted_blueprint(
    coordinator, tmp_path, with_claim
):
    """Provable deletion retires pending; an unresolved claim keeps it retryable."""
    rel = "automation/bp.yaml"
    target = tmp_path / "blueprints" / rel
    target.parent.mkdir(parents=True)
    target.write_text(
        "blueprint:\n  name: Test\n  domain: automation\n  source_url: https://new.example/bp.yaml\n",
        encoding="utf-8",
    )
    path = str(target)
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._start_background_refresh = MagicMock()
    coordinator._fire_update_event = MagicMock()
    coordinator._pending_recovered_announcements[rel] = {
        "local_file_hash": BlueprintFileStore.hash_file_if_regular(path),
        "identity": list(BlueprintFileStore._file_identity(target.stat())),
        "commit_token": "c" * 32,
        "previous_hash": "previous-local",
        "had_breaking_risks": False,
    }
    target.unlink()
    if with_claim:
        (target.parent / ".bp.yaml.Ab3dEf7h.delete").write_bytes(b"claimed")

    await coordinator._async_update_data()

    coordinator._fire_update_event.assert_not_called()
    if with_claim:
        assert rel in coordinator._pending_recovered_announcements
    else:
        assert rel not in coordinator._pending_recovered_announcements
        payload = coordinator._durable_payload
        assert payload is not None
        assert "pending_recovered_announcements" not in payload
        await coordinator._async_update_data()
        assert rel not in coordinator._pending_recovered_announcements


async def test_record_committed_unverified_preserves_commit_token(coordinator, tmp_path):
    """The unverified overwrite keeps the attempt's receipt token."""
    content = "blueprint:\n  name: T\n"
    prepared = PreparedBlueprintInstall(
        real_path=str(tmp_path / "bp.yaml"),
        parsed=None,
        blueprint_block=None,
        functional_domain=FunctionalDomain.AUTOMATION,
        current=None,
        name="T",
        source_url="https://example.com/bp.yaml",
        relative_path="automation/bp.yaml",
        content=content,
    )
    coordinator._staged_sources["automation/bp.yaml"] = {
        "local_file_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "commit_token": "d" * 32,
    }

    await coordinator._async_record_committed_unverified(
        prepared, best_effort=True, is_auto_update=True
    )

    entry = coordinator._staged_sources["automation/bp.yaml"]
    assert entry["commit_token"] == "d" * 32
    assert entry["worker_committed"] is True
    assert entry["unverified"] is True


async def test_recovery_seal_excludes_unreadable_candidate(coordinator, tmp_path):
    """One successful recovery cannot publish a sibling that failed its final read."""
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._start_background_refresh = MagicMock()
    first, second = "automation/a.yaml", "automation/b.yaml"
    root = tmp_path / "blueprints"
    (root / first).parent.mkdir(parents=True)
    old, new = "https://old.example/bp.yaml", "https://new.example/bp.yaml"
    for rel in (first, second):
        target = root / rel
        target.write_text(
            f"blueprint:\n  name: Test\n  domain: automation\n  source_url: {new}\n",
            encoding="utf-8",
        )
        coordinator._persisted_metadata[rel] = {"source_url": old, "local_file_hash": "old"}
        coordinator._staged_sources[rel] = {
            "source_url": new,
            "local_file_hash": BlueprintFileStore._hash_file(str(target)),
            "finalize_on_match": True,
        }
    real_hash = BlueprintFileStore.hash_file_if_regular

    def read_hash(path):
        """Fail only after the provisional batch is saved."""
        if path == str(root / first) and coordinator._store.async_save.await_count:
            raise PermissionError
        return real_hash(path)

    with patch.object(BlueprintFileStore, "hash_file_if_regular", side_effect=read_hash):
        await coordinator._async_update_data()
    durable = coordinator._durable_payload
    assert durable["metadata"][second]["source_url"] == new
    assert durable["metadata"][first]["source_url"] == old
    assert coordinator._persisted_metadata[first]["local_file_hash"] == "old"
    assert set(durable[STORAGE_KEY_STAGED_METADATA]) == {first}


async def test_recovery_save_drift_rejects_unchanged_declaration(coordinator, tmp_path):
    """An edit during recovery must not become an ordinary source switch next scan."""
    rel = "automation/bp.yaml"
    target = tmp_path / "blueprints" / rel
    target.parent.mkdir(parents=True)
    path = str(target)
    old = "https://old.example/bp.yaml"
    new = "https://new.example/bp.yaml"
    content = f"blueprint:\n  name: Test\n  domain: automation\n  source_url: {new}\n"
    target.write_text(content, encoding="utf-8")
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._start_background_refresh = MagicMock()
    coordinator._persisted_metadata[rel] = {"source_url": old}
    coordinator._staged_sources[rel] = {
        "source_url": new,
        "local_file_hash": BlueprintFileStore._hash_file(path),
        "finalize_on_match": True,
    }

    async def edit_during_save(payload):
        """Keep the candidate declaration but change the reviewed bytes."""
        if payload["metadata"][rel]["source_url"] == new:
            target.write_text(content.replace("Test", "Edited"), encoding="utf-8")

    coordinator._store.async_save = AsyncMock(side_effect=edit_during_save)
    await coordinator._async_update_data()
    marker = coordinator._staged_sources[rel]
    assert marker["rejected_local_file_hash"] == BlueprintFileStore._hash_file(path)
    assert coordinator._durable_payload[STORAGE_KEY_STAGED_METADATA][rel] == marker
    assert coordinator._durable_payload["metadata"][rel]["source_url"] == old
    assert (await coordinator._async_update_data())[path]["source_url"] == old
    assert coordinator._start_background_refresh.call_args.args[0][path]["source_url"] == old


async def test_standalone_staged_candidate_requires_verified_commit(coordinator, tmp_path):
    """A source-free repair can release reloads without creating an update row."""
    rel = "automation/bp.yaml"
    target = tmp_path / "blueprints" / rel
    target.parent.mkdir(parents=True)
    target.write_text("blueprint:\n  name: Local\n  domain: automation\n", encoding="utf-8")
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._start_background_refresh = MagicMock()
    coordinator._staged_sources[rel] = {
        "unverified": True,
        "local_file_hash": BlueprintFileStore._hash_file(str(target)),
    }
    await coordinator.async_record_pending_reload("automation", rel)
    with patch.object(BlueprintFileStore, "confirm_file_commit", return_value=False):
        await coordinator._async_update_data()
    assert await coordinator._async_pending_reload_has_claims("automation")
    assert str(target) not in await coordinator._async_update_data()
    assert not await coordinator._async_pending_reload_has_claims("automation")
    assert rel not in coordinator._durable_payload.get(STORAGE_KEY_STAGED_METADATA, {})
    assert rel not in coordinator._durable_payload["metadata"]


@pytest.mark.parametrize(
    "source_field",
    [
        "",
        "  source_url: '   '\n",
        "  source_url: ftp://example.com/bp.yaml\n",
        "  source_url: https://example.com:bad/foo\n",
        None,
    ],
)
async def test_untracked_recovery_rechecks_absence_and_source_removal(
    coordinator, tmp_path, source_field
):
    """Reappearance needs proof; only a readable standalone edit supersedes the marker."""
    rel = "automation/bp.yaml"
    target = tmp_path / "blueprints" / rel
    target.parent.mkdir(parents=True)
    local = "blueprint:\n  name: Local\n  domain: automation\n"
    source = "https://example.com/bp.yaml"
    tracked = local + f"  source_url: {source}\n"
    target.write_text(tracked, encoding="utf-8")
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._start_background_refresh = MagicMock()
    coordinator._staged_sources[rel] = {
        "unverified": True,
        "source_url": source,
        "local_file_hash": BlueprintFileStore._hash_file(str(target)),
    }
    await coordinator.async_record_pending_reload("automation", rel)
    target.unlink()

    async def reappear(_payload):
        """Restore the candidate while the missing-path save is in progress."""
        target.write_text(tracked, encoding="utf-8")

    with patch.object(coordinator._store, "async_save", side_effect=reappear):
        await coordinator._async_update_data()
    assert rel in coordinator._durable_payload[STORAGE_KEY_STAGED_METADATA]
    assert await coordinator._async_pending_reload_has_claims("automation")
    target.write_bytes(b"\xff")
    await coordinator._async_update_data()
    assert rel in coordinator._staged_sources
    target.write_text("[]" if source_field is None else local + source_field, encoding="utf-8")
    assert str(target) not in await coordinator._async_update_data()
    assert not await coordinator._async_pending_reload_has_claims("automation")
    assert rel not in coordinator._durable_payload.get(STORAGE_KEY_STAGED_METADATA, {})


@pytest.mark.parametrize("marker_kind", ["unverified", "finalize_on_match"])
async def test_missing_staged_candidate_retires_only_after_proof(
    coordinator, tmp_path, marker_kind
):
    """A claim, inspection error or failed save keeps the domain blocked."""
    rel = "automation/bp.yaml"
    target = tmp_path / "blueprints" / rel
    target.parent.mkdir(parents=True)
    backup = target.with_suffix(".yaml.bak.1")
    backup.write_bytes(b"history")
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._start_background_refresh = MagicMock()
    coordinator._staged_sources[rel] = {marker_kind: True, "local_file_hash": "candidate"}
    await coordinator.async_record_pending_reload("automation", rel)
    claim = target.with_name(".bp.yaml.abcdefgh.delete")
    claim.write_bytes(b"prior")
    await coordinator._async_update_data()
    assert rel in coordinator._staged_sources
    claim.unlink()
    with patch.object(BlueprintFileStore, "_find_orphaned_claims", side_effect=PermissionError):
        await coordinator._async_update_data()
    assert rel in coordinator._staged_sources
    with patch.object(coordinator._store, "async_save", side_effect=OSError("full")):
        await coordinator._async_update_data()
    assert await coordinator._async_pending_reload_has_claims("automation")
    assert rel in coordinator._durable_payload[STORAGE_KEY_STAGED_METADATA]
    await coordinator._async_update_data()
    assert not await coordinator._async_pending_reload_has_claims("automation")
    assert rel not in coordinator._durable_payload.get(STORAGE_KEY_STAGED_METADATA, {})
    assert "automation" in coordinator._pending_reloads
    assert backup.read_bytes() == b"history"


@pytest.mark.asyncio
@pytest.mark.parametrize("marker_kind", ["unverified", "finalize_on_match"])
async def test_staged_marker_promotes_on_durable_match(
    coordinator, tmp_path, monkeypatch, marker_kind
):
    """A later scan promotes a committed revision only after syncing its directory."""
    from custom_components.blueprints_updater import file_store
    from custom_components.blueprints_updater.exceptions import FileReplacementVerificationError

    rel = "automation/bp.yaml"
    source = "https://new.example/bp.yaml"
    bp_file = tmp_path / "blueprints" / rel
    bp_file.parent.mkdir(parents=True)
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._start_background_refresh = MagicMock()
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    prev = {
        "relative_path": rel,
        "domain": "automation",
        "source_url": "https://old.example/bp.yaml",
        "local_hash": "lh1",
        "local_file_hash": BlueprintFileStore._hash_file(path),
    }
    coordinator.data[path] = prev
    real_install = BlueprintFileStore.install

    def _install_and_fail_verification(*args, **kwargs):
        """Commit real bytes before reporting a verification failure."""
        real_install(*args, **kwargs)
        raise FileReplacementVerificationError("committed but unverified")

    with (
        patch.object(BlueprintFileStore, "install", side_effect=_install_and_fail_verification),
        pytest.raises(HomeAssistantError, match="committed but could not be verified"),
    ):
        await coordinator.async_install_blueprint(
            path,
            "blueprint:\n  name: New\n  domain: automation\n",
            source_url=source,
            prefer_source_url=True,
            reload_services=False,
            backup=False,
        )
    marker = coordinator._staged_sources[rel]
    assert marker["unverified"] is True
    assert await coordinator._async_pending_reload_has_claims("automation")
    assert "finalize_on_match" not in marker
    if marker_kind == "finalize_on_match":
        marker.pop("unverified")
        marker["finalize_on_match"] = True
    with monkeypatch.context() as fault:
        fail_sync = MagicMock(side_effect=OSError("sync still failing"))
        fault.setattr(file_store, "_fsync_dir", fail_sync)
        result = await coordinator._async_update_data()
        fail_sync.assert_called_once_with(str(bp_file.parent))
    assert await coordinator._async_pending_reload_has_claims("automation")
    assert result[path]["source_url"] == "https://old.example/bp.yaml"
    assert coordinator._staged_sources[rel] == marker

    committed = bp_file.read_bytes()
    sync_dir = file_store._fsync_dir

    def edit_during_sync(directory):
        """Change the active hash after the scan but before recovery verifies it."""
        synced = sync_dir(directory)
        bp_file.write_bytes(committed.replace(b"name: New", b"name: Edited"))
        return synced

    with monkeypatch.context() as fault:
        fault.setattr(file_store, "_fsync_dir", edit_during_sync)
        assert not BlueprintFileStore.confirm_file_commit(path, marker["local_file_hash"])
        assert b"name: Edited" in bp_file.read_bytes()
        bp_file.write_bytes(committed)
        result = await coordinator._async_update_data()
    assert result[path]["source_url"] == "https://old.example/bp.yaml"
    assert coordinator._staged_sources[rel] == marker
    bp_file.write_bytes(committed)

    result = await coordinator._async_update_data()
    assert result[path]["source_url"] == "https://new.example/bp.yaml"
    assert rel not in coordinator._staged_sources
    assert not await coordinator._async_pending_reload_has_claims("automation")
    assert coordinator._persisted_metadata[rel]["source_url"] == "https://new.example/bp.yaml"

    # Readable non-matching bytes supersede the unverified candidate:
    # the marker drops and the confirmed source resumes.
    _scan_reconcile_setup(
        coordinator,
        {
            rel: {
                "source_url": "https://new.example/bp.yaml",
                "local_file_hash": "h2",
                "unverified": True,
            }
        },
    )
    drifted = {
        **result[path],
        "local_file_hash": "h3",
        "source_url": "https://old.example/bp.yaml",
    }
    result2 = coordinator._handle_source_url_change(f"/config/blueprints/{rel}", drifted, prev)
    assert result2["source_url"] == "https://old.example/bp.yaml"
    assert rel not in coordinator._staged_sources

    # An unreadable file (no hash) keeps the unverified marker.
    _scan_reconcile_setup(
        coordinator,
        {
            rel: {
                "source_url": "https://new.example/bp.yaml",
                "local_file_hash": "h2",
                "unverified": True,
            }
        },
    )
    unreadable = {**drifted, "local_file_hash": None}
    coordinator._handle_source_url_change(f"/config/blueprints/{rel}", unreadable, prev)
    assert rel in coordinator._staged_sources


@pytest.mark.asyncio
async def test_publishing_marker_scan_restores_previous_on_drift(coordinator):
    """Crash-before-reverify restores the old association when bytes drifted."""
    rel = "automation/bp.yaml"
    # Durable crash state: candidate persisted, publishing marker retained.
    coordinator._persisted_metadata = {
        rel: {
            "source_url": "https://new.example/bp.yaml",
            "local_file_hash": "h2",
            "etag": "candidate-etag",
        }
    }
    coordinator._staged_sources = {
        rel: {
            "source_url": "https://new.example/bp.yaml",
            "local_file_hash": "h2",
            "publishing": True,
            "previous_source_url": "https://old.example/bp.yaml",
            "previous_local_file_hash": "h1",
        }
    }
    prev = {
        "relative_path": rel,
        "domain": "automation",
        "source_url": "https://new.example/bp.yaml",
        "local_hash": "lh2",
        "local_file_hash": "h2",
    }
    info = {
        "relative_path": rel,
        "domain": "automation",
        "source_url": "https://old.example/bp.yaml",
        "local_hash": "lh3",
        "local_file_hash": "h3",
    }
    result = coordinator._handle_source_url_change(f"/config/blueprints/{rel}", info, prev)
    # The rejection stays bound to the observed revision and candidate
    # source so the next scan cannot re-accept the unchanged declaration.
    assert coordinator._staged_sources[rel]["rejected_source_url"] == (
        "https://new.example/bp.yaml"
    )
    assert coordinator._staged_sources[rel]["rejected_local_file_hash"] == "h3"
    assert coordinator._persisted_metadata[rel]["source_url"] == ("https://old.example/bp.yaml")
    assert coordinator._persisted_metadata[rel].get("local_file_hash") != "h2"
    assert "etag" not in coordinator._persisted_metadata[rel]
    assert result["source_url"] == "https://old.example/bp.yaml"

    # Exact staged bytes on scan prove the candidate: it is adopted.
    coordinator._persisted_metadata[rel] = {
        "source_url": "https://new.example/bp.yaml",
        "local_file_hash": "h2",
    }
    coordinator._staged_sources[rel] = {
        "source_url": "https://new.example/bp.yaml",
        "local_file_hash": "h2",
        "publishing": True,
        "previous_source_url": "https://old.example/bp.yaml",
        "previous_local_file_hash": "h1",
    }
    exact_info = {
        "relative_path": rel,
        "domain": "automation",
        "source_url": "https://new.example/bp.yaml",
        "local_hash": "lh2",
        "local_file_hash": "h2",
    }
    exact_result = coordinator._handle_source_url_change(
        f"/config/blueprints/{rel}", exact_info, prev
    )
    assert exact_result["source_url"] == "https://new.example/bp.yaml"
    assert rel not in coordinator._staged_sources
    assert coordinator._persisted_metadata[rel]["source_url"] == ("https://new.example/bp.yaml")

    # Drifted candidate declaring the new source still rolls back: ordinary
    # source-change handling must not re-publish the rejected candidate.
    coordinator._persisted_metadata[rel] = {
        "source_url": "https://new.example/bp.yaml",
        "local_file_hash": "h2",
        "etag": "candidate-etag",
    }
    coordinator._staged_sources[rel] = {
        "source_url": "https://new.example/bp.yaml",
        "local_file_hash": "h2",
        "publishing": True,
        "previous_source_url": "https://old.example/bp.yaml",
        "previous_local_file_hash": "h1",
    }
    drifted_declared_info = {
        "relative_path": rel,
        "domain": "automation",
        "source_url": "https://new.example/bp.yaml",
        "local_hash": "lh3",
        "local_file_hash": "h3",
    }
    drifted_result = coordinator._handle_source_url_change(
        f"/config/blueprints/{rel}", drifted_declared_info, prev
    )
    assert drifted_result["source_url"] == "https://old.example/bp.yaml"
    assert coordinator._staged_sources[rel]["rejected_source_url"] == (
        "https://new.example/bp.yaml"
    )
    assert coordinator._persisted_metadata[rel]["source_url"] == ("https://old.example/bp.yaml")
    assert coordinator._persisted_metadata[rel]["local_file_hash"] == "h1"

    # The next ordinary scan of the same unchanged file keeps the
    # confirmed source instead of re-accepting the rejected declaration.
    second_result = coordinator._handle_source_url_change(
        f"/config/blueprints/{rel}", drifted_declared_info, drifted_result
    )
    assert second_result["source_url"] == "https://old.example/bp.yaml"
    assert second_result["updatable"] is False
    assert coordinator._staged_sources[rel]["rejected_local_file_hash"] == "h3"
    assert coordinator._persisted_metadata[rel]["local_file_hash"] == "h1"

    # A deliberate edit to a new revision supersedes the rejection and
    # resumes ordinary source-change handling.
    edited_info = {**drifted_declared_info, "local_hash": "lh4", "local_file_hash": "h4"}
    edited_result = coordinator._handle_source_url_change(
        f"/config/blueprints/{rel}", edited_info, second_result
    )
    assert rel not in coordinator._staged_sources
    assert edited_result["source_url"] == "https://new.example/bp.yaml"


async def test_source_rejection_allows_refresh_and_is_pruned_on_deletion(coordinator, tmp_path):
    """A durable source verdict neither blocks confirmed updates nor protects absent files."""
    rel = "automation/bp.yaml"
    bp_file = tmp_path / "blueprints" / rel
    bp_file.parent.mkdir(parents=True)
    bp_file.write_text(
        "blueprint:\n  name: Test\n  domain: automation\n"
        "  source_url: https://new.example/bp.yaml\n",
        encoding="utf-8",
    )
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    _scan_reconcile_setup(
        coordinator,
        {
            rel: {
                "rejected_source_url": "https://new.example/bp.yaml",
                "rejected_local_file_hash": BlueprintFileStore._hash_file(str(bp_file)),
                "previous_source_url": "https://old.example/bp.yaml",
            }
        },
    )
    coordinator._start_background_refresh = MagicMock()

    await coordinator._async_update_data()

    queue = coordinator._start_background_refresh.call_args.args[0]
    assert queue[str(bp_file)]["source_url"] == "https://old.example/bp.yaml"
    assert rel in coordinator._staged_sources

    bp_file.unlink()
    with patch.object(
        coordinator, "_async_delete_withdrawn_issue_by_relative_path"
    ) as delete_issue:
        await coordinator._async_prune_stale_metadata(set())
    delete_issue.assert_called_once()
    await coordinator._async_save_metadata(force=True)
    assert rel not in coordinator._persisted_metadata
    assert rel not in coordinator._staged_sources
    assert STORAGE_KEY_STAGED_METADATA not in coordinator._durable_payload


async def test_unconfirmed_deletion_survives_reload(coordinator, tmp_path):
    """A completed reload cannot retire an unconfirmed directory unlink."""
    rel = "automation/bp.yaml"
    target = tmp_path / "blueprints" / rel
    target.parent.mkdir(parents=True)
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    await coordinator.async_record_pending_reload("automation", rel, deleting=True)
    coordinator.hass.services.has_service.return_value = True
    _confirm_reloads(coordinator.hass)
    assert await coordinator.async_reconcile_reload_services(["automation"]) == set()
    coordinator.hass.services.async_call.assert_awaited_once()
    assert coordinator._durable_payload["pending_reload_domains"] == []
    assert not coordinator._durable_payload.get("pending_reload_details")
    assert coordinator._durable_payload["pending_deletions"] == [rel]
    with patch.object(coordinator, "_async_delete_withdrawn_issue_by_relative_path") as delete:
        with patch("custom_components.blueprints_updater.file_store._fsync_dir", return_value=None):
            await coordinator._async_prune_stale_metadata(set())
        delete.assert_not_called()
        assert rel in coordinator._pending_deletions
        backup = target.with_name("bp.yaml.bak.1")
        backup.write_bytes(b"backup")
        await coordinator._async_prune_stale_metadata(set())
        delete.assert_not_called()
        assert rel in coordinator._pending_deletions
        backup.unlink()
        target.parent.rmdir()
        await coordinator._async_prune_stale_metadata(set())
        delete.assert_called_once()
    assert rel not in coordinator._pending_deletions


@pytest.mark.asyncio
async def test_backup_claim_preserves_withdrawn_repair_after_reload(coordinator, tmp_path):
    """An absent file with no reload pending can still need backup cleanup."""
    rel = "automation/bp.yaml"
    target = tmp_path / "blueprints" / rel
    target.parent.mkdir(parents=True)
    claim = target.with_name(".bp.yaml.bak.1.abcdefgh.delete")
    claim.write_bytes(b"backup")
    assert not BlueprintFileStore.confirm_deletion(str(target))
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._persisted_metadata = {rel: {"source_url": "https://example.com/bp.yaml"}}
    with patch.object(coordinator, "_async_delete_withdrawn_issue_by_relative_path") as delete:
        await coordinator._async_prune_stale_metadata(set())
        await coordinator._async_save_metadata(force=True)
        delete.assert_not_called()
        assert rel in coordinator._durable_payload["metadata"]
        claim.unlink()
        await coordinator._async_prune_stale_metadata(set())
        delete.assert_called_once()


@pytest.mark.asyncio
async def test_normal_install_finalize_failure_keeps_recovery_state(
    coordinator, tmp_path, monkeypatch
):
    """A committed install whose finalize fails keeps intent and pending reload."""
    path = tmp_path / "test.yaml"
    original = "blueprint:\n  name: Original\n  domain: automation\n"
    replacement = "blueprint:\n  name: Replacement\n  domain: automation\n"
    path.write_text(original, encoding="utf-8")
    coordinator.data[str(path)] = {
        "name": "Original",
        "relative_path": "automation/test.yaml",
        "domain": FunctionalDomain.AUTOMATION,
        "source_url": None,
        "local_hash": hash_content(original),
        "local_file_hash": hash_content(original),
    }
    seen: dict[str, object] = {}
    real_install = BlueprintFileStore.install
    real_save = coordinator._store.async_save
    persisted_payloads: list[object] = []

    async def _capturing_save(payload):
        """Record each persisted Store payload, then delegate."""
        persisted_payloads.append(copy.deepcopy(payload))
        await real_save(payload)

    coordinator._store.async_save = _capturing_save

    def capturing_install(*args, **kwargs):
        """Record coordinator state at worker start, then delegate."""
        seen["inflight"] = dict(coordinator._inflight_counts)
        seen["staged"] = copy.deepcopy(coordinator._staged_sources)
        seen["pending"] = dict(coordinator._pending_reloads)
        seen["payload"] = persisted_payloads[-1] if persisted_payloads else None
        return real_install(*args, **kwargs)

    monkeypatch.setattr(BlueprintFileStore, "install", staticmethod(capturing_install))
    coordinator._async_finalize_blueprint_install = AsyncMock(
        side_effect=HomeAssistantError("Failed to save blueprint metadata: disk full")
    )

    with pytest.raises(HomeAssistantError, match="disk full"):
        await coordinator.async_install_blueprint(
            str(path), replacement, reload_services=False, backup=False
        )

    assert path.read_text(encoding="utf-8") == replacement
    # Intent and pending reload were durable before the worker ran.
    staged_seen = seen["staged"]
    assert isinstance(staged_seen, dict)
    assert staged_seen["automation/test.yaml"]["finalize_on_match"] is True
    assert seen["pending"]
    # The last persisted payload already carried intent + pending reload.
    seen_payload = seen["payload"]
    assert isinstance(seen_payload, dict)
    payload_staged = seen_payload["staged_metadata"]
    assert payload_staged["automation/test.yaml"]["finalize_on_match"] is True
    payload_pending = seen_payload["pending_reload_details"]
    assert "automation/test.yaml" in payload_pending["automation"]["paths"]
    inflight_seen = seen["inflight"]
    assert isinstance(inflight_seen, dict)
    assert os.path.realpath(str(path)) in inflight_seen
    # Committed locally (no install_progress passed): recovery retained.
    assert coordinator._staged_sources["automation/test.yaml"]["finalize_on_match"] is True
    assert coordinator._pending_reloads
    assert coordinator._inflight_counts == {}


@pytest.mark.asyncio
async def test_install_finalize_revision_mismatch_keeps_recovery_state(
    coordinator, tmp_path, monkeypatch
):
    """A mismatch raised after commit must not roll back reload recovery.

    The finalize hash read can itself raise ``FileRevisionMismatchError``
    when the file changes during the read. The worker already committed,
    so the pre-worker staged intent and pending reload stay durable and
    the failure surfaces as a finalization ``HomeAssistantError``.
    """
    path = tmp_path / "test.yaml"
    original = "blueprint:\n  name: Original\n  domain: automation\n"
    replacement = "blueprint:\n  name: Replacement\n  domain: automation\n"
    path.write_text(original, encoding="utf-8")
    coordinator.data[str(path)] = {
        "name": "Original",
        "relative_path": "automation/test.yaml",
        "domain": FunctionalDomain.AUTOMATION,
        "source_url": None,
        "local_hash": hash_content(original),
        "local_file_hash": hash_content(original),
    }
    coordinator._async_finalize_blueprint_install = AsyncMock(
        side_effect=FileRevisionMismatchError("changed while hashing")
    )

    with pytest.raises(HomeAssistantError, match="committed but install finalization failed"):
        await coordinator.async_install_blueprint(
            str(path), replacement, reload_services=False, backup=False
        )

    assert path.read_text(encoding="utf-8") == replacement
    assert coordinator._staged_sources["automation/test.yaml"]["finalize_on_match"] is True
    assert coordinator._pending_reloads
    assert coordinator._inflight_counts == {}


@pytest.mark.asyncio
async def test_publish_live_row_unchanged_during_candidate_save(coordinator, tmp_path):
    """Readers see the confirmed source until the second hash verifies."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text(
        "blueprint:\n  name: New\n  source_url: https://new.example/bp.yaml\n",
        encoding="utf-8",
    )
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://old.example/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
        }
    }
    coordinator._persisted_metadata = {
        "automation/bp.yaml": {"source_url": "https://old.example/bp.yaml"}
    }
    observed: list[tuple[object, object]] = []
    real_save = coordinator._store.async_save

    async def _capturing_save(payload):
        """Record live row source at save time, then delegate."""
        metadata = payload.get("metadata") if isinstance(payload, dict) else None
        entry = metadata.get("automation/bp.yaml") if isinstance(metadata, dict) else None
        observed.append(
            (
                entry.get("source_url") if isinstance(entry, dict) else None,
                coordinator.data[path].get("source_url"),
            )
        )
        await real_save(payload)

    coordinator._store.async_save = _capturing_save
    file_hash = BlueprintFileStore._hash_file(path)
    async with coordinator._file_store.transaction(os.path.realpath(path)):
        await coordinator._async_publish_source_locked(
            path, "automation/bp.yaml", "https://new.example/bp.yaml", file_hash
        )

    assert observed[0] == ("https://new.example/bp.yaml", "https://old.example/bp.yaml")
    assert coordinator.data[path]["source_url"] == "https://new.example/bp.yaml"


@pytest.mark.asyncio
async def test_publish_success_preserves_dismissal_changed_during_verify(coordinator, tmp_path):
    """A dismissal landed during re-verification survives publication."""
    path, file_hash = _publish_setup(coordinator, tmp_path)
    old_dismissal = {
        "dismissed_at_hash": "old-hash",
        "dismissed_at_ha_version": "2024.12.0",
        "issue_id": "issue-1",
    }
    new_dismissal = {
        "dismissed_at_hash": file_hash,
        "dismissed_at_ha_version": "2026.12.0",
        "issue_id": "issue-1",
    }
    coordinator.data[path]["dismissed_warning"] = old_dismissal
    coordinator._persisted_metadata["automation/bp.yaml"]["dismissed_warning"] = old_dismissal
    real_executor = coordinator.hass.async_add_executor_job
    started = asyncio.Event()
    release = asyncio.Event()
    hash_calls = {"count": 0}

    async def _gated_executor(fn, *args):
        """Pause only the second (post-publish) hash verification."""
        if getattr(fn, "__name__", "") == "hash_file_if_regular":
            hash_calls["count"] += 1
            if hash_calls["count"] == 2:
                started.set()
                await release.wait()
        return await real_executor(fn, *args)

    coordinator.hass.async_add_executor_job = _gated_executor

    async def _publish() -> None:
        """Publish under the per-path transaction."""
        async with coordinator._file_store.transaction(os.path.realpath(path)):
            await coordinator._async_publish_source_locked(
                path, "automation/bp.yaml", "https://new.example/bp.yaml", file_hash
            )

    task = asyncio.create_task(_publish())
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        await asyncio.wait_for(
            coordinator.async_set_dismissed_warning("automation/bp.yaml", path, new_dismissal),
            timeout=10,
        )
    finally:
        release.set()
        await asyncio.wait_for(task, timeout=10)

    assert coordinator.data[path]["source_url"] == "https://new.example/bp.yaml"
    assert coordinator.data[path]["dismissed_warning"] == new_dismissal
    assert coordinator._persisted_metadata["automation/bp.yaml"]["dismissed_warning"] == (
        new_dismissal
    )


@pytest.mark.asyncio
async def test_options_disable_during_enable_refresh_skips_forced_guard(coordinator):
    """A stale enable task must not schedule a forced pass after disable."""
    from custom_components.blueprints_updater import async_update_options
    from custom_components.blueprints_updater.const import (
        CONF_CHECK_COMPATIBILITY,
        DOMAIN,
    )

    entry = coordinator.config_entry
    entry.options = {CONF_CHECK_COMPATIBILITY: False}
    entry.data = {}
    coordinator._check_compatibility_cached = coordinator.check_compatibility
    coordinator.hass.data[DOMAIN] = {"coordinators": {entry.entry_id: coordinator}}
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()
    refresh_calls = 0

    async def _gated_refresh():
        """Block only the first (enable) refresh until released."""
        nonlocal refresh_calls
        refresh_calls += 1
        if refresh_calls == 1:
            refresh_started.set()
            await release_refresh.wait()

    coordinator.async_request_refresh = AsyncMock(side_effect=_gated_refresh)
    coordinator.async_schedule_post_update_compatibility_guard = MagicMock()
    coordinator.async_cancel_post_update_compatibility_guard = AsyncMock()
    coordinator.async_clear_incompatibility_issues = MagicMock()

    entry.options[CONF_CHECK_COMPATIBILITY] = True
    enable_task = asyncio.create_task(async_update_options(coordinator.hass, entry))
    try:
        await asyncio.wait_for(refresh_started.wait(), timeout=10)
        entry.options[CONF_CHECK_COMPATIBILITY] = False
        await async_update_options(coordinator.hass, entry)
        coordinator.async_clear_incompatibility_issues.assert_called_once()
    finally:
        release_refresh.set()
        try:
            await asyncio.wait_for(enable_task, timeout=10)
        except TimeoutError:
            enable_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await enable_task
            raise

    coordinator.async_schedule_post_update_compatibility_guard.assert_not_called()
    assert coordinator._check_compatibility_cached is False


@pytest.mark.asyncio
async def test_options_retry_interrupted_disable(coordinator):
    """An interrupted disable is retried once even though the option is cached."""
    from custom_components.blueprints_updater import async_update_options
    from custom_components.blueprints_updater.const import CONF_CHECK_COMPATIBILITY, DOMAIN

    entry = coordinator.config_entry
    coordinator.hass.data[DOMAIN] = {"coordinators": {entry.entry_id: coordinator}}
    coordinator._check_compatibility_cached = True
    entry.options = {CONF_CHECK_COMPATIBILITY: False}
    coordinator.async_cancel_post_update_compatibility_guard = AsyncMock(
        side_effect=[asyncio.CancelledError(), None]
    )
    coordinator.async_clear_incompatibility_issues = MagicMock()
    coordinator.async_request_refresh = AsyncMock()
    with pytest.raises(asyncio.CancelledError):
        await async_update_options(coordinator.hass, entry)
    coordinator.async_clear_incompatibility_issues.assert_not_called()
    await async_update_options(coordinator.hass, entry)
    await async_update_options(coordinator.hass, entry)
    coordinator.async_clear_incompatibility_issues.assert_called_once()
    assert coordinator.async_cancel_post_update_compatibility_guard.await_count == 2


@pytest.mark.asyncio
async def test_options_reenable_during_disable_cancel_keeps_issues(coordinator):
    """A stale disable must not clear issues after checks are re-enabled."""
    from custom_components.blueprints_updater import async_update_options
    from custom_components.blueprints_updater.const import (
        CONF_CHECK_COMPATIBILITY,
        DOMAIN,
    )

    entry = coordinator.config_entry
    entry.options = {CONF_CHECK_COMPATIBILITY: True}
    entry.data = {}
    coordinator._check_compatibility_cached = coordinator.check_compatibility
    coordinator.hass.data[DOMAIN] = {"coordinators": {entry.entry_id: coordinator}}
    cancel_started = asyncio.Event()
    release_cancel = asyncio.Event()

    async def _gated_cancel():
        """Pause the disable callback inside guard cancellation."""
        cancel_started.set()
        await release_cancel.wait()

    coordinator.async_cancel_post_update_compatibility_guard = AsyncMock(side_effect=_gated_cancel)
    coordinator.async_clear_incompatibility_issues = MagicMock()
    coordinator.async_request_refresh = AsyncMock()
    coordinator.async_schedule_post_update_compatibility_guard = MagicMock()

    entry.options[CONF_CHECK_COMPATIBILITY] = False
    disable_task = asyncio.create_task(async_update_options(coordinator.hass, entry))
    try:
        await asyncio.wait_for(cancel_started.wait(), timeout=10)
        entry.options[CONF_CHECK_COMPATIBILITY] = True
    finally:
        release_cancel.set()
        try:
            await asyncio.wait_for(asyncio.shield(disable_task), timeout=10)
        except TimeoutError:
            disable_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await disable_task
            raise
    assert coordinator.async_clear_incompatibility_issues.call_count == 0


@pytest.mark.asyncio
async def test_reload_confirmation_merges_consumer_baseline(coordinator):
    """The pre-dispatch snapshot is folded into the durable baseline."""
    from types import SimpleNamespace

    from custom_components.blueprints_updater.coordinator import _PendingReload

    _confirm_reloads(coordinator.hass)
    coordinator._pending_reloads[str(FunctionalDomain.AUTOMATION)] = _PendingReload(
        frozenset({"automation/a.yaml"}),
        1,
        frozenset({"automation/a.yaml"}),
    )
    coordinator._get_blueprint_consumers = MagicMock(return_value=["template.x"])
    coordinator.hass.states = MagicMock(get=MagicMock(return_value=SimpleNamespace(state="on")))

    confirmed = await coordinator._async_reload_with_confirmation(
        str(FunctionalDomain.AUTOMATION), "automation_reloaded"
    )

    assert confirmed is True
    pending = coordinator._pending_reloads[str(FunctionalDomain.AUTOMATION)]
    assert pending.consumer_ids == {"automation/a.yaml": frozenset({"template.x"})}


@pytest.mark.asyncio
async def test_unconfirmed_baseline_save_skips_reload_dispatch(coordinator):
    """An unconfirmed baseline save keeps pending and never dispatches."""
    from custom_components.blueprints_updater.coordinator import _PendingReload

    _confirm_reloads(coordinator.hass)
    coordinator._pending_reloads[str(FunctionalDomain.AUTOMATION)] = _PendingReload(
        frozenset({"automation/a.yaml"}),
        1,
        frozenset({"automation/a.yaml"}),
    )
    coordinator._get_blueprint_consumers = MagicMock(return_value=["template.x"])
    coordinator._store.async_save = AsyncMock()
    coordinator._store.last_write_succeeded = False

    confirmed = await coordinator._async_reload_with_confirmation(
        str(FunctionalDomain.AUTOMATION), "automation_reloaded"
    )

    assert confirmed is False
    coordinator.hass.services.async_call.assert_not_called()
    assert str(FunctionalDomain.AUTOMATION) in coordinator._pending_reloads


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", ["automation", "script"])
@pytest.mark.parametrize("change", ["claim", "generation"])
async def test_reload_rechecks_ownership_under_dispatch_lock(coordinator, domain, change):
    """A retained claim or new recovery intent defers the service call."""
    _confirm_reloads(coordinator.hass)
    coordinator._get_blueprint_consumers = MagicMock(return_value=[])
    await coordinator.async_record_pending_reload(domain, f"{domain}/a.yaml")

    async def check_claims(_domain):
        """Model a claim or generation change before the final dispatch."""
        assert coordinator._reload_dispatch_lock.locked()
        if change == "generation":
            await coordinator.async_record_pending_reload(domain, f"{domain}/b.yaml")
        return change == "claim"

    coordinator._async_pending_reload_has_claims = AsyncMock(side_effect=check_claims)
    assert await coordinator.async_reload_services([domain]) == set()
    coordinator._async_pending_reload_has_claims.assert_awaited_once_with(domain)
    coordinator.hass.services.async_call.assert_not_called()


@pytest.mark.asyncio
async def test_unconfirmed_baseline_retries_strict_save_before_dispatch(coordinator):
    """An in-memory baseline missing from the durable payload is re-saved."""
    from custom_components.blueprints_updater.coordinator import _PendingReload

    domain = str(FunctionalDomain.AUTOMATION)
    coordinator._pending_reloads[domain] = _PendingReload(
        frozenset({"automation/a.yaml"}),
        1,
        frozenset({"automation/a.yaml"}),
        {"automation/a.yaml": frozenset({"template.x"})},
    )
    # The last confirmed payload has no consumer baseline for this path.
    coordinator._durable_payload = {
        "metadata": {},
        "pending_reload_domains": ["automation"],
        "pending_reload_details": {"automation": {"paths": ["automation/a.yaml"], "generation": 1}},
    }
    coordinator._store.async_save = AsyncMock()

    effective = await coordinator._async_merge_reload_consumer_baseline(
        domain, {"automation/a.yaml": ["template.x"]}
    )

    # Unchanged in memory, but unconfirmed durably: the strict save retries.
    coordinator._store.async_save.assert_awaited_once()
    assert effective["automation/a.yaml"] == frozenset({"template.x"})
    durable_details = coordinator._durable_payload["pending_reload_details"]["automation"]
    assert durable_details["consumers"] == {"automation/a.yaml": ["template.x"]}


@pytest.mark.asyncio
async def test_script_reload_merges_consumer_baseline(coordinator):
    """The script path persists the snapshot baseline before dispatching."""
    from types import SimpleNamespace

    from custom_components.blueprints_updater.coordinator import _PendingReload

    domain = str(FunctionalDomain.SCRIPT)
    coordinator._pending_reloads[domain] = _PendingReload(
        frozenset({"script/a.yaml"}),
        1,
        frozenset({"script/a.yaml"}),
    )
    coordinator.hass.services.has_service = MagicMock(return_value=True)
    baselines_at_dispatch: list[object] = []

    async def _capture_baseline(*_args, **_kwargs):
        """Record the persisted baseline at dispatch time."""
        pending_now = coordinator._pending_reloads.get(domain)
        baselines_at_dispatch.append(
            dict(pending_now.consumer_ids) if pending_now is not None else None
        )

    durable_baselines_at_dispatch: list[object] = []
    original_capture = _capture_baseline

    async def _capture_both_baselines(*_args, **_kwargs):
        """Record live and durable baselines at dispatch time."""
        await original_capture(*_args, **_kwargs)
        durable = coordinator._durable_payload
        details = (
            durable.get("pending_reload_details", {}).get(domain, {})
            if isinstance(durable, dict)
            else {}
        )
        durable_baselines_at_dispatch.append(details.get("consumers") if details else None)

    coordinator.hass.services.async_call = AsyncMock(side_effect=_capture_both_baselines)
    coordinator.hass.states = MagicMock(get=MagicMock(return_value=SimpleNamespace(state="on")))
    coordinator._get_blueprint_consumers = MagicMock(
        side_effect=[["script.x"], ["script.x"], ["script.x"], [], [], []]
    )

    reloaded = await coordinator.async_reload_services({domain})
    assert reloaded == {domain}
    # script.x was already in the durable baseline when reload dispatched.
    assert baselines_at_dispatch[0] == {"script/a.yaml": frozenset({"script.x"})}
    assert durable_baselines_at_dispatch[0] == {"script/a.yaml": ["script.x"]}
    pending = coordinator._pending_reloads[domain]
    assert pending.consumer_ids == {"script/a.yaml": frozenset({"script.x"})}

    # A retry whose fresh lookup is empty still honors the stored baseline.
    reloaded_retry = await coordinator.async_reload_services({domain})
    assert reloaded_retry == set()
    assert baselines_at_dispatch[1] == {"script/a.yaml": frozenset({"script.x"})}


@pytest.mark.asyncio
async def test_setup_loads_pending_consumer_baseline(coordinator):
    """Persisted consumer baselines load with pending reload details."""
    payload = {
        "metadata": {},
        "pending_reload_domains": ["automation"],
        "pending_reload_details": {
            "automation": {
                "paths": ["automation/a.yaml"],
                "generation": 4,
                "consumers": {"automation/a.yaml": ["template.x", 5, "template.y"]},
            },
            "template": {
                "paths": None,
                "generation": 2,
                "consumers": "not-a-dict",
            },
        },
    }
    coordinator._store.async_load = AsyncMock(return_value=payload)

    await coordinator.async_setup()

    from custom_components.blueprints_updater.coordinator import _PendingReload

    pending = coordinator._pending_reloads.get("automation")
    assert isinstance(pending, _PendingReload)
    assert pending.generation == 4
    assert pending.consumer_ids == {"automation/a.yaml": frozenset({"template.x", "template.y"})}
    assert coordinator._pending_reload_generations["automation"] == 4
    template_pending = coordinator._pending_reloads.get("template")
    assert isinstance(template_pending, _PendingReload)
    assert template_pending.consumer_ids == {}


@pytest.mark.asyncio
async def test_auto_update_committed_unverified_reconcile_failure_still_handled(
    coordinator, tmp_path
):
    """A failing reload reconcile does not unhandle a committed install."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    info: dict[str, object] = {
        "name": "Old",
        "domain": FunctionalDomain.AUTOMATION,
        "relative_path": "automation/bp.yaml",
        "source_url": "https://example.com/bp.yaml",
        "local_file_hash": "old-hash",
        "remote_hash": "original-remote-hash",
        "updatable": True,
    }
    coordinator.data = {path: info}

    def committed_unverified(*_args, **kwargs):
        """Mark commit without verification, then fail like the worker."""
        progress = kwargs["install_progress"]
        progress.committed = True
        progress.file_result = None
        raise HomeAssistantError("Blueprint replacement committed but could not be verified")

    coordinator.async_install_blueprint = AsyncMock(side_effect=committed_unverified)
    coordinator.async_reconcile_reload_services = AsyncMock(side_effect=RuntimeError("boom"))

    handled = await coordinator._handle_auto_update_step(
        path,
        info,
        "blueprint:\n  name: New\n  domain: automation\n",
        [],
        [],
        set(),
        remote_hash="candidate-remote-hash",
        new_etag="new-etag",
        source_url="https://example.com/bp.yaml",
    )

    assert handled is True
    assert info["remote_hash"] == "original-remote-hash"
    assert info["update_blocking_reason"] == BlueprintBlockingReason.SYSTEM_ERROR


@pytest.mark.asyncio
async def test_auto_update_unverified_error_skips_row_owned_by_newer_install(coordinator, tmp_path):
    """A newer commit during reconcile owns the row; no stale error stamp."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    info: dict[str, object] = {
        "name": "Old",
        "domain": FunctionalDomain.AUTOMATION,
        "relative_path": "automation/bp.yaml",
        "source_url": "https://example.com/bp.yaml",
        "local_file_hash": "old-hash",
        "remote_hash": "original-remote-hash",
        "updatable": True,
    }
    coordinator.data = {path: info}

    def committed_unverified(*_args, **kwargs):
        """Mark commit without verification, then fail like the worker."""
        progress = kwargs["install_progress"]
        progress.committed = True
        progress.file_result = None
        progress.revision = coordinator._bump_file_revision(os.path.realpath(path))
        raise HomeAssistantError("Blueprint replacement committed but could not be verified")

    async def reconcile_and_supersede(_domains):
        """Simulate a newer install owning the row during reconcile."""
        coordinator._bump_file_revision(os.path.realpath(path))
        info["local_file_hash"] = "newer-hash"
        info["updatable"] = False
        return set()

    coordinator.async_install_blueprint = AsyncMock(side_effect=committed_unverified)
    coordinator.async_reconcile_reload_services = AsyncMock(side_effect=reconcile_and_supersede)

    handled = await coordinator._handle_auto_update_step(
        path,
        info,
        "blueprint:\n  name: New\n  domain: automation\n",
        [],
        [],
        set(),
        remote_hash="candidate-remote-hash",
        new_etag="new-etag",
        source_url="https://example.com/bp.yaml",
    )

    assert handled is True
    assert info["local_file_hash"] == "newer-hash"
    assert info["updatable"] is False
    assert "update_blocking_reason" not in info
    assert "auto_update_last_error" not in info


def _publish_setup(coordinator, tmp_path):
    """Set up a publish scenario; return (path, file_hash)."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text(
        "blueprint:\n  name: New\n  source_url: https://new.example/bp.yaml\n",
        encoding="utf-8",
    )
    path = str(bp_file)
    coordinator.data = {
        path: {
            "source_url": "https://old.example/bp.yaml",
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
        }
    }
    coordinator._persisted_metadata = {
        "automation/bp.yaml": {"source_url": "https://old.example/bp.yaml"}
    }
    return path, BlueprintFileStore._hash_file(path)


async def test_reinstall_preserves_pin_and_dismissal(coordinator, tmp_path):
    """Reinstalling identical bytes preserves independent persisted decisions."""
    path, _ = _publish_setup(coordinator, tmp_path)
    rel = "automation/bp.yaml"
    content = "blueprint:\n  name: Installed\n  domain: automation\n"
    await coordinator.async_install_blueprint(path, content, reload_services=False, backup=False)
    decisions = {
        "pinned": True,
        "upstream_incompatible_hash": "incompatible",
        "dismissed_warning": {
            "dismissed_at_hash": coordinator.data[path]["local_hash"],
            "dismissed_at_ha_version": get_ha_version(coordinator.hass),
            "issue_id": "incompatible_blueprint_test",
        },
    }
    coordinator.data[path].update(copy.deepcopy(decisions))
    coordinator._persisted_metadata[rel].update(copy.deepcopy(decisions))
    await coordinator.async_install_blueprint(path, content, reload_services=False, backup=False)
    for row in (
        coordinator.data[path],
        coordinator._persisted_metadata[rel],
        coordinator._store.async_save.call_args.args[0]["metadata"][rel],
    ):
        assert decisions.items() <= row.items()


@pytest.mark.parametrize("fail_completion", [False, True])
async def test_publication_retirement_failure_keeps_recovery(
    coordinator, tmp_path, fail_completion
):
    """No success or notification before the backend accepts marker retirement."""
    path, _digest = _publish_setup(coordinator, tmp_path)
    relative = "automation/bp.yaml"
    url = "https://new.example/bp.yaml"
    accepted = []

    async def save(payload):
        """Accept the publishing marker but fail to confirm its retirement."""
        if (
            accepted
            and STORAGE_KEY_STAGED_METADATA not in payload
            and ("source_retirement_evidence" not in payload) == fail_completion
        ):
            raise OSError("could not retire marker")
        accepted.append(copy.deepcopy(payload))

    coordinator._store.async_save = AsyncMock(side_effect=save)
    publication = coordinator.async_install_blueprint(
        path,
        "blueprint:\n  name: Installed\n  domain: automation\n",
        reload_services=False,
        backup=False,
        source_url=url,
        prefer_source_url=True,
    )
    with patch.object(coordinator, "async_set_updated_data") as notify:
        with pytest.raises(HomeAssistantError, match="could not retire marker"):
            await publication
        notify.assert_not_called()
    assert coordinator.data[path]["source_url"] == "https://old.example/bp.yaml"
    assert coordinator._staged_sources[relative]["publishing"] is True
    assert accepted[-1][STORAGE_KEY_STAGED_METADATA][relative]["publishing"] is True


@pytest.mark.parametrize("during_seal", [False, True])
async def test_restart_keeps_published_source_after_later_edit(coordinator, tmp_path, during_seal):
    """The publication itself must seal the new source before returning."""
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    directory = tmp_path / "blueprints" / "automation"
    directory.mkdir(parents=True)
    path, _ = _publish_setup(coordinator, directory)
    url = "https://new.example/bp.yaml"
    target = Path(path)

    def edit():
        """Change only the body, retaining the installed source declaration."""
        target.write_text(
            target.read_text(encoding="utf-8").replace("Installed", "Edited"), encoding="utf-8"
        )

    accepted = None

    async def save(payload):
        """Accept the seal but reject any attempt to compensate it."""
        nonlocal accepted
        if accepted is not None:
            raise OSError("compensation failed")
        if (
            STORAGE_KEY_STAGED_METADATA not in payload
            and "source_retirement_evidence" not in payload
        ):
            accepted = copy.deepcopy(payload)
            if during_seal:
                edit()

    coordinator._store.async_save = AsyncMock(side_effect=save)
    install = coordinator.async_install_blueprint(
        path,
        "blueprint:\n  name: Installed\n  domain: automation\n",
        reload_services=False,
        backup=False,
        source_url=url,
        prefer_source_url=True,
    )
    with patch.object(coordinator, "_fire_update_event") as announce:
        if during_seal:
            with pytest.raises(HomeAssistantError, match="file changed"):
                await install
            announce.assert_not_called()
            coordinator.async_update_listeners.assert_called_once()
            assert coordinator.data[path]["source_url"] == url
            assert not coordinator.data[path].get("local_file_hash")
        else:
            await install
            announce.assert_called_once()
    assert accepted is not None
    assert accepted["metadata"]["automation/bp.yaml"]["source_url"] == url
    assert "source_retirement_evidence" not in accepted
    if not during_seal:
        edit()
    assert "Edited" in target.read_text(encoding="utf-8")
    fresh = BlueprintUpdateCoordinator(
        coordinator.hass, coordinator.config_entry, timedelta(hours=24)
    )
    fresh._store.async_save = AsyncMock()
    fresh._store.async_load = AsyncMock(return_value=accepted)
    fresh._start_background_refresh = MagicMock()
    await fresh.async_setup()
    assert fresh._persisted_metadata["automation/bp.yaml"]["source_url"] == url
    assert (await fresh._async_update_data())[path]["source_url"] == url
    assert fresh._start_background_refresh.call_args.args[0][path]["source_url"] == url


async def test_restart_rejects_retirement_when_file_changed_and_rollback_failed(
    coordinator, tmp_path
):
    """The last accepted write can recover without the tracked scanner."""
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    directory = tmp_path / "blueprints" / "automation"
    directory.mkdir(parents=True)
    path, _digest = _publish_setup(coordinator, directory)
    relative = "automation/bp.yaml"
    accepted = None

    async def save(payload):
        """Accept retirement, then edit the file and reject compensation."""
        nonlocal accepted
        if accepted is not None:
            raise OSError("compensation failed")
        if STORAGE_KEY_STAGED_METADATA not in payload:
            accepted = copy.deepcopy(payload)
            Path(path).write_text(
                "blueprint:\n  name: Edited\n  domain: automation\n"
                "  source_url: https://new.example/bp.yaml\n",
                encoding="utf-8",
            )

    coordinator._store.async_save = AsyncMock(side_effect=save)
    with pytest.raises(HomeAssistantError, match="file changed"):
        await coordinator.async_install_blueprint(
            path,
            "blueprint:\n  name: Installed\n  domain: automation\n",
            reload_services=False,
            backup=False,
            source_url="https://new.example/bp.yaml",
            prefer_source_url=True,
        )
    assert accepted is not None
    assert accepted["metadata"][relative]["source_url"] == "https://new.example/bp.yaml"
    coordinator._store.async_load = AsyncMock(return_value=accepted)
    coordinator._start_background_refresh = MagicMock()
    coordinator.data = {}
    coordinator._staged_sources.clear()
    await coordinator.async_setup()
    assert coordinator._persisted_metadata[relative]["source_url"] == "https://old.example/bp.yaml"
    rows = await coordinator._async_update_data()
    assert rows[path]["source_url"] == "https://old.example/bp.yaml"
    Path(path).write_text(
        Path(path).read_text(encoding="utf-8").replace("Edited", "Deliberate"), encoding="utf-8"
    )
    rows = await coordinator._async_update_data()
    assert rows[path]["source_url"] == "https://new.example/bp.yaml"


@pytest.mark.parametrize("deferred", [True, False])
@pytest.mark.parametrize("outcome", ["drift", "cancel_committed", "cancel_failed"])
async def test_publication_settles_marker_retirement(coordinator, tmp_path, outcome, deferred):
    """A gated marker retirement settles the write and verifies before publishing."""
    drift = outcome == "drift"
    path, _digest = _publish_setup(coordinator, tmp_path)
    relative = "automation/bp.yaml"
    new_url = "https://new.example/bp.yaml"
    old_url = "https://old.example/bp.yaml"
    entered, release = asyncio.Event(), asyncio.Event()
    real_save = coordinator._store.async_save
    coordinator.hass.bus.async_fire = MagicMock()

    async def save(payload):
        """Pause only the marker-free write; allow compensation afterward."""
        if not entered.is_set() and STORAGE_KEY_STAGED_METADATA not in payload:
            entered.set()
            await release.wait()
            if outcome == "cancel_failed":
                raise OSError("retirement failed")
        await real_save(payload)

    coordinator._store.async_save = save
    progress = BlueprintInstallProgress()
    publication = coordinator.async_install_blueprint(
        path,
        "blueprint:\n  name: Installed\n  domain: automation\n",
        reload_services=False,
        backup=False,
        source_url=new_url,
        prefer_source_url=True,
        defer_finalization=deferred,
        install_progress=progress,
    )
    if deferred:
        await publication
        assert progress.file_result is not None
        assert progress.prepared is not None
        publication = coordinator.async_publish_verified_blueprint_install(
            path, relative, new_url, progress.file_result.content_hash, prepared=progress.prepared
        )
    task = asyncio.create_task(publication)
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        assert coordinator.data[path]["source_url"] == old_url
        assert relative in coordinator._staged_sources
        if drift:
            Path(path).write_text("blueprint:\n  name: Edited\n", encoding="utf-8")
        else:
            task.cancel()
    finally:
        release.set()
        mismatch = FileRevisionMismatchError if deferred else HomeAssistantError
        error = mismatch if drift else asyncio.CancelledError
        with pytest.raises(error):
            await asyncio.wait_for(task, timeout=10)

    committed = outcome == "cancel_committed"
    durable = coordinator._durable_payload
    assert isinstance(durable, dict)
    assert coordinator.data[path]["source_url"] == (new_url if committed else old_url)
    assert durable["metadata"][relative]["source_url"] == (new_url if committed else old_url)
    assert (relative in coordinator._staged_sources) is not committed
    assert (relative in durable.get(STORAGE_KEY_STAGED_METADATA, {})) is not committed
    if committed:
        coordinator.hass.bus.async_fire.assert_called_once_with(
            EVENT_BLUEPRINTS_UPDATER_UPDATED, ANY
        )
    else:
        coordinator.hass.bus.async_fire.assert_not_called()


@pytest.mark.asyncio
async def test_publish_confirming_save_failure_rolls_back(coordinator, tmp_path):
    """A failed confirming save after verification restores the old source."""
    path, file_hash = _publish_setup(coordinator, tmp_path)
    real_save = coordinator._store.async_save
    saves = {"count": 0}

    async def _flaky_save(payload):
        """Fail only the confirming (second) save."""
        saves["count"] += 1
        if saves["count"] == 2:
            raise RuntimeError("disk full")
        await real_save(payload)

    coordinator._store.async_save = _flaky_save

    async with coordinator._file_store.transaction(os.path.realpath(path)):
        with pytest.raises(HomeAssistantError, match="Failed to save blueprint metadata"):
            await coordinator._async_publish_source_locked(
                path, "automation/bp.yaml", "https://new.example/bp.yaml", file_hash
            )

    assert coordinator.data[path]["source_url"] == "https://old.example/bp.yaml"
    assert coordinator._persisted_metadata["automation/bp.yaml"]["source_url"] == (
        "https://old.example/bp.yaml"
    )


@pytest.mark.asyncio
async def test_publish_cancel_during_confirming_save_rolls_back(coordinator, tmp_path):
    """Cancellation during the confirming save rolls back before propagating."""
    path, file_hash = _publish_setup(coordinator, tmp_path)
    real_save = coordinator._store.async_save
    entered = asyncio.Event()
    release = asyncio.Event()
    saves = {"count": 0}

    accepted_payloads: list[object] = []

    async def _gated_save(payload):
        """Block only the confirming (second) save until released."""
        saves["count"] += 1
        if saves["count"] == 2:
            entered.set()
            await release.wait()
        await real_save(payload)
        accepted_payloads.append(copy.deepcopy(payload))

    coordinator._store.async_save = _gated_save

    async def _publish() -> None:
        """Publish under the per-path transaction."""
        async with coordinator._file_store.transaction(os.path.realpath(path)):
            await coordinator._async_publish_source_locked(
                path, "automation/bp.yaml", "https://new.example/bp.yaml", file_hash
            )

    task = asyncio.create_task(_publish())
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        task.cancel()
        # The owned confirming write must settle before rollback begins:
        # while it stays blocked, no rollback save has been entered.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=0.2)
        assert not task.done()
        assert saves["count"] == 2
        assert coordinator.data[path]["source_url"] == "https://old.example/bp.yaml"
    finally:
        release.set()
    done, _pending = await asyncio.wait({task}, timeout=10)
    assert task in done
    assert task.cancelled()
    assert coordinator.data[path]["source_url"] == "https://old.example/bp.yaml"
    assert coordinator._persisted_metadata["automation/bp.yaml"]["source_url"] == (
        "https://old.example/bp.yaml"
    )
    # The last accepted Store payload also carries the old source.
    last_payload = accepted_payloads[-1]
    assert isinstance(last_payload, dict)
    last_metadata = last_payload["metadata"]
    assert last_metadata["automation/bp.yaml"]["source_url"] == ("https://old.example/bp.yaml")
    durable = coordinator._durable_payload
    assert isinstance(durable, dict)
    assert durable["metadata"]["automation/bp.yaml"]["source_url"] == (
        "https://old.example/bp.yaml"
    )


@pytest.mark.asyncio
async def test_finalizer_cancellation_keeps_unverified_marker(coordinator, tmp_path):
    """A landed save still needs recovery if cancellation prevents verification."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    rel = "automation/bp.yaml"
    coordinator.data = {path: {"relative_path": rel, "domain": FunctionalDomain.AUTOMATION}}
    coordinator._staged_sources = {rel: {"source_url": "https://new.example/bp.yaml"}}
    metadata = {
        "name": "New",
        "domain": str(FunctionalDomain.AUTOMATION),
        "relative_path": rel,
        "source_url": "https://new.example/bp.yaml",
        "local_hash": "lh",
        "local_file_hash": "fh",
    }
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _gated_save(_payload):
        """Block the finalizer save until released, then succeed."""
        entered.set()
        await release.wait()

    coordinator._store.async_save = AsyncMock(side_effect=_gated_save)
    task = asyncio.create_task(
        coordinator._async_store_installed_blueprint_metadata(path, {"name": "New"}, metadata)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        task.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert rel in coordinator._staged_sources
    assert "source_url" not in coordinator.data[path]
    durable = coordinator._durable_payload
    assert isinstance(durable, dict)
    assert durable[STORAGE_KEY_STAGED_METADATA][rel]["local_file_hash"] == "fh"
    assert durable["metadata"].get(rel, {}).get("source_url") is None

    coordinator._staged_sources[rel] = {"source_url": "https://new.example/bp.yaml"}
    coordinator._persisted_metadata = {}
    coordinator.data[path] = {"relative_path": rel, "domain": FunctionalDomain.AUTOMATION}
    entered2 = asyncio.Event()
    release2 = asyncio.Event()

    async def _gated_failing_save(_payload):
        """Block, then fail unconfirmed, so cancellation settles unconfirmed."""
        entered2.set()
        await release2.wait()
        raise RuntimeError("disk full")

    coordinator._store.async_save = AsyncMock(side_effect=_gated_failing_save)
    task2 = asyncio.create_task(
        coordinator._async_store_installed_blueprint_metadata(path, {"name": "New"}, metadata)
    )
    try:
        await asyncio.wait_for(entered2.wait(), timeout=10)
        task2.cancel()
    finally:
        release2.set()
    with pytest.raises(asyncio.CancelledError):
        await task2
    # Unconfirmed cancellation restores the marker, and the detached
    # candidate never reached the live or persisted rows.
    assert rel in coordinator._staged_sources
    assert "source_url" not in coordinator.data[path]
    assert coordinator._persisted_metadata.get(rel, {}).get("source_url") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_outcome", ["success", "save_failed", "file_changed", "superseded"])
async def test_auto_update_verified_retry_refinalizes_same_revision(
    coordinator, tmp_path, retry_outcome
):
    """The verified retry reruns owned finalization instead of a bare save."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    rel = "automation/bp.yaml"
    info: dict[str, object] = {
        "name": "Old",
        "domain": FunctionalDomain.AUTOMATION,
        "relative_path": rel,
        "source_url": "https://example.com/bp.yaml",
        "local_file_hash": "old-hash",
        "remote_hash": "original-remote-hash",
        "updatable": True,
    }
    coordinator.data = {path: info}
    prepared = PreparedBlueprintInstall(
        real_path=os.path.realpath(path),
        parsed=None,
        blueprint_block={"name": "Old"},
        functional_domain=str(FunctionalDomain.AUTOMATION),
        current=dict(info),
        name="Old",
        source_url="https://example.com/bp.yaml",
        relative_path=rel,
        content="blueprint:\n  name: New\n  domain: automation\n",
    )

    # The retry re-verifies the active file and marker identity under the
    # path lock, so the committed hash must be the file's real hash.
    bp_file.write_text(prepared.content, encoding="utf-8")
    committed_hash = BlueprintFileStore._hash_file(path)

    def committed_verified(*_args, **kwargs):
        """Mark a verified commit, then fail finalization like the worker."""
        progress = kwargs["install_progress"]
        progress.committed = True
        progress.file_result = SimpleNamespace(content_hash=committed_hash)
        progress.prepared = prepared
        progress.revision = coordinator._bump_file_revision(os.path.realpath(path))
        if retry_outcome == "file_changed":
            bp_file.write_text(prepared.content.replace("New", "Edited"), encoding="utf-8")
        raise HomeAssistantError("Failed to save blueprint metadata: disk full")

    async def finalize(*_args, **_kwargs):
        """Simulate outcomes after the real retry's file and marker checks."""
        if retry_outcome == "save_failed":
            raise HomeAssistantError("disk still full")
        if retry_outcome == "superseded":
            coordinator._bump_file_revision(os.path.realpath(path))
            info["local_file_hash"] = "newest-hash"
            info["remote_hash"] = "newest-remote-hash"

    coordinator.async_install_blueprint = AsyncMock(side_effect=committed_verified)
    coordinator._async_finalize_blueprint_install = AsyncMock(side_effect=finalize)
    coordinator._staged_sources = {
        rel: {"finalize_on_match": True, "local_file_hash": committed_hash}
    }
    results_to_notify: list[str] = []
    updated_domains: set[str] = set()

    handled = await coordinator._handle_auto_update_step(
        path,
        info,
        "blueprint:\n  name: New\n  domain: automation\n",
        [],
        results_to_notify,
        updated_domains,
        remote_hash="candidate-remote-hash",
        new_etag="new-etag",
        source_url="https://example.com/bp.yaml",
    )

    assert handled is True
    if retry_outcome == "file_changed":
        coordinator._async_finalize_blueprint_install.assert_not_awaited()
    else:
        coordinator._async_finalize_blueprint_install.assert_awaited_once()
        finalize_call = coordinator._async_finalize_blueprint_install.await_args
        assert finalize_call is not None
        assert finalize_call.args[2].content_hash == committed_hash
    if retry_outcome == "success":
        assert results_to_notify == ["Old"]
        assert updated_domains == {str(FunctionalDomain.AUTOMATION)}
    elif retry_outcome == "superseded":
        assert info["local_file_hash"] == "newest-hash"
        assert info["remote_hash"] == "newest-remote-hash"
        assert results_to_notify == []
        assert updated_domains == set()
    else:
        assert coordinator._staged_sources[rel]["local_file_hash"] == committed_hash
        assert info["local_file_hash"] == "old-hash"
        assert info["update_blocking_reason"] == BlueprintBlockingReason.SYSTEM_ERROR
        assert results_to_notify == []
        assert updated_domains == set()


@pytest.mark.asyncio
async def test_reconcile_save_failure_skips_dispatch(coordinator):
    """An unconfirmed pre-dispatch record keeps domains pending, no reload."""
    coordinator._store.async_save = AsyncMock(side_effect=RuntimeError("disk full"))
    coordinator.async_reload_services = AsyncMock(return_value={str(FunctionalDomain.AUTOMATION)})

    unreloaded = await coordinator.async_reconcile_reload_services([FunctionalDomain.AUTOMATION])

    assert unreloaded == {FunctionalDomain.AUTOMATION}
    coordinator.async_reload_services.assert_not_awaited()
    assert str(FunctionalDomain.AUTOMATION) in coordinator._pending_reloads


@pytest.mark.asyncio
async def test_pending_reload_inflight_covers_paths_without_rows(coordinator):
    """Covered paths resolve against inflight counts even without a data row."""
    from custom_components.blueprints_updater.const import BLUEPRINTS_DATA_DIR
    from custom_components.blueprints_updater.coordinator import _PendingReload

    domain = str(FunctionalDomain.AUTOMATION)
    rel = "automation/bp.yaml"
    coordinator._pending_reloads[domain] = _PendingReload(frozenset({rel}), 1, frozenset({rel}))
    coordinator.data = {}
    root = coordinator.hass.config.path(BLUEPRINTS_DATA_DIR)
    coordinator._inflight_counts[os.path.realpath(os.path.join(root, rel))] = 1

    assert coordinator._pending_reload_mutation_inflight(domain) is True


@pytest.mark.asyncio
async def test_prune_confirmed_removed_consumers_requires_registry_absence(coordinator):
    """Only baseline-registered, registry-absent consumers leave the baseline."""
    from custom_components.blueprints_updater.coordinator import _PendingReload

    domain = str(FunctionalDomain.AUTOMATION)
    rel = "automation/a.yaml"
    coordinator._pending_reloads[domain] = _PendingReload(
        frozenset({rel}),
        1,
        frozenset({rel}),
        {rel: frozenset({"automation.x", "automation.y", "automation.z"})},
        {rel: frozenset({"automation.x", "automation.y"})},
    )
    coordinator._get_blueprint_consumers = MagicMock(return_value=["automation.x"])
    coordinator.hass.states = MagicMock(
        get=MagicMock(
            side_effect=lambda eid: SimpleNamespace(state="on") if eid == "automation.x" else None
        )
    )
    registry = SimpleNamespace(
        async_get=lambda eid: SimpleNamespace() if eid == "automation.x" else None
    )
    with patch(
        "custom_components.blueprints_updater.coordinator.er.async_get", return_value=registry
    ):
        previous = coordinator._pending_reloads[domain]
        assert not await coordinator._async_prune_confirmed_removed_consumers(domain, 0)
        coordinator._get_blueprint_consumers.assert_not_called()
        with (
            patch.object(coordinator._store, "async_save", side_effect=OSError("disk full")),
            pytest.raises(HomeAssistantError, match="disk full"),
        ):
            await coordinator._async_prune_confirmed_removed_consumers(domain, 1)
        assert coordinator._pending_reloads[domain] is previous
        assert await coordinator._async_prune_confirmed_removed_consumers(domain, 1) is True
    # automation.y was registered at baseline and is now confirmed gone;
    # automation.z was never registered, so absence alone cannot prune it.
    assert coordinator._pending_reloads[domain].consumer_ids == {
        rel: frozenset({"automation.x", "automation.z"})
    }
    assert coordinator._pending_reloads[domain].registered_consumer_ids == {
        rel: frozenset({"automation.x"})
    }

    # A registry entry for the missing id means it may still be expected.
    coordinator._get_blueprint_consumers = MagicMock(return_value=[])
    registry = SimpleNamespace(async_get=lambda _eid: SimpleNamespace())
    with patch(
        "custom_components.blueprints_updater.coordinator.er.async_get", return_value=registry
    ):
        assert await coordinator._async_prune_confirmed_removed_consumers(domain, 1) is False
    assert coordinator._pending_reloads[domain].consumer_ids == {
        rel: frozenset({"automation.x", "automation.z"})
    }

    # A disabled registry-backed consumer is omitted from usage and has no
    # state, but no longer blocks pruning of the confirmed reload baseline.
    coordinator._pending_reloads[domain] = _PendingReload(
        frozenset({rel}),
        1,
        frozenset({rel}),
        {rel: frozenset({"automation.x", "automation.off"})},
        {rel: frozenset({"automation.x", "automation.off"})},
    )
    coordinator._get_blueprint_consumers = MagicMock(return_value=["automation.x"])
    registry = SimpleNamespace(
        async_get=lambda eid: (
            SimpleNamespace(disabled=True)
            if eid == "automation.off"
            else SimpleNamespace(disabled=False)
        )
    )
    with patch(
        "custom_components.blueprints_updater.coordinator.er.async_get", return_value=registry
    ):
        assert await coordinator._async_prune_confirmed_removed_consumers(domain, 1) is True
    assert coordinator._pending_reloads[domain].consumer_ids == {rel: frozenset({"automation.x"})}

    # A live consumer now confirmed on another blueprint no longer blocks
    # reload of this baseline. A live consumer with unknown usage still would.
    coordinator._get_blueprint_consumers = MagicMock(return_value=[])
    with (
        patch(
            "custom_components.blueprints_updater.coordinator.er.async_get", return_value=registry
        ),
        patch(
            "custom_components.blueprints_updater.coordinator.blueprint_in_automation",
            side_effect=[None, "other.yaml"],
        ),
    ):
        assert await coordinator._async_prune_confirmed_removed_consumers(domain, 1) is False
        assert await coordinator._async_prune_confirmed_removed_consumers(domain, 1) is True
    assert coordinator._pending_reloads[domain].consumer_ids[rel] == frozenset()


@pytest.mark.asyncio
async def test_prune_inline_script_requires_a_loaded_entity(coordinator):
    """Only a loaded, available inline script leaves the blueprint baseline."""
    from custom_components.blueprints_updater.coordinator import _PendingReload

    domain = str(FunctionalDomain.SCRIPT)
    rel = "script/a.yaml"
    baseline = frozenset({"script.inline", "script.missing", "script.unavailable"})
    coordinator._pending_reloads[domain] = _PendingReload(
        frozenset({rel}), 1, frozenset({rel}), {rel: baseline}
    )
    component = MagicMock(spec=EntityComponent)
    inline = SimpleNamespace(referenced_blueprint=None)
    component.get_entity.side_effect = {
        "script.inline": inline,
        "script.missing": None,
        "script.unavailable": inline,
    }.get
    coordinator.hass.data[domain] = component
    coordinator._get_blueprint_consumers = MagicMock(return_value=[])
    coordinator.hass.states = MagicMock(
        get=MagicMock(
            side_effect=lambda entity_id: SimpleNamespace(
                state="unavailable" if entity_id == "script.unavailable" else "off"
            )
        )
    )

    with patch("custom_components.blueprints_updater.coordinator.er.async_get"):
        assert await coordinator._async_prune_confirmed_removed_consumers(domain, 1)
    assert coordinator._pending_reloads[domain].consumer_ids[rel] == {
        "script.missing",
        "script.unavailable",
    }


@pytest.mark.asyncio
async def test_prune_inline_template_requires_loaded_entity(coordinator):
    """An inline template is loaded on its platform, unlike a missing consumer."""
    from custom_components.blueprints_updater.coordinator import _PendingReload

    domain = str(FunctionalDomain.TEMPLATE)
    rel = "template/a.yaml"
    baseline = frozenset({"sensor.inline", "sensor.missing"})
    coordinator._pending_reloads[domain] = _PendingReload(
        frozenset({rel}), 1, frozenset({rel}), {rel: baseline}
    )
    coordinator._get_blueprint_consumers = MagicMock(return_value=[])
    coordinator.hass.states = MagicMock()
    platform = SimpleNamespace(
        entities={"sensor.inline": SimpleNamespace(referenced_blueprint=None)}
    )
    with (
        patch("custom_components.blueprints_updater.coordinator.er.async_get"),
        patch(
            "custom_components.blueprints_updater.coordinator.blueprint_in_template",
            return_value=None,
        ),
        patch(
            "custom_components.blueprints_updater.coordinator.async_get_platforms",
            return_value=[platform],
        ),
    ):
        assert await coordinator._async_prune_confirmed_removed_consumers(domain, 1)
    assert coordinator._pending_reloads[domain].consumer_ids[rel] == {"sensor.missing"}


@pytest.mark.asyncio
async def test_staged_drift_under_confirmed_declaration_retains_marker(coordinator):
    """Body drift under the confirmed source keeps intent, clears validators."""
    rel = "automation/bp.yaml"
    _scan_reconcile_setup(
        coordinator,
        {rel: {"source_url": "https://new.example/bp.yaml", "local_file_hash": "h2"}},
    )
    coordinator._persisted_metadata[rel]["etag"] = "e1"
    prev = {
        "relative_path": rel,
        "domain": "automation",
        "source_url": "https://old.example/bp.yaml",
        "local_hash": "lh1",
        "local_file_hash": "h1",
    }
    info = {
        "relative_path": rel,
        "domain": "automation",
        "source_url": "https://old.example/bp.yaml",
        "local_hash": "lh9",
        "local_file_hash": "h9",
    }
    result = coordinator._handle_source_url_change(f"/config/blueprints/{rel}", info, prev)
    assert result["source_url"] == "https://old.example/bp.yaml"
    assert rel in coordinator._staged_sources
    assert coordinator._persisted_metadata[rel].get("etag") is None

    # A transient unreadable hash also retains the marker.
    info_transient = {**info, "local_file_hash": None}
    coordinator._handle_source_url_change(f"/config/blueprints/{rel}", info_transient, prev)
    assert rel in coordinator._staged_sources


@pytest.mark.asyncio
async def test_publish_confirm_recheck_tamper_rolls_back(coordinator, tmp_path):
    """An edit landing before the confirming recheck rolls back publication."""
    path, file_hash = _publish_setup(coordinator, tmp_path)
    coordinator._staged_sources = {
        "automation/bp.yaml": {
            "source_url": "https://new.example/bp.yaml",
            "local_file_hash": file_hash,
        }
    }
    loop = asyncio.get_running_loop()
    calls = 0
    entered_confirm = asyncio.Event()
    release_confirm = asyncio.Event()

    async def _executor(target, *args, **kwargs):
        """Run hashes for real; pause the confirming (third) hash."""
        nonlocal calls
        calls += 1
        if calls == 3:
            entered_confirm.set()
            await release_confirm.wait()
        return await loop.run_in_executor(None, lambda: target(*args, **kwargs))

    coordinator.hass.async_add_executor_job = _executor

    async def _publish() -> None:
        """Publish under the per-path transaction."""
        async with coordinator._file_store.transaction(os.path.realpath(path)):
            await coordinator._async_publish_source_locked(
                path, "automation/bp.yaml", "https://new.example/bp.yaml", file_hash
            )

    task = asyncio.create_task(_publish())
    try:
        await asyncio.wait_for(entered_confirm.wait(), timeout=10)
        Path(path).write_text("tampered\n", encoding="utf-8")
    finally:
        release_confirm.set()
    with pytest.raises(FileRevisionMismatchError):
        await asyncio.wait_for(task, timeout=10)
    # The recovery marker and confirmed association survive the rollback.
    assert coordinator._staged_sources["automation/bp.yaml"]["source_url"] == (
        "https://new.example/bp.yaml"
    )
    assert coordinator._persisted_metadata["automation/bp.yaml"]["source_url"] == (
        "https://old.example/bp.yaml"
    )


@pytest.mark.asyncio
async def test_auto_update_precommit_error_skips_superseded_row(coordinator, tmp_path):
    """A superseded pre-commit failure never stamps the newer row."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    info: dict[str, object] = {
        "name": "Old",
        "domain": FunctionalDomain.AUTOMATION,
        "relative_path": "automation/bp.yaml",
        "source_url": "https://example.com/bp.yaml",
        "local_file_hash": "old-hash",
        "remote_hash": "original-remote-hash",
        "updatable": True,
    }
    coordinator.data = {path: info}
    work = RefreshWorkItem.capture(
        coordinator._refresh_generation,
        path,
        info,
        real_path=os.path.realpath(path),
        file_revision=coordinator._file_revisions.get(os.path.realpath(path), 0),
    )
    newer: dict[str, object] = {**info, "remote_hash": "newer-remote-hash"}

    def supersede_and_fail(*_args, **_kwargs):
        """Land a newer refresh owning the row, then fail pre-commit."""
        coordinator._refresh_generation += 1
        coordinator.data[path] = newer
        raise HomeAssistantError("pre-commit save failed")

    coordinator.async_install_blueprint = AsyncMock(side_effect=supersede_and_fail)

    handled = await coordinator._handle_auto_update_step(
        path,
        info,
        "blueprint:\n  name: New\n  domain: automation\n",
        [],
        [],
        set(),
        remote_hash="candidate-remote-hash",
        new_etag="new-etag",
        source_url="https://example.com/bp.yaml",
        refresh_work=work,
    )

    assert handled is True
    assert coordinator.data[path] is newer
    assert newer["remote_hash"] == "newer-remote-hash"
    assert "auto_update_last_error" not in newer
    assert "update_blocking_reason" not in newer


@pytest.mark.asyncio
async def test_publish_rollback_without_live_row_restores_validators(coordinator, tmp_path):
    """Rollback normalization restores fields even with no live data row."""
    path, file_hash = _publish_setup(coordinator, tmp_path)
    coordinator.data = {}
    coordinator._persisted_metadata["automation/bp.yaml"].update(
        {"etag": "e1", "remote_hash": "r1", "last_modified": "lm1"}
    )
    real_save = coordinator._store.async_save
    saves = {"count": 0}

    async def _flaky_save(payload):
        """Fail only the confirming (second) save."""
        saves["count"] += 1
        if saves["count"] == 2:
            raise RuntimeError("disk full")
        await real_save(payload)

    coordinator._store.async_save = _flaky_save

    async with coordinator._file_store.transaction(os.path.realpath(path)):
        with pytest.raises(HomeAssistantError, match="Failed to save blueprint metadata"):
            await coordinator._async_publish_source_locked(
                path, "automation/bp.yaml", "https://new.example/bp.yaml", file_hash
            )

    entry = coordinator._persisted_metadata["automation/bp.yaml"]
    assert entry["source_url"] == "https://old.example/bp.yaml"
    assert entry["etag"] == "e1"
    assert entry["remote_hash"] == "r1"
    assert entry["last_modified"] == "lm1"


@pytest.mark.asyncio
async def test_reconcile_retirement_save_failure_retains_pending(coordinator):
    """An unconfirmed retirement save keeps the domain pending for retry."""
    from custom_components.blueprints_updater.coordinator import _PendingReload

    domain = str(FunctionalDomain.AUTOMATION)
    coordinator._pending_reloads[domain] = _PendingReload(
        frozenset({"automation/bp.yaml"}), 1, frozenset({"automation/bp.yaml"})
    )
    coordinator.async_reload_services = AsyncMock(return_value={domain})
    real_save = coordinator._store.async_save
    saves = {"count": 0}

    async def _flaky_save(payload):
        """Pass the pre-dispatch save; fail only the retirement save."""
        saves["count"] += 1
        if saves["count"] == 2:
            raise RuntimeError("disk full")
        await real_save(payload)

    coordinator._store.async_save = _flaky_save

    unreloaded = await coordinator.async_reconcile_reload_services([FunctionalDomain.AUTOMATION])

    assert unreloaded == {domain}
    assert domain in coordinator._pending_reloads


@pytest.mark.asyncio
async def test_reconcile_retirement_save_keeps_pending_visible(coordinator):
    """Lock-free readers still see the pending record during its retirement save."""
    from custom_components.blueprints_updater.coordinator import _PendingReload

    domain = str(FunctionalDomain.AUTOMATION)
    coordinator._pending_reloads[domain] = _PendingReload(
        frozenset({"automation/bp.yaml"}), 1, frozenset({"automation/bp.yaml"})
    )
    coordinator.async_reload_services = AsyncMock(return_value={domain})
    real_save = coordinator._store.async_save
    saves = {"count": 0}
    visible_during_save: list[bool] = []

    async def _flaky_save(payload):
        """Fail the retirement save after recording foreground visibility."""
        saves["count"] += 1
        if saves["count"] == 2:
            visible_during_save.append(
                coordinator._pending_reload_relative_paths(domain) == {"automation/bp.yaml"}
            )
            raise RuntimeError("disk full")
        await real_save(payload)

    coordinator._store.async_save = _flaky_save

    unreloaded = await coordinator.async_reconcile_reload_services([FunctionalDomain.AUTOMATION])

    assert visible_during_save == [True]
    assert unreloaded == {domain}
    assert domain in coordinator._pending_reloads


@pytest.mark.asyncio
async def test_publish_clears_previous_source_caches_and_rollback_restores(coordinator, tmp_path):
    """Source switch clears remote caches; rollback restores them."""
    path, file_hash = _publish_setup(coordinator, tmp_path)
    row = coordinator.data[path]
    row["remote_content"] = "old source content"
    row["_cached_git_diff"] = {"diff": "old"}
    row["local_hash"] = "old-local-hash"

    async with coordinator._file_store.transaction(os.path.realpath(path)):
        await coordinator._async_publish_source_locked(
            path, "automation/bp.yaml", "https://new.example/bp.yaml", file_hash
        )
    assert row["remote_content"] is None
    assert row["_cached_git_diff"] is None
    assert "local_hash" not in row

    coordinator.data[path] = {
        "source_url": "https://old.example/bp.yaml",
        "relative_path": "automation/bp.yaml",
        "domain": FunctionalDomain.AUTOMATION,
        "remote_content": "old source content",
        "local_hash": "old-local-hash",
        "_cached_git_diff": {"diff": "old"},
    }
    coordinator._persisted_metadata = {
        "automation/bp.yaml": {"source_url": "https://old.example/bp.yaml"}
    }
    coordinator._staged_sources = {}
    real_save = coordinator._store.async_save
    saves = {"count": 0}

    async def _flaky_save(payload):
        """Fail only the confirming (second) save."""
        saves["count"] += 1
        if saves["count"] == 2:
            raise RuntimeError("disk full")
        await real_save(payload)

    coordinator._store.async_save = _flaky_save
    async with coordinator._file_store.transaction(os.path.realpath(path)):
        with pytest.raises(HomeAssistantError, match="Failed to save blueprint metadata"):
            await coordinator._async_publish_source_locked(
                path, "automation/bp.yaml", "https://new.example/bp.yaml", file_hash
            )
    restored = coordinator.data[path]
    assert restored["remote_content"] == "old source content"
    assert restored["local_hash"] == "old-local-hash"
    assert restored["_cached_git_diff"] == {"diff": "old"}


@pytest.mark.asyncio
async def test_update_data_after_shutdown_publishes_nothing(coordinator):
    """A replaced coordinator's late scan publishes and queues nothing."""
    coordinator.data = {"/config/blueprints/automation/bp.yaml": {"name": "Old"}}
    coordinator.scan_blueprints = MagicMock(return_value={})
    coordinator._start_background_refresh = MagicMock()
    coordinator._shutdown_requested = True
    generation_before = coordinator._refresh_generation

    result = await coordinator._async_update_data()

    assert result == coordinator.data
    assert coordinator._refresh_generation == generation_before
    coordinator._start_background_refresh.assert_not_called()


@pytest.mark.asyncio
async def test_background_refresh_guards_after_shutdown(coordinator):
    """Shutdown coordinators start no background work and run none."""
    coordinator._shutdown_requested = True
    coordinator._background_task = None
    coordinator._start_background_refresh({})
    assert coordinator._background_task is None

    coordinator._async_retry_pending_reloads = AsyncMock()
    await coordinator._async_background_refresh({})
    coordinator._async_retry_pending_reloads.assert_not_awaited()


@pytest.mark.asyncio
async def test_absent_file_exemption_requires_no_unresolved_claim(coordinator, tmp_path):
    """Absent with a pending claim (or inflight) is not a confirmed deletion."""
    rel = "automation/bp.yaml"
    root = tmp_path / "blueprints"
    (root / "automation").mkdir(parents=True)
    coordinator.hass.config.path = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._get_blueprint_consumers = MagicMock(return_value=[])

    # Genuinely absent, no claim: exempt.
    assert (
        await coordinator._has_unavailable_consumers_for_path(
            rel, previously_known_consumers=["automation.x"]
        )
        is False
    )

    # An orphaned delete claim may still restore the file: not exempt.
    claim = root / "automation" / ".bp.yaml.Ab3dEf7H.delete"
    claim.write_text("blueprint:\n  name: Claimed\n", encoding="utf-8")
    assert (
        await coordinator._has_unavailable_consumers_for_path(
            rel, previously_known_consumers=["automation.x"]
        )
        is True
    )
    # Even with no known consumers, the unresolved claim keeps it pending.
    assert (
        await coordinator._has_unavailable_consumers_for_path(rel, previously_known_consumers=[])
        is True
    )
    claim.unlink()

    # Mid-transaction absence is not a confirmed deletion either.
    coordinator._inflight_counts[os.path.realpath(root / "automation" / "bp.yaml")] = 1
    try:
        assert (
            await coordinator._has_unavailable_consumers_for_path(
                rel, previously_known_consumers=["automation.x"]
            )
            is True
        )
    finally:
        coordinator._inflight_counts.clear()

    # An unconfirmable claim scan also fails closed.
    with patch.object(BlueprintFileStore, "_find_orphaned_claims", side_effect=OSError("denied")):
        assert (
            coordinator._path_absent_without_unresolved_claim(str(root / "automation" / "bp.yaml"))
            is False
        )


@pytest.mark.asyncio
async def test_finalize_install_rejects_externally_edited_file(coordinator, tmp_path):
    """An edit after worker verification is not announced as this revision."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Edited\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    info: dict[str, object] = {
        "relative_path": "automation/bp.yaml",
        "domain": FunctionalDomain.AUTOMATION,
        "source_url": "https://example.com/bp.yaml",
    }
    coordinator.data = {path: info}
    prepared = PreparedBlueprintInstall(
        real_path=os.path.realpath(path),
        parsed=None,
        blueprint_block={"name": "New"},
        functional_domain=str(FunctionalDomain.AUTOMATION),
        current=dict(info),
        name="New",
        source_url="https://example.com/bp.yaml",
        relative_path="automation/bp.yaml",
        content="blueprint:\n  name: New\n  domain: automation\n",
    )
    from custom_components.blueprints_updater.file_store import FileTransactionResult

    file_result = FileTransactionResult(
        content_hash=hashlib.sha256(prepared.content.encode("utf-8")).hexdigest(),
        backups_count=0,
    )
    coordinator.hass.bus.async_fire = MagicMock()

    with pytest.raises(HomeAssistantError, match="changed before install finalization"):
        await coordinator._async_finalize_blueprint_install(path, prepared, file_result)

    coordinator.hass.bus.async_fire.assert_not_called()

    # A missing active file (hash None) is a mismatch, never a success.
    bp_file.unlink()
    with pytest.raises(HomeAssistantError, match="changed before install finalization"):
        await coordinator._async_finalize_blueprint_install(path, prepared, file_result)

    coordinator.hass.bus.async_fire.assert_not_called()
    assert info.get("local_file_hash") is None
    assert coordinator._durable_payload is None


@pytest.mark.asyncio
async def test_finalize_install_rechecks_hash_after_save_lock(coordinator, tmp_path):
    """An edit while waiting for the save lock is never finalized as success."""
    bp_file = tmp_path / "bp.yaml"
    content = "blueprint:\n  name: New\n  domain: automation\n"
    bp_file.write_text(content, encoding="utf-8")
    path = str(bp_file)
    info: dict[str, object] = {
        "relative_path": "automation/bp.yaml",
        "domain": FunctionalDomain.AUTOMATION,
        "source_url": "https://example.com/bp.yaml",
    }
    coordinator.data = {path: info}
    prepared = PreparedBlueprintInstall(
        real_path=os.path.realpath(path),
        parsed=None,
        blueprint_block={"name": "New"},
        functional_domain=str(FunctionalDomain.AUTOMATION),
        current=dict(info),
        name="New",
        source_url="https://example.com/bp.yaml",
        relative_path="automation/bp.yaml",
        content=content,
    )
    from custom_components.blueprints_updater.file_store import FileTransactionResult

    file_result = FileTransactionResult(
        content_hash=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        backups_count=0,
    )
    coordinator.hass.bus.async_fire = MagicMock()
    real_hash = BlueprintFileStore.hash_file_if_regular
    pre_lock_hashed = threading.Event()

    def signaling_hash(file_path):
        """Signal once the pre-lock hash has run."""
        result = real_hash(file_path)
        pre_lock_hashed.set()
        return result

    task = None
    with patch.object(BlueprintFileStore, "hash_file_if_regular", staticmethod(signaling_hash)):
        try:
            async with coordinator._save_lock:
                task = asyncio.create_task(
                    coordinator._async_finalize_blueprint_install(path, prepared, file_result)
                )
                assert await asyncio.to_thread(pre_lock_hashed.wait, 10)
                for _ in range(10):
                    await asyncio.sleep(0)
                # Edit lands while the finalizer waits for the save lock.
                bp_file.write_text(
                    "blueprint:\n  name: Edited\n  domain: automation\n", encoding="utf-8"
                )
            with pytest.raises(HomeAssistantError, match="changed while finalizing"):
                await asyncio.wait_for(task, timeout=10)
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    coordinator.hass.bus.async_fire.assert_not_called()
    assert info.get("local_file_hash") is None
    assert coordinator._durable_payload is None


@pytest.mark.asyncio
async def test_finalize_restore_rejects_missing_active_file(coordinator, tmp_path):
    """A missing active file is not announced as the restored revision."""
    from custom_components.blueprints_updater.coordinator import PreparedBlueprintRestore
    from custom_components.blueprints_updater.file_store import FileRevisionPrecondition

    bp_file = tmp_path / "bp.yaml"
    path = str(bp_file)
    coordinator.data = {
        path: {
            "relative_path": "automation/bp.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": "old-hash",
        }
    }
    prepared = PreparedBlueprintRestore(
        real_path=os.path.realpath(path),
        content="blueprint:\n  name: Restored\n  domain: automation\n",
        domain=str(FunctionalDomain.AUTOMATION),
        tracked_source_url="https://example.com/bp.yaml",
        precondition=FileRevisionPrecondition.existing("0" * 64),
    )

    with pytest.raises(HomeAssistantError, match="changed before restore finalization"):
        await coordinator._async_finalize_blueprint_restore(path, prepared, 0)

    assert coordinator.data[path]["local_file_hash"] == "old-hash"


@pytest.mark.asyncio
async def test_merge_baseline_marks_only_registered_consumers(coordinator):
    """Baseline capture records registry backing for later prune decisions."""
    from custom_components.blueprints_updater.coordinator import _PendingReload

    domain = str(FunctionalDomain.AUTOMATION)
    rel = "automation/a.yaml"
    coordinator._pending_reloads[domain] = _PendingReload(frozenset({rel}), 1, frozenset({rel}))
    registry = SimpleNamespace(
        async_get=lambda eid: SimpleNamespace() if eid == "automation.registered" else None
    )
    with patch(
        "custom_components.blueprints_updater.coordinator.er.async_get", return_value=registry
    ):
        await coordinator._async_merge_reload_consumer_baseline(
            domain, {rel: ["automation.registered", "automation.plain"]}
        )

    pending = coordinator._pending_reloads[domain]
    assert pending.consumer_ids == {rel: frozenset({"automation.registered", "automation.plain"})}
    assert pending.registered_consumer_ids == {rel: frozenset({"automation.registered"})}
    durable = coordinator._durable_payload
    assert isinstance(durable, dict)
    details = durable["pending_reload_details"][domain]
    assert details["registered_consumers"] == {rel: ["automation.registered"]}


@pytest.mark.asyncio
async def test_auto_update_retry_superseded_during_finalize_sends_no_notification(
    coordinator, tmp_path
):
    """A newer install landing inside finalize suppresses notify and stamps."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: Old\n  domain: automation\n", encoding="utf-8")
    path = str(bp_file)
    rel = "automation/bp.yaml"
    info: dict[str, object] = {
        "name": "Old",
        "domain": FunctionalDomain.AUTOMATION,
        "relative_path": rel,
        "source_url": "https://example.com/bp.yaml",
        "local_file_hash": "old-hash",
        "remote_hash": "original-remote-hash",
        "updatable": True,
    }
    coordinator.data = {path: info}
    prepared = PreparedBlueprintInstall(
        real_path=os.path.realpath(path),
        parsed=None,
        blueprint_block={"name": "Old"},
        functional_domain=str(FunctionalDomain.AUTOMATION),
        current=dict(info),
        name="Old",
        source_url="https://example.com/bp.yaml",
        relative_path=rel,
        content="blueprint:\n  name: New\n  domain: automation\n",
    )
    bp_file.write_text(prepared.content, encoding="utf-8")
    committed_hash = BlueprintFileStore._hash_file(path)
    newer: dict[str, object] = {**info, "remote_hash": "newer-remote-hash"}

    def committed_verified(*_args, **kwargs):
        """Mark a verified commit, then fail finalization like the worker."""
        progress = kwargs["install_progress"]
        progress.committed = True
        progress.file_result = SimpleNamespace(content_hash=committed_hash)
        progress.prepared = prepared
        progress.revision = coordinator._bump_file_revision(os.path.realpath(path))
        raise HomeAssistantError("Failed to save blueprint metadata: disk full")

    async def supersede_during_finalize(*_args, **_kwargs):
        """Land a newer install while this attempt finalizes."""
        coordinator._bump_file_revision(os.path.realpath(path))
        coordinator.data[path] = newer
        coordinator._staged_sources[rel] = {"source_url": "https://newer.example/bp.yaml"}

    coordinator.async_install_blueprint = AsyncMock(side_effect=committed_verified)
    coordinator._async_finalize_blueprint_install = AsyncMock(side_effect=supersede_during_finalize)
    coordinator._staged_sources = {
        rel: {"finalize_on_match": True, "local_file_hash": committed_hash}
    }
    results_to_notify: list[str] = []
    updated_domains: set[str] = set()

    handled = await coordinator._handle_auto_update_step(
        path,
        info,
        "blueprint:\n  name: New\n  domain: automation\n",
        [],
        results_to_notify,
        updated_domains,
        remote_hash="candidate-remote-hash",
        new_etag="new-etag",
        source_url="https://example.com/bp.yaml",
    )

    assert handled is True
    coordinator._async_finalize_blueprint_install.assert_awaited_once()
    assert coordinator.data[path] is newer
    assert newer["remote_hash"] == "newer-remote-hash"
    assert "auto_update_last_error" not in newer
    assert results_to_notify == []
    assert updated_domains == set()


@pytest.mark.asyncio
async def test_publish_verified_drift_distinguishes_marker_recovery_paths(coordinator, tmp_path):
    """Same-source drift keeps intent; third-source drift discards it durably."""
    loop = asyncio.get_running_loop()

    async def _publish_with_drift(drift_text: str) -> tuple[str, str]:
        """Publish while replacing the file at the second verification hash."""
        path, file_hash = _publish_setup(coordinator, tmp_path)
        coordinator._staged_sources = {
            "automation/bp.yaml": {
                "source_url": "https://new.example/bp.yaml",
                "local_file_hash": file_hash,
            }
        }
        hash_calls = 0
        entered_verify = asyncio.Event()
        release_verify = asyncio.Event()

        async def _executor(target, *args, **kwargs):
            """Run jobs for real; pause the second hash (post-candidate)."""
            nonlocal hash_calls
            is_hash = getattr(target, "__name__", "") == "hash_file_if_regular"
            if is_hash:
                hash_calls += 1
                if hash_calls == 2:
                    entered_verify.set()
                    await release_verify.wait()
            return await loop.run_in_executor(None, lambda: target(*args, **kwargs))

        coordinator.hass.async_add_executor_job = _executor
        task = asyncio.create_task(
            coordinator.async_publish_verified_blueprint_install(
                path, "automation/bp.yaml", "https://new.example/bp.yaml", file_hash
            )
        )
        try:
            await asyncio.wait_for(entered_verify.wait(), timeout=10)
            Path(path).write_text(drift_text, encoding="utf-8")
        finally:
            release_verify.set()
        with pytest.raises(FileRevisionMismatchError):
            await asyncio.wait_for(task, timeout=10)
        return path, file_hash

    # Body drift under the same source: rollback preserves the intent.
    await _publish_with_drift(
        "blueprint:\n  name: Drifted\n  source_url: https://new.example/bp.yaml\n"
    )
    assert coordinator._staged_sources["automation/bp.yaml"]["source_url"] == (
        "https://new.example/bp.yaml"
    )
    durable = coordinator._durable_payload
    assert isinstance(durable, dict)
    assert durable[STORAGE_KEY_STAGED_METADATA]["automation/bp.yaml"]["source_url"] == (
        "https://new.example/bp.yaml"
    )
    assert coordinator._persisted_metadata["automation/bp.yaml"]["source_url"] == (
        "https://old.example/bp.yaml"
    )

    # Third-source drift: publication rejects, then discard removes intent.
    path, _hash = await _publish_with_drift(
        "blueprint:\n  name: Third\n  source_url: https://third.example/bp.yaml\n"
    )
    revision = coordinator._file_revisions.get(os.path.realpath(path), 0)
    await coordinator.async_discard_rejected_staged_source(
        path, "automation/bp.yaml", "https://new.example/bp.yaml", revision
    )
    assert "automation/bp.yaml" not in coordinator._staged_sources
    durable = coordinator._durable_payload
    assert isinstance(durable, dict)
    assert "automation/bp.yaml" not in durable.get(STORAGE_KEY_STAGED_METADATA, {})


@pytest.mark.asyncio
async def test_publish_first_save_failure_compensates_on_disk(coordinator, tmp_path):
    """A first-save failure after landing compensates to the old source."""
    path, file_hash = _publish_setup(coordinator, tmp_path)
    landed = None
    landed_before_failure = None

    async def _save(payload):
        """Record as landed, then raise on the first (candidate) write."""
        nonlocal landed, landed_before_failure
        landed = copy.deepcopy(payload)
        if landed_before_failure is None:
            landed_before_failure = landed
            raise RuntimeError("failed after rename")

    coordinator._store.async_save = AsyncMock(side_effect=_save)
    async with coordinator._file_store.transaction(os.path.realpath(path)):
        with pytest.raises(HomeAssistantError, match="Failed to save blueprint metadata"):
            await coordinator._async_publish_source_locked(
                path, "automation/bp.yaml", "https://new.example/bp.yaml", file_hash
            )

    # Candidate landed first, then the compensating write restored the
    # confirmed association durably; no success was announced.
    assert coordinator._store.async_save.await_count == 2
    assert landed_before_failure is not None
    assert landed_before_failure["metadata"]["automation/bp.yaml"]["source_url"] == (
        "https://new.example/bp.yaml"
    )
    assert landed is not None
    compensated = landed["metadata"]
    assert compensated["automation/bp.yaml"]["source_url"] == "https://old.example/bp.yaml"
    assert coordinator.data[path]["source_url"] == "https://old.example/bp.yaml"
    assert coordinator._persisted_metadata["automation/bp.yaml"]["source_url"] == (
        "https://old.example/bp.yaml"
    )


@pytest.mark.asyncio
async def test_publish_unconfirmed_compensation_reinstates_publishing_marker(coordinator, tmp_path):
    """When compensation cannot confirm, the publishing marker is reinstated."""
    path, file_hash = _publish_setup(coordinator, tmp_path)
    coordinator._store.async_save = AsyncMock(side_effect=RuntimeError("disk full"))

    async with coordinator._file_store.transaction(os.path.realpath(path)):
        with pytest.raises(HomeAssistantError, match="Failed to save blueprint metadata"):
            await coordinator._async_publish_source_locked(
                path, "automation/bp.yaml", "https://new.example/bp.yaml", file_hash
            )

    marker = coordinator._staged_sources["automation/bp.yaml"]
    assert marker["publishing"] is True
    assert marker["source_url"] == "https://new.example/bp.yaml"
    assert marker["previous_source_url"] == "https://old.example/bp.yaml"
    assert coordinator.data[path]["source_url"] == "https://old.example/bp.yaml"


@pytest.mark.asyncio
async def test_domain_wide_pending_paths_include_filter_hidden_baseline(coordinator, tmp_path):
    """Domain-wide recovery covers durable rows a scan filter hides."""
    from custom_components.blueprints_updater.coordinator import _PendingReload

    domain = str(FunctionalDomain.AUTOMATION)
    coordinator._pending_reloads[domain] = _PendingReload(
        None,
        1,
        frozenset({"automation/explicit.yaml"}),
        consumer_ids={"automation/pruned.yaml": frozenset({"automation.saved"})},
    )
    coordinator.data = {
        "/config/blueprints/automation/visible.yaml": {
            "domain": FunctionalDomain.AUTOMATION,
            "relative_path": "automation/visible.yaml",
        }
    }
    coordinator._load_baseline_metadata = {
        "automation/hidden.yaml": {"source_url": "https://example.com/h.yaml"},
        "script/hidden.yaml": {"source_url": "https://example.com/s.yaml"},
    }
    assert coordinator._pending_reload_relative_paths(domain) == {
        "automation/explicit.yaml",
        "automation/visible.yaml",
        "automation/hidden.yaml",
        "automation/pruned.yaml",
    }
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    directory = tmp_path / "blueprints" / domain
    directory.mkdir(parents=True)
    claim = directory / ".hidden.yaml.deadbeef.delete"
    claim.write_bytes(b"claimed")
    with patch.object(os, "scandir", wraps=os.scandir) as scan:
        assert await coordinator._async_pending_reload_has_claims(domain)
        scan.assert_called_once_with(str(directory))
        claim.unlink()
        assert not await coordinator._async_pending_reload_has_claims(domain)

    # Path-specific scope is unchanged.
    coordinator._pending_reloads[domain] = _PendingReload(
        frozenset({"automation/only.yaml"}), 2, frozenset()
    )
    assert coordinator._pending_reload_relative_paths(domain) == {"automation/only.yaml"}


@pytest.mark.asyncio
async def test_shutdown_during_prune_and_initialize_publishes_nothing(coordinator):
    """Shutdown landing mid-prune/initialize blocks prune, merge, and publish."""
    coordinator.data = {"/config/blueprints/automation/bp.yaml": {"name": "Old"}}
    coordinator._persisted_metadata = {
        "automation/bp.yaml": {"source_url": "https://example.com/bp.yaml"}
    }
    coordinator._store.async_save = AsyncMock()
    coordinator.scan_blueprints = MagicMock(return_value={})

    def _flip_shutdown(*_args, **_kwargs):
        """Flip shutdown during the executor filter, reporting nothing valid."""
        coordinator._shutdown_requested = True
        return {}

    coordinator._filter_existing_metadata = MagicMock(side_effect=_flip_shutdown)
    generation_before = coordinator._refresh_generation
    result = await coordinator._async_update_data()

    assert result == coordinator.data
    assert coordinator._refresh_generation == generation_before
    # Prune applied nothing and scheduled no background save.
    assert "automation/bp.yaml" in coordinator._persisted_metadata
    coordinator._store.async_save.assert_not_awaited()

    # Shutdown landing during the second (in-lock) filter also stops prune.
    coordinator._shutdown_requested = False
    coordinator._persisted_metadata = {
        "automation/bp.yaml": {"source_url": "https://example.com/bp.yaml"}
    }
    coordinator._store.async_save = AsyncMock()
    filter_calls = {"count": 0}

    def _flip_on_second(*_args, **_kwargs):
        """Pass the first filter; flip shutdown during the second."""
        filter_calls["count"] += 1
        if filter_calls["count"] == 2:
            coordinator._shutdown_requested = True
        return {}

    coordinator._filter_existing_metadata = MagicMock(side_effect=_flip_on_second)
    result_mid = await coordinator._async_update_data()
    assert result_mid == coordinator.data
    assert "automation/bp.yaml" in coordinator._persisted_metadata
    coordinator._store.async_save.assert_not_awaited()

    coordinator._shutdown_requested = False
    coordinator._async_initialize_results = AsyncMock(
        side_effect=lambda _blueprints: (
            setattr(coordinator, "_shutdown_requested", True),
            {},
        )[1]
    )
    result2 = await coordinator._async_update_data()
    assert result2 == coordinator.data
    assert coordinator._refresh_generation == generation_before


@pytest.mark.asyncio
async def test_restore_finalizer_save_failure_keeps_rows_detached(coordinator, tmp_path):
    """A failed restore finalizer save leaves live/persisted rows confirmed."""
    from custom_components.blueprints_updater.coordinator import PreparedBlueprintRestore
    from custom_components.blueprints_updater.file_store import FileRevisionPrecondition

    content = "blueprint:\n  name: Restored\n  domain: automation\n"
    bp_file = tmp_path / "blueprints" / "automation" / "bp.yaml"
    bp_file.parent.mkdir(parents=True)
    bp_file.write_text(content, encoding="utf-8")
    path = str(bp_file)
    rel = "automation/bp.yaml"
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator.data = {
        path: {
            "relative_path": rel,
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": "old-hash",
            "etag": "old-etag",
        }
    }
    coordinator._persisted_metadata = {
        rel: {"source_url": "https://example.com/bp.yaml", "local_file_hash": "old-hash"}
    }
    coordinator._staged_sources = {rel: {"finalize_on_match": True}}
    coordinator._store.async_save = AsyncMock(side_effect=RuntimeError("disk full"))
    prepared = PreparedBlueprintRestore(
        real_path=os.path.realpath(path),
        content=content,
        domain=str(FunctionalDomain.AUTOMATION),
        tracked_source_url="https://example.com/bp.yaml",
        precondition=FileRevisionPrecondition.existing("0" * 64),
    )

    with pytest.raises(HomeAssistantError, match="Failed to save blueprint metadata"):
        await coordinator._async_finalize_blueprint_restore(path, prepared, 0)

    assert coordinator.data[path]["local_file_hash"] == "old-hash"
    assert coordinator.data[path]["etag"] == "old-etag"
    assert coordinator._persisted_metadata[rel]["local_file_hash"] == "old-hash"
    assert rel in coordinator._staged_sources


@pytest.mark.asyncio
async def test_publish_post_save_edit_rolls_back_without_notice(coordinator, tmp_path):
    """An edit during the confirming save rolls back; no success is announced."""
    from custom_components.blueprints_updater.exceptions import FileRevisionMismatchError

    path, file_hash = _publish_setup(coordinator, tmp_path)
    bp_file = tmp_path / "bp.yaml"
    real_save = coordinator._store.async_save
    saves = {"count": 0}

    async def _save_and_edit(payload):
        """Confirm the save, then land an external edit (second save)."""
        saves["count"] += 1
        await real_save(payload)
        if saves["count"] == 2:
            bp_file.write_text(
                "blueprint:\n  name: Edited\n  source_url: https://new.example/bp.yaml\n",
                encoding="utf-8",
            )

    coordinator._store.async_save = _save_and_edit
    coordinator.async_set_updated_data = MagicMock()
    async with coordinator._file_store.transaction(os.path.realpath(path)):
        with pytest.raises(FileRevisionMismatchError):
            await coordinator._async_publish_source_locked(
                path, "automation/bp.yaml", "https://new.example/bp.yaml", file_hash
            )

    coordinator.async_set_updated_data.assert_not_called()
    assert coordinator.data[path]["source_url"] == "https://old.example/bp.yaml"
    assert coordinator._persisted_metadata["automation/bp.yaml"]["source_url"] == (
        "https://old.example/bp.yaml"
    )
    assert bp_file.read_text(encoding="utf-8").startswith("blueprint:\n  name: Edited")


@pytest.mark.asyncio
async def test_install_finalizer_post_save_edit_keeps_rows_and_marker(coordinator, tmp_path):
    """A post-save edit in install finalization keeps rows/marker detached."""
    bp_file = tmp_path / "blueprints" / "automation" / "bp.yaml"
    bp_file.parent.mkdir(parents=True)
    original = "blueprint:\n  name: New\n  domain: automation\n"
    bp_file.write_text(original, encoding="utf-8")
    path = str(bp_file)
    rel = "automation/bp.yaml"
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator.data = {
        path: {
            "relative_path": rel,
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": "https://old.example/bp.yaml",
        }
    }
    coordinator._persisted_metadata = {rel: {"source_url": "https://old.example/bp.yaml"}}
    coordinator._staged_sources = {rel: {"source_url": "https://new.example/bp.yaml"}}
    real_save = coordinator._store.async_save

    async def _save_and_edit(_payload):
        """Land the write, then edit the active file before re-verification."""
        await real_save(_payload)
        bp_file.write_text("blueprint:\n  name: Edited\n  domain: automation\n", encoding="utf-8")

    coordinator._store.async_save = _save_and_edit
    metadata: dict[str, object] = {
        "name": "New",
        "domain": str(FunctionalDomain.AUTOMATION),
        "relative_path": rel,
        "source_url": "https://new.example/bp.yaml",
        "local_hash": "lh",
        "local_file_hash": BlueprintFileStore._hash_file(path),
    }
    with pytest.raises(HomeAssistantError, match="changed while finalizing"):
        await coordinator._async_store_installed_blueprint_metadata(
            path,
            {"name": "New"},
            metadata,
            persist=True,
            expected_active_hash=str(metadata["local_file_hash"]),
            active_path=os.path.realpath(path),
        )

    # Live row still shows the confirmed source; the marker is restored.
    assert coordinator.data[path]["source_url"] == "https://old.example/bp.yaml"
    assert rel in coordinator._staged_sources
    durable = coordinator._durable_payload
    assert isinstance(durable, dict)
    assert durable["metadata"][rel]["source_url"] == "https://old.example/bp.yaml"
    assert (
        durable[STORAGE_KEY_STAGED_METADATA][rel]["local_file_hash"] == metadata["local_file_hash"]
    )

    # persist=False applies the candidate directly.
    coordinator._store.async_save = AsyncMock()
    await coordinator._async_store_installed_blueprint_metadata(
        path, {"name": "New"}, metadata, persist=False
    )
    assert coordinator.data[path]["source_url"] == "https://new.example/bp.yaml"


@pytest.mark.asyncio
async def test_restore_finalizer_post_save_edit_keeps_rows_and_marker(coordinator, tmp_path):
    """A post-save edit in restore finalization keeps rows/marker detached."""
    from custom_components.blueprints_updater.coordinator import PreparedBlueprintRestore
    from custom_components.blueprints_updater.file_store import FileRevisionPrecondition

    content = "blueprint:\n  name: Restored\n  domain: automation\n"
    bp_file = tmp_path / "blueprints" / "automation" / "bp.yaml"
    bp_file.parent.mkdir(parents=True)
    bp_file.write_text(content, encoding="utf-8")
    path = str(bp_file)
    rel = "automation/bp.yaml"
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator.data = {
        path: {
            "relative_path": rel,
            "domain": FunctionalDomain.AUTOMATION,
            "local_file_hash": "old-hash",
            "etag": "old-etag",
        }
    }
    coordinator._persisted_metadata = {
        rel: {"source_url": "https://example.com/bp.yaml", "local_file_hash": "old-hash"}
    }
    coordinator._staged_sources = {rel: {"finalize_on_match": True}}
    real_save = coordinator._store.async_save

    async def _save_and_edit(_payload):
        """Land the write, then edit the active file before re-verification."""
        await real_save(_payload)
        bp_file.write_text("blueprint:\n  name: Edited\n  domain: automation\n", encoding="utf-8")

    coordinator._store.async_save = _save_and_edit
    prepared = PreparedBlueprintRestore(
        real_path=os.path.realpath(path),
        content=content,
        domain=str(FunctionalDomain.AUTOMATION),
        tracked_source_url="https://example.com/bp.yaml",
        precondition=FileRevisionPrecondition.existing("0" * 64),
    )
    with pytest.raises(HomeAssistantError, match="changed while finalizing"):
        await coordinator._async_finalize_blueprint_restore(path, prepared, 0)

    assert coordinator.data[path]["local_file_hash"] == "old-hash"
    assert coordinator.data[path]["etag"] == "old-etag"
    assert rel in coordinator._staged_sources
    durable = coordinator._durable_payload
    assert isinstance(durable, dict)
    assert durable["metadata"][rel]["local_file_hash"] == "old-hash"
    assert durable[STORAGE_KEY_STAGED_METADATA][rel]["finalize_on_match"] is True
