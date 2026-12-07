"""Tests targeting edge cases and setup failures in the integration initialization."""

from datetime import timedelta
from http import HTTPStatus
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_CORE_CONFIG_UPDATE
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError

import custom_components.blueprints_updater as bp_updater
from custom_components.blueprints_updater import (
    _async_register_services,
    async_setup,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.blueprints_updater.const import (
    ALLOWED_RELOAD_DOMAINS,
    DOMAIN,
    FunctionalDomain,
    IntegrationService,
)
from custom_components.blueprints_updater.coordinator import BlueprintUpdateCoordinator
from custom_components.blueprints_updater.ha_compat import httpx


async def _async_none(*args, **kwargs) -> None:
    """Mock async function returning None."""


async def _async_true(*args, **kwargs) -> bool:
    """Mock async function returning True."""
    return True


@pytest.mark.asyncio
async def test_initialization_lifecycle_handling(hass: HomeAssistant) -> None:
    """Test the initialization lifecycle.

    Includes service registration and core configuration event handling.
    The service registration check handles variants where service name and
    handler could be positional arguments or keyword arguments.
    """
    hass.data.clear()

    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.state = ConfigEntryState.SETUP_IN_PROGRESS
    entry.domain = DOMAIN
    entry.options = {}
    entry.data = {}

    coordinator = MagicMock()
    coordinator.config_entry = entry
    coordinator.async_setup = AsyncMock(side_effect=_async_none)
    coordinator.async_config_entry_first_refresh = AsyncMock(side_effect=_async_none)
    coordinator.async_fetch_blueprint = AsyncMock(side_effect=_async_none)
    coordinator.async_install_blueprint = AsyncMock(side_effect=_async_none)
    coordinator.async_shutdown = AsyncMock(side_effect=_async_none)
    coordinator.data = {"test.yaml": {"relative_path": "test.yaml", "updatable": True}}

    hass.config_entries = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock(side_effect=_async_none)
    hass.config_entries.async_unload_platforms = AsyncMock(side_effect=_async_true)

    init_path = "custom_components.blueprints_updater.__init__"
    with (
        patch(f"{init_path}.BlueprintUpdateCoordinator", return_value=coordinator),
        patch.object(bp_updater, "async_register_admin_service") as mock_register,
        patch.object(hass.services, "has_service", return_value=False),
    ):
        await async_setup(hass, {})

        mock_listen = cast(MagicMock, hass.bus.async_listen)
        callback = next(
            call.args[1]
            for call in mock_listen.call_args_list
            if call.args[0] == EVENT_CORE_CONFIG_UPDATE
        )
        callback(MagicMock())

        hass.data.setdefault(DOMAIN, {})
        callback(MagicMock())

        await async_setup_entry(hass, entry)
        await async_unload_entry(hass, entry)

        hass.config_entries.async_forward_entry_setups.side_effect = Exception("Setup fail")
        with pytest.raises(Exception, match="Setup fail"):
            await async_setup_entry(hass, entry)

        update_all_handler = None
        for call in mock_register.call_args_list:
            service_name = call.args[2] if len(call.args) > 2 else call.kwargs.get("service")
            if service_name == "update_all":
                update_all_handler = (
                    call.args[3] if len(call.args) > 3 else call.kwargs.get("service_func")
                )
                break
        assert update_all_handler is not None

        hass.data[DOMAIN]["coordinators"] = {}
        await update_all_handler(ServiceCall(hass, DOMAIN, "update_all", {}))

        coordinator.data = {}
        hass.data[DOMAIN]["coordinators"] = {"entry": coordinator}
        await update_all_handler(ServiceCall(hass, DOMAIN, "update_all", {}))

        coordinator.data = {"test.yaml": {"relative_path": "test.yaml", "updatable": True}}
        coordinator.config_entry = None
        await update_all_handler(ServiceCall(hass, DOMAIN, "update_all", {}))
        coordinator.data = {
            "test.yaml": {
                "relative_path": "test.yaml",
                "updatable": True,
                "remote_content": "new_bp:",
            }
        }
        coordinator.config_entry = entry
        with patch.object(
            coordinator,
            "async_reconcile_reload_services",
            new_callable=AsyncMock,
            side_effect=Exception("Update fail"),
        ) as reconcile_reload:
            await update_all_handler(ServiceCall(hass, DOMAIN, "update_all", {}))
            reconcile_reload.assert_awaited_once_with({FunctionalDomain.AUTOMATION})

        hass.config_entries.async_forward_entry_setups.side_effect = None
        with (
            patch.object(
                bp_updater, "async_register_admin_service", side_effect=Exception("Reg fail")
            ),
            pytest.raises(Exception, match="Reg fail"),
        ):
            await async_setup_entry(hass, entry)


@pytest.mark.asyncio
async def test_reload_lifecycle_independent_of_setup(hass: HomeAssistant) -> None:
    """Test that async_setup_entry registers services even if async_setup is skipped.

    This mimics the real-world reload scenario where async_setup is only called
    once during boot, but async_setup_entry is called again after an unload.
    """
    hass.data.clear()

    entry = MagicMock()
    entry.entry_id = "reload_test_entry"
    entry.state = ConfigEntryState.SETUP_IN_PROGRESS
    entry.domain = DOMAIN
    entry.options = {}
    entry.data = {}

    coordinator = MagicMock()
    coordinator.config_entry = entry
    coordinator.async_setup = AsyncMock(side_effect=_async_none)
    coordinator.async_config_entry_first_refresh = AsyncMock(side_effect=_async_none)
    coordinator.async_shutdown = AsyncMock(side_effect=_async_none)
    coordinator.data = {}

    hass.config_entries = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock(side_effect=_async_none)
    hass.config_entries.async_unload_platforms = AsyncMock(side_effect=_async_true)

    init_path = "custom_components.blueprints_updater.__init__"
    with (
        patch(f"{init_path}.BlueprintUpdateCoordinator", return_value=coordinator),
        patch.object(bp_updater, "async_register_admin_service") as mock_register,
        patch.object(hass.services, "has_service", return_value=False),
    ):
        await async_setup_entry(hass, entry)

        calls = [
            call.args[2] if len(call.args) > 2 else call.kwargs.get("service")
            for call in mock_register.call_args_list
        ]
        assert "reload" in calls
        assert "update_all" in calls

        cast(MagicMock, hass.services.has_service).return_value = True
        with patch.object(hass.services, "async_remove") as mock_remove:
            await async_unload_entry(hass, entry)
            assert mock_remove.called
        mock_register.reset_mock()
        cast(MagicMock, hass.services.has_service).return_value = False
        await async_setup_entry(hass, entry)

        try:
            calls_after_reload = [
                call.args[2] if len(call.args) > 2 else call.kwargs.get("service")
                for call in mock_register.call_args_list
            ]
            assert "reload" in calls_after_reload
            assert "update_all" in calls_after_reload
        finally:
            await async_unload_entry(hass, entry)


@pytest.mark.asyncio
async def test_coordinator_error_paths_fetch_refresh_and_configs(hass: HomeAssistant) -> None:
    """Target specific uncovered lines in coordinator.py."""
    entry = MagicMock()
    entry.entry_id = "test_entry"
    with patch("homeassistant.helpers.frame.report_usage"):
        coordinator = BlueprintUpdateCoordinator(hass, entry, timedelta(hours=1))

    coordinator.data = {"p": {"local_hash": "abc", "relative_path": "path"}}

    res: list[str] = []
    dom: set[str] = set()
    with patch.object(coordinator, "_detect_risks_for_update", new=AsyncMock(return_value=[])):
        await coordinator._process_blueprint_content(
            path="p",
            info=coordinator.data["p"],
            remote_content="invalid: yaml: :",
            new_etag="e",
            source_url="u",
            results_to_notify=res,
            updated_domains=dom,
        )

    mock_resp = MagicMock()
    mock_resp.is_redirect = False
    mock_resp.status_code = HTTPStatus.OK
    mock_resp.url = httpx.URL("https://mock-url.example.com")
    mock_resp.headers = {"Content-Type": "application/json"}
    mock_resp.content = b"not valid json"
    mock_resp.json = MagicMock(side_effect=ValueError("JSON fail"))

    coord_path = "custom_components.blueprints_updater.coordinator"
    prov_path = "custom_components.blueprints_updater.providers"

    with (
        patch(f"{coord_path}.get_guarded_async_client") as mock_client,
        patch.object(
            coordinator,
            "_async_get_bounded_response",
            new=AsyncMock(return_value=mock_resp),
        ),
        patch(f"{prov_path}.ProviderRegistry.get_provider") as mock_get,
    ):
        mock_get.return_value = MagicMock()
        with pytest.raises(HomeAssistantError, match="Invalid JSON response"):
            await coordinator._async_fetch_content(
                mock_client.return_value,
                "https://mock-url.example.com",
            )

    with patch(
        "custom_components.blueprints_updater.coordinator.BlueprintUpdateCoordinator.async_config_entry_first_refresh",
        new_callable=AsyncMock,
    ) as mock_refresh:
        mock_refresh.side_effect = Exception("Refresh fail")
        entry = MagicMock()
        entry.data = {}
        entry.options = {"update_interval": 24}
        entry.entry_id = "test_entry"

        with (
            patch(
                "custom_components.blueprints_updater.BlueprintUpdateCoordinator",
                return_value=coordinator,
            ),
            pytest.raises(Exception, match="Refresh fail"),
        ):
            await async_setup_entry(hass, entry)

    mock_comp = MagicMock()
    mock_comp.get_entity.return_value = None
    hass.data[FunctionalDomain.AUTOMATION] = mock_comp
    assert coordinator._get_entities_configs(["automation.missing"]) == {}

    with (
        patch.object(coordinator.hass.services, "async_call", new_callable=AsyncMock) as mock_call,
        patch.object(coordinator.hass.services, "has_service", return_value=True),
        patch.object(
            coordinator, "_async_reload_with_confirmation", new_callable=AsyncMock
        ) as mock_confirm,
    ):
        mock_confirm.return_value = True
        await coordinator.async_reload_services(None)
        # Automation/template are confirmed via events; script uses the call.
        # Derive the split from the production domain set so a fourth reload
        # domain fails here for the right reason (unclassified dispatch).
        confirmed_pairs = {
            (call.args[0], call.args[1])
            for call in mock_confirm.await_args_list
            if len(call.args) > 1
        }
        expected_confirmed = {
            (FunctionalDomain.AUTOMATION, "automation_reloaded"),
            (FunctionalDomain.TEMPLATE, "event_template_reloaded"),
        }
        assert {domain for domain, _event in confirmed_pairs} == {
            domain for domain in ALLOWED_RELOAD_DOMAINS if domain != FunctionalDomain.SCRIPT
        }
        # Pairs, not separate sets: swapped domain/event names must fail.
        assert confirmed_pairs == expected_confirmed
        assert mock_confirm.await_count == len(expected_confirmed)
        mock_call.assert_awaited_once_with(FunctionalDomain.SCRIPT, "reload", blocking=True)


@pytest.mark.asyncio
async def test_unload_failure_does_not_clear_services(hass: HomeAssistant) -> None:
    """Test that a failed unload does not clear services or coordinators.

    When hass.config_entries.async_unload_platforms returns False, async_unload_entry
    should also return False and leave the integration's services and coordinators
    intact to avoid ending up in a partially-unloaded state.
    """
    entry = MagicMock()
    entry.entry_id = "unload_failure_entry"
    coordinator = MagicMock()
    coordinator.async_shutdown = AsyncMock()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["coordinators"] = {entry.entry_id: coordinator}

    with (
        patch.object(
            hass.config_entries,
            "async_unload_platforms",
            return_value=False,
            new_callable=AsyncMock,
        ) as mock_unload_platforms,
        patch.object(hass.services, "has_service", return_value=True),
        patch.object(hass.services, "async_remove") as mock_remove,
    ):
        result = await async_unload_entry(hass, entry)

    assert result is False
    assert hass.data[DOMAIN]["coordinators"] == {entry.entry_id: coordinator}
    coordinator.async_shutdown.assert_not_awaited()
    mock_remove.assert_not_called()

    mock_unload_platforms.assert_called_once()


@pytest.mark.asyncio
async def test_unload_shutdown_failure_stays_retryable(hass: HomeAssistant) -> None:
    """A failed shutdown leaves the coordinator registered for a retry unload.

    The coordinator must only be popped after a successful shutdown; the
    failed attempt propagates and skips service cleanup, and a second
    unload attempt retries the shutdown and then cleans up.
    """
    entry = MagicMock()
    entry.entry_id = "shutdown_failure_entry"
    coordinator = MagicMock()
    coordinator.async_shutdown = AsyncMock(side_effect=[RuntimeError("shutdown failed"), None])

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["coordinators"] = {entry.entry_id: coordinator}

    with (
        patch.object(
            hass.config_entries,
            "async_unload_platforms",
            return_value=True,
            new_callable=AsyncMock,
        ),
        patch.object(hass.services, "has_service", return_value=True),
        patch.object(hass.services, "async_remove") as mock_remove,
    ):
        with pytest.raises(RuntimeError, match="shutdown failed"):
            await async_unload_entry(hass, entry)

        # Failed shutdown: coordinator retained, no service cleanup yet.
        assert hass.data[DOMAIN]["coordinators"] == {entry.entry_id: coordinator}
        mock_remove.assert_not_called()

        # Retry: shutdown succeeds, coordinator popped, services removed.
        assert await async_unload_entry(hass, entry) is True
        assert entry.entry_id not in hass.data[DOMAIN]["coordinators"]
        assert mock_remove.call_count == len(IntegrationService)
    assert coordinator.async_shutdown.await_count == 2


@pytest.mark.asyncio
async def test_service_registration_rollback(hass: HomeAssistant) -> None:
    """Test that service registration rolls back if one fails."""
    with (
        patch.object(hass.services, "has_service", return_value=False),
        patch.object(hass.services, "async_register") as mock_register,
        patch.object(hass.services, "async_remove") as mock_remove,
    ):
        mock_register.side_effect = [None, Exception("Failed"), None]

        with pytest.raises(Exception, match="Failed"):
            _async_register_services(hass)

        assert mock_register.call_count == 2
        mock_remove.assert_called_once_with(DOMAIN, IntegrationService.IMPORT_BLUEPRINT)


@pytest.mark.asyncio
async def test_setup_entry_rollback(hass: HomeAssistant) -> None:
    """Test that async_setup_entry rolls back on failure."""
    entry = MagicMock()
    entry.entry_id = "setup_rollback_entry"
    entry.data = {}
    entry.options = {}
    entry.state = ConfigEntryState.SETUP_IN_PROGRESS

    coordinator_mock = MagicMock()
    coordinator_mock.async_setup = AsyncMock()
    coordinator_mock.async_config_entry_first_refresh = AsyncMock()
    coordinator_mock.async_shutdown = AsyncMock()
    coordinator_mock.data = {}

    with (
        patch(
            "custom_components.blueprints_updater.BlueprintUpdateCoordinator",
            return_value=coordinator_mock,
        ),
        patch.object(hass.config_entries, "async_forward_entry_setups", new_callable=AsyncMock),
        patch.object(
            hass.config_entries, "async_unload_platforms", new_callable=AsyncMock
        ) as mock_unload,
        patch(
            "custom_components.blueprints_updater._async_register_services",
            side_effect=Exception("Setup Failed"),
        ),
    ):
        with pytest.raises(Exception, match="Setup Failed"):
            await async_setup_entry(hass, entry)

        assert entry.entry_id not in hass.data.get(DOMAIN, {}).get("coordinators", {})
        mock_unload.assert_called_once()
        coordinator_mock.async_shutdown.assert_awaited_once()


@pytest.mark.asyncio
async def test_setup_rollback_shutdown_failure_does_not_mask_original_error(
    hass: HomeAssistant,
) -> None:
    """A failing rollback shutdown logs but never replaces the setup error."""
    entry = MagicMock()
    entry.entry_id = "rollback_masking_entry"
    entry.data = {}
    entry.options = {}
    entry.state = ConfigEntryState.SETUP_IN_PROGRESS

    coordinator_mock = MagicMock()
    coordinator_mock.async_setup = AsyncMock()
    coordinator_mock.async_config_entry_first_refresh = AsyncMock()
    coordinator_mock.async_shutdown = AsyncMock(side_effect=RuntimeError("Shutdown Failed"))
    coordinator_mock.data = {}

    with (
        patch(
            "custom_components.blueprints_updater.BlueprintUpdateCoordinator",
            return_value=coordinator_mock,
        ),
        patch.object(hass.config_entries, "async_forward_entry_setups", new_callable=AsyncMock),
        patch.object(hass.config_entries, "async_unload_platforms", new_callable=AsyncMock),
        patch(
            "custom_components.blueprints_updater._async_register_services",
            side_effect=Exception("Setup Failed"),
        ),
        pytest.raises(Exception, match="Setup Failed"),
    ):
        await async_setup_entry(hass, entry)

    # Rollback still dropped the failed coordinator despite shutdown failing.
    assert entry.entry_id not in hass.data.get(DOMAIN, {}).get("coordinators", {})
    coordinator_mock.async_shutdown.assert_awaited_once()


@pytest.mark.asyncio
async def test_setup_entry_rollback_on_forward_failure(hass: HomeAssistant) -> None:
    """Test that async_setup_entry rolls back correctly when forward_entry_setups fails."""
    entry = MagicMock()
    entry.entry_id = "forward_failure_entry"
    entry.data = {}
    entry.options = {}
    entry.state = ConfigEntryState.SETUP_IN_PROGRESS

    coordinator_mock = MagicMock()
    coordinator_mock.async_setup = AsyncMock()
    coordinator_mock.async_config_entry_first_refresh = AsyncMock()
    coordinator_mock.async_shutdown = AsyncMock()
    coordinator_mock.data = {}

    with (
        patch(
            "custom_components.blueprints_updater.BlueprintUpdateCoordinator",
            return_value=coordinator_mock,
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            side_effect=Exception("Forward Failed"),
        ),
        patch.object(
            hass.config_entries, "async_unload_platforms", new_callable=AsyncMock
        ) as mock_unload,
        patch(
            "custom_components.blueprints_updater._async_register_services",
        ) as mock_register_services,
    ):
        with pytest.raises(Exception, match="Forward Failed"):
            await async_setup_entry(hass, entry)

        assert entry.entry_id not in hass.data.get(DOMAIN, {}).get("coordinators", {})
        mock_unload.assert_awaited_once_with(entry, bp_updater.PLATFORMS)
        mock_register_services.assert_not_called()
        coordinator_mock.async_shutdown.assert_awaited_once()


@pytest.mark.asyncio
async def test_setup_entry_rollback_on_initial_refresh_failure(hass: HomeAssistant) -> None:
    """Shut down coordinator resources when the initial refresh fails."""
    entry = MagicMock()
    entry.entry_id = "refresh_failure_entry"
    entry.data = {}
    entry.options = {}
    entry.state = ConfigEntryState.SETUP_IN_PROGRESS

    coordinator_mock = MagicMock()
    coordinator_mock.async_setup = AsyncMock()
    coordinator_mock.async_config_entry_first_refresh = AsyncMock(
        side_effect=HomeAssistantError("Refresh Failed")
    )
    coordinator_mock.async_shutdown = AsyncMock()

    with (
        patch(
            "custom_components.blueprints_updater.BlueprintUpdateCoordinator",
            return_value=coordinator_mock,
        ),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", new_callable=AsyncMock
        ) as mock_forward,
        pytest.raises(HomeAssistantError, match="Refresh Failed"),
    ):
        await async_setup_entry(hass, entry)

    assert entry.entry_id not in hass.data.get(DOMAIN, {}).get("coordinators", {})
    mock_forward.assert_not_awaited()
    coordinator_mock.async_shutdown.assert_awaited_once()
