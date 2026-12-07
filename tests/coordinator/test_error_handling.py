"""Tests for coordinator error handling and edge cases."""

import os
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.blueprints_updater.const import (
    FunctionalDomain,
)
from custom_components.blueprints_updater.ha_compat import httpx

from .utils import merge_previous_rows


@pytest.mark.asyncio
async def test_metadata_persistence_failures(coordinator, mock_makedirs):
    """Test failures during metadata persistence."""
    coordinator.setup_complete = True
    coordinator.data = {"p1": {"relative_path": "a.yaml", "etag": "e"}}
    # Simulate the load-time baseline async_setup would have captured.
    coordinator._load_baseline_metadata = {}

    mock_store = AsyncMock()
    coordinator._store = mock_store

    with (
        patch(
            "custom_components.blueprints_updater.coordinator.os.path.isfile", return_value=False
        ),
        patch(
            "custom_components.blueprints_updater.coordinator.get_blueprint_relative_path",
            return_value=None,
        ),
    ):
        await coordinator._async_save_metadata()
        mock_store.async_save.assert_not_called()

    mock_store.async_save = AsyncMock(side_effect=Exception("Disk full"))
    with (
        patch("custom_components.blueprints_updater.coordinator.os.path.isfile", return_value=True),
        patch(
            "custom_components.blueprints_updater.coordinator.get_blueprint_relative_path",
            side_effect=lambda hass, path: os.path.basename(path) if os.path.isfile(path) else None,
        ),
        patch("custom_components.blueprints_updater.coordinator._LOGGER.exception") as mock_error,
    ):
        await coordinator._async_save_metadata(force=True)
        assert any(
            "Failed to save metadata to storage" in str(call) for call in mock_error.call_args_list
        )


@pytest.mark.asyncio
async def test_background_refresh_error_scenarios(coordinator, mock_makedirs):
    """Test background refresh resilience to errors."""
    blueprints = {"path1": {"source_url": "url1", "relative_path": "a.yaml"}}

    coordinator._async_update_blueprint_in_place = AsyncMock(
        side_effect=RuntimeError("Worker Boom")
    )

    with patch("custom_components.blueprints_updater.coordinator._LOGGER.exception") as mock_exc:
        await coordinator._async_background_refresh(blueprints)
        assert any(
            "Error in background worker for %s" in str(call) for call in mock_exc.call_args_list
        )


@pytest.mark.asyncio
async def test_blueprint_installation_security_and_errors(coordinator, tmp_path):
    """Test security checks and error handling during installation."""
    path = "/config/blueprints/automation/test.yaml"

    with (
        patch.object(coordinator, "_is_safe_path", return_value=False),
        pytest.raises(HomeAssistantError, match="Security violation"),
    ):
        await coordinator.async_install_blueprint(path, "content")

    coordinator.config_entry.options = {"max_backups": 1}
    safe_path = tmp_path / "test.yaml"
    safe_path.write_text("original", encoding="utf-8")
    with (
        patch.object(coordinator, "_is_safe_path", return_value=True),
        patch(
            "custom_components.blueprints_updater.file_store.shutil.copy2",
            side_effect=OSError("Permission denied"),
        ),
        pytest.raises(HomeAssistantError, match="Permission denied"),
    ):
        await coordinator.async_install_blueprint(str(safe_path), "content", backup=True)

    assert safe_path.read_text(encoding="utf-8") == "original"


@pytest.mark.asyncio
async def test_async_fetch_content_failures(coordinator, mock_makedirs):
    """Test failures during remote content fetching."""
    mock_session = MagicMock()
    mock_request = MagicMock()
    mock_session.get = AsyncMock(
        side_effect=httpx.RequestError("Network Down", request=mock_request)
    )

    with (
        patch("custom_components.blueprints_updater.coordinator._LOGGER.debug"),
        pytest.raises(httpx.RequestError),
    ):
        await coordinator._async_fetch_content(mock_session, "https://url", "etag")


@pytest.mark.asyncio
async def test_notification_handling(coordinator, mock_makedirs):
    """Test persistent notification creation."""
    coordinator.hass.services.async_call = AsyncMock()
    coordinator.async_translate = AsyncMock(return_value="translated")

    await coordinator._async_handle_notifications(["BP1", "BP2"], {FunctionalDomain.AUTOMATION})
    coordinator.hass.services.async_call.assert_any_call("persistent_notification", "create", ANY)


@pytest.mark.asyncio
async def test_invalidate_metadata(coordinator, mock_makedirs):
    """The source-change merge clears the old validator before the next fetch."""
    path = "automation/test.yaml"
    old_url = "https://old.example/blueprint.yaml"
    new_url = "https://new.example/blueprint.yaml"
    validators = {"etag": "e", "last_modified": "Wed, 01 Jul 2026 12:00:00 GMT"}
    coordinator._persisted_metadata = {path: {**validators, "remote_hash": "old-hash"}}
    prev = {**validators, "relative_path": path, "remote_hash": "old-hash", "source_url": old_url}
    coordinator.data = {path: prev}
    returned = []
    invalidate = coordinator._invalidate_blueprint_metadata

    def record_result(*args):
        """Capture the invalidated row that the scan merges."""
        row = invalidate(*args)
        returned.append(row)
        return row

    results: dict[str, dict[str, object]] = {
        path: {"relative_path": path, "source_url": new_url, "local_hash": "local"}
    }
    with patch.object(coordinator, "_invalidate_blueprint_metadata", side_effect=record_result):
        merge_previous_rows(coordinator, results)
    coordinator.data = results
    assert returned[0]["etag"] is None
    assert coordinator.data[path]["etag"] is None
    await coordinator._async_save_metadata(force=True, skip_filter=True)
    assert coordinator._persisted_metadata[path]["source_url"] == new_url
    assert coordinator._persisted_metadata[path]["etag"] is None
    assert coordinator._persisted_metadata[path]["last_modified"] is None
    durable = coordinator._durable_payload
    assert durable is not None
    metadata = durable["metadata"]
    assert isinstance(metadata, dict)
    assert metadata[path]["last_modified"] is None
    fetch = AsyncMock(return_value=(None, None, None))
    session = MagicMock()
    with patch.object(coordinator, "_async_fetch_content", fetch):
        await coordinator._async_update_blueprint_in_place(session, path, results[path], [], set())
    fetch.assert_awaited_once_with(session, new_url, etag=None, last_modified=None, force=False)


@pytest.mark.asyncio
async def test_prune_stale_metadata_exception(coordinator, mock_makedirs):
    """Test _async_prune_stale_metadata handles path errors."""
    with patch(
        "custom_components.blueprints_updater.coordinator.get_blueprint_relative_path",
        side_effect=ValueError("Bad path"),
    ):
        await coordinator._async_prune_stale_metadata({"/some/path"})


@pytest.mark.asyncio
async def test_async_update_data_scan_failure(coordinator, mock_makedirs):
    """Test _async_update_data handles scanning failures gracefully."""
    with (
        patch.object(coordinator, "scan_blueprints", side_effect=Exception("Scan Crash")),
        patch("custom_components.blueprints_updater.coordinator._LOGGER.exception") as mock_error,
    ):
        with pytest.raises(HomeAssistantError, match="Blueprint scan failed: Scan Crash"):
            await coordinator._async_update_data()
        assert any("Blueprint scan failed" in str(call) for call in mock_error.call_args_list)
