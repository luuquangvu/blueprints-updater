"""Tests for Blueprints Updater initialization."""

import contextlib
from datetime import timedelta
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError

from custom_components.blueprints_updater.__init__ import (
    async_setup,
    async_setup_entry,
    async_unload_entry,
    async_update_options,
)
from custom_components.blueprints_updater.const import (
    CONF_CHECK_COMPATIBILITY,
    DOMAIN,
    FunctionalDomain,
)
from custom_components.blueprints_updater.coordinator import BlueprintUpdateCoordinator
from tests.ha_test_harness import MockConfigEntry


def _setup_test_coordinator(hass: HomeAssistant, entry_id: str, coordinator: Any) -> None:
    """Register a coordinator in hass.data for testing."""
    hass.data.setdefault(DOMAIN, {}).setdefault("coordinators", {})[entry_id] = coordinator


@pytest.mark.asyncio
async def test_setup_entry(hass: HomeAssistant):
    """Test setting up the entry."""
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.options = {}
    entry.data = {"old_config": "value"}

    hass.config_entries = MagicMock()
    hass.config_entries.async_update_entry = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()

    coordinator_mock = MagicMock()
    coordinator_mock.async_setup = AsyncMock()
    coordinator_mock.async_config_entry_first_refresh = AsyncMock()

    with patch(
        "custom_components.blueprints_updater.__init__.BlueprintUpdateCoordinator",
        return_value=coordinator_mock,
    ):
        assert await async_setup_entry(hass, entry) is True

    assert DOMAIN in hass.data
    assert entry.entry_id in hass.data[DOMAIN]["coordinators"]
    assert hass.config_entries.async_update_entry.called
    assert hass.config_entries.async_forward_entry_setups.called


@pytest.mark.asyncio
async def test_service_registration(hass: HomeAssistant):
    """Test that services are registered."""
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.data = {}
    entry.options = MappingProxyType(
        {
            "max_backups": 3,
        }
    )

    hass.config_entries = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()

    coordinator_mock = MagicMock()
    coordinator_mock.config_entry = entry
    coordinator_mock.async_setup = AsyncMock()
    coordinator_mock.async_config_entry_first_refresh = AsyncMock()

    _setup_test_coordinator(hass, entry.entry_id, coordinator_mock)

    with (
        patch(
            "custom_components.blueprints_updater.__init__.BlueprintUpdateCoordinator",
            return_value=coordinator_mock,
        ),
        patch(
            "custom_components.blueprints_updater.__init__.async_register_admin_service"
        ) as mock_register,
        patch.object(hass.services, "has_service", return_value=False),
    ):
        hass.config_entries = MagicMock()
        hass.config_entries.async_forward_entry_setups = AsyncMock()
        await async_setup(hass, {})
        await async_setup_entry(hass, entry)

        calls = [
            call.args[2] if len(call.args) > 2 else call.kwargs.get("service")
            for call in mock_register.call_args_list
        ]
        assert "reload" in calls
        assert "restore_blueprint" in calls
        assert "update_all" in calls

        restore_call = next(
            call
            for call in mock_register.call_args_list
            if (len(call.args) > 2 and call.args[2] == "restore_blueprint")
            or call.kwargs.get("service") == "restore_blueprint"
        )
        schema = (
            restore_call.args[4]
            if len(restore_call.args) > 4
            else restore_call.kwargs.get("schema")
        )
        assert schema is not None
        schema({"entity_id": "update.test", "version": 4})

        mock_register.reset_mock()
        with patch.object(hass.services, "has_service", return_value=True):
            await async_setup_entry(hass, entry)
        mock_register.assert_not_called()


@pytest.mark.asyncio
async def test_service_handlers(hass: HomeAssistant):
    """Test service handlers' logic."""
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.options = {"max_backups": 3}
    entry.data = {}

    hass.config_entries = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()

    coordinator_mock = MagicMock()
    coordinator_mock.config_entry = entry
    coordinator_mock.async_setup = AsyncMock()
    coordinator_mock.async_config_entry_first_refresh = AsyncMock()
    coordinator_mock.async_request_refresh = AsyncMock()

    _setup_test_coordinator(hass, entry.entry_id, coordinator_mock)

    with (
        patch(
            "custom_components.blueprints_updater.__init__.BlueprintUpdateCoordinator",
            return_value=coordinator_mock,
        ),
        patch(
            "custom_components.blueprints_updater.__init__.async_register_admin_service"
        ) as mock_register,
        patch.object(hass.services, "has_service", return_value=False),
    ):
        hass.config_entries = MagicMock()
        hass.config_entries.async_forward_entry_setups = AsyncMock()
        await async_setup(hass, {})
        await async_setup_entry(hass, entry)

        reload_handler = next(
            (
                call.args[3] if len(call.args) > 3 else call.kwargs.get("service_func")
                for call in mock_register.call_args_list
                if (len(call.args) > 2 and call.args[2] == "reload")
                or call.kwargs.get("service") == "reload"
            ),
            None,
        )
        assert reload_handler is not None
        await reload_handler(ServiceCall(hass, DOMAIN, "reload", {}))
        assert coordinator_mock.async_request_refresh.called

        update_all_handler = next(
            (
                call.args[3] if len(call.args) > 3 else call.kwargs.get("service_func")
                for call in mock_register.call_args_list
                if (len(call.args) > 2 and call.args[2] == "update_all")
                or call.kwargs.get("service") == "update_all"
            ),
            None,
        )
        assert update_all_handler is not None

        coordinator_mock.data = {
            "path1": {
                "domain": FunctionalDomain.AUTOMATION,
                "updatable": True,
                "remote_content": "...",
                "last_error": None,
            },
            "path2": {
                "domain": FunctionalDomain.AUTOMATION,
                "updatable": True,
                "remote_content": "...",
                "last_error": None,
            },
            "path3": {
                "domain": FunctionalDomain.SCRIPT,
                "updatable": True,
                "remote_content": "...",
                "last_error": None,
            },
        }
        coordinator_mock.async_install_blueprint = AsyncMock()
        coordinator_mock.async_reconcile_reload_services = AsyncMock()

        await update_all_handler(ServiceCall(hass, DOMAIN, "update_all", {"backup": True}))
        assert coordinator_mock.async_install_blueprint.await_count == 3
        coordinator_mock.async_reconcile_reload_services.assert_awaited_once_with(
            {FunctionalDomain.AUTOMATION, FunctionalDomain.SCRIPT}
        )


@pytest.mark.asyncio
async def test_restore_blueprint_handler(hass: HomeAssistant):
    """Test restore_blueprint handler specifically."""
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.options = {"max_backups": 3}
    entry.data = {}

    hass.config_entries = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()

    coordinator_mock = MagicMock()
    coordinator_mock.config_entry = entry
    coordinator_mock.async_setup = AsyncMock()
    coordinator_mock.async_config_entry_first_refresh = AsyncMock()

    _setup_test_coordinator(hass, entry.entry_id, coordinator_mock)

    with (
        patch(
            "custom_components.blueprints_updater.__init__.BlueprintUpdateCoordinator",
            return_value=coordinator_mock,
        ) as mock_coordinator_class,
        patch(
            "custom_components.blueprints_updater.__init__.async_register_admin_service"
        ) as mock_register,
        patch.object(hass.services, "has_service", return_value=False),
    ):
        mock_coordinator_class.generate_unique_id = BlueprintUpdateCoordinator.generate_unique_id
        hass.config_entries = MagicMock()
        hass.config_entries.async_forward_entry_setups = AsyncMock()
        await async_setup(hass, {})
        await async_setup_entry(hass, entry)

        restore_handler = next(
            (
                call.args[3] if len(call.args) > 3 else call.kwargs.get("service_func")
                for call in mock_register.call_args_list
                if (len(call.args) > 2 and call.args[2] == "restore_blueprint")
                or call.kwargs.get("service") == "restore_blueprint"
            ),
            None,
        )

        assert restore_handler is not None

        with pytest.raises(ServiceValidationError) as exc:
            await restore_handler(ServiceCall(hass, DOMAIN, "restore_blueprint", {}))
        assert exc.value.translation_key == "missing_entity_id"
        with patch("homeassistant.helpers.entity_registry.async_get") as mock_er:
            mock_er.return_value.async_get.return_value = None
            with pytest.raises(ServiceValidationError) as exc:
                await restore_handler(
                    ServiceCall(hass, DOMAIN, "restore_blueprint", {"entity_id": "update.none"})
                )
            assert exc.value.translation_key == "invalid_entity"

            bad_entity = MagicMock()
            bad_entity.domain = "switch"
            mock_er.return_value.async_get.return_value = bad_entity
            with pytest.raises(ServiceValidationError) as exc:
                await restore_handler(
                    ServiceCall(hass, DOMAIN, "restore_blueprint", {"entity_id": "switch.test"})
                )
            assert exc.value.translation_key == "invalid_entity"

            good_entity = MagicMock()
            good_entity.domain = "update"
            good_entity.config_entry_id = entry.entry_id
            good_entity.unique_id = "other_id"
            mock_er.return_value.async_get.return_value = good_entity
            coordinator_mock.data = {}
            with pytest.raises(ServiceValidationError) as exc:
                await restore_handler(
                    ServiceCall(hass, DOMAIN, "restore_blueprint", {"entity_id": "update.test"})
                )
            assert exc.value.translation_key == "not_found"

            coordinator_mock.data = {
                "test.yaml": {
                    "updatable": True,
                }
            }
            with pytest.raises(ServiceValidationError) as exc:
                await restore_handler(
                    ServiceCall(hass, DOMAIN, "restore_blueprint", {"entity_id": "update.test"})
                )
            assert exc.value.translation_key == "not_found"

            coordinator_mock.data = {
                "test.yaml": {"relative_path": "test.yaml", "updatable": True, "backups_count": 3}
            }
            good_entity.unique_id = BlueprintUpdateCoordinator.generate_unique_id(
                "test_entry", "test.yaml"
            )
            coordinator_mock.async_restore_blueprint = AsyncMock(
                side_effect=lambda path, version=1: {
                    "success": False,
                    "translation_key": "invalid_version",
                    "translation_kwargs": {"version": str(version), "max_backups": "3"},
                }
            )

            with pytest.raises(ServiceValidationError) as exc:
                await restore_handler(
                    ServiceCall(
                        hass,
                        DOMAIN,
                        "restore_blueprint",
                        {"entity_id": "update.test", "version": 0},
                    )
                )
            assert exc.value.translation_key == "invalid_version"
            assert exc.value.translation_placeholders is not None
            assert exc.value.translation_placeholders["version"] == "0"
            assert exc.value.translation_placeholders["max_backups"] == "3"

            with pytest.raises(ServiceValidationError) as exc:
                await restore_handler(
                    ServiceCall(
                        hass,
                        DOMAIN,
                        "restore_blueprint",
                        {"entity_id": "update.test", "version": 5},
                    )
                )
            assert exc.value.translation_key == "invalid_version"
            assert exc.value.translation_placeholders is not None
            assert exc.value.translation_placeholders["version"] == "5"
            assert exc.value.translation_placeholders["max_backups"] == "3"

            coordinator_mock.async_restore_blueprint = AsyncMock(
                return_value={
                    "success": False,
                    "translation_key": "system_error",
                    "translation_kwargs": {"error": "Disk write failed"},
                }
            )
            with pytest.raises(ServiceValidationError) as exc:
                await restore_handler(
                    ServiceCall(
                        hass,
                        DOMAIN,
                        "restore_blueprint",
                        {"entity_id": "update.test", "version": 1},
                    )
                )
            assert exc.value.translation_key == "system_error"
            assert exc.value.translation_placeholders is not None
            assert exc.value.translation_placeholders["error"] == "Disk write failed"

            coordinator_mock.async_restore_blueprint = AsyncMock(
                return_value={"success": True, "translation_key": "success"}
            )
            coordinator_mock.async_request_refresh = AsyncMock()
            coordinator_mock.async_translate = AsyncMock(return_value="Success")

            result = await restore_handler(
                ServiceCall(
                    hass,
                    DOMAIN,
                    "restore_blueprint",
                    {"entity_id": "update.test", "version": 1},
                )
            )
            assert result["success"] is True
            assert coordinator_mock.async_restore_blueprint.called


@pytest.mark.asyncio
async def test_unload_entry(hass: HomeAssistant):
    """Test unloading the entry and service cleanup."""
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.options = {}
    entry.data = {}

    hass.config_entries = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)

    coordinator_mock = MagicMock()
    coordinator_mock.async_setup = AsyncMock()
    coordinator_mock.async_config_entry_first_refresh = AsyncMock()
    coordinator_mock.async_shutdown = AsyncMock()

    with (
        patch(
            "custom_components.blueprints_updater.__init__.BlueprintUpdateCoordinator",
            return_value=coordinator_mock,
        ),
        patch.object(hass.services, "has_service", return_value=False),
    ):
        await async_setup_entry(hass, entry)

    with (
        patch.object(hass.services, "has_service", return_value=True),
        patch.object(hass.services, "async_remove") as mock_remove,
    ):
        await async_unload_entry(hass, entry)

        assert entry.entry_id not in hass.data[DOMAIN].get("coordinators", {})
        assert mock_remove.called
        coordinator_mock.async_shutdown.assert_awaited_once()

    hass.data[DOMAIN].setdefault("coordinators", {})[entry.entry_id] = coordinator_mock
    with (
        patch.object(hass.services, "has_service", return_value=False),
        patch("custom_components.blueprints_updater.__init__._LOGGER") as mock_logger,
    ):
        await async_unload_entry(hass, entry)
        mock_logger.debug.assert_any_call(
            "Expected %s.%s service to exist during unload, but it was "
            "not found. This may indicate unexpected registration or "
            "unload ordering.",
            DOMAIN,
            "reload",
        )


@pytest.mark.asyncio
async def test_restore_handler_multi_coordinator_selection(hass: HomeAssistant):
    """Ensure restore handler selects the correct coordinator based on entity's config_entry_id."""
    entry_one = MagicMock()
    entry_one.entry_id = "entry_one"
    entry_one.options = {}
    entry_one.data = {}
    entry_two = MagicMock()
    entry_two.entry_id = "entry_two"
    entry_two.options = {}
    entry_two.data = {}

    coordinator_one = MagicMock(spec=BlueprintUpdateCoordinator)
    coordinator_one.config_entry = entry_one
    coordinator_one.data = {}

    coordinator_two = MagicMock(spec=BlueprintUpdateCoordinator)
    coordinator_two.config_entry = entry_two
    coordinator_two.data = {}

    _setup_test_coordinator(hass, entry_one.entry_id, coordinator_one)
    _setup_test_coordinator(hass, entry_two.entry_id, coordinator_two)

    mock_entity_registry = MagicMock()

    with (
        patch("homeassistant.core.async_get_hass_or_none", return_value=hass),
        patch(
            "custom_components.blueprints_updater.__init__.BlueprintUpdateCoordinator"
        ) as mock_coord_class,
        patch(
            "custom_components.blueprints_updater.__init__.async_register_admin_service"
        ) as mock_register,
        patch.object(hass.services, "has_service", return_value=False),
        patch("homeassistant.helpers.entity_registry.async_get", return_value=mock_entity_registry),
    ):
        mock_coord_class.return_value = coordinator_one
        mock_coord_class.generate_unique_id = BlueprintUpdateCoordinator.generate_unique_id
        hass.config_entries = MagicMock()
        hass.config_entries.async_forward_entry_setups = AsyncMock()
        await async_setup(hass, {})
        await async_setup_entry(hass, entry_one)

        mock_coord_class.return_value = coordinator_two
        await async_setup_entry(hass, entry_two)

        restore_handler = next(
            (
                call.args[3] if len(call.args) > 3 else call.kwargs.get("service_func")
                for call in mock_register.call_args_list
                if (len(call.args) > 2 and call.args[2] == "restore_blueprint")
                or call.kwargs.get("service") == "restore_blueprint"
            ),
            None,
        )

        entity_entry = MagicMock()
        entity_entry.domain = "update"
        entity_entry.config_entry_id = "entry_two"
        entity_entry.unique_id = BlueprintUpdateCoordinator.generate_unique_id(
            "entry_two", "two.yaml"
        )
        mock_entity_registry.async_get.return_value = entity_entry

        coordinator_two.data = {"two.yaml": {"relative_path": "two.yaml", "backups_count": 3}}
        coordinator_two.async_restore_blueprint = AsyncMock(
            return_value={"success": True, "message": "Success"}
        )

        assert restore_handler is not None
        await restore_handler(
            ServiceCall(hass, DOMAIN, "restore_blueprint", {"entity_id": "update.two"})
        )
        coordinator_two.async_restore_blueprint.assert_called_once()
        coordinator_one.async_restore_blueprint.assert_not_called()

        hass.data[DOMAIN]["coordinators"].pop("entry_two")
        with pytest.raises(ServiceValidationError) as exc:
            await restore_handler(
                ServiceCall(hass, DOMAIN, "restore_blueprint", {"entity_id": "update.two"})
            )
        assert exc.value.translation_key == "not_found"


@pytest.mark.asyncio
async def test_async_update_all_handler_fetches_remote_content(hass: HomeAssistant):
    """Ensure update_all fetches missing remote content if updatable is True."""
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.options = {}
    entry.data = {}

    coordinator = MagicMock(spec=BlueprintUpdateCoordinator)
    coordinator.config_entry = entry
    coordinator.data = {
        "test.yaml": {
            "relative_path": "test.yaml",
            "updatable": True,
            "remote_content": None,
        }
    }

    _setup_test_coordinator(hass, entry.entry_id, coordinator)

    mock_coordinator = MagicMock()
    mock_coordinator.data = {
        "test.yaml": {
            "relative_path": "test.yaml",
            "updatable": True,
            "remote_content": None,
        }
    }
    mock_coordinator.async_setup = AsyncMock()
    mock_coordinator.async_config_entry_first_refresh = AsyncMock()
    with (
        patch(
            "custom_components.blueprints_updater.__init__.BlueprintUpdateCoordinator",
            return_value=mock_coordinator,
        ),
        patch(
            "custom_components.blueprints_updater.__init__.async_register_admin_service"
        ) as mock_register,
        patch.object(hass.services, "has_service", return_value=False),
    ):
        hass.config_entries = MagicMock()
        hass.config_entries.async_forward_entry_setups = AsyncMock()
        await async_setup(hass, {})
        await async_setup_entry(hass, entry)

        update_all_handler = next(
            (
                call.args[3] if len(call.args) > 3 else call.kwargs.get("service_func")
                for call in mock_register.call_args_list
                if (len(call.args) > 2 and call.args[2] == "update_all")
                or call.kwargs.get("service") == "update_all"
            ),
            None,
        )

        mock_coordinator.async_fetch_blueprint = AsyncMock()
        mock_coordinator.async_install_blueprint = AsyncMock()
        mock_coordinator.async_reload_services = AsyncMock()
        mock_coordinator.async_request_refresh = AsyncMock()

        assert update_all_handler is not None
        await update_all_handler(ServiceCall(hass, DOMAIN, "update_all", {}))

        mock_coordinator.async_fetch_blueprint.assert_called_once_with("test.yaml", force=True)


@pytest.mark.asyncio
async def test_async_update_all_handler_continues_on_failure(hass: HomeAssistant):
    """Ensure update_all continues to next blueprint if one fails."""
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.options = {}
    entry.data = {}

    mock_coordinator = MagicMock()
    mock_coordinator.config_entry = entry
    mock_coordinator.data = {
        "fail.yaml": {
            "domain": FunctionalDomain.SCRIPT,
            "relative_path": "fail.yaml",
            "updatable": True,
            "remote_content": "...",
            "last_error": None,
        },
        "success.yaml": {
            "domain": FunctionalDomain.AUTOMATION,
            "relative_path": "success.yaml",
            "updatable": True,
            "remote_content": "...",
            "last_error": None,
        },
    }

    _setup_test_coordinator(hass, entry.entry_id, mock_coordinator)

    mock_coordinator.async_setup = AsyncMock()
    mock_coordinator.async_config_entry_first_refresh = AsyncMock()

    with (
        patch(
            "custom_components.blueprints_updater.__init__.BlueprintUpdateCoordinator",
            return_value=mock_coordinator,
        ),
        patch(
            "custom_components.blueprints_updater.__init__.async_register_admin_service"
        ) as mock_register,
        patch.object(hass.services, "has_service", return_value=False),
    ):
        hass.config_entries = MagicMock()
        hass.config_entries.async_forward_entry_setups = AsyncMock()
        await async_setup(hass, {})
        await async_setup_entry(hass, entry)

        update_all_handler = next(
            (
                call.args[3] if len(call.args) > 3 else call.kwargs.get("service_func")
                for call in mock_register.call_args_list
                if (len(call.args) > 2 and call.args[2] == "update_all")
                or call.kwargs.get("service") == "update_all"
            ),
            None,
        )

        async def mock_install(path: str, *args: Any, **kwargs: Any):
            """Mock install blueprint."""
            if path == "fail.yaml":
                raise ValueError("Update failed")
            return

        mock_coordinator.async_install_blueprint = AsyncMock(side_effect=mock_install)
        mock_coordinator.async_reconcile_reload_services = AsyncMock()
        mock_coordinator.async_request_refresh = AsyncMock()

        assert update_all_handler is not None
        await update_all_handler(ServiceCall(hass, DOMAIN, "update_all", {}))

        assert mock_coordinator.async_install_blueprint.call_count == 2

        mock_coordinator.async_reconcile_reload_services.assert_awaited_once_with(
            {FunctionalDomain.AUTOMATION}
        )
        mock_coordinator.async_request_refresh.assert_called_once()


@pytest.mark.asyncio
async def test_async_update_options_missing_coordinator_returns(hass: HomeAssistant):
    """An options update for an unloaded entry is a no-op, not a KeyError."""
    entry = MagicMock()
    entry.entry_id = "missing_entry"
    entry.options = {"update_interval": 12}
    coordinators: dict[str, BlueprintUpdateCoordinator] = {}
    hass.data.setdefault(DOMAIN, {})["coordinators"] = coordinators

    await async_update_options(hass, entry)


@pytest.mark.asyncio
async def test_async_update_options_refreshes_coordinator(hass: HomeAssistant):
    """Test that async_update_options refreshes the coordinator's config entry and interval."""
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.options = {"update_interval": 12}

    coordinator_mock = MagicMock(spec=BlueprintUpdateCoordinator)
    coordinator_mock.config_entry = MagicMock()
    coordinator_mock.async_request_refresh = AsyncMock()

    _setup_test_coordinator(hass, entry.entry_id, coordinator_mock)

    await async_update_options(hass, entry)

    assert coordinator_mock.config_entry == entry
    assert coordinator_mock.update_interval == timedelta(hours=12)
    assert coordinator_mock.async_request_refresh.called


@pytest.mark.asyncio
async def test_async_update_options_guard_transitions(hass: HomeAssistant):
    """Disabling cancels the guard; enabling schedules a forced pass."""
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.options = {"update_interval": 12}

    coordinator_mock = MagicMock(spec=BlueprintUpdateCoordinator)
    coordinator_mock.async_request_refresh = AsyncMock()
    coordinator_mock.async_cancel_post_update_compatibility_guard = AsyncMock()
    coordinator_mock.async_clear_incompatibility_issues = MagicMock()
    coordinator_mock.async_schedule_post_update_compatibility_guard = MagicMock()
    coordinator_mock.check_compatibility = False
    # Cached enabled while the property already reads disabled (HA mutated
    # options first): this is the enabled-to-disabled transition quadrant.
    coordinator_mock._check_compatibility_cached = True

    _setup_test_coordinator(hass, entry.entry_id, coordinator_mock)

    await async_update_options(hass, entry)
    coordinator_mock.async_cancel_post_update_compatibility_guard.assert_awaited_once()
    coordinator_mock.async_clear_incompatibility_issues.assert_called_once()
    coordinator_mock.async_schedule_post_update_compatibility_guard.assert_not_called()
    assert coordinator_mock._check_compatibility_cached is False

    entry.options = {"update_interval": 6}
    await async_update_options(hass, entry)
    coordinator_mock.async_cancel_post_update_compatibility_guard.assert_awaited_once()
    coordinator_mock.async_clear_incompatibility_issues.assert_called_once()

    # Re-enable: Core mutates entry.options before firing the listener, so
    # the property already reads True while the cache still holds False.
    coordinator_mock.check_compatibility = True
    await async_update_options(hass, entry)
    coordinator_mock.async_schedule_post_update_compatibility_guard.assert_called_once_with(
        force=True
    )
    assert coordinator_mock._check_compatibility_cached is True


def _real_coordinator_with_entry(hass: HomeAssistant, *, enabled: bool):
    """Build a real coordinator whose entry starts with compatibility state."""
    options = {CONF_CHECK_COMPATIBILITY: enabled}
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options=options,
        entry_id="test_entry",
    )
    with patch("homeassistant.helpers.frame.report_usage"):
        coordinator = BlueprintUpdateCoordinator(hass, entry, timedelta(hours=24))
    _setup_test_coordinator(hass, entry.entry_id, coordinator)
    return entry, coordinator, options


@pytest.mark.asyncio
async def test_async_update_options_first_enable_from_disabled_real_coordinator(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
):
    """The first enable after a disabled start schedules the forced pass."""
    import asyncio

    entry, coordinator, options = _real_coordinator_with_entry(hass, enabled=False)
    # Construction captured the initial disabled value before any update.
    assert coordinator._check_compatibility_cached is False
    assert coordinator.check_compatibility is False
    schedule = MagicMock()
    monkeypatch.setattr(coordinator, "async_request_refresh", AsyncMock())
    monkeypatch.setattr(coordinator, "async_schedule_post_update_compatibility_guard", schedule)
    monkeypatch.setattr(coordinator, "async_cancel_post_update_compatibility_guard", AsyncMock())
    monkeypatch.setattr(coordinator, "async_clear_incompatibility_issues", MagicMock())

    # Mirror HA: mutate the shared entry options, then fire the listener.
    options[CONF_CHECK_COMPATIBILITY] = True
    assert entry.options[CONF_CHECK_COMPATIBILITY] is True
    assert coordinator.check_compatibility is True
    await asyncio.wait_for(async_update_options(hass, entry), timeout=10)

    assert coordinator.check_compatibility is True
    assert coordinator._check_compatibility_cached is True
    schedule.assert_called_once_with(force=True)


@pytest.mark.asyncio
async def test_async_update_options_cancelled_refresh_still_schedules_forced_guard(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
):
    """Cancelling the enable refresh still schedules the forced pass."""
    import asyncio

    entry, coordinator, options = _real_coordinator_with_entry(hass, enabled=False)
    schedule = MagicMock()
    started = asyncio.Event()
    release = asyncio.Event()

    async def _gated_refresh():
        """Block until released, then return."""
        started.set()
        await release.wait()

    monkeypatch.setattr(coordinator, "async_request_refresh", AsyncMock(side_effect=_gated_refresh))
    monkeypatch.setattr(coordinator, "async_schedule_post_update_compatibility_guard", schedule)
    monkeypatch.setattr(coordinator, "async_cancel_post_update_compatibility_guard", AsyncMock())
    monkeypatch.setattr(coordinator, "async_clear_incompatibility_issues", MagicMock())

    options[CONF_CHECK_COMPATIBILITY] = True
    assert entry.options[CONF_CHECK_COMPATIBILITY] is True
    assert coordinator.check_compatibility is True
    task = asyncio.create_task(async_update_options(hass, entry))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        task.cancel()
    except BaseException:
        release.set()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, timeout=10)
        raise
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    schedule.assert_called_once_with(force=True)


@pytest.mark.asyncio
async def test_async_update_options_overlapping_transitions_latest_enable_wins(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
):
    """A stale enable listener cannot schedule after disable+re-enable."""
    import asyncio

    entry, coordinator, options = _real_coordinator_with_entry(hass, enabled=False)
    entered_first = asyncio.Event()
    release_first = asyncio.Event()
    later_done = asyncio.Event()
    refresh_calls = 0

    async def gated_refresh() -> None:
        """Gate only the first listener's refresh."""
        nonlocal refresh_calls
        refresh_calls += 1
        if refresh_calls == 1:
            entered_first.set()
            await release_first.wait()
        else:
            later_done.set()

    schedule = MagicMock()
    monkeypatch.setattr(coordinator, "async_request_refresh", gated_refresh)
    monkeypatch.setattr(coordinator, "async_schedule_post_update_compatibility_guard", schedule)
    monkeypatch.setattr(coordinator, "async_cancel_post_update_compatibility_guard", AsyncMock())
    monkeypatch.setattr(coordinator, "async_clear_incompatibility_issues", MagicMock())

    async def _fire_listener() -> None:
        """Fire one options listener task, mirroring HA's update dispatch."""
        await async_update_options(hass, entry)

    first_task: asyncio.Task[None] | None = None
    try:
        options[CONF_CHECK_COMPATIBILITY] = True
        assert entry.options[CONF_CHECK_COMPATIBILITY] is True
        assert coordinator.check_compatibility is True
        first_task = asyncio.create_task(_fire_listener())
        await asyncio.wait_for(entered_first.wait(), timeout=10)

        # Disable completes while the first enable is still refreshing.
        later_done.clear()
        options[CONF_CHECK_COMPATIBILITY] = False
        await asyncio.wait_for(_fire_listener(), timeout=10)
        await asyncio.wait_for(later_done.wait(), timeout=10)
        schedule.assert_not_called()

        # The second enable completes and is the only one to schedule.
        options[CONF_CHECK_COMPATIBILITY] = True
        await asyncio.wait_for(_fire_listener(), timeout=10)
        schedule.assert_called_once_with(force=True)
    except BaseException:
        release_first.set()
        if first_task is not None and not first_task.done():
            first_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(first_task, timeout=10)
        raise
    release_first.set()
    # Let the stale first listener finish; it must not schedule again.
    assert first_task is not None
    await asyncio.wait_for(first_task, timeout=10)
    schedule.assert_called_once_with(force=True)


@pytest.mark.asyncio
async def test_async_update_options_stale_disable_listener_skips_clear_for_replacement(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
):
    """A discarded coordinator's listener must not clear replacement issues."""
    import asyncio

    entry, coordinator, options = _real_coordinator_with_entry(hass, enabled=True)
    options[CONF_CHECK_COMPATIBILITY] = False
    clear = MagicMock()
    entered_cancel = asyncio.Event()
    release_cancel = asyncio.Event()

    async def _gated_cancel():
        """Block the disable-path cancel until released."""
        entered_cancel.set()
        await release_cancel.wait()

    monkeypatch.setattr(
        coordinator,
        "async_cancel_post_update_compatibility_guard",
        AsyncMock(side_effect=_gated_cancel),
    )
    monkeypatch.setattr(coordinator, "async_clear_incompatibility_issues", clear)
    refresh_mock = AsyncMock()
    monkeypatch.setattr(coordinator, "async_request_refresh", refresh_mock)

    task = asyncio.create_task(async_update_options(hass, entry))
    try:
        await asyncio.wait_for(entered_cancel.wait(), timeout=10)
        # Replacement coordinator registers while the old listener waits.
        replacement = MagicMock()
        hass.data[DOMAIN]["coordinators"][entry.entry_id] = replacement
    finally:
        release_cancel.set()
    await asyncio.wait_for(task, timeout=10)

    clear.assert_not_called()
    replacement.async_clear_incompatibility_issues.assert_not_called()
    # The stale listener must not refresh the discarded coordinator either.
    refresh_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_async_update_options_superseded_disable_skips_refresh(hass, monkeypatch):
    """A disable waiting on cancellation cannot refresh after re-enable."""
    import asyncio

    entry, coordinator, options = _real_coordinator_with_entry(hass, enabled=True)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def cancel_guard():
        """Pause the disable listener until after re-enable completes."""
        entered.set()
        await release.wait()

    refresh = AsyncMock()
    monkeypatch.setattr(coordinator, "async_request_refresh", refresh)
    monkeypatch.setattr(coordinator, "async_cancel_post_update_compatibility_guard", cancel_guard)
    monkeypatch.setattr(coordinator, "async_schedule_post_update_compatibility_guard", MagicMock())
    options[CONF_CHECK_COMPATIBILITY] = False
    stale = asyncio.create_task(async_update_options(hass, entry))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        options[CONF_CHECK_COMPATIBILITY] = True
        await async_update_options(hass, entry)
    finally:
        release.set()
        await asyncio.wait_for(stale, timeout=10)
    refresh.assert_awaited_once()

    await async_update_options(hass, entry)
    assert refresh.await_count == 2


@pytest.mark.asyncio
async def test_init_unload_path(hass: HomeAssistant):
    """Test unloading entry in __init__.py."""
    entry = MagicMock()
    entry.entry_id = "test_entry"

    mock_coord = MagicMock()
    mock_coord.async_shutdown = AsyncMock()
    hass.data[DOMAIN] = {"coordinators": {"test_entry": mock_coord}}

    hass.config_entries = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)

    assert await async_unload_entry(hass, entry) is True
    assert "test_entry" not in hass.data[DOMAIN]["coordinators"]
    mock_coord.async_shutdown.assert_awaited_once()


@pytest.mark.asyncio
async def test_restore_blueprint_fails_with_legacy_id(hass: HomeAssistant):
    """Ensure restore fails when only legacy-style unique IDs exist in the registry.

    Legacy ID format was: f"{DOMAIN}-{blueprint_path}"
    """
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.options = {}
    entry.data = {}

    coordinator_mock = MagicMock(spec=BlueprintUpdateCoordinator)
    coordinator_mock.config_entry = entry
    coordinator_mock.data = {"test.yaml": {"relative_path": "test.yaml", "updatable": True}}

    _setup_test_coordinator(hass, entry.entry_id, coordinator_mock)

    with (
        patch(
            "custom_components.blueprints_updater.__init__.BlueprintUpdateCoordinator",
            return_value=coordinator_mock,
        ) as mock_coord_class,
        patch(
            "custom_components.blueprints_updater.__init__.async_register_admin_service"
        ) as mock_register,
        patch.object(hass.services, "has_service", return_value=False),
        patch("homeassistant.helpers.entity_registry.async_get") as mock_er,
    ):
        mock_coord_class.generate_unique_id = BlueprintUpdateCoordinator.generate_unique_id
        hass.config_entries = MagicMock()
        hass.config_entries.async_forward_entry_setups = AsyncMock()
        await async_setup(hass, {})
        await async_setup_entry(hass, entry)

        restore_handler = next(
            (
                call.args[3] if len(call.args) > 3 else call.kwargs.get("service_func")
                for call in mock_register.call_args_list
                if (len(call.args) > 2 and call.args[2] == "restore_blueprint")
                or call.kwargs.get("service") == "restore_blueprint"
            ),
            None,
        )

        assert restore_handler is not None

        good_entity = MagicMock()
        good_entity.domain = "update"
        good_entity.config_entry_id = entry.entry_id
        good_entity.unique_id = f"{DOMAIN}-test.yaml"

        mock_er.return_value.async_get.return_value = good_entity

        with pytest.raises(ServiceValidationError) as exc:
            await restore_handler(
                ServiceCall(hass, DOMAIN, "restore_blueprint", {"entity_id": "update.test"})
            )
        assert exc.value.translation_key == "not_found"
