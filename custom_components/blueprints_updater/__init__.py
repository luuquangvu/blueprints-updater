"""Blueprints Updater integration for Home Assistant."""

import asyncio
import inspect
import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EVENT_CORE_CONFIG_UPDATE,
    Platform,
)
from homeassistant.core import Event, HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import translation
from homeassistant.helpers.entity_registry import EntityRegistry
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
)
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN, IntegrationService
from .coordinator import BlueprintUpdateCoordinator
from .ha_compat import vol
from .network import async_warm_http2_support
from .utils import get_update_interval, normalize_domain

try:
    _ADMIN_SVC_SIG = inspect.signature(async_register_admin_service)
    _SUPPORTS_RESPONSE_AVAILABLE = "supports_response" in _ADMIN_SVC_SIG.parameters
except (ValueError, TypeError, AttributeError):
    _SUPPORTS_RESPONSE_AVAILABLE = False

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.UPDATE]


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, _: ConfigType) -> bool:
    """Set up the Blueprints Updater component.

    Args:
        hass: HomeAssistant instance.
        _: Unused config object.

    Returns:
        True if initialization was successful.

    """

    def _clear_cache(_: Event) -> None:
        """Clear translation cache on config update."""
        if DOMAIN not in hass.data:
            return

        if "translation_cache" in hass.data[DOMAIN]:
            _LOGGER.debug("Clearing Blueprints Updater translation cache due to config change")
            hass.data[DOMAIN]["translation_cache"] = {}

        for active_coordinator in hass.data[DOMAIN].get("coordinators", {}).values():
            if hasattr(active_coordinator, "clear_translations"):
                active_coordinator.clear_translations()

    hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, _clear_cache)

    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Blueprints Updater from a config entry.

    Args:
        hass: HomeAssistant instance.
        entry: Configuration entry from the user.

    Returns:
        True if the entry was set up successfully.

    """
    _LOGGER.debug("Setting up Blueprints Updater entry: %s", entry.entry_id)

    if entry.data:
        _LOGGER.info("Migrating configuration data to options for %s", entry.entry_id)
        hass.config_entries.async_update_entry(
            entry, data={}, options={**entry.options, **entry.data}
        )

    interval_hours = get_update_interval(entry)

    blueprint_coordinator = BlueprintUpdateCoordinator(
        hass,
        entry,
        timedelta(hours=interval_hours),
    )
    coordinators = hass.data.setdefault(DOMAIN, {}).setdefault("coordinators", {})
    platform_forwarding_started = False

    async def _async_rollback_setup() -> None:
        """Release resources acquired during a partial config-entry setup.

        Rollback failures are logged and swallowed so they never mask the
        original setup error (or cancellation) being handled by the caller.
        The coordinator is always dropped from the registry: setup failed,
        so no loaded entry owns it and a retry creates a fresh coordinator.
        """
        try:
            if platform_forwarding_started:
                try:
                    await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
                except Exception:
                    _LOGGER.exception(
                        "Failed to unload platforms during setup rollback for entry %s",
                        entry.entry_id,
                    )
        finally:
            if coordinators.get(entry.entry_id) is blueprint_coordinator:
                del coordinators[entry.entry_id]
            try:
                await blueprint_coordinator.async_shutdown()
            except Exception:
                _LOGGER.exception(
                    "Failed to shut down coordinator during setup rollback for entry %s",
                    entry.entry_id,
                )

    try:
        await blueprint_coordinator.async_setup()
        await async_warm_http2_support(hass)
        await blueprint_coordinator.async_config_entry_first_refresh()
        coordinators[entry.entry_id] = blueprint_coordinator
        platform_forwarding_started = True
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        _async_register_services(hass)
        entry.async_on_unload(entry.add_update_listener(async_update_options))
        blueprint_coordinator.setup_complete = True
        blueprint_coordinator.async_set_updated_data(blueprint_coordinator.data)

        @callback
        def _on_ha_started(_: HomeAssistant) -> None:
            """Trigger post-update compatibility check on Home Assistant startup.

            Args:
                _: HomeAssistant instance passed by async_at_started.

            """
            if hasattr(blueprint_coordinator, "async_schedule_post_update_compatibility_guard"):
                blueprint_coordinator.async_schedule_post_update_compatibility_guard()
            elif getattr(blueprint_coordinator, "check_compatibility", False) and hasattr(
                blueprint_coordinator, "async_run_post_update_compatibility_guard"
            ):
                coro = blueprint_coordinator.async_run_post_update_compatibility_guard()
                if inspect.isawaitable(coro):
                    blueprint_coordinator._post_ha_update_task = hass.async_create_background_task(
                        coro,
                        name=f"{DOMAIN}_post_ha_update_check",
                    )

        entry.async_on_unload(async_at_started(hass, _on_ha_started))
    except asyncio.CancelledError:
        await _async_rollback_setup()
        raise
    except Exception as err:
        _LOGGER.debug("Setup failed for entry %s, performing rollback: %s", entry.entry_id, err)
        await _async_rollback_setup()
        raise

    return True


def _async_register_services(hass: HomeAssistant) -> None:
    """Register custom services for the integration.

    Args:
        hass: HomeAssistant instance.

    """

    def _get_coordinators() -> list[BlueprintUpdateCoordinator]:
        """Get all available coordinators from hass data.

        Returns:
            List of BlueprintUpdateCoordinator instances.

        """
        return list(hass.data.get(DOMAIN, {}).get("coordinators", {}).values())

    async def _translate(key: str, category: str = "exceptions", **kwargs: str) -> str:
        """Translate a key using the coordinator if available, otherwise fallback.

        Args:
            key: Translation key.
            category: Translation category (e.g. 'exceptions', 'common').
            **kwargs: Placeholder values.

        Returns:
            Translated string.

        """
        coordinators = _get_coordinators()
        if coordinators:
            return await coordinators[0].async_translate(key, category=category, **kwargs)

        lang = getattr(hass.config, "language", "en")
        cache_key = (lang, category)
        cache = hass.data.setdefault(DOMAIN, {}).setdefault("translation_cache", {})

        if cache_key not in cache:
            try:
                cache[cache_key] = await translation.async_get_translations(
                    hass, lang, category, [DOMAIN]
                )
            except (OSError, ValueError) as err:
                _LOGGER.debug(
                    "Could not load translations for %s %s during setup: %s",
                    DOMAIN,
                    category,
                    err,
                )
                cache[cache_key] = {}

        translations = cache[cache_key]

        msg = translations.get(f"component.{DOMAIN}.{category}.{key}.message") or translations.get(
            f"component.{DOMAIN}.{category}.{key}", key
        )

        try:
            return msg.format(**kwargs) if kwargs else msg
        except (KeyError, ValueError, IndexError) as err:
            _LOGGER.debug("Error formatting translation for %s: %s", key, err)
            return msg

    async def async_import_blueprint_handler(call: ServiceCall) -> None:
        """Handle the import blueprint action."""
        url = call.data.get("url")
        confirm = call.data.get("confirm", False)

        if not url:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="missing_url",
            )

        coordinators = _get_coordinators()
        if not coordinators:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="no_coordinator",
            )

        active_coordinator = coordinators[0]
        await active_coordinator.async_import_blueprint(url, confirm=confirm)

    async def async_reload_action_handler(_: ServiceCall) -> None:
        """Handle the reload action call."""
        for active_coordinator in _get_coordinators():
            await active_coordinator.async_request_refresh()

    async def async_check_compatibility_handler(_: ServiceCall) -> None:
        """Handle checking blueprints compatibility against Home Assistant Core."""
        for active_coordinator in _get_coordinators():
            try:
                await active_coordinator.async_run_post_update_compatibility_guard(force=True)
            except Exception:
                _LOGGER.exception(
                    "Error checking blueprint compatibility for entry %s",
                    active_coordinator.config_entry.entry_id,
                )

    async def async_restore_blueprint_handler(call: ServiceCall) -> dict:
        """Handle the restore blueprint action."""
        entity_id = call.data.get("entity_id")
        if not entity_id:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="missing_entity_id",
            )

        entity_registry: EntityRegistry = er.async_get(hass)
        entity_entry = entity_registry.async_get(entity_id)
        if not entity_entry or entity_entry.domain != "update":
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_entity",
            )

        config_entry_id = entity_entry.config_entry_id
        active_coordinator = (
            hass.data.get(DOMAIN, {}).get("coordinators", {}).get(config_entry_id)
            if config_entry_id
            else None
        )

        if not active_coordinator:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="not_found",
            )

        target_path = None
        for path, info in active_coordinator.data.items():
            relative_path = info.get("relative_path")
            if not relative_path:
                _LOGGER.debug("Skipping blueprint without relative_path: %s", path)
                continue

            expected_id = BlueprintUpdateCoordinator.generate_unique_id(
                active_coordinator.config_entry.entry_id, relative_path
            )
            if entity_entry.unique_id == expected_id:
                target_path = path
                break

        if not target_path:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="not_found",
            )

        version = int(call.data.get("version", 1))
        config_entry = active_coordinator.config_entry
        if not config_entry:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="system_error",
                translation_placeholders={"error": "Config entry not found"},
            )

        result = await active_coordinator.async_restore_blueprint(target_path, version=version)
        if not result.get("success"):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key=result.get("translation_key", "system_error"),
                translation_placeholders=result.get("translation_kwargs", {}),
            )

        key = result.pop("translation_key", "success")
        kwargs = result.pop("translation_kwargs", {})
        result["message"] = await _translate(key, **kwargs)
        return result

    restore_schema = vol.Schema(
        {
            vol.Required("entity_id"): cv.entity_id,
            vol.Optional("version", default=1): vol.All(
                vol.Coerce(int),
                NumberSelector(
                    NumberSelectorConfig(
                        mode=NumberSelectorMode.BOX,
                    )
                ),
            ),
        }
    )

    async def async_update_all_handler(call: ServiceCall) -> None:
        """Handle updating all available blueprints."""
        coordinators = _get_coordinators()
        if not coordinators:
            return

        backup_pref = call.data.get("backup", True)

        for active_coordinator in coordinators:
            try:
                targets = [
                    (path, info)
                    for path, info in active_coordinator.data.items()
                    if info.get("updatable") and not info.get("last_error")
                ]

                if not targets:
                    continue

                config_entry = active_coordinator.config_entry
                if not config_entry:
                    continue

                _LOGGER.info(
                    "Starting bulk update for up to %d blueprints in %s",
                    len(targets),
                    config_entry.entry_id,
                )

                updated_domains: set[str] = set()
                for path, info in targets:
                    try:
                        remote_content = info.get("remote_content")

                        if remote_content is None:
                            _LOGGER.debug("Fetching missing content for bulk update of %s", path)
                            await active_coordinator.async_fetch_blueprint(path, force=True)
                            info = active_coordinator.data.get(path, info)
                            remote_content = info.get("remote_content")

                        if isinstance(remote_content, str) and remote_content:
                            await active_coordinator.async_install_blueprint(
                                path, remote_content, reload_services=False, backup=backup_pref
                            )
                            updated_domains.add(normalize_domain(info.get("domain")))
                    except Exception:
                        _LOGGER.exception(
                            "Failed to update blueprint path %s",
                            path,
                        )
                        continue

                if updated_domains:
                    await active_coordinator.async_reconcile_reload_services(updated_domains)
                    await active_coordinator.async_request_refresh()
            except Exception:
                config_entry = getattr(active_coordinator, "config_entry", None)
                entry_id = (
                    getattr(config_entry, "entry_id", "unknown") if config_entry else "unknown"
                )
                _LOGGER.exception(
                    "Failed to update blueprints for config entry %s",
                    entry_id,
                )

    registered_services = []
    try:
        if not hass.services.has_service(DOMAIN, IntegrationService.IMPORT_BLUEPRINT):
            async_register_admin_service(
                hass,
                DOMAIN,
                IntegrationService.IMPORT_BLUEPRINT,
                async_import_blueprint_handler,
                schema=vol.Schema(
                    {
                        vol.Required("url"): cv.string,
                        vol.Required("confirm", default=False): cv.boolean,
                    }
                ),
            )
            registered_services.append(IntegrationService.IMPORT_BLUEPRINT)

        if not hass.services.has_service(DOMAIN, IntegrationService.RELOAD):
            async_register_admin_service(
                hass,
                DOMAIN,
                IntegrationService.RELOAD,
                async_reload_action_handler,
            )
            registered_services.append(IntegrationService.RELOAD)

        if not hass.services.has_service(DOMAIN, IntegrationService.RESTORE_BLUEPRINT):
            restore_kwargs: dict = {"schema": restore_schema}
            if _SUPPORTS_RESPONSE_AVAILABLE:
                restore_kwargs["supports_response"] = SupportsResponse.ONLY
            async_register_admin_service(
                hass,
                DOMAIN,
                IntegrationService.RESTORE_BLUEPRINT,
                async_restore_blueprint_handler,
                **restore_kwargs,
            )
            registered_services.append(IntegrationService.RESTORE_BLUEPRINT)

        if not hass.services.has_service(DOMAIN, IntegrationService.UPDATE_ALL):
            async_register_admin_service(
                hass,
                DOMAIN,
                IntegrationService.UPDATE_ALL,
                async_update_all_handler,
                schema=vol.Schema({vol.Optional("backup", default=True): cv.boolean}),
            )
            registered_services.append(IntegrationService.UPDATE_ALL)

        if not hass.services.has_service(DOMAIN, IntegrationService.CHECK_COMPATIBILITY):
            async_register_admin_service(
                hass,
                DOMAIN,
                IntegrationService.CHECK_COMPATIBILITY,
                async_check_compatibility_handler,
            )
            registered_services.append(IntegrationService.CHECK_COMPATIBILITY)
    except asyncio.CancelledError:
        raise
    except Exception as err:
        _LOGGER.debug(
            "Service registration failed, rolling back: %s (Error: %s)",
            registered_services,
            err,
        )
        for service in registered_services:
            hass.services.async_remove(DOMAIN, service)
        raise


async def async_update_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Update options for a config entry.

    Args:
        hass: HomeAssistant instance.
        entry: Configuration entry.

    """
    _LOGGER.debug("Updating options for Blueprints Updater entry: %s", entry.entry_id)
    coordinators = (hass.data.get(DOMAIN) or {}).get("coordinators") or {}
    blueprint_coordinator = coordinators.get(entry.entry_id)
    if blueprint_coordinator is None:
        return
    # HA has already mutated entry.options before firing this listener, so
    # read the pre-transition value from the coordinator's cache instead.
    was_enabled = getattr(
        blueprint_coordinator,
        "_check_compatibility_cached",
        blueprint_coordinator.check_compatibility,
    )
    interval_hours = get_update_interval(entry)
    blueprint_coordinator.config_entry = entry
    blueprint_coordinator.update_interval = timedelta(hours=interval_hours)
    is_enabled = blueprint_coordinator.check_compatibility
    blueprint_coordinator._check_compatibility_cached = is_enabled
    # Transition token: only the latest enable may schedule the forced pass.
    transition_token = getattr(blueprint_coordinator, "_compat_transition_token", 0)
    if is_enabled != was_enabled:
        transition_token += 1
        blueprint_coordinator._compat_transition_token = transition_token
        blueprint_coordinator._compat_cleanup_pending = not is_enabled

    if not is_enabled and blueprint_coordinator._compat_cleanup_pending is True:
        await blueprint_coordinator.async_cancel_post_update_compatibility_guard()
        # Re-check before clearing: a re-enable may have landed during cancel;
        # a discarded coordinator must not clear the replacement's issues.
        coordinators_now = (hass.data.get(DOMAIN) or {}).get("coordinators") or {}
        if (
            not blueprint_coordinator.check_compatibility
            and blueprint_coordinator._compat_cleanup_pending
            and coordinators_now.get(entry.entry_id) is blueprint_coordinator
            and transition_token == getattr(blueprint_coordinator, "_compat_transition_token", 0)
        ):
            blueprint_coordinator.async_clear_incompatibility_issues()
            blueprint_coordinator._compat_cleanup_pending = False

    try:
        # A newer transition may supersede this listener on the same coordinator.
        coordinators_now = (hass.data.get(DOMAIN) or {}).get("coordinators") or {}
        if coordinators_now.get(
            entry.entry_id
        ) is blueprint_coordinator and transition_token == getattr(
            blueprint_coordinator, "_compat_transition_token", 0
        ):
            await blueprint_coordinator.async_request_refresh()
    finally:
        # Schedule even when the refresh is cancelled, unless this listener
        # was superseded or the coordinator was discarded (unloaded/replaced).
        coordinators = (hass.data.get(DOMAIN) or {}).get("coordinators") or {}
        if (
            is_enabled
            and not was_enabled
            and coordinators.get(entry.entry_id) is blueprint_coordinator
            and blueprint_coordinator.check_compatibility
            and transition_token == getattr(blueprint_coordinator, "_compat_transition_token", 0)
        ):
            blueprint_coordinator.async_schedule_post_update_compatibility_guard(force=True)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry.

    Args:
        hass: HomeAssistant instance.
        entry: Configuration entry.

    Returns:
        True if the entry was unloaded successfully.

    """
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok and (domain_data := hass.data.get(DOMAIN)):
        coordinators = domain_data.get("coordinators", {})
        try:
            if blueprint_coordinator := coordinators.pop(entry.entry_id, None):
                await blueprint_coordinator.async_shutdown()
        finally:
            # Core won't retry a FAILED_UNLOAD entry. Services must no longer
            # resolve a coordinator whose platforms have been unloaded.
            if not coordinators:
                domain_data.pop("translation_cache", None)
                for service in IntegrationService:
                    if hass.services.has_service(DOMAIN, service):
                        hass.services.async_remove(DOMAIN, service)
                    else:
                        _LOGGER.debug(
                            "Expected %s.%s service to exist during unload, but it was "
                            "not found. This may indicate unexpected registration or "
                            "unload ordering.",
                            DOMAIN,
                            service,
                        )

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clean up issues and resources when config entry is removed.

    Args:
        hass: HomeAssistant instance.
        entry: Configuration entry.

    """
    _LOGGER.debug("Removing Blueprints Updater entry: %s", entry.entry_id)
    issue_registry = ir.async_get(hass)
    other_entries = [
        e.entry_id
        for e in hass.config_entries.async_entries(DOMAIN)
        if getattr(e, "entry_id", None) != entry.entry_id
    ]
    for (iss_domain, iss_id), issue_entry in list(issue_registry.issues.items()):
        if iss_domain != DOMAIN:
            continue
        data = getattr(issue_entry, "data", None)
        issue_entry_id = data.get("config_entry_id") if isinstance(data, dict) else None
        if issue_entry_id == entry.entry_id or (
            not other_entries
            and issue_entry_id is None
            and BlueprintUpdateCoordinator._is_incompatible_blueprint_issue(
                iss_domain, iss_id, issue_entry
            )
        ):
            ir.async_delete_issue(hass, DOMAIN, iss_id)
