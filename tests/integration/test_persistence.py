"""Test persistence across real Home Assistant entry restarts."""

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import Event, HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.blueprints_updater.const import (
    DOMAIN,
    STORAGE_KEY_STAGED_METADATA,
    FunctionalDomain,
)
from custom_components.blueprints_updater.file_store import BlueprintFileStore
from tests.ha_test_harness import MockConfigEntry, flush_store
from tests.integration.utils import wait_coordinator_done


@pytest.mark.asyncio
async def test_pending_reload_persists_and_retries_after_restart(hass: HomeAssistant) -> None:
    """Test durable pending reload state with Home Assistant's real Store."""
    relative_path = "automation/persisted.yaml"
    bp_path = Path(hass.config.path("blueprints")) / relative_path
    bp_path.parent.mkdir(parents=True, exist_ok=True)
    bp_path.write_text(
        "blueprint:\n"
        "  name: Persisted\n"
        "  domain: automation\n"
        "  source_url: https://example.com/persisted.yaml\n",
        encoding="utf-8",
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options={"update_interval": 24},
        entry_id="persistence_entry",
    )
    entry.add_to_hass(hass)

    remote_refresh = (
        "custom_components.blueprints_updater.coordinator."
        "BlueprintUpdateCoordinator._async_update_blueprint_in_place"
    )
    with patch(remote_refresh, new_callable=AsyncMock):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
        await wait_coordinator_done(coordinator)

    assert not hass.services.has_service(FunctionalDomain.AUTOMATION, "reload")
    unreloaded = await coordinator.async_reconcile_reload_services([FunctionalDomain.AUTOMATION])

    assert unreloaded == {FunctionalDomain.AUTOMATION}
    assert set(coordinator._pending_reloads) == {FunctionalDomain.AUTOMATION}
    assert coordinator._durable_payload["pending_reload_domains"] == ["automation"]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    reload_events: list[Event] = []

    def _record_reload(event: Event) -> None:
        """Record the real Core completion event."""
        reload_events.append(event)

    Path(hass.config.path("configuration.yaml")).write_text("automation: []\n", encoding="utf-8")
    assert await async_setup_component(hass, FunctionalDomain.AUTOMATION, {})
    unsubscribe = hass.bus.async_listen("automation_reloaded", _record_reload)
    try:
        with patch(remote_refresh, new_callable=AsyncMock):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            restarted = hass.data[DOMAIN]["coordinators"][entry.entry_id]
            await wait_coordinator_done(restarted)
    finally:
        unsubscribe()

    assert len(reload_events) == 1
    assert restarted._pending_reloads == {}
    assert restarted._durable_payload["pending_reload_domains"] == []
    # The cleared pending state was also persisted to the real Store.
    await flush_store(restarted._store)
    stored_payload = await restarted._store.async_load()
    assert isinstance(stored_payload, dict)
    assert stored_payload["pending_reload_domains"] == []
    assert stored_payload["pending_reload_details"] == {}
    assert relative_path in restarted._persisted_metadata
    assert restarted.data[str(bp_path)]["reload_pending"] is False

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def _setup_unmocked_store_coordinator(
    hass: HomeAssistant,
    relative_path: str,
    content: str,
    entry_id: str,
) -> tuple[MockConfigEntry, Path]:
    """Helper to set up a MockConfigEntry and blueprint file with HA's real Store."""
    bp_path = Path(hass.config.path("blueprints")) / relative_path
    bp_path.parent.mkdir(parents=True, exist_ok=True)
    bp_path.write_text(content, encoding="utf-8")

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options={"update_interval": 24},
        entry_id=entry_id,
    )
    entry.add_to_hass(hass)
    return entry, bp_path


@pytest.mark.asyncio
async def test_unmocked_storage_persistence_lifecycle(hass: HomeAssistant) -> None:
    """Ensure metadata survives a Store round-trip and validators are cleared on mismatch."""
    relative_path = "automation/unmocked_store.yaml"
    content = (
        "blueprint:\n"
        "  name: Unmocked Store\n"
        "  domain: automation\n"
        "  source_url: https://example.com/unmocked.yaml\n"
    )
    entry, bp_path = await _setup_unmocked_store_coordinator(
        hass, relative_path, content, "unmocked_store_entry"
    )

    with patch(
        "custom_components.blueprints_updater.coordinator."
        "BlueprintUpdateCoordinator._async_update_blueprint_in_place",
        new_callable=AsyncMock,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
        await wait_coordinator_done(coordinator)

        bp_key = str(bp_path)
        assert bp_key in coordinator.data

        # Seed simulated non-None remote values on the matching coordinator.data entry
        coordinator.data[bp_key].update(
            {
                "remote_hash": "a1b2c3d4e5f6",
                "etag": '"etag-12345"',
                "last_modified": "Fri, 07 Aug 2026 12:00:00 GMT",
                "source_url": "https://example.com/unmocked.yaml",
            }
        )

        await coordinator._async_save_metadata()
        await flush_store(coordinator._store)

        # Assert persisted metadata contains the non-None values before unloading
        assert relative_path in coordinator._persisted_metadata
        pre_unload_saved = coordinator._persisted_metadata[relative_path]
        assert pre_unload_saved["etag"] == '"etag-12345"'
        assert pre_unload_saved["remote_hash"] == "a1b2c3d4e5f6"
        assert pre_unload_saved["last_modified"] == "Fri, 07 Aug 2026 12:00:00 GMT"

        # Simulate entry restart (unload + setup)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        reloaded_coordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
        await wait_coordinator_done(reloaded_coordinator)

        # Verify metadata survived Store round-trip and validators are cleared on hash mismatch
        assert relative_path in reloaded_coordinator._persisted_metadata
        restarted_saved = reloaded_coordinator._persisted_metadata[relative_path]

        assert restarted_saved["etag"] is None
        assert restarted_saved["last_modified"] is None

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.parametrize("legacy_marker", [False, True])
async def test_restart_recovers_committed_deferred_source(
    hass: HomeAssistant, legacy_marker: bool
) -> None:
    """A committed repair resumes update checks when its publisher did not finish."""
    relative_path = "automation/deferred.yaml"
    old_url = "https://example.com/old.yaml"
    new_url = "https://example.com/new.yaml"
    content = f"blueprint:\n  name: Deferred\n  domain: automation\n  source_url: {old_url}\n"
    entry, path = await _setup_unmocked_store_coordinator(
        hass, relative_path, content, "deferred_source_entry"
    )
    remote_refresh = (
        "custom_components.blueprints_updater.coordinator."
        "BlueprintUpdateCoordinator._async_update_blueprint_in_place"
    )
    with patch(remote_refresh, new_callable=AsyncMock) as refresh:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
        await wait_coordinator_done(coordinator)
        await coordinator.async_install_blueprint(
            str(path),
            content.replace(old_url, new_url),
            reload_services=False,
            source_url=new_url,
            defer_finalization=True,
            prefer_source_url=True,
        )
        if legacy_marker:
            payload = await coordinator._store.async_load()
            payload[STORAGE_KEY_STAGED_METADATA][relative_path].pop("finalize_on_match")
            await coordinator._store.async_save(payload)

        assert await hass.config_entries.async_unload(entry.entry_id)
        refresh.reset_mock()
        digest = await hass.async_add_executor_job(BlueprintFileStore._hash_file, str(path))
        with patch.object(
            BlueprintFileStore, "confirm_file_commit", wraps=BlueprintFileStore.confirm_file_commit
        ) as confirm:
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            restarted = hass.data[DOMAIN]["coordinators"][entry.entry_id]
            await wait_coordinator_done(restarted)
            confirm.assert_any_call(str(path), digest)

        assert restarted.data[str(path)]["source_url"] == new_url
        assert relative_path not in restarted._staged_sources
        assert restarted._persisted_metadata[relative_path]["source_url"] == new_url
        refresh.assert_awaited_once()
        _session, queued_path, queued_info, *_ = refresh.await_args_list[0].args
        assert queued_path == str(path)
        assert queued_info["source_url"] == new_url
        assert await hass.config_entries.async_unload(entry.entry_id)
