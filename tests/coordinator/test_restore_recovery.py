"""Background recovery of interrupted blueprint restores."""

from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.blueprints_updater import file_store
from custom_components.blueprints_updater.file_store import BlueprintFileStore


async def test_background_recovery_rescans_only_after_restore_settles(coordinator, tmp_path):
    """A retained claim defers reload until recovery triggers a fresh local scan."""
    rel = "automation/bp.yaml"
    target = tmp_path / "blueprints" / rel
    target.parent.mkdir(parents=True)
    path = str(target)
    source = "https://example.com/bp.yaml"
    original = f"blueprint:\n  name: Original\n  domain: automation\n  source_url: {source}\n"
    restored = original.replace("Original", "Restored")
    target.write_text(original, encoding="utf-8")
    target.with_suffix(".yaml.bak.1").write_text(restored, encoding="utf-8")
    coordinator.hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    coordinator.data = {path: {"relative_path": rel, "domain": "automation", "source_url": source}}
    coordinator._start_background_refresh = MagicMock()
    coordinator.async_request_refresh = AsyncMock()
    coordinator._async_reload_with_confirmation = AsyncMock(return_value=True)
    sync = file_store._fsync_dir

    def interrupt_rotation(directory):
        """Fail after installation while the previous file is still claimed."""
        if target.exists() and target.read_text(encoding="utf-8") == restored:
            raise OSError("sync failed")
        return sync(directory)

    with patch.object(file_store, "_fsync_dir", side_effect=interrupt_rotation):
        result = await coordinator.async_restore_blueprint(path)
    assert result["verification_pending"]
    await coordinator._async_update_data()
    assert coordinator._start_background_refresh.call_args.args[0] == {}
    assert BlueprintFileStore._find_orphaned_claims(path)

    async def rescan():
        """Run the follow-up scan after recovery has released its locks."""
        assert not coordinator._refresh_lock.locked()
        assert not coordinator._reload_dispatch_lock.locked()
        await coordinator._async_update_data()

    coordinator.async_request_refresh = AsyncMock(side_effect=rescan)
    with (
        patch.object(BlueprintFileStore, "recover_orphaned_claims"),
        patch("custom_components.blueprints_updater.coordinator.get_guarded_async_client"),
    ):
        await coordinator._async_background_refresh({})
    coordinator.async_request_refresh.assert_not_awaited()
    coordinator._async_reload_with_confirmation.assert_not_awaited()
    assert rel in coordinator._staged_sources

    await coordinator._async_background_refresh({})
    coordinator.async_request_refresh.assert_awaited_once()
    assert not BlueprintFileStore._find_orphaned_claims(path)
    assert rel not in coordinator._staged_sources
    await coordinator._async_retry_pending_reloads()
    coordinator._async_reload_with_confirmation.assert_awaited_once()
    assert not coordinator._pending_reloads
