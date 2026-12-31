"""Compatibility imports for libraries provided by Home Assistant."""

from __future__ import annotations

import contextvars
import importlib
import inspect
from collections.abc import Awaitable, Callable
from types import ModuleType
from typing import TYPE_CHECKING, cast

from homeassistant.components.template import config as template_config
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store as HAStore

from .const import CURRENT_HASH_ALGORITHM_VERSION, STORAGE_KEY_HASH_ALGORITHM_VERSION


def _import_first(*module_names: str) -> ModuleType:
    """Return the first importable module from a compatibility list."""
    last_error: ModuleNotFoundError | None = None
    for module_name in module_names:
        try:
            return importlib.import_module(module_name)
        except ModuleNotFoundError as err:
            if err.name != module_name:
                raise
            last_error = err
    raise ModuleNotFoundError(
        f"None of the supported modules are installed: {', '.join(module_names)}"
    ) from last_error


def _http_library_pair(module_name: str) -> tuple[ModuleType, ModuleType]:
    """Import an HTTP client and the transport library it is paired with."""
    suffix = module_name.removeprefix("httpx") if module_name.startswith("httpx") else ""
    httpcore_name = f"httpcore{suffix}" if suffix else "httpcore"
    return importlib.import_module(module_name), importlib.import_module(httpcore_name)


def _active_http_libraries() -> tuple[ModuleType, ModuleType]:
    """Return the HTTP client and transport modules used by Home Assistant."""
    httpx_client = importlib.import_module("homeassistant.helpers.httpx_client")

    client_class = getattr(httpx_client, "HassHttpXAsyncClient", None)
    if isinstance(client_class, type):
        for base in client_class.__mro__[1:]:
            if base.__name__ == "AsyncClient":
                return _http_library_pair(base.__module__.partition(".")[0])

    for module_name in ("httpx2", "httpx"):
        if isinstance(getattr(httpx_client, module_name, None), ModuleType):
            return _http_library_pair(module_name)

    return _http_library_pair(_import_first("httpx2", "httpx").__name__)


if TYPE_CHECKING:
    import httpcore2 as httpcore
    import httpx2 as httpx
    import probatio as vol
else:
    httpx, httpcore = _active_http_libraries()
    vol = _import_first("probatio", "voluptuous")


async def async_validate_template_config(hass: HomeAssistant, config: dict[str, object]) -> object:
    """Validate one template section without reporting setup errors to the user."""
    validate_section = getattr(template_config, "async_validate_config_section", None)
    if validate_section is not None:
        return await validate_section(hass, config)

    # Core 2027.1 inlines these steps in async_validate_config. The whole-domain
    # validator logs and consumes invalid sections instead of propagating errors.
    resolve = getattr(template_config, "_async_resolve_template_config", None)
    validate = getattr(template_config, "_async_validate_triggers_and_conditions", None)
    if not inspect.iscoroutinefunction(resolve) or not inspect.iscoroutinefunction(validate):
        raise HomeAssistantError("Home Assistant template section validators are unavailable")
    section = await resolve(hass, config)
    await validate(hass, section)
    return section


# Per-task write confirmation for Store saves. A plain instance flag is
# shared by every concurrent save, so one save finishing could make a
# sibling save that never reached the backend look confirmed (or vice
# versa). A ContextVar is copied per task, keeping each caller's outcome
# attributable to its own ``async_save``.
_STORE_WRITE_SUCCEEDED: contextvars.ContextVar[bool | None] = contextvars.ContextVar(
    "blueprints_updater_store_write_succeeded", default=None
)


class Store(HAStore[dict[str, object]]):
    """Store with migration support and confirmed-write tracking."""

    @property
    def last_write_succeeded(self) -> bool | None:
        """Return whether this task's most recent save reached the backend."""
        return _STORE_WRITE_SUCCEEDED.get()

    @last_write_succeeded.setter
    def last_write_succeeded(self, value: bool | None) -> None:
        """Record the current task's write outcome."""
        _STORE_WRITE_SUCCEEDED.set(value)

    async def _async_write_data(
        self, data: dict[str, object] | str, legacy_data: dict[str, object] | None = None
    ) -> None:
        """Record whether the storage backend actually completed a write."""
        self.last_write_succeeded = False
        if isinstance(data, str):
            if legacy_data is None:
                raise TypeError("Missing legacy Home Assistant storage payload")
            # Older Core versions pass the path before the payload.
            legacy_write = cast(
                "Callable[[str, dict[str, object]], Awaitable[None]]",
                super()._async_write_data,
            )
            await legacy_write(data, legacy_data)
        else:
            await super()._async_write_data(data)
        self.last_write_succeeded = True

    async def async_save(self, data: dict[str, object]) -> None:
        """Save data and expose whether the write completed."""
        self.last_write_succeeded = None
        await super().async_save(data)

    async def _async_migrate_func(
        self,
        old_major_version: int,
        old_minor_version: int,
        old_data: dict[str, object],
    ) -> dict[str, object]:
        """Migrate storage data to newer versions.

        Args:
            old_major_version: The major version of the stored data.
            old_minor_version: The minor version of the stored data.
            old_data: The stored data dictionary.

        Returns:
            The migrated storage data dictionary.

        """
        if old_major_version < 2:
            metadata = old_data.get("metadata")
            if isinstance(metadata, dict):
                for entry in metadata.values():
                    if isinstance(entry, dict):
                        entry.pop("remote_hash", None)
                        entry.pop("etag", None)
                        entry.pop("last_modified", None)
            old_data[STORAGE_KEY_HASH_ALGORITHM_VERSION] = CURRENT_HASH_ALGORITHM_VERSION
        return old_data


__all__ = ["Store", "httpcore", "httpx", "vol"]
