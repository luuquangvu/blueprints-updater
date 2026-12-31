"""Tests for coordinator storage, persistence, and metadata pruning."""

import asyncio
import copy
import hashlib
import os
from collections.abc import Callable
from types import MappingProxyType, SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store as HAStore
from homeassistant.util.file import WriteError

from custom_components.blueprints_updater.const import (
    CURRENT_HASH_ALGORITHM_VERSION,
    STORAGE_KEY_HASH_ALGORITHM_VERSION,
    STORAGE_KEY_PENDING_RELOAD_DETAILS,
    FilterMode,
    FunctionalDomain,
)
from custom_components.blueprints_updater.coordinator import (
    BlueprintScanContext,
    BlueprintUpdateCoordinator,
    Store,
    _await_owned_shielded,
    _await_owned_task,
)
from custom_components.blueprints_updater.exceptions import FileRevisionMismatchError


@pytest.mark.parametrize("unconfirmed", [False, True])
async def test_strict_pin_does_not_publish_failed_save(coordinator, tmp_path, unconfirmed):
    """A failed strict pin leaves the original row and the durable metadata unpinned."""
    relative = "automation/bp.yaml"
    path = str(tmp_path / "bp.yaml")
    coordinator.data = {path: {"relative_path": relative, "updatable": True}}

    async def save(_payload):
        """Only the first write fails; rollback and retry are confirmed."""
        first = coordinator._store.async_save.await_count == 1
        if first:
            assert coordinator.data[path] == {"relative_path": relative, "updatable": True}
            assert coordinator._current_pin_snapshot(relative)["pinned"] is None
            if not unconfirmed:
                raise OSError("disk full")
        coordinator._store.last_write_succeeded = not first

    coordinator._store.async_save.side_effect = save

    with pytest.raises(HomeAssistantError, match="not confirmed" if unconfirmed else "disk full"):
        await coordinator.async_pin_blueprint(relative, path, "manual", raise_errors=True)
    assert coordinator.data[path] == {"relative_path": relative, "updatable": True}
    assert coordinator._current_pin_snapshot(relative)["pinned"] is None

    assert coordinator._store.async_save.await_count == 2
    assert "pinned" not in coordinator._durable_payload["metadata"].get(relative, {})
    await coordinator.async_pin_blueprint(relative, path, "manual", raise_errors=True)
    assert coordinator.data[path]["pinned"] is True
    assert coordinator._durable_payload["metadata"][relative]["pinned"] is True


async def test_strict_unpin_keeps_pin_until_save_is_confirmed(coordinator, tmp_path):
    """A failed unpin stays effective in memory until a confirmed retry."""
    relative = "automation/bp.yaml"
    path = str(tmp_path / "bp.yaml")
    pin = {"pinned": True, "pinned_reason": "manual"}
    coordinator.data = {path: {"relative_path": relative, **pin}}
    coordinator._persisted_metadata = {relative: dict(pin)}
    coordinator._store.async_save.side_effect = [OSError("disk full"), None, None]

    with pytest.raises(HomeAssistantError, match="disk full"):
        await coordinator.async_unpin_blueprint(relative, path, raise_errors=True)
    assert coordinator.data[path]["pinned"] is True
    assert pin.items() <= coordinator._persisted_metadata[relative].items()
    assert pin.items() <= coordinator._durable_payload["metadata"][relative].items()

    assert await coordinator.async_unpin_blueprint(relative, path, raise_errors=True)
    assert "pinned" not in coordinator.data[path]
    assert "pinned" not in coordinator._durable_payload["metadata"].get(relative, {})


async def test_pin_rollback_unconfirmed_forces_next_save(coordinator, tmp_path):
    """An uncertain replacement invalidates the previous save-suppression baseline."""
    relative = "automation/bp.yaml"
    path = str(tmp_path / "bp.yaml")
    coordinator.data = {path: {"relative_path": relative}}
    await coordinator._async_save_metadata(force=True, skip_filter=True)
    coordinator._store.async_save.side_effect = [OSError("sync"), OSError("rollback"), None]
    with pytest.raises(HomeAssistantError, match="rollback of pin state was not confirmed"):
        await coordinator.async_pin_blueprint(relative, path, "manual", raise_errors=True)
    await coordinator._async_save_metadata(skip_filter=True)
    assert coordinator._store.async_save.await_count == 4
    assert "pinned" not in coordinator._store.async_save.call_args.args[0]["metadata"].get(
        relative, {}
    )


@pytest.mark.asyncio
async def test_prune_preserves_hashes_only_metadata(coordinator, mock_makedirs):
    """Test that blueprints with only a hash (and no ETag) are not pruned if they exist."""
    coordinator._persisted_metadata = {"automation/hash_only.yaml": {"remote_hash": "some_hash"}}

    with (
        patch.object(coordinator, "_filter_existing_metadata", side_effect=lambda root, meta: meta),
        patch.object(coordinator, "_async_save_metadata") as mock_save,
    ):
        await coordinator._async_prune_stale_metadata(set())

    assert "automation/hash_only.yaml" in coordinator._persisted_metadata
    assert (
        coordinator._persisted_metadata["automation/hash_only.yaml"]["remote_hash"] == "some_hash"
    )
    mock_save.assert_not_called()


@pytest.mark.asyncio
async def test_async_prune_stale_metadata_triggers_save(coordinator, mock_makedirs):
    """Test that pruning stale metadata triggers a background save operation."""
    coordinator._persisted_metadata = {"automation/stale.yaml": {"remote_hash": "some_hash"}}

    with (
        patch(
            "custom_components.blueprints_updater.coordinator.os.path.isfile", return_value=False
        ),
        patch(
            "custom_components.blueprints_updater.coordinator.get_blueprint_relative_path",
            side_effect=lambda hass, path: None,
        ),
        patch.object(coordinator, "_async_save_metadata") as mock_save,
    ):
        await coordinator._async_prune_stale_metadata(set())

    assert "automation/stale.yaml" not in coordinator._persisted_metadata
    mock_save.assert_called_once_with(force=True)


def test_filter_existing_metadata_requires_real_file(coordinator, tmp_path):
    """A safe in-root lexical path is not enough to retain deleted metadata."""
    blueprint_root = tmp_path / "blueprints"
    target = blueprint_root / "automation" / "deleted.yaml"
    target.parent.mkdir(parents=True)
    target.write_text("content", encoding="utf-8")
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    metadata = {"automation/deleted.yaml": {"remote_hash": "hash"}}

    assert coordinator._filter_existing_metadata(str(blueprint_root), metadata) == metadata
    target.unlink()
    assert coordinator._filter_existing_metadata(str(blueprint_root), metadata) == {}


@pytest.mark.asyncio
async def test_save_keeps_metadata_for_staged_absent_path(coordinator, tmp_path):
    """Transient claim-window absence keeps staged entries; gone paths drop."""
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._persisted_metadata = {
        "automation/staged.yaml": {"remote_hash": "staged-hash"},
        "automation/inflight.yaml": {"remote_hash": "inflight-hash"},
        "automation/gone.yaml": {"remote_hash": "gone-hash"},
    }
    coordinator._inflight_counts[str(tmp_path / "blueprints" / "automation" / "inflight.yaml")] = 1
    coordinator._staged_sources = {
        "automation/staged.yaml": {"source_url": "https://example.com/bp.yaml"}
    }
    coordinator.data = {}
    payloads: list[dict] = []

    async def _capture_save(payload):
        """Record the payload and confirm the write like the Store shim."""
        payloads.append(copy.deepcopy(payload))
        coordinator._store.last_write_succeeded = True

    coordinator._store.async_save = _capture_save

    await coordinator._async_save_metadata_locked(force=True)

    assert set(payloads[-1]["metadata"]) == {
        "automation/staged.yaml",
        "automation/inflight.yaml",
    }
    assert coordinator._persisted_metadata == {
        "automation/staged.yaml": {"remote_hash": "staged-hash"},
        "automation/inflight.yaml": {"remote_hash": "inflight-hash"},
    }


@pytest.mark.asyncio
async def test_save_metadata_honors_cleared_in_memory_state(coordinator, mock_makedirs):
    """Test that clearing an ETag in-memory correctly results in it being removed from save."""
    path = "/config/blueprints/automation/test.yaml"
    coordinator._persisted_metadata = {
        "automation/test.yaml": {"etag": "old_etag", "remote_hash": "old_hash"}
    }

    coordinator.data = {
        path: {
            "name": "Test",
            "relative_path": "automation/test.yaml",
            "source_url": None,
            "etag": None,
            "remote_hash": None,
        }
    }

    with (
        patch.object(coordinator._store, "async_save") as mock_save,
        patch("custom_components.blueprints_updater.coordinator.os.path.isfile", return_value=True),
    ):
        await coordinator._async_save_metadata(force=True, skip_filter=True)

        mock_save.assert_called_once()
        save_data = mock_save.call_args[0][0]
        saved_metadata = save_data["metadata"]
        assert "automation/test.yaml" not in saved_metadata


@pytest.mark.asyncio
async def test_metadata_pruning(coordinator, mock_makedirs):
    """Test that stale metadata is pruned during update."""
    path_valid = "/config/blueprints/automation/valid.yaml"

    coordinator._persisted_metadata = {
        "automation/valid.yaml": {"etag": "etag1", "remote_hash": "hash1"},
        "automation/stale.yaml": {"etag": "etag2", "remote_hash": "hash2"},
    }

    blueprints = {
        path_valid: {
            "name": "Valid",
            "relative_path": "automation/valid.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": "https://url",
            "local_hash": "hash1",
        }
    }

    with (
        patch.object(coordinator, "scan_blueprints", return_value=blueprints),
        patch.object(coordinator, "_start_background_refresh"),
        patch(
            "custom_components.blueprints_updater.coordinator.get_blueprint_relative_path",
            side_effect=lambda hass, path: (
                "automation/valid.yaml"
                if "valid.yaml" in path
                else os.path.basename(path).replace("\\", "/")
            ),
        ),
    ):
        await coordinator._async_update_data()

    assert "automation/valid.yaml" in coordinator._persisted_metadata
    assert "automation/stale.yaml" not in coordinator._persisted_metadata


@pytest.mark.asyncio
async def test_async_save_metadata_empty_data(coordinator, mock_makedirs):
    """Test that saving metadata with empty data clears the store."""
    coordinator.data = {}
    coordinator.setup_complete = True
    coordinator._persisted_metadata = {"stale": {"etag": "etag", "remote_hash": "hash"}}

    coordinator._store.last_write_succeeded = True
    with (
        patch.object(coordinator, "_filter_existing_metadata", return_value={}),
        patch.object(coordinator._store, "async_save", new_callable=AsyncMock) as mock_save,
    ):
        await coordinator._async_save_metadata()

    mock_save.assert_called_once_with(
        {
            "metadata": {},
            "pending_reload_domains": [],
            "pending_reload_details": {},
            STORAGE_KEY_HASH_ALGORITHM_VERSION: CURRENT_HASH_ALGORITHM_VERSION,
        }
    )
    assert not coordinator._persisted_metadata


@pytest.mark.asyncio
async def test_prune_metadata_persistence(coordinator, mock_makedirs):
    """Test that stale metadata is pruned from memory and persisted to disk."""
    path_exist = "/config/blueprints/automation/exist.yaml"

    coordinator._persisted_metadata = {
        "automation/exist.yaml": {"etag": "e1", "remote_hash": "h1"},
        "automation/stale.yaml": {"etag": "e2", "remote_hash": "h2"},
    }
    coordinator.setup_complete = True

    coordinator.data = {
        path_exist: {"relative_path": "automation/exist.yaml", "etag": "e1", "remote_hash": "h1"}
    }

    tasks = []

    def create_background_task(coro, name=None):
        """Create test background task."""
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    with (
        patch.object(
            coordinator.hass, "async_create_background_task", side_effect=create_background_task
        ),
        patch.object(coordinator._store, "async_save", new_callable=AsyncMock) as mock_save,
        patch.object(
            coordinator,
            "_filter_existing_metadata",
            side_effect=lambda root, meta: {
                k: v for k, v in meta.items() if k == "automation/exist.yaml"
            },
        ),
    ):
        await coordinator._async_prune_stale_metadata({path_exist})

        if tasks:
            await asyncio.gather(*tasks)

    assert "automation/stale.yaml" not in coordinator._persisted_metadata
    assert "automation/exist.yaml" in coordinator._persisted_metadata
    assert mock_save.called, "async_save was not called"
    saved_data = mock_save.call_args[0][0]
    assert "automation/stale.yaml" not in saved_data["metadata"]
    assert saved_data["metadata"]["automation/exist.yaml"]["etag"] == "e1"


@pytest.mark.asyncio
async def test_cold_start_rehydration(coordinator, mock_makedirs):
    """Test that persisted hashes are used on reboot but verified later."""
    path = "/config/blueprints/automation/test.yaml"
    local_hash = "current_hash"
    coordinator.data = {}
    coordinator._persisted_metadata = {
        "automation/test.yaml": {"remote_hash": local_hash, "source_url": "https://url"}
    }
    coordinator._first_update_done = False

    blueprints = {
        path: {
            "name": "Test",
            "relative_path": "automation/test.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": "https://url",
            "local_hash": local_hash,
        }
    }

    with (
        patch.object(coordinator, "scan_blueprints", return_value=blueprints),
        patch.object(coordinator, "_start_background_refresh"),
    ):
        results = await coordinator._async_update_data()

    assert not results[path]["updatable"]
    assert results[path]["remote_hash"] == local_hash
    assert coordinator._first_update_done


@pytest.mark.asyncio
async def test_startup_defers_pending_reload_recovery(coordinator, tmp_path):
    """Pending reload recovery must not delay the first refresh."""
    bp_dir = tmp_path / "blueprints" / "automation"
    bp_dir.mkdir(parents=True)
    path = str(bp_dir / "test.yaml")
    other_path = str(bp_dir / "other.yaml")
    (bp_dir / "test.yaml").write_text(
        "blueprint:\n  name: Test\n  domain: automation\n"
        "  source_url: https://example.com/test.yaml\n",
        encoding="utf-8",
    )
    (bp_dir / "other.yaml").write_text(
        "blueprint:\n  name: Other\n  domain: automation\n"
        "  source_url: https://example.com/other.yaml\n",
        encoding="utf-8",
    )
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator._record_pending_reload_locked(FunctionalDomain.AUTOMATION)
    real_path = os.path.realpath(path)
    other_real_path = os.path.realpath(other_path)
    coordinator._file_revisions = {real_path: 7, other_real_path: 3}

    def _scan_changing_revision(*_args, **_kwargs):
        """Run the real scan, then change one revision after the snapshot."""
        scanned = BlueprintUpdateCoordinator.scan_blueprints(*_args, **_kwargs)
        coordinator._file_revisions[real_path] = 8
        return scanned

    with (
        patch.object(coordinator, "scan_blueprints", side_effect=_scan_changing_revision),
        patch.object(
            coordinator, "_async_retry_pending_reloads", new_callable=AsyncMock
        ) as retry_pending,
        patch.object(coordinator, "_start_background_refresh") as start_background,
    ):
        results = await coordinator._async_update_data()

    retry_pending.assert_not_awaited()
    start_background.assert_called_once()
    queued, generation = start_background.call_args.args
    assert set(queued) == {other_path}
    assert generation == coordinator._refresh_generation
    # The queued refresh receives the pre-scan snapshot, not the live map.
    assert start_background.call_args.kwargs["file_revisions_snapshot"] == {
        real_path: 7,
        other_real_path: 3,
    }
    assert coordinator._file_revisions[real_path] == 8
    assert results[other_path]["reload_pending"] is True


@pytest.mark.asyncio
async def test_etag_invalidation_on_mismatch(coordinator, mock_makedirs):
    """Test that ETag is invalidated when local and remote hashes mismatch on startup."""
    path = "/config/blueprints/automation/test.yaml"
    local_hash = "current_hash"
    remote_hash = "stale_hash"
    coordinator.data = {}
    coordinator._persisted_metadata = {
        "automation/test.yaml": {"remote_hash": remote_hash, "etag": "stale_etag"}
    }
    coordinator._first_update_done = False

    blueprints = {
        path: {
            "name": "Test",
            "relative_path": "automation/test.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": "https://url",
            "local_hash": local_hash,
        }
    }

    with (
        patch.object(coordinator, "scan_blueprints", return_value=blueprints),
        patch.object(coordinator, "_start_background_refresh"),
    ):
        results = await coordinator._async_update_data()

    assert results[path]["updatable"]
    assert results[path]["etag"] is None
    assert results[path]["remote_hash"] == remote_hash


@pytest.mark.asyncio
async def test_persisted_metadata_not_reused_after_first_update(coordinator, mock_makedirs):
    """Test that persisted hashes/ETags are only used for the very first update."""
    path = "/config/blueprints/automation/test.yaml"
    initial_hash = "initial_hash"
    coordinator._persisted_metadata = {
        "automation/test.yaml": {
            "remote_hash": initial_hash,
            "etag": "initial_etag",
            "last_modified": "initial_mod",
            "source_url": "https://url",
        }
    }
    coordinator._first_update_done = False

    blueprints = {
        path: {
            "name": "Test",
            "relative_path": "automation/test.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": "https://url",
            "local_hash": initial_hash,
        }
    }

    with (
        patch.object(coordinator, "scan_blueprints", return_value=blueprints),
        patch.object(coordinator, "_start_background_refresh"),
    ):
        first_results = await coordinator._async_update_data()
    coordinator.data = first_results
    assert coordinator._first_update_done

    coordinator._persisted_metadata["automation/test.yaml"] = {
        "remote_hash": "stale_hash",
        "etag": "stale_etag",
        "last_modified": "stale_mod",
    }

    with (
        patch.object(coordinator, "scan_blueprints", return_value=blueprints),
        patch.object(coordinator, "_start_background_refresh"),
    ):
        results = await coordinator._async_update_data()

    assert results[path]["remote_hash"] == initial_hash
    assert results[path]["etag"] == "initial_etag"
    assert results[path]["last_modified"] == "initial_mod"


@pytest.mark.asyncio
async def test_metadata_preservation_during_scan(coordinator, mock_makedirs):
    """Test that existing metadata is preserved during a scan until refreshed."""
    path = "/config/blueprints/automation/test.yaml"
    local_hash = "some_hash"
    coordinator.data = {
        path: {
            "local_hash": local_hash,
            "remote_hash": "remote_hash",
            "remote_content": "remote_content",
            "updatable": False,
            "invalid_remote_hash": "stale_error",
            "last_error": "failed_previously",
            "etag": "some_etag",
        }
    }

    blueprints = {
        path: {
            "name": "Test",
            "relative_path": "automation/test.yaml",
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": "https://url",
            "local_hash": local_hash,
        }
    }

    with (
        patch.object(coordinator, "scan_blueprints", return_value=blueprints),
        patch.object(coordinator, "_start_background_refresh"),
    ):
        results = await coordinator._async_update_data()

    assert results[path]["invalid_remote_hash"] == "stale_error"
    assert results[path]["last_error"] == "failed_previously"
    assert results[path]["etag"] == "some_etag"
    assert results[path]["remote_content"] == "remote_content"


@pytest.mark.asyncio
async def test_backup_max_limit(coordinator, tmp_path):
    """Test that backups exceeding max_backups are cleaned up."""
    bp_file = tmp_path / "test.yaml"
    bp_file.write_text("v0")

    coordinator.config_entry = MagicMock()
    coordinator.config_entry.options = MappingProxyType({"max_backups": 2})
    coordinator.hass.async_add_executor_job = AsyncMock(side_effect=lambda fn, *args: fn(*args))

    for i in range(1, 5):
        await coordinator.async_install_blueprint(
            str(bp_file), f"v{i}", reload_services=False, backup=True
        )

    assert bp_file.read_text() == "v4"
    assert (tmp_path / "test.yaml.bak.1").read_text() == "v3"
    assert (tmp_path / "test.yaml.bak.2").read_text() == "v2"
    assert not (tmp_path / "test.yaml.bak.3").exists()


@pytest.mark.asyncio
async def test_backup_rotation(coordinator, tmp_path):
    """Test that backups rotate correctly: .bak.1 is newest, .bak.3 is oldest."""
    bp_file = tmp_path / "test.yaml"
    bp_file.write_text("version_0")

    coordinator.config_entry = MagicMock()
    coordinator.config_entry.options = MappingProxyType({"max_backups": 3})
    coordinator.hass.async_add_executor_job = AsyncMock(side_effect=lambda fn, *args: fn(*args))

    for i in range(1, 4):
        await coordinator.async_install_blueprint(
            str(bp_file), f"version_{i}", reload_services=False, backup=True
        )

    assert bp_file.read_text() == "version_3"
    assert (tmp_path / "test.yaml.bak.1").read_text() == "version_2"
    assert (tmp_path / "test.yaml.bak.2").read_text() == "version_1"
    assert (tmp_path / "test.yaml.bak.3").read_text() == "version_0"


@pytest.mark.asyncio
async def test_async_restore_blueprint_error(hass, coordinator, tmp_path):
    """Test error handling during blueprint restoration."""
    path = str(tmp_path / "test.yaml")
    source_url = "https://example.com/test.yaml"
    valid_content = f"blueprint:\n  name: Test\n  domain: automation\n  source_url: {source_url}\n"
    (tmp_path / "test.yaml").write_text(valid_content, encoding="utf-8")
    (tmp_path / "test.yaml.bak.1").write_text(valid_content, encoding="utf-8")
    coordinator.data = {
        path: {
            "updatable": False,
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": source_url,
        }
    }

    with (
        patch(
            "custom_components.blueprints_updater.coordinator.BlueprintUpdateCoordinator._execute_restore_file",
            side_effect=Exception("Disk error"),
        ),
    ):
        result = await coordinator.async_restore_blueprint(path)

    assert result["success"] is False
    assert result["translation_key"] == "system_error"
    assert "Disk error" in result["translation_kwargs"]["error"]


@pytest.mark.asyncio
async def test_async_restore_blueprint_translates_revision_mismatch(coordinator, tmp_path):
    """A concurrent local edit produces the same actionable response as install."""
    path = tmp_path / "test.yaml"
    source_url = "https://example.com/test.yaml"
    current_content = (
        f"blueprint:\n  name: Current\n  domain: automation\n  source_url: {source_url}\n"
    )
    backup_content = current_content.replace("Current", "Backup")
    path.write_text(current_content, encoding="utf-8")
    (tmp_path / "test.yaml.bak.1").write_text(backup_content, encoding="utf-8")
    coordinator.data = {
        str(path): {
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": source_url,
        }
    }

    async def _executor_job(target, *args):
        """Edit the target after restore preparation but before commit."""
        if target is BlueprintUpdateCoordinator._execute_restore_file:
            path.write_text("concurrent local edit", encoding="utf-8")
        return target(*args)

    coordinator.hass.async_add_executor_job = AsyncMock(side_effect=_executor_job)

    result = await coordinator.async_restore_blueprint(str(path))

    assert result == {
        "success": False,
        "translation_key": "system_error",
        "translation_kwargs": {"error": "Local blueprint changed; refresh and retry the update"},
    }
    assert path.read_text(encoding="utf-8") == "concurrent local edit"


@pytest.mark.asyncio
async def test_async_restore_blueprint_translates_preparation_revision_mismatch(
    coordinator, tmp_path
):
    """A revision mismatch during preparation has the actionable restore response."""
    path = tmp_path / "test.yaml"
    path.write_text("current content", encoding="utf-8")

    with patch.object(
        coordinator._file_store,
        "capture_precondition",
        side_effect=FileRevisionMismatchError("Blueprint path became a symlink"),
    ):
        result = await coordinator.async_restore_blueprint(str(path))

    assert result == {
        "success": False,
        "translation_key": "system_error",
        "translation_kwargs": {"error": "Local blueprint changed; refresh and retry the update"},
    }


@pytest.mark.asyncio
async def test_async_restore_blueprint_missing(hass, coordinator, mock_makedirs):
    """Test restoration when backup is missing."""
    path = "/config/blueprints/automation/test.yaml"
    coordinator.data = {path: {"updatable": False}}

    with (
        patch(
            "custom_components.blueprints_updater.coordinator.os.path.isfile", return_value=False
        ),
    ):
        result = await coordinator.async_restore_blueprint(path)

    assert result["success"] is False
    assert result["translation_key"] == "missing_backup"


@pytest.mark.asyncio
async def test_async_restore_blueprint_success(hass, coordinator, tmp_path):
    """Test successful restoration of a blueprint backup."""
    bp_dir = tmp_path / "blueprints" / "automation"
    bp_dir.mkdir(parents=True)
    path = str(bp_dir / "test.yaml")
    source_url = "https://example.com/test.yaml"
    current_content = (
        f"blueprint:\n  name: Current\n  domain: automation\n  source_url: {source_url}\n"
    )
    backup_content = current_content.replace("Current", "Backup")
    (bp_dir / "test.yaml").write_text(current_content, encoding="utf-8")
    (bp_dir / "test.yaml.bak.1").write_text(backup_content, encoding="utf-8")
    current_hash = hashlib.sha256(current_content.encode("utf-8")).hexdigest()
    backup_hash = hashlib.sha256(backup_content.encode("utf-8")).hexdigest()
    coordinator.data = {
        path: {
            "updatable": False,
            "domain": FunctionalDomain.AUTOMATION,
            "relative_path": "automation/test.yaml",
            "source_url": source_url,
            "local_file_hash": current_hash,
        }
    }
    coordinator._persisted_metadata = {
        "automation/test.yaml": {"source_url": source_url, "local_file_hash": current_hash}
    }
    hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))

    hass.services.has_service = MagicMock(return_value=True)
    hass.services.async_call = AsyncMock()
    coordinator.async_request_refresh = AsyncMock()

    result = await coordinator.async_restore_blueprint(path)

    assert result["success"] is True
    assert result["translation_key"] == "success"
    assert "name: Backup" in (bp_dir / "test.yaml").read_text(encoding="utf-8")
    # Success publishes the backup file's hash, not the replaced file's.
    assert coordinator.data[path]["local_file_hash"] == backup_hash
    # The real metadata save adopted the restored recovery state durably.
    assert coordinator._persisted_metadata["automation/test.yaml"]["local_file_hash"] == backup_hash
    durable = coordinator._durable_payload
    assert isinstance(durable, dict)
    durable_metadata = durable["metadata"]
    assert isinstance(durable_metadata, dict)
    assert durable_metadata["automation/test.yaml"]["local_file_hash"] == backup_hash
    pending_details = durable[STORAGE_KEY_PENDING_RELOAD_DETAILS]
    assert isinstance(pending_details, dict)
    assert FunctionalDomain.AUTOMATION in pending_details
    hass.services.async_call.assert_any_await(
        FunctionalDomain.AUTOMATION, "reload", blocking=True, context=ANY
    )


@pytest.mark.asyncio
async def test_async_restore_blueprint_unsafe_path(coordinator, mock_makedirs):
    """Test that restoring to an unsafe path is blocked."""
    coordinator._is_safe_path = BlueprintUpdateCoordinator._is_safe_path.__get__(coordinator)
    result = await coordinator.async_restore_blueprint("/config/secrets.yaml")
    assert result["success"] is False
    assert result["translation_key"] == "system_error"


@pytest.mark.asyncio
async def test_restore_versioned(coordinator, tmp_path):
    """Test restoring from a specific backup version."""
    bp_file = tmp_path / "test.yaml"
    source_url = "https://example.com/test.yaml"

    def content(name: str) -> str:
        """Build valid automation blueprint content."""
        return f"blueprint:\n  name: {name}\n  domain: automation\n  source_url: {source_url}\n"

    bp_file.write_text(content("current"), encoding="utf-8")
    (tmp_path / "test.yaml.bak.1").write_text(content("backup_v1"), encoding="utf-8")
    (tmp_path / "test.yaml.bak.2").write_text(content("backup_v2"), encoding="utf-8")
    coordinator.data[str(bp_file)] = {
        "domain": FunctionalDomain.AUTOMATION,
        "source_url": source_url,
    }

    coordinator.hass.async_add_executor_job = AsyncMock(side_effect=lambda fn, *args: fn(*args))
    coordinator.async_reload_services = AsyncMock()
    coordinator.async_request_refresh = AsyncMock()

    result = await coordinator.async_restore_blueprint(str(bp_file), version=2)
    assert result["success"] is True
    assert "name: backup_v2" in bp_file.read_text(encoding="utf-8")
    assert "name: backup_v1" in (tmp_path / "test.yaml.bak.2").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_restore_invalid_version_details(coordinator):
    """Test that invalid backup version returns version and max_backups details."""
    result = await coordinator.async_restore_blueprint(
        "/config/blueprints/automation/test.yaml", version=999
    )
    assert result["success"] is False
    assert result["translation_key"] == "invalid_version"
    assert result["translation_kwargs"]["version"] == "999"
    assert "max_backups" in result["translation_kwargs"]


def test_execute_restore_file_returns_system_error_on_oserror(tmp_path):
    """Verify restore executor reports filesystem failures as system_error."""
    target = tmp_path / "restore.yaml"

    with patch("builtins.open", side_effect=OSError("disk failure")):
        success, message, count = BlueprintUpdateCoordinator._execute_restore_file(
            str(target), 1, 3
        )

    assert success is False
    assert message == "system_error"
    assert count == 0


@pytest.mark.asyncio
async def test_async_install_blueprint_with_crlf_file(coordinator, tmp_path):
    """Verify that updating a blueprint with CRLF line endings succeeds without error."""
    bp_file = tmp_path / "crlf_test.yaml"
    crlf_content = (
        "blueprint:\r\n"
        "  name: CRLF Blueprint\r\n"
        "  domain: automation\r\n"
        "  source_url: https://example.com/bp.yaml\r\n"
    )
    bp_file.write_bytes(crlf_content.encode("utf-8"))

    context = BlueprintScanContext(
        hass=coordinator.hass,
        real_blueprint_path=str(tmp_path),
        filter_mode=FilterMode.ALL,
        selected_set=set(),
        max_backups=3,
    )
    with patch(
        "custom_components.blueprints_updater.coordinator.get_blueprint_relative_path",
        return_value="automation/crlf_test.yaml",
    ):
        scanned = BlueprintUpdateCoordinator._scan_single_blueprint_file(str(bp_file), context)

    assert scanned is not None
    assert scanned["local_file_hash"] == hashlib.sha256(crlf_content.encode("utf-8")).hexdigest()

    coordinator.data = {str(bp_file): dict(scanned)}
    coordinator.config_entry = MagicMock()
    coordinator.config_entry.options = MappingProxyType({"max_backups": 3})
    coordinator.hass.async_add_executor_job = AsyncMock(side_effect=lambda fn, *args: fn(*args))

    new_content = (
        "blueprint:\n"
        "  name: Updated Blueprint\n"
        "  domain: automation\n"
        "  input: {}\n"
        "  source_url: https://example.com/bp.yaml\n"
    )
    await coordinator.async_install_blueprint(
        str(bp_file), new_content, reload_services=False, backup=True
    )

    assert bp_file.read_bytes() == new_content.encode("utf-8")
    backup_file = bp_file.with_name(f"{bp_file.name}.bak.1")
    assert backup_file.read_bytes() == crlf_content.encode("utf-8")


@pytest.mark.asyncio
async def test_store_migration_clears_stale_hashes(coordinator):
    """Test that Store migrates v1 data to v2 by clearing stale hashes."""
    from custom_components.blueprints_updater.const import (
        CURRENT_HASH_ALGORITHM_VERSION,
        STORAGE_KEY_HASH_ALGORITHM_VERSION,
    )

    # Module-level Store: the class object captured at import time, immune
    # to the conftest patch that replaces coordinator.Store per-test.
    store = Store(coordinator.hass, 2, "test_store")
    old_data: dict[str, object] = {
        "metadata": {
            "automation/test.yaml": {
                "source_url": "https://example.com/test.yaml",
                "remote_hash": "old_hash_123",
                "etag": '"etag-old"',
                "last_modified": "Thu, 01 Jan 2026 00:00:00 GMT",
                "pinned": True,
            }
        },
        "pending_reload_domains": ["automation"],
    }

    migrated = await store._async_migrate_func(1, 1, old_data)
    metadata = migrated.get("metadata")
    assert isinstance(metadata, dict)
    entry = metadata["automation/test.yaml"]
    assert isinstance(entry, dict)
    assert "remote_hash" not in entry
    assert "etag" not in entry
    assert "last_modified" not in entry
    assert entry["source_url"] == "https://example.com/test.yaml"
    assert entry["pinned"] is True
    assert migrated[STORAGE_KEY_HASH_ALGORITHM_VERSION] == CURRENT_HASH_ALGORITHM_VERSION


@pytest.mark.asyncio
async def test_async_setup_clears_stale_hashes_on_algorithm_mismatch(coordinator):
    """Test that async_setup clears remote hashes and ETags on version mismatch."""
    mock_store = AsyncMock()
    mock_store.async_load.return_value = {
        "metadata": {
            "automation/test.yaml": {
                "source_url": "https://example.com/test.yaml",
                "remote_hash": "old_hash_456",
                "etag": '"etag-456"',
                "last_modified": "Thu, 01 Jan 2026 00:00:00 GMT",
            }
        },
    }
    coordinator._store = mock_store

    await coordinator.async_setup()

    assert "automation/test.yaml" in coordinator._persisted_metadata
    persisted = coordinator._persisted_metadata["automation/test.yaml"]
    assert "remote_hash" not in persisted
    assert "etag" not in persisted
    assert "last_modified" not in persisted
    assert persisted["source_url"] == "https://example.com/test.yaml"


@pytest.mark.asyncio
async def test_async_initialize_results_does_not_restore_stale_hash_version(coordinator):
    """Ensure results init cannot restore metadata computed by previous hash algorithm."""
    coordinator._persisted_metadata = {
        "automation/test.yaml": {
            "source_url": "https://example.com/test.yaml",
            "remote_hash": "old_stale_hash",
            "etag": '"stale-etag"',
            "last_modified": "Thu, 01 Jan 2026 00:00:00 GMT",
        }
    }
    coordinator._persisted_hash_algorithm_version = 1

    blueprints = {
        "/config/blueprints/automation/test.yaml": {
            "name": "Test BP",
            "relative_path": "automation/test.yaml",
            "domain": "automation",
            "source_url": "https://example.com/test.yaml",
            "local_hash": "new_algo_local_hash",
        }
    }

    results = await coordinator._async_initialize_results(blueprints)
    bp_result = results["/config/blueprints/automation/test.yaml"]

    assert bp_result["remote_hash"] is None
    assert bp_result["etag"] is None
    assert bp_result["last_modified"] is None
    assert bp_result["local_hash"] == "new_algo_local_hash"


@pytest.mark.asyncio
async def test_reload_dispatch_without_event_keeps_pending_until_confirmation_event(
    coordinator, tmp_path
):
    """Service dispatch alone never clears pending reload; the matching event does."""
    rel_path = "automation/test.yaml"
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    path = str(tmp_path / "blueprints" / rel_path)
    (tmp_path / "blueprints" / "automation").mkdir(parents=True)
    coordinator.data = {
        path: {
            "relative_path": rel_path,
            "domain": FunctionalDomain.AUTOMATION,
            "source_url": "https://example.com/test.yaml",
            "reload_pending": False,
        }
    }
    coordinator._record_pending_reload_locked(FunctionalDomain.AUTOMATION, rel_path)
    coordinator._mark_pending_reload_state()
    # Unknown consumers would block confirmation without the absence exemption.
    coordinator._get_blueprint_consumers = MagicMock(return_value=None)

    saved_payloads: list[dict[str, object]] = []

    async def _capture_save(payload):
        """Record every durable payload in order and confirm the write."""
        coordinator._store.last_write_succeeded = True
        saved_payloads.append(copy.deepcopy(payload))

    coordinator._store.async_save = AsyncMock(side_effect=_capture_save)
    coordinator.hass.services.has_service = MagicMock(return_value=True)

    listeners: list[tuple[str, Callable[[object], None]]] = []

    def _listen(event_type, listener):
        """Capture the confirmation listener for one event type."""
        listeners.append((event_type, listener))
        return lambda: None

    coordinator.hass.bus.async_listen = MagicMock(side_effect=_listen)

    # Dispatch succeeds but no confirmation event arrives: pending stays.
    coordinator.hass.services.async_call = AsyncMock()
    unreloaded = await coordinator.async_reconcile_reload_services({FunctionalDomain.AUTOMATION})
    assert unreloaded == {FunctionalDomain.AUTOMATION}
    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads
    assert coordinator.data[path]["reload_pending"] is True
    first_pending = saved_payloads[-1][STORAGE_KEY_PENDING_RELOAD_DETAILS]
    assert isinstance(first_pending, dict)
    assert FunctionalDomain.AUTOMATION in first_pending

    # A same-type event from a different reload context must not clear it.
    async def _call_and_fire_foreign(domain, service, blocking=None, context=None):
        """Fire the confirmation event with a foreign context."""
        _event_type, listener = listeners[-1]
        listener(
            SimpleNamespace(
                data={}, context=SimpleNamespace(id="foreign-reload", parent_id="foreign-parent")
            )
        )

    coordinator.hass.services.async_call = AsyncMock(side_effect=_call_and_fire_foreign)
    unreloaded_foreign = await coordinator.async_reconcile_reload_services(
        {FunctionalDomain.AUTOMATION}
    )
    assert unreloaded_foreign == {FunctionalDomain.AUTOMATION}
    assert FunctionalDomain.AUTOMATION in coordinator._pending_reloads
    assert coordinator.data[path]["reload_pending"] is True
    foreign_pending = saved_payloads[-1][STORAGE_KEY_PENDING_RELOAD_DETAILS]
    assert isinstance(foreign_pending, dict)
    assert FunctionalDomain.AUTOMATION in foreign_pending

    # The confirmation event carrying the service call's context clears it.
    async def _call_and_fire(domain, service, blocking=None, context=None):
        """Fire the confirmation event with the call's own context."""
        _event_type, listener = listeners[-1]
        listener(SimpleNamespace(data={}, context=context))

    coordinator.hass.services.async_call = AsyncMock(side_effect=_call_and_fire)
    unreloaded2 = await coordinator.async_reconcile_reload_services({FunctionalDomain.AUTOMATION})
    assert unreloaded2 == set()
    assert FunctionalDomain.AUTOMATION not in coordinator._pending_reloads
    assert coordinator.data[path]["reload_pending"] is False
    final_pending = saved_payloads[-1][STORAGE_KEY_PENDING_RELOAD_DETAILS]
    assert isinstance(final_pending, dict)
    assert FunctionalDomain.AUTOMATION not in final_pending
    # In order: present from the first save until the confirming save.
    domain_payload_indexes = []
    for index, payload in enumerate(saved_payloads):
        details = payload.get(STORAGE_KEY_PENDING_RELOAD_DETAILS)
        if isinstance(details, dict) and FunctionalDomain.AUTOMATION in details:
            domain_payload_indexes.append(index)
    assert domain_payload_indexes == list(range(len(saved_payloads) - 1))


def _make_shim_store(coordinator, key: str) -> Store:
    """Create a real integration Store against the mock hass."""
    coordinator.hass.loop = asyncio.get_running_loop()
    return Store(coordinator.hass, 2, key)


@pytest.mark.asyncio
async def test_store_shim_confirms_completed_backend_write(coordinator, monkeypatch):
    """A completed backend write flips the shim flag to True for this task."""
    store = _make_shim_store(coordinator, "shim_confirm_write")
    calls = []

    async def _record_write(self, *args):
        """Record the payload HA Core would have written."""
        calls.append(args)

    monkeypatch.setattr(HAStore, "_async_write_data", _record_write)
    store.last_write_succeeded = False
    await store.async_save({"metadata": {}})
    assert len(calls) == 1
    # The payload follows the path on older Core versions.
    assert calls[0][-1]["data"] == {"metadata": {}}
    assert store.last_write_succeeded is True


@pytest.mark.asyncio
async def test_store_shim_unconfirmed_when_backend_write_fails(coordinator, monkeypatch):
    """Preserve Core's error behavior and never confirm a failed backend write."""
    store = _make_shim_store(coordinator, "shim_failed_write")

    async def _fail_write(self, *args):
        """Simulate a disk failure beneath the shim."""
        raise WriteError("disk full")

    monkeypatch.setattr(HAStore, "_async_write_data", _fail_write)
    # Core 2027.1 propagates WriteError; earlier releases logged it internally.
    core_store = HAStore(coordinator.hass, 2, "core_failed_write")
    store.last_write_succeeded = True
    try:
        await core_store.async_save({"metadata": {}})
    except WriteError:
        with pytest.raises(WriteError, match="disk full"):
            await store.async_save({"metadata": {}})
    else:
        await store.async_save({"metadata": {}})
    assert store.last_write_succeeded is False


@pytest.mark.asyncio
async def test_store_shim_legacy_string_branch(coordinator, monkeypatch):
    """The legacy string-data branch forwards (path, payload) and confirms."""
    store = _make_shim_store(coordinator, "shim_legacy_write")
    calls = []

    async def _record_write(self, *args):
        """Record the legacy forwarded arguments."""
        calls.append(args)

    monkeypatch.setattr(HAStore, "_async_write_data", _record_write)
    await store._async_write_data("/config/.storage/x", {"k": "v"})
    assert calls == [("/config/.storage/x", {"k": "v"})]
    assert store.last_write_succeeded is True
    with pytest.raises(TypeError, match="Missing legacy"):
        await store._async_write_data("/config/.storage/x")
    assert store.last_write_succeeded is False


@pytest.mark.asyncio
async def test_store_shim_flag_is_task_local(coordinator):
    """Each task's confirmation outcome is attributable to its own save."""
    store = _make_shim_store(coordinator, "shim_task_local")
    store.last_write_succeeded = True

    async def _child():
        """Set and read back the flag in a child task context."""
        store.last_write_succeeded = False
        await asyncio.sleep(0)
        return store.last_write_succeeded

    assert await asyncio.create_task(_child()) is False
    assert store.last_write_succeeded is True


@pytest.mark.asyncio
async def test_await_owned_shielded_absorbs_caller_cancellation():
    """The coordinator shield settles the owned task and returns its result."""
    release = asyncio.Event()

    async def _work():
        """Wait for release, then produce a value."""
        await release.wait()
        return 42

    task = asyncio.ensure_future(_work())
    caller = asyncio.ensure_future(_await_owned_shielded(task))
    await asyncio.sleep(0)
    caller.cancel()
    release.set()
    assert await caller == 42
    assert task.done()
    assert not task.cancelled()


@pytest.mark.asyncio
async def test_cancelled_save_cannot_overtake_next_write(coordinator):
    """An executor-backed save must finish before the next writer enters."""
    started = asyncio.Event()
    release = asyncio.Event()
    writes = []

    async def save(_payload):
        """Record the completion order of simulated disk writes."""
        first = not started.is_set()
        started.set()
        if first:
            await release.wait()
        writes.append(first)

    coordinator._store.async_save.side_effect = save
    first = asyncio.create_task(coordinator._async_save_metadata(force=True))
    await started.wait()
    first.cancel()
    second = asyncio.create_task(coordinator._async_save_metadata(force=True))
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    assert writes == [True, False]


@pytest.mark.asyncio
async def test_await_owned_task_reraises_after_settling():
    """Save shielding settles the write, then re-raises caller cancellation."""
    release = asyncio.Event()
    settled = []

    async def _save():
        """Wait for release, then record settlement."""
        await release.wait()
        settled.append(True)

    task = asyncio.ensure_future(_save())
    caller = asyncio.ensure_future(_await_owned_task(task))
    await asyncio.sleep(0)
    caller.cancel()
    await asyncio.sleep(0)
    assert not caller.done()
    assert not settled
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert settled == [True]
    assert task.done()
