"""Tests for Home Assistant compatibility imports."""

import inspect
from types import ModuleType

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.blueprints_updater import ha_compat


def test_core_storage_write_hook() -> None:
    """Detect changes to the private hook used to confirm durable writes."""
    write = ha_compat.HAStore._async_write_data
    assert inspect.iscoroutinefunction(write)
    assert tuple(inspect.signature(write).parameters) in {
        ("self", "path", "data"),
        ("self", "data"),
    }


def test_core_template_validators() -> None:
    """Verify the active Core helpers still accept the section validator's arguments."""
    module = ha_compat.template_config
    names = (
        ("async_validate_config_section",)
        if hasattr(module, "async_validate_config_section")
        else ("_async_resolve_template_config", "_async_validate_triggers_and_conditions")
    )
    for name in names:
        helper = getattr(module, name)
        assert inspect.iscoroutinefunction(helper), name
        assert tuple(inspect.signature(helper).parameters) == ("hass", "config"), name


async def test_template_section_validation(hass: HomeAssistant) -> None:
    """Check that Core returns one resolved section and propagates schema errors."""
    section = await ha_compat.async_validate_template_config(
        hass, {"sensor": [{"name": "Test", "state": "42"}]}
    )
    assert isinstance(section, dict)
    assert "sensor" in section
    with pytest.raises(ha_compat.vol.Invalid):
        await ha_compat.async_validate_template_config(hass, {"invalid_platform": []})
    # Only the event trigger platform checks for event_type. A schema-only
    # fallback would silently accept this section.
    with pytest.raises(ha_compat.vol.Invalid, match="event_type"):
        await ha_compat.async_validate_template_config(
            hass, {"trigger": [{"platform": "event"}], "sensor": [{"name": "Test", "state": "42"}]}
        )


async def test_template_helper_drift(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject incomplete validation if Core removes a required helper."""
    module = ha_compat.template_config
    monkeypatch.delattr(module, "async_validate_config_section", raising=False)
    monkeypatch.delattr(module, "_async_validate_triggers_and_conditions", raising=False)
    with pytest.raises(HomeAssistantError, match="validators are unavailable"):
        await ha_compat.async_validate_template_config(hass, {})


def test_active_http_libraries_follow_legacy_ha_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use legacy httpx/httpcore even when a newer client is installed."""
    httpx_module = ModuleType("httpx")
    httpx2_module = ModuleType("httpx2")
    httpcore_module = ModuleType("httpcore")
    httpcore2_module = ModuleType("httpcore2")
    factory_module = ModuleType("homeassistant.helpers.httpx_client")
    factory_module.__dict__["httpx"] = httpx_module

    installed_modules = {
        "homeassistant.helpers.httpx_client": factory_module,
        "httpx": httpx_module,
        "httpx2": httpx2_module,
        "httpcore": httpcore_module,
        "httpcore2": httpcore2_module,
    }
    monkeypatch.setattr(
        ha_compat.importlib,
        "import_module",
        lambda module_name: installed_modules[module_name],
    )

    assert ha_compat._active_http_libraries() == (httpx_module, httpcore_module)


def test_active_http_libraries_follow_new_ha_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use httpx2/httpcore2 when the Home Assistant factory imports them."""
    httpx2_module = ModuleType("httpx2")
    httpcore2_module = ModuleType("httpcore2")
    factory_module = ModuleType("homeassistant.helpers.httpx_client")
    factory_module.__dict__["httpx2"] = httpx2_module

    installed_modules = {
        "homeassistant.helpers.httpx_client": factory_module,
        "httpx2": httpx2_module,
        "httpcore2": httpcore2_module,
    }
    monkeypatch.setattr(
        ha_compat.importlib,
        "import_module",
        lambda module_name: installed_modules[module_name],
    )

    assert ha_compat._active_http_libraries() == (httpx2_module, httpcore2_module)


def test_active_http_libraries_follow_factory_client_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prefer the client base class used by the Home Assistant factory."""
    httpx_module = ModuleType("httpx")
    httpx2_module = ModuleType("httpx2")
    httpcore_module = ModuleType("httpcore")
    httpcore2_module = ModuleType("httpcore2")
    async_client_base = type("AsyncClient", (), {"__module__": "httpx2"})
    factory_client = type("HassHttpXAsyncClient", (async_client_base,), {})
    factory_module = ModuleType("homeassistant.helpers.httpx_client")
    factory_module.__dict__["HassHttpXAsyncClient"] = factory_client
    factory_module.__dict__["httpx"] = httpx_module

    installed_modules = {
        "homeassistant.helpers.httpx_client": factory_module,
        "httpx": httpx_module,
        "httpx2": httpx2_module,
        "httpcore": httpcore_module,
        "httpcore2": httpcore2_module,
    }
    monkeypatch.setattr(
        ha_compat.importlib,
        "import_module",
        lambda module_name: installed_modules[module_name],
    )

    assert ha_compat._active_http_libraries() == (httpx2_module, httpcore2_module)


def test_active_http_libraries_fall_back_to_importable_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fall back to the first importable HTTP client when the factory is opaque."""
    httpx2_module = ModuleType("httpx2")
    httpcore2_module = ModuleType("httpcore2")
    factory_module = ModuleType("homeassistant.helpers.httpx_client")
    factory_client = type("HassHttpXAsyncClient", (), {})
    factory_module.__dict__["HassHttpXAsyncClient"] = factory_client

    installed_modules = {
        "homeassistant.helpers.httpx_client": factory_module,
        "httpx2": httpx2_module,
        "httpcore2": httpcore2_module,
    }
    monkeypatch.setattr(
        ha_compat.importlib,
        "import_module",
        lambda module_name: installed_modules[module_name],
    )

    assert ha_compat._active_http_libraries() == (httpx2_module, httpcore2_module)


def test_import_first_falls_back_to_next_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use the next supported module when the preferred one is not installed."""
    voluptuous_module = ModuleType("voluptuous")

    def fake_import(module_name: str) -> ModuleType:
        if module_name == "probatio":
            raise ModuleNotFoundError("not installed", name=module_name)
        return voluptuous_module

    monkeypatch.setattr(ha_compat.importlib, "import_module", fake_import)

    assert ha_compat._import_first("probatio", "voluptuous") is voluptuous_module


def test_import_first_reraises_missing_internal_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not mask a broken preferred module by silently using a fallback."""

    def fake_import(module_name: str) -> ModuleType:
        raise ModuleNotFoundError("missing dependency", name="dependency")

    monkeypatch.setattr(ha_compat.importlib, "import_module", fake_import)

    with pytest.raises(ModuleNotFoundError, match="missing dependency"):
        ha_compat._import_first("probatio", "voluptuous")


def test_import_first_reports_when_no_module_is_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Report a clear error when none of the supported modules is installed."""

    def fake_import(module_name: str) -> ModuleType:
        raise ModuleNotFoundError("not installed", name=module_name)

    monkeypatch.setattr(ha_compat.importlib, "import_module", fake_import)

    with pytest.raises(ModuleNotFoundError, match="None of the supported modules"):
        ha_compat._import_first("probatio", "voluptuous")
