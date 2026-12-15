"""Blueprint validation, template inspection, schema fingerprinting, and normalization."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import difflib
import hashlib
import json
import logging
import math
import os
import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cache
from pathlib import Path, PurePosixPath
from types import FunctionType
from typing import TYPE_CHECKING, Final, TypedDict

import homeassistant.components.template.config as template_config
import orjson
import yaml
import yaml.resolver
from homeassistant.components.automation.config import AUTOMATION_BLUEPRINT_SCHEMA
from homeassistant.components.automation.const import CONF_TRIGGER_VARIABLES
from homeassistant.components.blueprint import models
from homeassistant.components.blueprint.const import (
    CONF_BLUEPRINT,
    CONF_INPUT,
    CONF_SOURCE_URL,
)
from homeassistant.components.blueprint.errors import InvalidBlueprint
from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
from homeassistant.const import (
    ATTR_AREA_ID,
    ATTR_DEVICE_ID,
    ATTR_ENTITY_ID,
    ATTR_FLOOR_ID,
    ATTR_LABEL_ID,
    CONF_ACTION,
    CONF_ALIAS,
    CONF_ATTRIBUTE,
    CONF_CONDITION,
    CONF_CONDITIONS,
    CONF_DEFAULT,
    CONF_DOMAIN,
    CONF_ELSE,
    CONF_EVENT,
    CONF_EVENT_DATA,
    CONF_EVENT_DATA_TEMPLATE,
    CONF_ID,
    CONF_IF,
    CONF_PARALLEL,
    CONF_PLATFORM,
    CONF_RESPONSE_VARIABLE,
    CONF_SELECTOR,
    CONF_SEQUENCE,
    CONF_SERVICE,
    CONF_SERVICE_DATA,
    CONF_SERVICE_TEMPLATE,
    CONF_STATE,
    CONF_STOP,
    CONF_TARGET,
    CONF_THEN,
    CONF_TRIGGER,
    CONF_TRIGGERS,
    CONF_UNTIL,
    CONF_VARIABLES,
    CONF_WAIT_FOR_TRIGGER,
    CONF_WHILE,
)

if TYPE_CHECKING:
    from homeassistant.const import ATTR_CONFIG_ENTRY_ID, CONF_SERVICE_DATA_TEMPLATE
else:
    try:
        from homeassistant.const import ATTR_CONFIG_ENTRY_ID
    except ImportError:
        ATTR_CONFIG_ENTRY_ID = "config_entry_id"

    try:
        from homeassistant.const import CONF_SERVICE_DATA_TEMPLATE
    except ImportError:
        CONF_SERVICE_DATA_TEMPLATE = "data_template"
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, TemplateError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import selector as ha_selector
from homeassistant.helpers.template import MAX_CUSTOM_TEMPLATE_SIZE, TemplateEnvironment
from homeassistant.util import yaml as yaml_util
from homeassistant.util.yaml.objects import Input
from jinja2 import nodes
from jinja2.parser import Parser

from .const import (
    CONF_ACTIONS,
    JINJA_EXPRESSION_MARKERS,
    PLURAL_CONFIG_KEYS,
    BlueprintRiskType,
    FunctionalDomain,
)
from .ha_compat import vol
from .providers import registry
from .utils import extract_leaf_strings, redact_url

_DEVICE_AUTOMATION_EXCEPTIONS: tuple[type[Exception], ...]
_ENTITY_NOT_FOUND_EXCEPTIONS: tuple[type[Exception], ...]
try:
    from homeassistant.components.device_automation.exceptions import (
        DeviceNotFound,
        EntityNotFound,
        InvalidDeviceAutomationConfig,
    )

    _DEVICE_AUTOMATION_EXCEPTIONS = (InvalidDeviceAutomationConfig, DeviceNotFound)
    _ENTITY_NOT_FOUND_EXCEPTIONS = (EntityNotFound,)
except ImportError:
    _DEVICE_AUTOMATION_EXCEPTIONS = ()
    _ENTITY_NOT_FOUND_EXCEPTIONS = ()

_LOGGER = logging.getLogger(__name__)


def _template_blueprint_schema(config: object) -> Callable[[object], object] | None:
    """Select the first callable template schema exported by this Core version."""
    for name in ("TEMPLATE_BLUEPRINT_SCHEMA", "BLUEPRINT_SCHEMA"):
        schema = getattr(config, name, None)
        if callable(schema):
            return schema
    return None


TEMPLATE_BLUEPRINT_SCHEMA = _template_blueprint_schema(template_config)


class SelectorType(StrEnum):
    """Home Assistant Core selector type identifiers."""

    ACTION = "action"
    ADDON = "addon"
    APP = "app"
    AREA = "area"
    ASSIST_PIPELINE = "assist_pipeline"
    ATTRIBUTE = "attribute"
    AUTOMATION_BEHAVIOR = "automation_behavior"
    BACKUP_LOCATION = "backup_location"
    BOOLEAN = "boolean"
    CHOOSE = "choose"
    COLOR_RGB = "color_rgb"
    COLOR_TEMP = "color_temp"
    CONDITION = "condition"
    CONFIG_ENTRY = "config_entry"
    CONSTANT = "constant"
    CONVERSATION_AGENT = "conversation_agent"
    COUNTRY = "country"
    DATE = "date"
    DATETIME = "datetime"
    DEVICE = "device"
    DEVICE_CLASS = "device_class"
    DURATION = "duration"
    ENTITY = "entity"
    FILE = "file"
    FLOOR = "floor"
    ICON = "icon"
    LABEL = "label"
    LANGUAGE = "language"
    LOCATION = "location"
    MEDIA = "media"
    NUMBER = "number"
    NUMERIC_THRESHOLD = "numeric_threshold"
    OBJECT = "object"
    QR_CODE = "qr_code"
    SELECT = "select"
    SERIAL_PORT = "serial_port"
    STATE = "state"
    STATE_CLASS = "state_class"
    STATISTIC = "statistic"
    TARGET = "target"
    TEMPLATE = "template"
    TEXT = "text"
    THEME = "theme"
    TIME = "time"
    TRIGGER = "trigger"
    UNIT_OF_MEASUREMENT = "unit_of_measurement"


JSONDict = Mapping[str, "JSONValue"]
JSONList = Sequence["JSONValue"]
JSONValue = None | bool | int | float | str | JSONDict | JSONList


class StructuredRisk(TypedDict):
    """Structured breaking change risk.

    The ``args`` field must be JSON-serializable, as it is used for
    deduplication and logging. Typical shapes include e.g.
    ``{"input": "<string>"}`` or ``{"entity": "<entity_id>", "error": "<string>"}``.
    """

    type: BlueprintRiskType
    args: JSONDict


_MATH_MODULE: Final[str] = "math"
_MATH_UNAVAILABLE_MSG: Final[str] = (
    f"'{_MATH_MODULE}' is not available in Home Assistant templates."
)
_AST_CTX_LOAD: Final[str] = "load"
_ALLOWED_TEMPLATE_EXTENSION: Final[str] = ".jinja"
_CUSTOM_TEMPLATES_FOLDER: Final[str] = "custom_templates"
_DEFAULT_DUMMY_VALUE: Final[str] = "test.dummy"
_DEFAULT_SELECT_OPTION: Final[str] = "option1"
_CONF_SELECTOR: Final[str] = CONF_SELECTOR
_CONF_MANDATORY: Final[str] = "mandatory"
_UTF8_ENCODING: Final[str] = "utf-8"
_ROOT_PATH: Final[str] = "root"

_BOM_UTF8: Final[str] = "\ufeff"
_EOL_LF: Final[str] = "\n"
_EOL_CR: Final[str] = "\r"
_EOL_CRLF: Final[str] = "\r\n"


# Candidate source identifiers only. HA determines which replacements exist.
_PYTHON_MATH_NAMES: Final = frozenset(name for name in dir(math) if not name.startswith("_"))


@cache
def _core_math_globals() -> dict[str, object]:
    """Capture Core's own math bindings independently of the active registry."""
    env = TemplateEnvironment(None)
    return {name: env.globals[name] for name in _PYTHON_MATH_NAMES if name in env.globals}


@cache
def _core_numeric_filters() -> dict[str, object]:
    """Resolve Core's numeric filters independently of the active registry."""
    filters = TemplateEnvironment(None).filters
    return {name: filters[name] for name in ("round", "int", "float") if name in filters}


def _multi_or_single(sub_cfg: object, dummy: str) -> list[str] | str:
    """Generate list of dummy strings or single string based on 'multiple' flag.

    Args:
        sub_cfg: Selector configuration mapping.
        dummy: Dummy string value.

    Returns:
        List containing dummy string if multiple=True, otherwise dummy string.

    """
    if isinstance(sub_cfg, Mapping) and sub_cfg.get("multiple"):
        return [dummy]
    return dummy


_ID_DUMMY_DEFAULTS: Final[dict[str, str]] = {
    SelectorType.DEVICE: f"dummy_{ATTR_DEVICE_ID}",
    SelectorType.AREA: f"dummy_{ATTR_AREA_ID}",
    SelectorType.FLOOR: f"dummy_{ATTR_FLOOR_ID}",
    SelectorType.LABEL: f"dummy_{ATTR_LABEL_ID}",
    SelectorType.CONFIG_ENTRY: f"dummy_{ATTR_CONFIG_ENTRY_ID}",
}

_SIMPLE_DUMMY_SELECTORS: Final[dict[str, object]] = {
    SelectorType.ACTION: [],
    SelectorType.ADDON: "core_ssh",
    SelectorType.APP: "dummy",
    SelectorType.ASSIST_PIPELINE: "preferred",
    SelectorType.ATTRIBUTE: "state",
    SelectorType.AUTOMATION_BEHAVIOR: "all",
    SelectorType.BACKUP_LOCATION: "/backup",
    SelectorType.BOOLEAN: False,
    SelectorType.COLOR_RGB: [255, 255, 255],
    SelectorType.CONDITION: [
        {CONF_CONDITION: "state", ATTR_ENTITY_ID: _DEFAULT_DUMMY_VALUE, "state": "on"}
    ],
    SelectorType.CONVERSATION_AGENT: "homeassistant",
    SelectorType.DATE: "2026-01-01",
    SelectorType.DATETIME: "2026-01-01 00:00:00",
    SelectorType.DURATION: {"hours": 0, "minutes": 0, "seconds": 0},
    SelectorType.FILE: "00000000-0000-0000-0000-000000000000",
    SelectorType.ICON: "mdi:home",
    SelectorType.LOCATION: {"latitude": 0.0, "longitude": 0.0},
    SelectorType.NUMERIC_THRESHOLD: {"type": "above", "value": {"number": 0.0}},
    SelectorType.QR_CODE: "dummy",
    SelectorType.SERIAL_PORT: "/dev/ttyUSB0",
    SelectorType.STATE: "on",
    SelectorType.STATISTIC: "sensor.dummy",
    SelectorType.TEMPLATE: "",
    SelectorType.TEXT: "",
    SelectorType.THEME: "default",
    SelectorType.TIME: "00:00:00",
    SelectorType.TRIGGER: [{CONF_TRIGGER: "state", ATTR_ENTITY_ID: _DEFAULT_DUMMY_VALUE}],
}


def _dummy_choose_value(sub_cfg: object) -> object:
    """Derive dummy value for a choose selector from its configured choices.

    Args:
        sub_cfg: Choose selector configuration mapping.

    Returns:
        Mapping or value satisfying the choose selector schema.

    """
    if isinstance(sub_cfg, Mapping):
        choices = sub_cfg.get("choices")
        if isinstance(choices, Mapping) and choices:
            first_key = next(iter(choices.keys()))
            first_choice = choices[first_key]
            if isinstance(first_choice, Mapping):
                sub_sel = first_choice.get("selector")
                if isinstance(sub_sel, Mapping):
                    sub_dummy = generate_dummy_input_value(sub_sel)
                    return {"active_choice": first_key, first_key: sub_dummy}
    return {}


def _dummy_device_class_value(sub_cfg: object) -> object:
    """Derive dummy value for a device_class selector honoring domain and multiple flag.

    Args:
        sub_cfg: Device class selector configuration mapping.

    Returns:
        Device class string or list of strings satisfying schema constraints.

    """
    dummy = "battery"
    if isinstance(sub_cfg, Mapping):
        domain = sub_cfg.get("domain")
        if domain == "switch":
            dummy = "switch"
        elif domain == "cover":
            dummy = "door"
        elif domain == "valve":
            dummy = "water"
        elif domain == "update":
            dummy = "firmware"
    return _multi_or_single(sub_cfg, dummy)


def _dummy_state_class_value(sub_cfg: object) -> list[str] | str:
    """Derive dummy value for a state_class selector honoring state_classes and multiple flag.

    Args:
        sub_cfg: State class selector configuration mapping.

    Returns:
        Sensor state class string or list of strings satisfying schema constraints.

    """
    dummy = "measurement"
    if isinstance(sub_cfg, Mapping):
        state_classes = sub_cfg.get("state_classes")
        if (
            isinstance(state_classes, Sequence)
            and not isinstance(state_classes, (str, bytes, bytearray))
            and state_classes
        ):
            first = state_classes[0]
            if isinstance(first, str) and first:
                dummy = first
        elif isinstance(state_classes, str) and state_classes:
            dummy = state_classes
    return _multi_or_single(sub_cfg, dummy)


def _dummy_object_value(sub_cfg: object) -> object:
    """Derive dummy value for an object selector honoring configured fields and multiple flag.

    Args:
        sub_cfg: Object selector configuration mapping.

    Returns:
        Dictionary or list of dictionaries satisfying schema constraints.

    """
    obj: dict[str, object] = {}
    if isinstance(sub_cfg, Mapping):
        fields = sub_cfg.get("fields")
        if isinstance(fields, Mapping):
            for field_name, field_info in fields.items():
                if isinstance(field_info, Mapping) and field_info.get("required"):
                    field_sel = field_info.get("selector")
                    if isinstance(field_sel, Mapping):
                        obj[str(field_name)] = generate_dummy_input_value(field_sel)
                    else:
                        obj[str(field_name)] = "dummy"
        if sub_cfg.get("multiple"):
            return [obj]
    return obj


def _dummy_number_value(sub_cfg: object) -> float | int:
    """Derive dummy value for a number selector honoring bounds.

    Args:
        sub_cfg: Number selector configuration mapping.

    Returns:
        Numeric dummy value satisfying schema constraints.

    """
    if not isinstance(sub_cfg, Mapping):
        return 0

    if "min" in sub_cfg:
        try:
            return float(sub_cfg["min"])
        except (ValueError, TypeError):
            return 0
    if "max" in sub_cfg:
        try:
            max_val = float(sub_cfg["max"])
            return min(max_val, 0)
        except (ValueError, TypeError):
            return 0
    return 0


def _dummy_select_value(sub_cfg: object) -> object:
    """Derive dummy value for a select selector from its option configuration.

    Args:
        sub_cfg: Select selector configuration mapping.

    Returns:
        Selected dummy option scalar or list.

    """
    if isinstance(sub_cfg, Mapping):
        options = sub_cfg.get("options")
        if (
            isinstance(options, Sequence)
            and not isinstance(options, (str, bytes, bytearray))
            and options
        ):
            first = options[0]
            val = first.get("value", first) if isinstance(first, Mapping) else first
            return [val] if sub_cfg.get("multiple") else val
    return _multi_or_single(sub_cfg, _DEFAULT_SELECT_OPTION)


def _dummy_color_temp_value(sub_cfg: object) -> int:
    """Derive dummy value for a color_temp selector honoring unit and bounds.

    Args:
        sub_cfg: Color temp selector configuration mapping.

    Returns:
        Integer color temperature in mireds or Kelvin satisfying schema constraints.

    """
    if not isinstance(sub_cfg, Mapping):
        return 300

    is_kelvin = sub_cfg.get("unit") == "kelvin"
    default_val = 3000 if is_kelvin else 300
    min_val = sub_cfg.get("min")
    max_val = sub_cfg.get("max")
    if min_val is not None:
        with contextlib.suppress(ValueError, TypeError):
            default_val = max(default_val, int(min_val))
    if max_val is not None:
        with contextlib.suppress(ValueError, TypeError):
            default_val = min(default_val, int(max_val))
    return default_val


def _dummy_country_value(sub_cfg: object) -> list[str] | str:
    """Derive dummy value for a country selector honoring options and multiple flag.

    Args:
        sub_cfg: Country selector configuration mapping.

    Returns:
        Two-letter country code string or list of codes satisfying schema constraints.

    """
    country = "US"
    if isinstance(sub_cfg, Mapping):
        countries = sub_cfg.get("countries")
        if (
            isinstance(countries, Sequence)
            and not isinstance(countries, (str, bytes, bytearray))
            and countries
        ):
            first = countries[0]
            if isinstance(first, str) and len(first) == 2:
                country = first.upper()
    return _multi_or_single(sub_cfg, country)


def _dummy_language_value(sub_cfg: object) -> list[str] | str:
    """Derive dummy value for a language selector honoring options and multiple flag.

    Args:
        sub_cfg: Language selector configuration mapping.

    Returns:
        Language code string or list of language codes satisfying schema constraints.

    """
    lang = "en"
    if isinstance(sub_cfg, Mapping):
        languages = sub_cfg.get("languages")
        if (
            isinstance(languages, Sequence)
            and not isinstance(languages, (str, bytes, bytearray))
            and languages
        ):
            first = languages[0]
            if isinstance(first, str):
                lang = first
    return _multi_or_single(sub_cfg, lang)


def _dummy_media_value(sub_cfg: object) -> object:
    """Derive dummy value for a media selector honoring accept and multiple constraints.

    Args:
        sub_cfg: Media selector configuration mapping.

    Returns:
        Dictionary or list of dictionaries satisfying media selector schema.

    """
    has_accept = isinstance(sub_cfg, Mapping) and "accept" in sub_cfg
    dummy_item: dict[str, str] = {
        "media_content_id": "dummy",
        "media_content_type": "dummy",
    }
    if not has_accept:
        dummy_item["entity_id"] = "media_player.dummy"

    if isinstance(sub_cfg, Mapping) and sub_cfg.get("multiple"):
        return [dummy_item]
    return dummy_item


def _extract_selector_domain(cfg: object) -> str:
    """Extract domain from selector configuration mapping or filter if present.

    Args:
        cfg: Selector configuration mapping or filter dictionary.

    Returns:
        The extracted domain string, or 'test' as a fallback.

    """
    domain = "test"
    if isinstance(cfg, Mapping):
        domain_cfg = cfg.get("domain")
        if not domain_cfg:
            filt = cfg.get("filter")
            if isinstance(filt, Mapping):
                domain_cfg = filt.get("domain")
            elif (
                isinstance(filt, Sequence)
                and not isinstance(filt, (str, bytes, bytearray))
                and filt
                and isinstance(filt[0], Mapping)
            ):
                domain_cfg = filt[0].get("domain")
        if isinstance(domain_cfg, str) and domain_cfg:
            domain = domain_cfg
        elif (
            isinstance(domain_cfg, Sequence)
            and not isinstance(domain_cfg, (str, bytes, bytearray))
            and domain_cfg
        ):
            first = domain_cfg[0]
            if isinstance(first, str) and first:
                domain = first
    return domain


def _dummy_entity_value(sub_cfg: object) -> list[str] | str:
    """Derive dummy entity ID honoring domain filter and multiple flag.

    Args:
        sub_cfg: Entity selector configuration mapping.

    Returns:
        Entity ID string or list of entity ID strings satisfying schema constraints.

    """
    domain = _extract_selector_domain(sub_cfg)
    dummy_entity = f"{domain}.dummy"
    return _multi_or_single(sub_cfg, dummy_entity)


def _dummy_target_value(sub_cfg: object) -> dict[str, str]:
    """Derive dummy target mapping honoring entity domain filter.

    Args:
        sub_cfg: Target selector configuration mapping.

    Returns:
        Dictionary satisfying target selector schema.

    """
    domain = "test"
    if isinstance(sub_cfg, Mapping):
        domain = _extract_selector_domain(sub_cfg.get("entity"))

    return {ATTR_ENTITY_ID: f"{domain}.dummy"}


_CANDIDATE_DYNAMIC_DUMMIES: Final[tuple[object, ...]] = (
    _DEFAULT_DUMMY_VALUE,
    "",
    "dummy",
    0,
    False,
    {},
    [],
)


def _is_dummy_value_valid_for_selector(sel_cfg: Mapping[str, object], dummy: object) -> bool:
    """Verify if the generated dummy value satisfies the Home Assistant selector schema.

    Args:
        sel_cfg: Selector configuration mapping.
        dummy: Generated candidate dummy value.

    Returns:
        Whether the installed Core selector accepts this value.

    """
    if not isinstance(sel_cfg, Mapping) or not sel_cfg:
        return False

    try:
        selector: object = ha_selector.selector(dict(sel_cfg))
        if not callable(selector):
            return False
        selector(dummy)
        return True
    except Exception as err:
        if "outside the event loop" in str(err):
            return True
        _LOGGER.debug(
            "Selector %r rejected dummy value %r: %s",
            sel_cfg,
            dummy,
            err,
        )
        return False


def generate_dummy_input_value(sel_cfg: object) -> object:
    """Generate a minimal valid mock value for a given Home Assistant selector config.

    Args:
        sel_cfg: Selector mapping from blueprint input definition.

    Returns:
        Dummy value appropriate for passing Home Assistant schema validation.

    """
    if not isinstance(sel_cfg, Mapping):
        return _DEFAULT_DUMMY_VALUE

    for sel_type, sub_cfg in sel_cfg.items():
        if sel_type in _ID_DUMMY_DEFAULTS:
            return _multi_or_single(sub_cfg, _ID_DUMMY_DEFAULTS[sel_type])
        if sel_type == SelectorType.ENTITY:
            return _dummy_entity_value(sub_cfg)
        if sel_type == SelectorType.TARGET:
            return _dummy_target_value(sub_cfg)
        if sel_type in _SIMPLE_DUMMY_SELECTORS:
            return copy.deepcopy(_SIMPLE_DUMMY_SELECTORS[sel_type])
        if (
            sel_type == SelectorType.CONSTANT
            and isinstance(sub_cfg, Mapping)
            and "value" in sub_cfg
        ):
            return copy.deepcopy(sub_cfg["value"])
        if sel_type == SelectorType.NUMBER:
            return _dummy_number_value(sub_cfg)
        if sel_type == SelectorType.SELECT:
            return _dummy_select_value(sub_cfg)
        if sel_type == SelectorType.COLOR_TEMP:
            return _dummy_color_temp_value(sub_cfg)
        if sel_type == SelectorType.COUNTRY:
            return _dummy_country_value(sub_cfg)
        if sel_type == SelectorType.LANGUAGE:
            return _dummy_language_value(sub_cfg)
        if sel_type == SelectorType.MEDIA:
            return _dummy_media_value(sub_cfg)
        if sel_type == SelectorType.CHOOSE:
            return _dummy_choose_value(sub_cfg)
        if sel_type == SelectorType.DEVICE_CLASS:
            return _dummy_device_class_value(sub_cfg)
        if sel_type == SelectorType.STATE_CLASS:
            return _dummy_state_class_value(sub_cfg)
        if sel_type == SelectorType.OBJECT:
            return _dummy_object_value(sub_cfg)

    # For any selector not explicitly handled (e.g. newly introduced in HA core),
    # dynamically probe against HA live selector schemas to avoid drift.
    for candidate in _CANDIDATE_DYNAMIC_DUMMIES:
        if _is_dummy_value_valid_for_selector(sel_cfg, candidate):
            return copy.deepcopy(candidate)

    return _DEFAULT_DUMMY_VALUE


def get_standard_dummy_ids() -> frozenset[str]:
    """Derive standard dummy identifiers from ID defaults, simple selectors, and dummy generators.

    Returns:
        Frozenset of standard dummy string identifiers used in baseline validation.

    """
    dummy_ids: set[str] = set(_ID_DUMMY_DEFAULTS.values())
    dummy_ids.add(_DEFAULT_DUMMY_VALUE)

    for val in _SIMPLE_DUMMY_SELECTORS.values():
        for item in extract_leaf_strings(val):
            if item.endswith(".dummy") or item.startswith("dummy_"):
                dummy_ids.add(item)

    for sel_type in SelectorType:
        val = generate_dummy_input_value({sel_type: {}})
        for item in extract_leaf_strings(val):
            if item.endswith(".dummy") or item.startswith("dummy_"):
                dummy_ids.add(item)

    return frozenset(dummy_ids)


STANDARD_DUMMY_IDS: Final[frozenset[str]] = get_standard_dummy_ids()


_EMPTY_UNSAFE_SELECTORS: Final[frozenset[str]] = frozenset(
    {
        SelectorType.TARGET,
        SelectorType.ENTITY,
        SelectorType.DEVICE,
        SelectorType.AREA,
        SelectorType.FLOOR,
        SelectorType.LABEL,
    }
)


def is_invalid_for_input_default(value: object, cfg: Mapping[str, object]) -> bool:
    """Check if a default value is null or empty for selectors requiring non-empty values.

    Args:
        value: Default value defined in the input metadata.
        cfg: Input configuration dictionary.

    Returns:
        True if the default value is unsafe/empty when substituted.

    """
    if value is None:
        return True
    if value is False:
        sel = cfg.get(_CONF_SELECTOR)
        return bool(
            isinstance(sel, Mapping) and sel and any(k in sel for k in _EMPTY_UNSAFE_SELECTORS)
        )
    if value in ("", {}, []):
        sel = cfg.get(_CONF_SELECTOR)
        if isinstance(sel, Mapping) and sel:
            if SelectorType.TARGET in sel:
                return not (isinstance(value, Mapping) and any(value.values()))
            if any(k in sel for k in _EMPTY_UNSAFE_SELECTORS):
                return True
            # In Home Assistant, action sequence [] is valid; "" or {} is not.
            # Non-target selectors (text, object, select, etc.) allow empty defaults.
            return value != [] if SelectorType.ACTION in sel else False

        # Untyped input (missing or empty selector) defaulting to empty is unsafe
        return True

    if isinstance(value, Mapping):
        sel = cfg.get(_CONF_SELECTOR)
        if isinstance(sel, Mapping) and SelectorType.TARGET in sel:
            return not any(value.values())

    return False


def _iter_input_nodes(value: object, path: str) -> list[tuple[Input, str]]:
    """Recursively collect all !input nodes and their structural YAML paths.

    Args:
        value: Arbitrary structure parsed from YAML.
        path: Dot-delimited path of the current element.

    Returns:
        List of tuples of (Input, path).

    """
    results: list[tuple[Input, str]] = []
    if isinstance(value, Input):
        results.append((value, path))
    elif isinstance(value, Mapping):
        for k, v in value.items():
            child_path = f"{path}.{k}" if path else str(k)
            results.extend(_iter_input_nodes(v, child_path))
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for i, elem in enumerate(value):
            child_path = f"{path}[{i}]"
            results.extend(_iter_input_nodes(elem, child_path))
    return results


_HA_TARGET_FIELD_KEYS: Final = frozenset(str(key) for key in cv.TARGET_SERVICE_FIELDS)
_HA_SERVICE_ACTION_KEYS: Final[frozenset[str]] = frozenset({CONF_ACTION, CONF_SERVICE})
_HA_VARIABLE_BLOCK_KEYS: Final[frozenset[str]] = frozenset({CONF_VARIABLES, CONF_TRIGGER_VARIABLES})
_TRIGGER_PATH_SEGMENTS: Final[frozenset[str]] = frozenset(
    {CONF_TRIGGER, CONF_TRIGGERS, CONF_WAIT_FOR_TRIGGER}
)
_CONDITION_PATH_SEGMENTS: Final[frozenset[str]] = frozenset(
    {CONF_CONDITION, CONF_CONDITIONS, CONF_IF, CONF_WHILE, CONF_UNTIL}
)
_ACTION_PATH_SEGMENTS: Final[frozenset[str]] = frozenset(
    {CONF_ACTION, CONF_ACTIONS, CONF_SEQUENCE, CONF_THEN, CONF_ELSE, CONF_DEFAULT}
)
ACTION_PATH_SEGMENTS: Final[frozenset[str]] = _ACTION_PATH_SEGMENTS
TRIGGER_PATH_SEGMENTS: Final[frozenset[str]] = _TRIGGER_PATH_SEGMENTS
CONDITION_PATH_SEGMENTS: Final[frozenset[str]] = _CONDITION_PATH_SEGMENTS
_PAYLOAD_ANCESTOR_KEYS: Final[frozenset[str]] = frozenset(
    {
        CONF_SERVICE_DATA,
        CONF_SERVICE_DATA_TEMPLATE,
        CONF_SERVICE_TEMPLATE,
        CONF_EVENT_DATA,
        CONF_EVENT_DATA_TEMPLATE,
        "context",
        CONF_VARIABLES,
        CONF_TARGET,
        "data",
        "data_template",
        "service_data",
        "service_template",
        "event_data",
        "variables",
        "target",
        "for_each",
    }
)
PAYLOAD_ANCESTOR_KEYS: Final[frozenset[str]] = _PAYLOAD_ANCESTOR_KEYS
LITERAL_ACTION_FIELDS: Final = frozenset(
    {CONF_ALIAS, CONF_EVENT, CONF_ID, CONF_RESPONSE_VARIABLE, CONF_STOP}
)
STATE_CONDITION_COMPARISONS: Final = frozenset({CONF_ATTRIBUTE, CONF_STATE})
STATE_TRIGGER_COMPARISONS: Final = frozenset({CONF_ATTRIBUTE, "from", "to", "not_from", "not_to"})
_FIXED_MODERNIZATION_KEYS: Final[frozenset[str]] = frozenset(
    {CONF_SERVICE, CONF_SERVICE_TEMPLATE, CONF_SERVICE_DATA_TEMPLATE, CONF_PLATFORM}
)


def _get_path_segments(path: str) -> set[str]:
    """Extract individual key segments from a dot/bracket notation path.

    Args:
        path: Path string with dot or bracket notation.

    Returns:
        Set of segment names.

    """
    return {seg.split("[")[0] for seg in path.split(".") if seg}


def _check_target_inputs(
    value: object, path: str, empty_default_inputs: Mapping[str, object]
) -> list[str]:
    """Validate that target and entity fields do not reference empty-default inputs.

    Args:
        value: Node value to check.
        path: Path string of the node.
        empty_default_inputs: Mapping of input name to default value for invalid-default inputs.

    Returns:
        List of error strings.

    """
    errors: list[str] = []
    for inp, item_path in _iter_input_nodes(value, path):
        if inp.name in empty_default_inputs:
            default_repr = repr(empty_default_inputs[inp.name])
            segments = _get_path_segments(item_path)
            if _TRIGGER_PATH_SEGMENTS & segments:
                errors.append(
                    f"Unsafe '!input {inp.name}' at '{item_path}': trigger entity/device cannot "
                    f"default to an invalid value ({default_repr}). Provide a non-empty default "
                    "or make the input mandatory."
                )
            elif _CONDITION_PATH_SEGMENTS & segments:
                errors.append(
                    f"Unsafe '!input {inp.name}' at '{item_path}': condition entity/device cannot "
                    f"default to an invalid value ({default_repr}). Provide a non-empty default "
                    "or make the input mandatory."
                )
            else:
                errors.append(
                    f"Unsafe '!input {inp.name}' at '{item_path}': input defaults to an invalid "
                    f"target value ({default_repr}). Home Assistant requires a valid "
                    "entity/device ID or template. Use a Jinja template "
                    f"'{{{{ {inp.name} }}}}' referencing an automation variable instead, "
                    "or provide a non-empty default."
                )
    return errors


def _check_service_action_inputs(
    value: object, path: str, empty_default_inputs: Mapping[str, object]
) -> list[str]:
    """Validate that action or service names do not reference empty-default inputs.

    Args:
        value: Node value to check.
        path: Path string of the node.
        empty_default_inputs: Mapping of input name to default value for invalid-default inputs.

    Returns:
        List of error strings.

    """
    errors: list[str] = []
    for inp, item_path in _iter_input_nodes(value, path):
        if inp.name in empty_default_inputs:
            default_repr = repr(empty_default_inputs[inp.name])
            errors.append(
                f"Unsafe '!input {inp.name}' at '{item_path}': service/action name cannot "
                f"default to an empty value ({default_repr})."
            )
    return errors


def validate_safe_input_usages(
    obj: object,
    empty_default_inputs: Mapping[str, object] | None = None,
    path: str = _ROOT_PATH,
) -> list[str]:
    """Check for unsafe !input usages where the input defaults to empty/null in targets/actions.

    Args:
        obj: Blueprint data tree to traverse.
        empty_default_inputs: Optional mapping of input name to invalid default value.
        path: Current traversal path.

    Returns:
        List of error strings for unsafe usages.

    """
    if empty_default_inputs is None:
        if not isinstance(obj, Mapping):
            return []
        blueprint_meta = obj.get(CONF_BLUEPRINT)
        raw_inputs = blueprint_meta.get(CONF_INPUT) if isinstance(blueprint_meta, Mapping) else None
        input_configs = extract_input_configs(raw_inputs)
        empty_default_inputs = {
            k: v[CONF_DEFAULT]
            for k, v in input_configs.items()
            if CONF_DEFAULT in v and is_invalid_for_input_default(v[CONF_DEFAULT], v)
        }

    if not empty_default_inputs:
        return []

    errors: list[str] = []

    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if k in _HA_VARIABLE_BLOCK_KEYS:
                continue

            child_path = f"{path}.{k}" if path != _ROOT_PATH else str(k)

            if k in _HA_TARGET_FIELD_KEYS or k == CONF_TARGET:
                errors.extend(_check_target_inputs(v, child_path, empty_default_inputs))

            if k in _HA_SERVICE_ACTION_KEYS and not isinstance(v, (list, tuple, Mapping)):
                errors.extend(_check_service_action_inputs(v, child_path, empty_default_inputs))

            errors.extend(validate_safe_input_usages(v, empty_default_inputs, child_path))
    elif isinstance(obj, Sequence) and not isinstance(obj, (str, bytes, bytearray)):
        for idx, item in enumerate(obj):
            errors.extend(validate_safe_input_usages(item, empty_default_inputs, f"{path}[{idx}]"))

    return errors


_RE_MATH_CALL: Final[re.Pattern[str]] = re.compile(
    r"(?:\(\s*)*\bmath(?:\s*\))*\s*\.\s*([a-zA-Z_][a-zA-Z0-9_]*)\b"
)
_RE_MATH_FLOOR_CEIL: Final[re.Pattern[str]] = re.compile(
    r"(?:\(\s*\bmath\s*\)|\bmath)\s*\.\s*(floor|ceil)\b"
)
_JINJA_STRING_PATTERN: Final[str] = r"""(?:'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")"""
# Match quoted strings first so filter-like text within them is preserved.
_RE_NUMBER_FILTER: Final[re.Pattern[str]] = re.compile(
    rf"{_JINJA_STRING_PATTERN}|\|\s*(float|int)(?!\s*[(.\w])",
    re.DOTALL,
)


def _find_matching_paren(s: str, start_idx: int) -> int:
    """Find the index of the matching closing parenthesis.

    Args:
        s: Input string.
        start_idx: Index of opening parenthesis.

    Returns:
        Index of matching closing parenthesis, or -1 if unbalanced.

    """
    depth = 0
    in_quote: str | None = None
    escape = False
    for i in range(start_idx, len(s)):
        c = s[i]
        if escape:
            escape = False
            continue
        if c == "\\" and in_quote:
            escape = True
            continue
        if in_quote:
            if c == in_quote:
                in_quote = None
            continue
        if c in ("'", '"'):
            in_quote = c
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _has_top_level_comma(s: str) -> bool:
    """Check if expression contains top-level comma outside parens and quotes.

    Args:
        s: Expression string.

    Returns:
        True if expression has a top-level comma.

    """
    depth = 0
    in_quote: str | None = None
    escape = False
    for c in s:
        if escape:
            escape = False
            continue
        if c == "\\" and in_quote:
            escape = True
            continue
        if in_quote:
            if c == in_quote:
                in_quote = None
            continue
        if c in ("'", '"'):
            in_quote = c
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif c == "," and depth == 0:
            return True
    return False


def _has_top_level_keyword_arg(s: str) -> bool:
    """Check whether ``s`` has a top-level keyword-argument ``=``.

    Args:
        s: Expression string.

    Returns:
        True if a ``=`` outside parens/quotes is not part of a comparison.

    """
    depth = 0
    in_quote: str | None = None
    escape = False
    previous = ""
    for index, c in enumerate(s):
        if escape:
            escape = False
            previous = c
            continue
        if c == "\\" and in_quote:
            escape = True
            previous = c
            continue
        if in_quote:
            if c == in_quote:
                in_quote = None
            previous = c
            continue
        if c in ("'", '"'):
            in_quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif (
            c == "="
            and depth == 0
            and previous not in "=!<>"
            and (index + 1 >= len(s) or s[index + 1] != "=")
        ):
            return True
        previous = c
    return False


def _is_float_with_zero_default(operand: str, env: TemplateEnvironment) -> bool:
    """Prove the entire operand is a float filter with an exact zero fallback."""
    if (
        "float" not in operand
        or "float" not in env.filters
        or env.filters["float"] is not _core_numeric_filters().get("float")
    ):
        return False
    try:
        body = env.parse("{{ " + operand + " }}").body
    except Exception:
        return False
    if len(body) != 1 or not isinstance(body[0], nodes.Output) or len(body[0].nodes) != 1:
        return False
    expr = body[0].nodes[0]
    return (
        isinstance(expr, nodes.Filter)
        and expr.name == "float"
        and len(expr.args) == 1
        and isinstance(expr.args[0], nodes.Const)
        and expr.args[0].value == 0
        and not expr.kwargs
        and expr.dyn_args is None
        and expr.dyn_kwargs is None
    )


def _rewrite_floor_ceil_in_expr(
    text: str,
    quote: str = '"',
    *,
    calls: Iterable[re.Match[str]] | None = None,
    offset: int = 0,
    env: TemplateEnvironment | None = None,
) -> str:
    """Rewrite math rounding calls into round(0, ...) filter forms.

    Args:
        text: Jinja expression string.
        quote: Quote character to use around the rounding method ('"' or "'").
        calls: Receiver spans validated against the template's AST.
        offset: Start of this operand in the original tag.
        env: HA environment used for the candidate.

    Returns:
        Rewritten expression string.

    Raises:
        ValueError: If safe conversion is not possible.

    """
    if env is None:
        env = TemplateEnvironment(None)
    parts: list[str] = []
    cursor = 0
    matches = list(calls if calls is not None else _RE_MATH_FLOOR_CEIL.finditer(text))

    def _rewrite_children(operand: str, start: int, stop: int, first: int) -> str:
        """Descend only into aligned receivers, never quoted lookalikes."""
        end = first
        while end < len(matches) and matches[end].start() < offset + stop:
            end += 1
        if end == first:
            return operand
        try:
            return _rewrite_floor_ceil_in_expr(
                operand,
                quote=quote,
                calls=matches[first:end],
                offset=offset + text.index(operand, start),
                env=env,
            )
        except RecursionError as err:
            raise ValueError("math.floor/ceil expression nested too deeply") from err

    for index, m in enumerate(matches):
        if m.start() - offset < cursor:
            continue  # Nested calls are handled with their enclosing operand.
        func = m.group(1)
        parts.append(text[cursor : m.start() - offset])
        after_name = m.end() - offset
        idx = after_name
        while idx < len(text) and text[idx] in " \t":
            idx += 1
        if idx >= len(text) or text[idx] != "(":
            raise ValueError(f"math.{func} must be called with parentheses")
        close_idx = _find_matching_paren(text, idx)
        if close_idx == -1:
            raise ValueError(f"Unmatched parenthesis in math.{func} call")
        cursor = close_idx + 1
        raw_arg = text[idx + 1 : close_idx].strip()
        if not raw_arg:
            raise ValueError(f"math.{func} called with no arguments")
        if _has_top_level_comma(raw_arg):
            raise ValueError(f"math.{func} called with multiple arguments")
        if raw_arg.startswith("*"):
            raise ValueError(f"math.{func} called with argument expansion")
        if _has_top_level_keyword_arg(raw_arg):
            raise ValueError(f"math.{func} called with a keyword argument")

        # Home Assistant's round filter first casts to float. Keep exact
        # integer literals out of that conversion, including grouped ones.
        literal = raw_arg
        while literal.startswith("(") and _find_matching_paren(literal, 0) == len(literal) - 1:
            literal = literal[1:-1].strip()
        # Strip unary signs only for the numeric proof. Emit the original
        # operand, and never drop a sign from a nested rounding call.
        number = literal
        while number.startswith(("+", "-")):
            number = number[1:].strip()
            while number.startswith("(") and _find_matching_paren(number, 0) == len(number) - 1:
                number = number[1:-1].strip()
        if re.fullmatch(
            r"(?:[0-9](?:_?[0-9])*|0[xX][0-9a-fA-F_]+|0[oO][0-7_]+|0[bB][01_]+)", number
        ):
            parts.append(f"({raw_arg})")
            continue
        nested_call = _RE_MATH_FLOOR_CEIL.match(number)
        if nested_call is not None:
            open_index = nested_call.end()
            while open_index < len(number) and number[open_index] in " \t":
                open_index += 1
            if (
                open_index < len(number)
                and number[open_index] == "("
                and _find_matching_paren(number, open_index) == len(number) - 1
            ):
                inner = _rewrite_children(literal, idx + 1, close_idx, index + 1)
                # The inner rounding operation produces an integer. Rounding it
                # again is redundant and could instead lose precision.
                parts.append(inner if literal == number else f"({inner})")
                continue
        digits = r"[0-9](?:_?[0-9])*"
        if _is_float_with_zero_default(literal, env):
            raw_arg = _rewrite_children(raw_arg, idx + 1, close_idx, index + 1)
        elif not re.fullmatch(
            rf"{digits}(?:\.{digits}(?:[eE][+-]?{digits})?|[eE][+-]?{digits})",
            number,
        ) or not math.isfinite(float(number)):
            raise ValueError("Cannot prove the rounding filter preserves this operand")

        # Equal numeric samples cannot establish return types or semantics.
        if "round" not in env.filters or env.filters["round"] is not _core_numeric_filters().get(
            "round"
        ):
            raise ValueError("Cannot verify HA round filter")

        if (
            raw_arg.startswith("(")
            and raw_arg.endswith(")")
            and _find_matching_paren(raw_arg, 0) == len(raw_arg) - 1
        ):
            replacement = f"({raw_arg} | round(0, {quote}{func}{quote}))"
        else:
            replacement = f"(({raw_arg}) | round(0, {quote}{func}{quote}))"

        parts.append(replacement)
    parts.append(text[cursor:])
    return "".join(parts)


def _flush_target_chunk(
    current_chunk: list[str],
    current_key: str | None,
    target_keys: frozenset[str],
    target_chunks: list[list[str]],
    other_chunks: list[list[str]],
) -> None:
    """Flush accumulated lines into target or non-target chunk collections.

    Args:
        current_chunk: Accumulated property lines.
        current_key: Property key name.
        target_keys: Set of recognized target field names from HA Core.
        target_chunks: Collected target-related property chunks.
        other_chunks: Collected non-target property chunks.

    """
    if not current_chunk:
        return
    if current_key in target_keys:
        target_chunks.append(current_chunk)
    else:
        other_chunks.append(current_chunk)


def _is_service_action_call(value: str) -> bool:
    """Check if key-value pair denotes a Home Assistant service/action invocation.

    Args:
        value: Parsed YAML value of the action property.

    Returns:
        True if the line defines an action calling a service or template.

    """
    tokens = value.split(maxsplit=1)
    if not tokens:
        return False
    action_call = tokens[0]
    return "." in action_call or any(marker in value for marker in ("{", *JINJA_EXPRESSION_MARKERS))


def _collect_action_child_lines(
    lines: list[str],
    start_idx: int,
    action_indent: int,
    has_dash: bool,
    end_idx: int | None = None,
    value_continuation_lines: frozenset[int] | set[int] | None = None,
) -> tuple[list[str], int | None, int]:
    """Collect indented child lines belonging to an action block.

    Args:
        lines: Full document lines.
        start_idx: Starting index to inspect child lines (i + 1).
        action_indent: Indentation level of the parent action line.
        has_dash: Whether the parent action line started with a list bullet.
        end_idx: Composed YAML end bound for the action mapping, if known.
        value_continuation_lines: Line indices that continue a composed scalar
            value rather than starting a sibling mapping key.

    Returns:
        Tuple of (child_lines, base_child_indent, next_index).

    """
    n = len(lines) if end_idx is None else min(len(lines), end_idx)
    j = start_idx
    child_lines: list[str] = []
    base_child_indent: int | None = None
    continuation_lines = value_continuation_lines or frozenset()

    while j < n:
        next_line = lines[j]
        next_stripped = next_line.strip()
        if not next_stripped or next_stripped.startswith("#"):
            child_lines.append(next_line)
            j += 1
            continue

        if j in continuation_lines:
            # Scalar continuations: collect without indentation checks.
            child_lines.append(next_line)
            j += 1
            continue

        next_indent = len(next_line) - len(next_line.lstrip())
        next_key_token = next_stripped.partition(":")[0].strip().strip("'\"")
        if next_indent < action_indent:
            break
        if end_idx is None and next_indent == action_indent and next_line.lstrip().startswith("- "):
            # Bound mappings keep same-indent indentless sequences.
            break
        if (
            not has_dash
            and j not in continuation_lines
            and next_indent == action_indent
            and (
                next_key_token in (CONF_ACTION, "service", "service_template")
                or next_key_token in _ACTION_PATH_SEGMENTS
            )
        ):
            break

        if base_child_indent is None:
            base_child_indent = next_indent

        if next_indent < base_child_indent:
            break

        child_lines.append(next_line)
        j += 1

    return child_lines, base_child_indent, j


def _partition_target_chunks(
    child_lines: list[str],
    start_line_idx: int,
    sibling_keys: Mapping[int, str],
    target_keys: frozenset[str],
    skipped_line_indices: frozenset[int] | set[int] | None = None,
) -> tuple[bool, list[list[str]], list[list[str]]]:
    """Partition child lines into target and non-target chunks.

    Args:
        child_lines: Child lines of the action block.
        start_line_idx: Absolute 0-based index of the first child line.
        sibling_keys: Composed mapping keys by source line.
        target_keys: Set of recognized target field names from HA Core.
        skipped_line_indices: Optional set of 0-based line indices to preserve unchanged.

    Returns:
        Tuple of (has_target, target_chunks, other_chunks).

    """
    has_target = False
    target_chunks: list[list[str]] = []
    other_chunks: list[list[str]] = []
    current_chunk: list[str] = []
    current_key: str | None = None

    for blk_offset, blk_line in enumerate(child_lines):
        line_idx = start_line_idx + blk_offset
        blk_stripped = blk_line.strip()
        if (
            not blk_stripped
            or blk_stripped.startswith("#")
            or (skipped_line_indices is not None and line_idx in skipped_line_indices)
        ):
            if current_chunk:
                current_chunk.append(blk_line)
            else:
                other_chunks.append([blk_line])
            continue

        if (key := sibling_keys.get(line_idx)) is not None:
            _flush_target_chunk(
                current_chunk, current_key, target_keys, target_chunks, other_chunks
            )
            current_chunk = []
            if key == CONF_TARGET:
                has_target = True
            current_key = key
        current_chunk.append(blk_line)
    _flush_target_chunk(current_chunk, current_key, target_keys, target_chunks, other_chunks)

    return has_target, target_chunks, other_chunks


def _format_wrapped_target_block(
    base_child_indent: int,
    target_chunks: list[list[str]],
    other_chunks: list[list[str]],
    *,
    list_prefix: str = "",
    protect_trailing_block_scalar: bool = False,
) -> list[str]:
    """Construct replacement lines with target fields nested under a 'target:' mapping.

    Args:
        base_child_indent: Indentation level for the 'target:' key.
        target_chunks: Property chunks to be indented under 'target:'.
        other_chunks: Non-target property chunks retained as-is.
        list_prefix: Original sequence indicators to move to the first retained key.
        protect_trailing_block_scalar: Insert the target block before a final
            block-scalar body so its value is not changed by an added newline.

    Returns:
        List of formatted lines containing other properties followed by target block.

    """
    indent_str = " " * base_child_indent
    extra_indent = "  "
    target_lines_flattened: list[str] = []
    dash_replaced = False
    for chunk in target_chunks:
        for item in chunk:
            if list_prefix and not dash_replaced and item.startswith(list_prefix):
                item = f"{indent_str}{item[base_child_indent:]}"
                dash_replaced = True
            target_lines_flattened.append(f"{extra_indent}{item}")
    new_target_block = [f"{indent_str}{CONF_TARGET}:{_EOL_LF}", *target_lines_flattened]
    other_lines_flattened = [item for chunk in other_chunks for item in chunk]

    if protect_trailing_block_scalar and other_chunks:
        trailing_length = len(other_chunks[-1])
        leading_lines = other_lines_flattened[:-trailing_length]
        trailing_lines = other_lines_flattened[-trailing_length:]
        if leading_lines and not leading_lines[-1].endswith(
            ("\n", "\r", "\x85", "\u2028", "\u2029")
        ):
            leading_lines[-1] = f"{leading_lines[-1]}{_EOL_LF}"
        if new_target_block[-1] and not new_target_block[-1].endswith(
            ("\n", "\r", "\x85", "\u2028", "\u2029")
        ):
            new_target_block[-1] = f"{new_target_block[-1]}{_EOL_LF}"
        if list_prefix:
            for index, item in enumerate([*leading_lines, *new_target_block]):
                if item.strip() and not item.lstrip().startswith("#"):
                    if index < len(leading_lines):
                        leading_lines[index] = f"{list_prefix}{item[base_child_indent:]}"
                    else:
                        target_index = index - len(leading_lines)
                        new_target_block[target_index] = f"{list_prefix}{item[base_child_indent:]}"
                    break
        return [*leading_lines, *new_target_block, *trailing_lines]

    if list_prefix and other_lines_flattened:
        for index, item in enumerate(other_lines_flattened):
            if item.strip() and not item.lstrip().startswith("#"):
                other_lines_flattened[index] = f"{list_prefix}{item[base_child_indent:]}"
                break
    if other_lines_flattened and not other_lines_flattened[-1].endswith(
        ("\n", "\r", "\x85", "\u2028", "\u2029")
    ):
        other_lines_flattened[-1] = f"{other_lines_flattened[-1]}{_EOL_LF}"
    return [*other_lines_flattened, *new_target_block]


def _has_existing_action_target(node: yaml.MappingNode, target_keys: frozenset[str]) -> bool:
    """Avoid exposing inherited target fields when moving an explicit override."""
    for key, value in node.value:
        if isinstance(key, yaml.ScalarNode) and key.value == CONF_TARGET:
            return True
        if key.tag != "tag:yaml.org,2002:merge":
            continue
        sources = value.value if isinstance(value, yaml.SequenceNode) else [value]
        for source in sources:
            if isinstance(source, yaml.MappingNode) and any(
                isinstance(inherited, yaml.ScalarNode)
                and (inherited.value == CONF_TARGET or inherited.value in target_keys)
                for inherited, _ in _mapping_entries(source)
            ):
                return True
    return False


def _wrap_action_target_blocks(
    lines: list[str],
    target_keys: frozenset[str],
    skipped_line_indices: frozenset[int] | set[int] | None = None,
) -> list[str]:
    """Wrap legacy top-level target fields under 'target:' without multiline regexes.

    Args:
        lines: Lines of the YAML document.
        target_keys: Set of recognized target field names from HA Core.
        skipped_line_indices: Optional set of 0-based line indices to preserve unchanged.

    Returns:
        List of modified lines with target fields properly wrapped.

    """
    result: list[str] = []
    i = 0
    n = len(lines)
    action_value_ends: dict[int, int] = {}
    action_mapping_ends: dict[int, int] = {}
    action_sibling_keys: dict[int, dict[int, str]] = {}
    action_key_indents: dict[int, int] = {}
    visited: set[int] = set()
    value_continuation_lines: set[int] = set()
    values_seen: set[int] = set()

    def _collect_value_continuation_lines(node: yaml.Node) -> None:
        """Record lines that continue a composed scalar value."""
        if id(node) in values_seen:
            return
        values_seen.add(id(node))
        if isinstance(node, yaml.MappingNode):
            for _key, value in node.value:
                _collect_value_continuation_lines(value)
        elif isinstance(node, yaml.SequenceNode):
            for child in node.value:
                _collect_value_continuation_lines(child)
        elif (
            isinstance(node, yaml.ScalarNode)
            and node.start_mark is not None
            and node.end_mark is not None
        ):
            end_line = node.end_mark.line + (node.end_mark.column > 0)
            value_continuation_lines.update(range(node.start_mark.line + 1, end_line))

    def _collect_action_lines(
        node: yaml.Node, limit: int | None = None, from_sequence: bool = False
    ) -> None:
        if id(node) in visited:
            return
        visited.add(id(node))
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                if isinstance(key, yaml.ScalarNode) and key.value in _PAYLOAD_ANCESTOR_KEYS:
                    continue
                if (
                    isinstance(key, yaml.ScalarNode)
                    and key.value == CONF_ACTION
                    and not _has_existing_action_target(node, target_keys)
                    and key.start_mark is not None
                    and isinstance(value, yaml.ScalarNode)
                    and value.end_mark is not None
                    and (
                        (
                            value.tag == "tag:yaml.org,2002:str"
                            and _is_service_action_call(value.value)
                        )
                        # Per-action ``!input`` services own target siblings in
                        # single mappings too; a root ``!input`` never reaches here.
                        or value.tag == "!input"
                    )
                ):
                    end_mark = value.end_mark
                    action_line = key.start_mark.line
                    action_value_ends[action_line] = end_mark.line + (end_mark.column > 0)
                    if node.end_mark is not None:
                        # Include the end line only when a scalar ends on it.
                        owned_end_line = False
                        pending_nodes: list[yaml.Node] = [node]
                        while pending_nodes and not owned_end_line:
                            current = pending_nodes.pop()
                            if isinstance(current, yaml.ScalarNode):
                                owned_end_line = (
                                    current.end_mark is not None
                                    and current.end_mark.line == node.end_mark.line
                                )
                            elif isinstance(current, yaml.MappingNode):
                                for child_key, child_value in current.value:
                                    pending_nodes.extend((child_key, child_value))
                            elif isinstance(current, yaml.SequenceNode):
                                pending_nodes.extend(current.value)
                        mapping_end = node.end_mark.line + (
                            1 if owned_end_line and node.end_mark.column > 0 else 0
                        )
                        if limit is not None:
                            # Bound before the next sibling's dash line.
                            mapping_end = min(mapping_end, limit)
                        action_mapping_ends[action_line] = mapping_end
                    # Mapping column = sibling column (explicit keys after "? ").
                    action_key_indents[action_line] = (
                        node.start_mark.column
                        if node.start_mark is not None
                        else key.start_mark.column
                    )
                    siblings = {
                        sibling.start_mark.line: sibling.value
                        for sibling, _ in node.value
                        if isinstance(sibling, yaml.ScalarNode) and sibling.start_mark is not None
                    }
                    # A standalone explicit-key indicator is outside the
                    # composed key span. Leave that mapping's layout alone.
                    if any(
                        lines[line].strip().removeprefix("- ").split("#", 1)[0].strip() == "?"
                        for line in range(
                            min(siblings) if node.start_mark is None else node.start_mark.line,
                            max(siblings) + 1,
                        )
                        if line not in value_continuation_lines
                    ):
                        action_value_ends.pop(action_line)
                    else:
                        action_sibling_keys[action_line] = siblings
                if isinstance(key, yaml.ScalarNode) and key.value in (
                    _ACTION_PATH_SEGMENTS | {CONF_PARALLEL, "choose", "repeat"}
                ):
                    _collect_action_lines(value)
        elif isinstance(node, yaml.SequenceNode):
            for index, child in enumerate(node.value):
                next_start = (
                    node.value[index + 1].start_mark.line
                    if index + 1 < len(node.value) and node.value[index + 1].start_mark is not None
                    else None
                )
                _collect_action_lines(child, next_start, from_sequence=True)

    try:
        root = yaml.compose("".join(lines), Loader=yaml.SafeLoader)
        if isinstance(root, yaml.MappingNode):
            _collect_value_continuation_lines(root)
            for key, value in root.value:
                if isinstance(key, yaml.ScalarNode) and key.value in _ACTION_PATH_SEGMENTS:
                    _collect_action_lines(value)
    except (yaml.YAMLError, RecursionError):
        return lines

    while i < n:
        line = lines[i]

        if skipped_line_indices is not None and i in skipped_line_indices:
            result.append(line)
            i += 1
            continue

        raw_l = line.lstrip()
        if not raw_l or raw_l.startswith("#"):
            result.append(line)
            i += 1
            continue

        has_dash = raw_l.startswith("- ")
        if i not in action_value_ends:
            result.append(line)
            i += 1
            continue

        action_indent = len(line) - len(raw_l)
        child_start = max(i + 1, action_value_ends[i])
        child_lines, _child_indent, j = _collect_action_child_lines(
            lines,
            child_start,
            action_indent,
            has_dash,
            action_mapping_ends.get(i),
            value_continuation_lines,
        )

        sibling_keys = action_sibling_keys[i]
        mapping_start = min(sibling_keys)
        base_child_indent = action_key_indents[i]
        mapping_prefix = lines[mapping_start:child_start]
        mapping_lines = [*mapping_prefix, *child_lines]
        has_target, target_chunks, other_chunks = _partition_target_chunks(
            mapping_lines, mapping_start, sibling_keys, target_keys, skipped_line_indices
        )

        # The main loop already emitted a sibling that precedes the action key.
        prefix_count = i - mapping_start
        if prefix_count:
            del result[-prefix_count:]

        if has_target or not target_chunks:
            result.extend(lines[mapping_start:j])
            i = j
            continue

        first_sibling_key = sibling_keys.get(mapping_start)
        # The composed mapping starts after its own dash. Move the whole
        # sequence prefix, including any shorthand outer parallel dash.
        prefix = lines[mapping_start][:base_child_indent]
        list_prefix = (
            prefix
            if first_sibling_key in target_keys and re.fullmatch(r" *(?:- +)+", prefix)
            else ""
        )
        final_line_index = j - 1
        final_key: str | None = None
        for line_index in range(final_line_index, mapping_start - 1, -1):
            if (key_at_line := sibling_keys.get(line_index)) is not None:
                final_key = key_at_line
                break
        protect_trailing_block_scalar = bool(
            final_key not in target_keys
            and skipped_line_indices is not None
            and final_line_index in skipped_line_indices
            and not lines[final_line_index].endswith(("\n", "\r", "\x85", "\u2028", "\u2029"))
        )
        result.extend(
            _format_wrapped_target_block(
                base_child_indent,
                target_chunks,
                other_chunks,
                list_prefix=list_prefix,
                protect_trailing_block_scalar=protect_trailing_block_scalar,
            )
        )
        i = j

    return result


_RE_JINJA_STRING: Final[re.Pattern[str]] = re.compile(_JINJA_STRING_PATTERN, re.DOTALL)
_RE_JINJA_OPENER: Final[re.Pattern[str]] = re.compile(r"\{[{%#]")
_RE_JINJA_RAW_START: Final[re.Pattern[str]] = re.compile(r"\{%[-+]?\s*raw\s*[-+]?%\}")
_RE_JINJA_RAW_END: Final[re.Pattern[str]] = re.compile(r"\{%[-+]?\s*endraw\s*[-+]?%\}")


def _jinja_tag_end(text: str, start: int) -> int | None:
    """Find a tag's end with the same bracket balancing as the Jinja lexer."""
    delimiter = "}}" if text[start + 1] == "{" else "%}"
    closing: list[str] = []
    brackets = {"(": ")", "[": "]", "{": "}"}
    index = start + 2
    while index < len(text):
        if not closing and text.startswith(delimiter, index):
            return index + len(delimiter)
        char = text[index]
        if char in "'\"":
            literal = _RE_JINJA_STRING.match(text, index)
            if literal is None:
                return None
            index = literal.end()
            continue
        if char in brackets:
            closing.append(brackets[char])
        elif char in ")]}" and (not closing or closing.pop() != char):
            return None
        index += 1
    return None


def _iter_template_tag_spans(text: str) -> Iterator[tuple[int, int]]:
    """Yield tag spans, skipping Jinja comments and raw bodies."""
    position = 0
    while opener := _RE_JINJA_OPENER.search(text, position):
        start = opener.start()
        position = opener.end()
        if opener.group() == "{#":
            comment_end = text.find("#}", position)
            if comment_end == -1:
                return
            position = comment_end + 2
        elif raw := _RE_JINJA_RAW_START.match(text, start):
            raw_end = _RE_JINJA_RAW_END.search(text, raw.end())
            if raw_end is None:
                return
            position = raw_end.end()
        elif (end := _jinja_tag_end(text, start)) is not None:
            yield start, end
            position = end


def _yaml_scalar_spans(text: str) -> list[tuple[int, int]]:
    """Return char spans of every YAML scalar in ``text`` (empty if unparseable)."""
    try:
        root = yaml.compose(text)
    except (yaml.YAMLError, RecursionError):
        return []
    if root is None:
        return []

    def _offset(mark: yaml.Mark) -> int:
        """Convert a YAML mark to a character offset.

        ``mark.index`` is the loader's absolute character offset. Deriving
        it from ``mark.column`` undercounts literal U+FEFF characters,
        which the scanner does not count as a column.
        """
        return mark.index

    spans: list[tuple[int, int]] = []

    pending = [root]
    seen: set[yaml.Node] = set()
    while pending:
        node = pending.pop()
        if node in seen:
            continue
        seen.add(node)
        if isinstance(node, yaml.ScalarNode):
            if node.start_mark is not None and node.end_mark is not None:
                spans.append((_offset(node.start_mark), _offset(node.end_mark)))
        elif isinstance(node, yaml.MappingNode):
            for key_node, value_node in node.value:
                pending.extend((key_node, value_node))
        elif isinstance(node, yaml.SequenceNode):
            pending.extend(node.value)
    spans.sort()
    return spans


def _blank_yaml_comments(text: str, scalar_spans: list[tuple[int, int]]) -> str:
    """Blank YAML comment text (outside scalar spans), preserving offsets."""
    if not scalar_spans:
        return text
    chars = list(text)
    span_starts = [start for start, _end in scalar_spans]

    def _in_scalar(position: int) -> bool:
        """Return whether ``position`` lies inside a scalar span."""
        index = bisect_right(span_starts, position) - 1
        return index >= 0 and position < scalar_spans[index][1]

    line_start = 0
    while line_start < len(text):
        line_end = text.find("\n", line_start)
        if line_end == -1:
            line_end = len(text)
        for index in range(line_start, line_end):
            if text[index] == "#" and not _in_scalar(index):
                for blank_index in range(index, line_end):
                    if chars[blank_index] not in "\r\n":
                        chars[blank_index] = " "
                break
        line_start = line_end + 1
    return "".join(chars)


def _modernize_jinja_tag(
    tag: str,
    sites: Sequence[_MathSite],
    quote: str,
    *,
    env: TemplateEnvironment,
    math_bindings_unknown: bool = False,
) -> str:
    """Rewrite bare ``math.<attr>`` references in one tag using walker sites.

    Raises:
        ValueError: If textual references cannot be aligned with AST sites,
            or a reference cannot be rewritten safely.
    """

    def _number_default(match: re.Match[str]) -> str:
        """Overridden filters need not accept Core's default argument."""
        name = match.group(1)
        if name and name in env.filters and env.filters[name] is _core_numeric_filters().get(name):
            return f"| {name}(0)"
        return match.group(0)

    if math_bindings_unknown or _MATH_MODULE in env.globals or not sites:
        return _RE_NUMBER_FILTER.sub(_number_default, tag)

    def _candidates(text: str) -> list[re.Match[str]]:
        """Return bare math references outside string literals in ``text``."""
        # Jinja names include Unicode continuations (e.g. the middle dot)
        # that Python's regex word boundaries do not recognize.
        names: dict[int, str] = {}
        receivers: set[int] = set()
        tokens: list[tuple[int, str]] = []
        previous = before_previous = ""
        previous_kind = ""
        offset = 0
        # Preserve source offsets across Jinja's newline normalization.
        aligned = text.replace("\r\n", " \n").replace("\r", "\n")
        for _, kind, value in env.lex(aligned):
            if not aligned.startswith(value, offset):
                raise ValueError("Math reference alignment failed")
            if kind == "name":
                names[offset] = value
                if value == "math" and previous != ".":
                    receivers.add(offset)
            elif value == "(":
                # Exclude postfix calls such as f (math).pi; operators like
                # `not` instead introduce a grouped bare receiver.
                if previous_kind == "name":
                    if before_previous != "." and previous in {
                        "and",
                        "or",
                        "not",
                        "in",
                        "if",
                        "elif",
                        "else",
                        "do",
                        "print",
                    }:
                        receivers.add(offset)
                elif previous_kind not in {"integer", "float", "string"} and previous not in {
                    ".",
                    ")",
                    "]",
                    "}",
                }:
                    receivers.add(offset)
            if kind != "whitespace":
                tokens.append((offset, value))
                before_previous, previous = previous, value
                previous_kind = kind
            offset += len(value)
        found: list[re.Match[str]] = []
        for index, (offset, _) in enumerate(tokens):
            if names.get(offset) != "math":
                continue
            left = right = index
            while (
                left > 0
                and right + 1 < len(tokens)
                and tokens[left - 1][1] == "("
                and tokens[right + 1][1] == ")"
            ):
                left -= 1
                right += 1
            pos = tokens[left][0]
            if pos not in receivers or right + 1 >= len(tokens) or tokens[right + 1][1] != ".":
                continue
            match = _RE_MATH_CALL.match(text, pos)
            if match is None or names.get(match.start(1)) != match.group(1):
                continue
            found.append(match)
        return found

    candidates = _candidates(tag)
    if len(candidates) != len(sites):
        raise ValueError("Math reference alignment failed")
    for match, site in zip(candidates, sites, strict=True):
        if match.group(1) != site.attr:
            raise ValueError("Math reference alignment failed")

    def _is_bound(site: _MathSite) -> bool:
        """Return whether either name may be locally bound for this site."""
        return site.math_may_bound or site.attr_may_bound

    def _is_round_call(match: re.Match[str]) -> bool:
        """Identify a rounding call without copying the unprocessed tag."""
        if match.group(1) not in ("floor", "ceil"):
            return False
        end = match.end()
        while end < len(tag) and tag[end] in " \t":
            end += 1
        return tag.startswith("(", end)

    active_sites = list(sites)
    result = tag
    if any(site.attr in ("floor", "ceil") for site in sites):
        round_indexes = [
            index
            for index, (match, site) in enumerate(zip(candidates, sites, strict=True))
            if not _is_bound(site) and _is_round_call(match)
        ]
        if round_indexes:
            if any(
                _is_bound(site) and _is_round_call(match)
                for match, site in zip(candidates, sites, strict=True)
            ):
                raise ValueError("Mixed bound and unbound math round calls")
            result = _rewrite_floor_ceil_in_expr(
                tag, quote=quote, calls=(candidates[i] for i in round_indexes), env=env
            )
            consumed = set(round_indexes)
            active_sites = [site for i, site in enumerate(sites) if i not in consumed]
            candidates = _candidates(result)
            if len(candidates) != len(active_sites) or any(
                match.group(1) != site.attr
                for match, site in zip(candidates, active_sites, strict=True)
            ):
                raise ValueError("Math reference alignment failed after round rewrite")

    parts: list[str] = []
    last = 0
    for match, site in zip(candidates, active_sites, strict=True):
        parts.append(result[last : match.start()])
        # Core's log converts both operands to floats. Python's math.log
        # also accepts integers too large for that conversion.
        if _is_bound(site) or site.attr == "log":
            parts.append(match.group(0))
        elif site.attr not in _PYTHON_MATH_NAMES or site.attr not in env.globals:
            raise ValueError("Unresolved math identifier in Jinja template")
        elif env.globals[site.attr] is not _core_math_globals().get(site.attr) and not (
            type(env.globals[site.attr]) is float
            and env.globals[site.attr] == _core_math_globals().get(site.attr)
        ):
            parts.append(match.group(0))
        elif (
            match.start()
            and match.group(0).startswith("(")
            and ("_" + result[match.start() - 1]).isidentifier()
        ):
            # Preserve the separator in expressions such as not(math).pi.
            parts.append(f"({match.group(1)})")
        else:
            parts.append(match.group(1))
        last = match.end()
    parts.append(result[last:])
    result = "".join(parts)
    return _RE_NUMBER_FILTER.sub(_number_default, result)


_UNKNOWN_VARIABLES_BINDING: Final[str] = "\0unknown_variables"
"""Sentinel for names bound by an unresolved ``variables: !input``."""


def _mapping_entries(mapping: yaml.MappingNode) -> list[tuple[yaml.Node, yaml.Node]]:
    """Apply YAML merges in loader order, retaining the first position of overridden keys."""
    if not any(key.tag == "tag:yaml.org,2002:merge" for key, _ in mapping.value):
        return mapping.value
    cache: dict[int, dict[str, tuple[yaml.Node, yaml.Node]]] = {}

    def _entries(node: yaml.MappingNode) -> dict[str, tuple[yaml.Node, yaml.Node]]:
        """Resolve each merge source once, with earlier sequence members winning."""
        if id(node) in cache:
            return cache[id(node)]
        entries: dict[str, tuple[yaml.Node, yaml.Node]] = {}
        cache[id(node)] = entries
        direct: dict[str, tuple[yaml.Node, yaml.Node]] = {}
        for key, value in node.value:
            if key.tag == "tag:yaml.org,2002:merge":
                sources = reversed(value.value) if isinstance(value, yaml.SequenceNode) else [value]
                for source in sources:
                    if isinstance(source, yaml.MappingNode):
                        entries.update(_entries(source))
            elif isinstance(key, yaml.ScalarNode):
                direct[key.value] = (key, value)
        entries.update(direct)
        return entries

    return list(_entries(mapping).values())


def _variable_mapping_names(mapping: yaml.MappingNode) -> set[str]:
    """Collect keys inherited through YAML merges without expanding alias graphs."""
    names: set[str] = set()
    pending = [mapping]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        for key, value in current.value:
            if key.tag == "tag:yaml.org,2002:merge":
                for source in value.value if isinstance(value, yaml.SequenceNode) else [value]:
                    if isinstance(source, yaml.MappingNode):
                        pending.append(source)
                    else:
                        names.add(_UNKNOWN_VARIABLES_BINDING)
            elif isinstance(key, yaml.ScalarNode) and key.tag == "tag:yaml.org,2002:str":
                names.add(key.value)
    return names


def _document_level_variable_names(text: str) -> dict[str, set[str]]:
    """Return attach-time and run-time bindings keyed by their YAML section."""
    try:
        root = yaml.compose(text)
    except (yaml.YAMLError, RecursionError):
        return {}
    if not isinstance(root, yaml.MappingNode):
        return {}
    bindings: dict[str, set[str]] = {}
    for key_node, value_node in _mapping_entries(root):
        if (
            isinstance(key_node, yaml.ScalarNode)
            and key_node.tag == "tag:yaml.org,2002:str"
            and key_node.value in _HA_VARIABLE_BLOCK_KEYS
            and isinstance(value_node, yaml.ScalarNode)
            and value_node.tag == "!input"
        ):
            # The instance-supplied mapping keys are statically unknown.
            bindings.setdefault(key_node.value, set()).add(_UNKNOWN_VARIABLES_BINDING)
        elif (
            isinstance(key_node, yaml.ScalarNode)
            and key_node.tag == "tag:yaml.org,2002:str"
            and key_node.value in _HA_VARIABLE_BLOCK_KEYS
            and isinstance(value_node, yaml.MappingNode)
        ):
            bindings.setdefault(key_node.value, set()).update(_variable_mapping_names(value_node))
    return bindings


def _modernize_jinja_expressions(
    text: str,
    quote_hint: str | None = None,
    mask_yaml_comments: bool = True,
    initial_variable_names: Iterable[str] | None = None,
    env: TemplateEnvironment | None = None,
) -> str:
    """Modernize math references inside Jinja tags using one AST scope analysis.

    The walker records, per textual tag, whether ``math`` or the referenced
    name may be locally bound at that reference. Textual candidates are
    aligned with walker sites; any mismatch aborts via ``ValueError`` so the
    caller keeps the original content.

    Args:
        text: YAML or template string content.
        env: HA environment used for the candidate.
        quote_hint: Quote character to use for inserted literals when the
            text is a decoded YAML scalar whose original quoting context
            is known to the caller.
        mask_yaml_comments: Blank YAML comments before parsing. Must be
            False for extracted scalar content, where ``#`` is literal
            text and masking could hide Jinja bindings.
        initial_variable_names: Names already bound in the outermost
            template scope (for example the blueprint's top-level
            ``variables:`` keys), preserved instead of rewritten.

    Returns:
        String with Jinja template tags modernized.

    Raises:
        ValueError: If safe conversion is not possible.
    """
    if all(marker not in text for marker in JINJA_EXPRESSION_MARKERS):
        return text
    blanked = _blank_yaml_comments(text, _yaml_scalar_spans(text)) if mask_yaml_comments else text
    if env is None:
        env = TemplateEnvironment(None)
    try:
        parser = _ElseRecordingParser(env, blanked)
        ast = parser.parse()
    except Exception as err:
        raise ValueError("Unparseable Jinja template") from err
    walker = _TemplateScopeWalker(env, parser.argument_positions, parser.print_ids)
    initial_names = set(initial_variable_names or ())
    try:
        walker.run(
            ast,
            initial_scope=_TemplateScope(initial_names.copy(), initial_names.copy()),
            explicit_else_ids=parser.explicit_else_ids,
        )
    except RecursionError as err:
        # Deeply chained/nested expressions exhaust the walker recursion;
        # honor the ValueError contract so callers keep the original text.
        raise ValueError("Jinja template nested too deeply to modernize") from err
    spans = list(_iter_template_tag_spans(blanked))
    if len(spans) != len(walker.tag_sites):
        raise ValueError("Jinja tag alignment failed")
    parts: list[str] = []
    last = 0
    quote_parity = 0
    previous_start = 0
    for (start, end), sites in zip(spans, walker.tag_sites, strict=True):
        parts.append(text[last:start])
        quote = quote_hint
        if quote is None:
            line_break = max(
                text.rfind("\n", previous_start, start),
                text.rfind("\r", previous_start, start),
            )
            if line_break >= 0:
                quote_parity = 0
            quote_parity ^= text.count('"', max(previous_start, line_break + 1), start) % 2
            previous_start = start
            quote = "'" if quote_parity else '"'
        parts.append(
            _modernize_jinja_tag(
                text[start:end],
                sites,
                quote,
                env=env,
                math_bindings_unknown=_UNKNOWN_VARIABLES_BINDING in initial_names,
            )
        )
        last = end
    parts.append(text[last:])
    result = "".join(parts)
    if result != text:
        # Safety net: a rewritten template must still parse as Jinja.
        # (Per-tag reparsing is impossible: statement fragments such as a
        # lone ``{% macro %}`` opener do not parse standalone.)
        try:
            env.parse(result)
        except Exception as err:
            raise ValueError("Rewritten Jinja does not parse") from err
    return result


def _is_plain_yaml_safe(value: str) -> bool:
    """Return whether ``value`` can be emitted as a plain YAML scalar."""
    if not value or value != value.strip():
        return False
    if "\n" in value or "\r" in value or ": " in value or " #" in value:
        return False
    if value.endswith(":") or value[0] in "-?:,[]{}#&*!|>'\"%@`":
        return False
    # U+0085 (NEL), U+2028 (LS), and U+2029 (PS) are YAML line breaks:
    # emitted raw they break plain scalars (and fold to spaces in quoted
    # forms on reparse), so they must never use plain/single-quoted forms.
    return all(
        ord(char) >= 0x20
        and not 0x7F <= ord(char) <= 0x9F
        and not 0xD800 <= ord(char) <= 0xDFFF
        and char not in "\u2028\u2029\ufffe\uffff"
        for char in value
    )


def _encode_rewritten_yaml_scalar(style: str | None, new_value: str) -> str:
    """Encode a rewritten scalar value in its original YAML style."""
    has_surrogate = any(0xD800 <= ord(char) <= 0xDFFF for char in new_value)
    if (
        style == "'"
        and not has_surrogate
        and "\n" not in new_value
        and "\r" not in new_value
        and "\x85" not in new_value
        and "\u2028" not in new_value
        and "\u2029" not in new_value
    ):
        return "'" + new_value.replace("'", "''") + "'"
    if style in (None, "") and _is_plain_yaml_safe(new_value):
        return new_value
    # Escape YAML-non-printable chars; ensure_ascii would break non-BMP pairs.
    encoded = json.dumps(new_value, ensure_ascii=False)
    for codepoint in (*range(0x7F, 0xA0), *range(0xD800, 0xE000), 0xFFFE, 0xFFFF):
        encoded = encoded.replace(chr(codepoint), f"\\u{codepoint:04x}")
    return encoded.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _action_trigger_scalar_records(text: str) -> list[tuple[int, int, yaml.ScalarNode, bool]]:
    """Return scalar spans, nodes, and whether they can render at run time."""
    try:
        root = yaml.compose(text)
    except (yaml.YAMLError, RecursionError):
        return []
    if not isinstance(root, yaml.MappingNode):
        return []

    def _offset(mark: yaml.Mark) -> int:
        """Convert a YAML mark to a character offset.

        ``mark.index`` is the loader's absolute character offset. Deriving
        it from ``mark.column`` undercounts literal U+FEFF characters,
        which the scanner does not count as a column.
        """
        return mark.index

    records: dict[tuple[int, int], tuple[yaml.ScalarNode, bool]] = {}
    visited: set[tuple[int, bool, bool, bool, bool]] = set()
    literal_spans: set[tuple[int, int]] = set()

    def _collect(
        node: yaml.Node,
        run_time: bool,
        in_payload: bool = False,
        literal: bool = False,
        variable_names: bool = False,
    ) -> None:
        """Collect scalar records, including both contexts for shared aliases."""
        visit = (id(node), run_time, in_payload, literal, variable_names)
        if visit in visited:
            return
        visited.add(visit)
        if isinstance(node, yaml.ScalarNode):
            if node.start_mark is not None and node.end_mark is not None:
                span = (_offset(node.start_mark), _offset(node.end_mark))
                if literal:
                    literal_spans.add(span)
                previous = records.get(span)
                records[span] = (node, run_time or (previous is not None and previous[1]))
        elif isinstance(node, yaml.MappingNode):
            if not in_payload:
                fields = {
                    key.value: value
                    for key, value in _mapping_entries(node)
                    if isinstance(key, yaml.ScalarNode)
                }
                condition = fields.get(CONF_CONDITION)
                if isinstance(condition, yaml.ScalarNode) and (
                    condition.value == CONF_STATE or condition.tag == "!input"
                ):
                    # Core compares these strings verbatim, including merged lists.
                    for comparison in STATE_CONDITION_COMPARISONS.intersection(fields):
                        _collect(fields[comparison], run_time, literal=True)
                trigger = fields.get(CONF_TRIGGER, fields.get(CONF_PLATFORM))
                if isinstance(trigger, yaml.ScalarNode) and (
                    trigger.value == "state" or trigger.tag == "!input"
                ):
                    for comparison in STATE_TRIGGER_COMPARISONS.intersection(fields):
                        _collect(fields[comparison], run_time, literal=True)
            for key_node, value_node in node.value:
                field = key_node.value if isinstance(key_node, yaml.ScalarNode) else None
                _collect(key_node, run_time, in_payload, literal or variable_names)
                _collect(
                    value_node,
                    run_time,
                    in_payload or field in _PAYLOAD_ANCESTOR_KEYS,
                    literal or (not in_payload and field in LITERAL_ACTION_FIELDS),
                    variable_names=(
                        variable_names
                        if key_node.tag == "tag:yaml.org,2002:merge"
                        else not in_payload and field == CONF_VARIABLES
                    ),
                )
        elif isinstance(node, yaml.SequenceNode):
            for child in node.value:
                _collect(child, run_time, in_payload, literal, variable_names)

    section_keys = _ACTION_PATH_SEGMENTS | _TRIGGER_PATH_SEGMENTS
    for key_node, value_node in root.value:
        if (
            isinstance(key_node, yaml.ScalarNode)
            and isinstance(key_node.value, str)
            and key_node.value in section_keys
        ):
            _collect(value_node, run_time=key_node.value not in (CONF_TRIGGER, CONF_TRIGGERS))
    return [
        (start, end, *records[(start, end)])
        for start, end in sorted(records.keys() - literal_spans)
    ]


def _static_repeat_count(entries: list[tuple[yaml.Node, yaml.Node]]) -> int | None:
    """Match Core's integer coercion and literal list length without rendering."""
    for key, value in entries:
        if not isinstance(key, yaml.ScalarNode):
            continue
        if key.value == "for_each" and isinstance(value, yaml.SequenceNode):
            return len(value.value)
        if (
            key.value == "count"
            and isinstance(value, yaml.ScalarNode)
            and value.tag in ("tag:yaml.org,2002:int", "tag:yaml.org,2002:str")
        ):
            try:
                return max(0, int(value.value))
            except ValueError:
                return None
    return None


def _zero_timeout(node: yaml.Node) -> bool:
    """Recognize static zero durations without evaluating templates or inputs."""
    if isinstance(node, yaml.ScalarNode):
        return node.tag.startswith("tag:yaml.org,2002:") and bool(
            re.fullmatch(r"0+(?::0+){0,2}(?:\.0+)?", node.value)
        )
    return (
        isinstance(node, yaml.MappingNode)
        and bool(node.value)
        and all(
            isinstance(key, yaml.ScalarNode)
            and key.value in {"days", "hours", "minutes", "seconds", "milliseconds"}
            and isinstance(value, yaml.ScalarNode)
            and _zero_timeout(value)
            for key, value in node.value
        )
    )


def _variables_action_names(item: yaml.Node) -> set[str]:
    """Return names bound by one ``variables:`` action mapping item."""
    names: set[str] = set()
    if not isinstance(item, yaml.MappingNode):
        return names
    for key_node, value_node in item.value:
        if (
            isinstance(key_node, yaml.ScalarNode)
            and key_node.tag == "tag:yaml.org,2002:str"
            and key_node.value == "variables"
            and isinstance(value_node, yaml.ScalarNode)
            and value_node.tag == "!input"
        ):
            # The instance-supplied mapping keys are statically unknown.
            names.add(_UNKNOWN_VARIABLES_BINDING)
        elif (
            isinstance(key_node, yaml.ScalarNode)
            and key_node.tag == "tag:yaml.org,2002:str"
            and key_node.value == "variables"
            and isinstance(value_node, yaml.MappingNode)
        ):
            names.update(_variable_mapping_names(value_node))
    return names


def _response_variable_name(item: yaml.Node) -> set[str]:
    """Return the name bound by one action's ``response_variable`` key."""
    if not isinstance(item, yaml.MappingNode):
        return set()
    for key_node, value_node in item.value:
        if (
            isinstance(key_node, yaml.ScalarNode)
            and key_node.tag == "tag:yaml.org,2002:str"
            and key_node.value == CONF_RESPONSE_VARIABLE
            and isinstance(value_node, yaml.ScalarNode)
            and value_node.tag == "!input"
        ):
            # The instance-supplied response name is statically unknown.
            return {_UNKNOWN_VARIABLES_BINDING}
        if (
            isinstance(key_node, yaml.ScalarNode)
            and key_node.tag == "tag:yaml.org,2002:str"
            and key_node.value == CONF_RESPONSE_VARIABLE
            and isinstance(value_node, yaml.ScalarNode)
            and value_node.tag == "tag:yaml.org,2002:str"
            and isinstance(value_node.value, str)
            and value_node.value
        ):
            return {value_node.value}
    return set()


def _scalar_preceding_action_names(
    text: str, domain: FunctionalDomain | str | None = None
) -> dict[int, frozenset[str]]:
    """Map scalar start offsets to names bound by preceding actions.

    A ``variables:`` action binds its names for the actions that follow
    it in the same sequence (and nested sequences executed after it), so
    a later scalar referencing ``math`` must keep a user ``math`` instead
    of rewriting to the HA global. Scalars inside the ``variables``
    action itself see only the names bound before it.
    """
    result: dict[int, frozenset[str]] = {}
    try:
        root = yaml.compose(text)
    except (yaml.YAMLError, RecursionError):
        return result
    if not isinstance(root, yaml.MappingNode):
        return result

    _executable_value_keys = (
        _ACTION_PATH_SEGMENTS | _TRIGGER_PATH_SEGMENTS | {CONF_PARALLEL, "choose", "repeat"}
    )

    binding_summaries: dict[tuple[int, bool, bool], set[str]] = {}
    relevant_names = _PYTHON_MATH_NAMES | {_MATH_MODULE, _UNKNOWN_VARIABLES_BINDING}
    discovering = True

    def _collect(
        node: yaml.Node,
        inherited: frozenset[str],
        in_payload: bool = False,
        in_executable_sequence: bool = False,
        branch_kind: str | None = None,
    ) -> set[str]:
        """Discover bindings or collect scalar scopes using the discovered summaries."""
        key = (id(node), in_payload, in_executable_sequence)
        if discovering and key in binding_summaries:
            return binding_summaries[key]
        names = _walk(node, inherited, in_payload, in_executable_sequence, branch_kind)
        names.intersection_update(relevant_names)
        if discovering:
            binding_summaries[key] = names
        return names

    def _walk(
        node: yaml.Node,
        inherited: frozenset[str],
        in_payload: bool,
        in_executable_sequence: bool,
        branch_kind: str | None,
    ) -> set[str]:
        """Visit each child in the current pass."""
        if isinstance(node, yaml.ScalarNode):
            if (
                not discovering
                and node.start_mark is not None
                and any(marker in node.value for marker in JINJA_EXPRESSION_MARKERS)
            ):
                result[node.start_mark.index] = inherited
            if node.tag == "!input" and in_executable_sequence and not in_payload:
                # Instance-supplied actions and trigger lists can introduce bindings.
                return {_UNKNOWN_VARIABLES_BINDING}
            return set()
        if isinstance(node, yaml.MappingNode):
            discovered: set[str] = set()
            # A repeat body runs ``sequence`` before testing ``until``/``while``,
            # so those fields see sequence bindings; ``count``/``for_each`` see entry scope.
            # Earlier-iteration writes are live in the body itself.
            repeat_bindings: set[str] = set()
            repeat_sequence_ids: set[int] = set()
            repeat_count = None
            entries = node.value
            if not in_payload:
                effective_entries = _mapping_entries(node)
                field_names = {
                    key_node.value
                    for key_node, _value in effective_entries
                    if isinstance(key_node, yaml.ScalarNode) and isinstance(key_node.value, str)
                }
                if "sequence" in field_names and field_names & {
                    "until",
                    "while",
                    "count",
                    "for_each",
                }:
                    entries = effective_entries
                    repeat_count = _static_repeat_count(entries)
                    for key_node, value_node in entries:
                        if isinstance(key_node, yaml.ScalarNode) and key_node.value == "sequence":
                            repeat_sequence_ids.add(id(value_node))
                            if not discovering and repeat_count not in (0, 1):
                                repeat_bindings.update(
                                    binding_summaries[(id(value_node), False, True)]
                                )
            for key_node, value_node in entries:
                _collect(key_node, inherited, in_payload)
                if id(value_node) in repeat_sequence_ids:
                    writes = _collect(
                        value_node,
                        inherited | repeat_bindings,
                        in_executable_sequence=True,
                    )
                    if repeat_count != 0:
                        discovered.update(writes)
                    continue
                # A genuine ``variables:`` action mapping binds sequentially;
                # every other payload-ancestor value is inert data.
                is_payload_value = in_payload or (
                    isinstance(key_node, yaml.ScalarNode)
                    and isinstance(key_node.value, str)
                    and key_node.value in _PAYLOAD_ANCESTOR_KEYS
                    and not (
                        key_node.value == "variables" and isinstance(value_node, yaml.MappingNode)
                    )
                )
                if (
                    not is_payload_value
                    and isinstance(key_node, yaml.ScalarNode)
                    and key_node.tag == "tag:yaml.org,2002:str"
                    and key_node.value == "variables"
                    and isinstance(value_node, yaml.MappingNode)
                ):
                    # Entries bind sequentially: an initializer sees only
                    # preceding entries, never the name it assigns.
                    current = set(inherited)
                    for subkey_node, subvalue_node in _mapping_entries(value_node):
                        _collect(subkey_node, frozenset(current))
                        _collect(subvalue_node, frozenset(current), in_payload=True)
                        if (
                            isinstance(subkey_node, yaml.ScalarNode)
                            and subkey_node.tag == "tag:yaml.org,2002:str"
                            and subkey_node.value in relevant_names
                        ):
                            current.add(subkey_node.value)
                elif is_payload_value:
                    # Payload data is not executed: visit scalars with the
                    # outer bindings but let nothing bound here escape.
                    _collect(value_node, inherited, in_payload=True)
                else:
                    effective = inherited
                    if (
                        repeat_bindings
                        and isinstance(key_node, yaml.ScalarNode)
                        and key_node.value in ("until", "while")
                    ):
                        effective = frozenset(set(inherited) | repeat_bindings)
                    key_name = (
                        key_node.value
                        if isinstance(key_node, yaml.ScalarNode) and isinstance(key_node.value, str)
                        else None
                    )
                    child_executable = (
                        (
                            key_name in _executable_value_keys
                            or (
                                in_executable_sequence
                                and isinstance(value_node, (yaml.MappingNode, yaml.SequenceNode))
                            )
                        )
                        and key_name not in ("condition", "conditions")
                        # A scalar service/action name (``action: !input svc``)
                        # cannot bind variables; only block-shaped values can.
                        and not (
                            isinstance(value_node, yaml.ScalarNode)
                            and key_name in _HA_SERVICE_ACTION_KEYS
                        )
                    )
                    bindings = _collect(
                        value_node,
                        effective,
                        in_executable_sequence=child_executable,
                        branch_kind=key_name
                        if child_executable
                        and (
                            key_name in _TRIGGER_PATH_SEGMENTS
                            or key_name in (CONF_PARALLEL, "choose")
                        )
                        else None,
                    )
                    # Core handles an immediate timeout before attaching triggers.
                    if key_name != CONF_WAIT_FOR_TRIGGER or not any(
                        isinstance(k, yaml.ScalarNode) and k.value == "timeout" and _zero_timeout(v)
                        for k, v in node.value
                    ):
                        discovered.update(bindings)
            if not in_payload:
                # A skipped action exports neither its own bindings nor
                # those of nested sequences. Dynamic guards may still run.
                if in_executable_sequence and any(
                    isinstance(key, yaml.ScalarNode)
                    and key.value == "enabled"
                    and isinstance(value, yaml.ScalarNode)
                    and value.tag == "tag:yaml.org,2002:bool"
                    and value.value.lower() in ("false", "no", "off")
                    for key, value in node.value
                ):
                    return set()
                # A single (non-list) action mapping binds like a list item.
                discovered.update(_variables_action_names(node))
                discovered.update(_response_variable_name(node))
            return set() if in_payload else discovered
        if isinstance(node, yaml.SequenceNode):
            if in_payload:
                for child in node.value:
                    _collect(child, inherited, in_payload=True)
                return set()
            bound = set(inherited)
            discovered = set()
            if node.tag == "!input" and in_executable_sequence:
                discovered.add(_UNKNOWN_VARIABLES_BINDING)
                bound.add(_UNKNOWN_VARIABLES_BINDING)
            sibling_writes: Counter[str] = Counter()
            if branch_kind == CONF_PARALLEL and not discovering:
                for child in node.value:
                    sibling_writes.update(binding_summaries[id(child), False, True])
            for child in node.value:
                child_scope = frozenset(bound)
                if sibling_writes:
                    own_writes = binding_summaries[id(child), False, True]
                    child_scope |= {
                        name
                        for name, count in sibling_writes.items()
                        if count > 1 or name not in own_writes
                    }
                child_bound = _collect(
                    child, child_scope, in_executable_sequence=in_executable_sequence
                )
                if branch_kind is None:
                    bound.update(child_bound)
                discovered.update(child_bound)
            return discovered
        return set()

    # Trigger ``variables:`` merge into the run scope: collect each
    # trigger from a fresh scope and seed actions with their union.
    trigger_values: list[yaml.Node] = []
    action_values: list[yaml.Node] = []
    accepts_run_variables = domain in (FunctionalDomain.SCRIPT, FunctionalDomain.AUTOMATION)
    for key_node, value_node in _mapping_entries(root):
        if not (isinstance(key_node, yaml.ScalarNode) and isinstance(key_node.value, str)):
            continue
        if key_node.value in _TRIGGER_PATH_SEGMENTS:
            trigger_values.append(value_node)
        elif key_node.value in _ACTION_PATH_SEGMENTS:
            action_values.append(value_node)
        elif key_node.value == CONF_BLUEPRINT and isinstance(value_node, yaml.MappingNode):
            accepts_run_variables |= any(
                isinstance(field, yaml.ScalarNode)
                and field.value == "domain"
                and isinstance(value, yaml.ScalarNode)
                and value.value in (FunctionalDomain.SCRIPT, FunctionalDomain.AUTOMATION)
                for field, value in _mapping_entries(value_node)
            )
    for value_node in (*trigger_values, *action_values):
        _collect(value_node, frozenset(), in_executable_sequence=True)
    discovering = False
    trigger_seed: set[str] = set()
    for value_node in trigger_values:
        if isinstance(value_node, yaml.SequenceNode):
            if value_node.tag == "!input":
                trigger_seed.add(_UNKNOWN_VARIABLES_BINDING)
            for child in value_node.value:
                trigger_seed.update(_collect(child, frozenset(), in_executable_sequence=True))
        else:
            trigger_seed.update(_collect(value_node, frozenset(), in_executable_sequence=True))
    if accepts_run_variables:
        # Script callers and automation.trigger can supply arbitrary run variables.
        trigger_seed.add(_UNKNOWN_VARIABLES_BINDING)
    for value_node in action_values:
        _collect(value_node, frozenset(trigger_seed), in_executable_sequence=True)
    return result


def _verified_folded_offsets(text: str, expected: Mapping[int, str]) -> set[int]:
    """Compose once and identify rebuilt folded scalars with exact decoded values."""
    try:
        root = yaml.compose(text)
    except (yaml.YAMLError, RecursionError):
        return set()
    stack: list[yaml.Node] = [root] if root is not None else []
    visited: set[int] = set()
    verified: set[int] = set()
    while stack:
        current = stack.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        if isinstance(current, yaml.ScalarNode):
            if (
                current.style == ">"
                and current.tag == "tag:yaml.org,2002:str"
                and current.start_mark is not None
                and current.value == expected.get(current.start_mark.index)
            ):
                verified.add(current.start_mark.index)
        elif isinstance(current, yaml.MappingNode):
            for key_node, value_node in current.value:
                stack.append(key_node)
                stack.append(value_node)
        elif isinstance(current, yaml.SequenceNode):
            stack.extend(current.value)
    return verified


_RE_YAML_LINE_BREAK: Final[re.Pattern[str]] = re.compile(r"\r\n|[\r\n\x85\u2028\u2029]")


def _block_scalar_body_start(raw: str) -> int | None:
    """Return the offset after the first YAML line break."""
    terminator = _RE_YAML_LINE_BREAK.search(raw)
    return terminator.end() if terminator else None


def _encode_folded_scalar(raw: str, original: str, value: str) -> tuple[str, str] | None:
    """Rebuild a folded scalar and return its expected value for batch verification."""
    body_start = _block_scalar_body_start(raw)
    if body_start is None:
        return None
    body = raw[body_start:]
    terminator = "\r\n" if raw[:body_start].endswith("\r\n") else raw[body_start - 1]
    # Recover the indentation the YAML loader actually stripped, including
    # detached headers and significant extra spaces under explicit indents.
    physical = next((line for line in body.splitlines() if line.strip(" ")), "")
    decoded = next((line for line in original.splitlines() if line.strip(" ")), "")
    width = len(physical) - len(physical.lstrip(" ")) - (len(decoded) - len(decoded.lstrip(" ")))
    indent = " " * width
    core = value.rstrip("\n")
    lines = core.split("\n")
    # Preserve the separator before the following key even when chomped.
    physical_trailing = 0
    end = len(body)
    while end and body[end - 1] in "\r\n\x85\u2028\u2029":
        end -= 2 if body.endswith("\r\n", 0, end) else 1
        physical_trailing += 1
    parts: list[str] = []
    previous = 0
    for index, line in enumerate(lines):
        if not line:
            continue
        breaks = index - previous
        # Only adjacent base-indented lines need an extra blank line.
        if (
            parts
            and not lines[previous].startswith((" ", "\t"))
            and not line.startswith((" ", "\t"))
        ):
            breaks += 1
        parts.append(terminator * breaks + indent + line)
        previous = index
    trailing = max(len(value) - len(core), physical_trailing)
    return raw[:body_start] + "".join(parts) + terminator * trailing, value


def _modernize_yaml_scalar_values(
    text: str, domain: FunctionalDomain | str | None = None, env: TemplateEnvironment | None = None
) -> str:
    """Modernize Jinja in each action/trigger scalar in its own scope.

    Every scalar is analyzed from its YAML-decoded value with a fresh
    Jinja scope, so assignments in one scalar never bind references in
    another, and YAML escapes are parsed as the text they decode to.
    Scalars that cannot be aligned are left unchanged.
    """
    records = _action_trigger_scalar_records(text)
    if not any(
        node.tag == "tag:yaml.org,2002:str"
        and any(marker in node.value for marker in JINJA_EXPRESSION_MARKERS)
        for _start, _end, node, _run_time in records
    ):
        return text
    bindings = _document_level_variable_names(text)
    if env is None:
        env = TemplateEnvironment(None)
    trigger_names = bindings.get(CONF_TRIGGER_VARIABLES, set())
    run_time_names = trigger_names | bindings.get(CONF_VARIABLES, set())
    preceding_names = _scalar_preceding_action_names(text, domain)
    replacements: list[tuple[int, int, str]] = []
    folded_values: dict[int, str] = {}
    for start, end, node, run_time in records:
        variable_names = run_time_names if run_time else trigger_names
        record_initial_names = variable_names | preceding_names.get(start, frozenset())
        # Only str-tagged scalars may be rewritten (else tags are lost).
        if node.tag != "tag:yaml.org,2002:str":
            continue
        raw = text[start:end]
        if node.style == ">":
            # Folded: analyze decoded value; re-encode by inverse folding, verified.
            decoded_folded = node.value
            if not isinstance(decoded_folded, str) or all(
                marker not in decoded_folded for marker in JINJA_EXPRESSION_MARKERS
            ):
                continue
            try:
                folded_new_value = _modernize_jinja_expressions(
                    decoded_folded,
                    env=env,
                    mask_yaml_comments=False,
                    initial_variable_names=record_initial_names,
                )
            except ValueError:
                continue
            if folded_new_value == decoded_folded:
                continue
            if encoded := _encode_folded_scalar(raw, decoded_folded, folded_new_value):
                replacement, folded_values[start] = encoded
                replacements.append((start, end, replacement))
            continue
        if node.style == "|":
            body_start = _block_scalar_body_start(raw)
            if body_start is None:
                continue
            body = raw[body_start:]
            if all(marker not in body for marker in JINJA_EXPRESSION_MARKERS):
                continue
            try:
                new_body = _modernize_jinja_expressions(
                    body,
                    mask_yaml_comments=False,
                    initial_variable_names=record_initial_names,
                    env=env,
                )
            except ValueError:
                continue
            if new_body != body:
                replacements.append((start, end, raw[:body_start] + new_body))
            continue
        decoded = node.value
        if not isinstance(decoded, str) or all(
            marker not in decoded for marker in JINJA_EXPRESSION_MARKERS
        ):
            continue
        try:
            new_value = _modernize_jinja_expressions(
                decoded,
                env=env,
                quote_hint="'" if node.style == '"' else None,
                mask_yaml_comments=False,
                initial_variable_names=record_initial_names,
            )
        except ValueError:
            continue
        if new_value != decoded:
            replacements.append((start, end, _encode_rewritten_yaml_scalar(node.style, new_value)))
    if not replacements:
        return text

    def _render() -> tuple[str, dict[int, str], dict[int, int]]:
        """Build the candidate and map folded source offsets to candidate offsets."""
        parts: list[str] = []
        last = 0
        shift = 0
        expected: dict[int, str] = {}
        source_offsets: dict[int, int] = {}
        for start, end, replacement in replacements:
            parts.extend((text[last:start], replacement))
            if start in folded_values:
                expected[start + shift] = folded_values[start]
                source_offsets[start + shift] = start
            shift += len(replacement) - (end - start)
            last = end
        parts.append(text[last:])
        return "".join(parts), expected, source_offsets

    candidate, expected, source_offsets = _render()
    if expected:
        invalid = expected.keys() - _verified_folded_offsets(candidate, expected)
        if invalid:
            rejected = {source_offsets[offset] for offset in invalid}
            replacements = [edit for edit in replacements if edit[0] not in rejected]
            candidate, expected, _ = _render()
            # Restoring a rejected edit can change the context of another one.
            if expected and expected.keys() - _verified_folded_offsets(candidate, expected):
                replacements = [edit for edit in replacements if edit[0] not in folded_values]
                candidate, _, _ = _render()
    try:
        yaml_util.parse_yaml(candidate)
    except (HomeAssistantError, ValueError, KeyError, AttributeError, IndexError, RecursionError):
        _LOGGER.debug("Per-scalar Jinja modernization produced invalid YAML; reverting")
        return text
    return candidate


def _derive_value_for_path(path: str) -> object | None:
    """Derive compatible dummy value for a single observed blueprint usage path.

    Analyzes dot-notation or bracket-notation structural paths using Home Assistant
    Core constants and schema segments instead of brittle regular expressions.

    Args:
        path: Dot-notation or bracket-notation structural path.

    Returns:
        Derived dummy value, or None if the path shape cannot be determined.

    """
    segments = [seg for seg in path.split(".") if seg]
    if not segments:
        return None

    last_seg = segments[-1]
    last_base = last_seg.split("[")[0]
    is_indexed = "[" in last_seg

    # Target dictionary matching (e.g. "target", "data.target")
    if last_seg == CONF_TARGET:
        return {ATTR_ENTITY_ID: _DEFAULT_DUMMY_VALUE}

    # Entity/Device/Area/Floor/Label field matching using HA Core constants
    if last_base == ATTR_ENTITY_ID:
        return _DEFAULT_DUMMY_VALUE
    if last_base == ATTR_DEVICE_ID:
        return f"dummy_{ATTR_DEVICE_ID}"
    if last_base == ATTR_AREA_ID:
        return f"dummy_{ATTR_AREA_ID}"
    if last_base == ATTR_FLOOR_ID:
        return f"dummy_{ATTR_FLOOR_ID}"
    if last_base == ATTR_LABEL_ID:
        return f"dummy_{ATTR_LABEL_ID}"

    parent_seg = segments[-2] if len(segments) > 1 else None
    parent_base = parent_seg.split("[")[0] if parent_seg else None
    parent_is_indexed = "[" in parent_seg if parent_seg else False

    # Action items vs action sequence blocks
    if last_base in _ACTION_PATH_SEGMENTS or (
        parent_is_indexed and parent_base in _ACTION_PATH_SEGMENTS and last_base == CONF_SERVICE
    ):
        if (
            parent_is_indexed
            and parent_base in _ACTION_PATH_SEGMENTS
            and last_base in _HA_SERVICE_ACTION_KEYS
        ):
            return "homeassistant.update_entity"
        if is_indexed:
            return {
                CONF_ACTION: "homeassistant.update_entity",
                CONF_TARGET: {ATTR_ENTITY_ID: _DEFAULT_DUMMY_VALUE},
            }
        return []

    # Trigger items vs trigger blocks
    if last_base in _TRIGGER_PATH_SEGMENTS or (
        parent_is_indexed and parent_base in _TRIGGER_PATH_SEGMENTS and last_base == "platform"
    ):
        if (
            parent_is_indexed
            and parent_base in _TRIGGER_PATH_SEGMENTS
            and last_base in (CONF_TRIGGER, "platform")
        ):
            return "state"
        if is_indexed:
            return {CONF_TRIGGER: "state", ATTR_ENTITY_ID: _DEFAULT_DUMMY_VALUE}
        return [{CONF_TRIGGER: "state", ATTR_ENTITY_ID: _DEFAULT_DUMMY_VALUE}]

    # Condition items vs condition blocks
    if last_base in _CONDITION_PATH_SEGMENTS:
        if (
            parent_is_indexed
            and parent_base in _CONDITION_PATH_SEGMENTS
            and last_base == CONF_CONDITION
        ):
            return "state"
        if is_indexed:
            return {CONF_CONDITION: "state", ATTR_ENTITY_ID: _DEFAULT_DUMMY_VALUE, "state": "on"}
        return [{CONF_CONDITION: "state", ATTR_ENTITY_ID: _DEFAULT_DUMMY_VALUE, "state": "on"}]

    # Variables blocks vs variable child
    if any(seg.split("[")[0] in _HA_VARIABLE_BLOCK_KEYS for seg in segments[:-1]):
        return _DEFAULT_DUMMY_VALUE
    return {} if last_base in _HA_VARIABLE_BLOCK_KEYS else None


def derive_dummy_input_value(
    input_name: str,
    input_cfg: Mapping[str, object],
    blueprint_dict: Mapping[str, object],
) -> object | None:
    """Derive a valid dummy value for an input from its selector or observed usage.

    Args:
        input_name: Input key name.
        input_cfg: Input definition configuration dictionary.
        blueprint_dict: Parsed blueprint dictionary.

    Returns:
        A mock value compatible with schema validation, or None if the shape cannot be determined.

    """
    sel = input_cfg.get(_CONF_SELECTOR)
    if isinstance(sel, Mapping) and sel:
        dummy = generate_dummy_input_value(sel)
        if not _is_dummy_value_valid_for_selector(sel, dummy):
            _LOGGER.debug(
                "Generated dummy value %r failed schema validation for selector %r; "
                "skipping baseline validation",
                dummy,
                sel,
            )
            return None
        return dummy

    usages = [path for inp, path in _iter_input_nodes(blueprint_dict, "") if inp.name == input_name]

    if not usages:
        return _DEFAULT_DUMMY_VALUE

    derived_values: list[object] = []
    for path in usages:
        val = _derive_value_for_path(path)
        if val is None:
            return None
        derived_values.append(val)

    first = derived_values[0]
    return None if any(v != first for v in derived_values[1:]) else first


def is_synthetic_identifier(val: str) -> bool:
    """Determine if a string value is a synthetic dummy identifier rather than an ordinary value.

    Args:
        val: String value to check.

    Returns:
        True if value is a synthetic dummy identifier token.

    """
    if not val:
        return False
    if val in STANDARD_DUMMY_IDS:
        return True
    return bool(val.endswith(".dummy") or val.startswith("dummy_") or val == "dummy")


_RE_YAML_PATH_SEGMENT: Final[re.Pattern[str]] = re.compile(r"([^.\[\]]+)|\[(\d+)\]")
"""Pattern matching dot-and-bracket YAML path components."""

_RE_IDENTIFIER_TOKEN: Final[re.Pattern[str]] = re.compile(r"[a-zA-Z0-9_.-]+")
_RE_UNAVAILABLE_NAME: Final[re.Pattern[str]] = re.compile(
    r"'([A-Za-z_][A-Za-z0-9_]*)(\(\))?' is not available"
)
"""Pattern extracting isolated alphanumeric tokens from validation error messages."""


def _parse_yaml_path(path: str) -> tuple[str | int, ...]:
    """Parse a dot-and-bracket path string into a tuple of string keys and int indices.

    Args:
        path: Path string such as 'action[0].target.entity_id'.

    Returns:
        Tuple of path segments matching _extract_config_path_from_error format.

    """
    segments: list[str | int] = []
    for m in _RE_YAML_PATH_SEGMENT.finditer(path):
        key, idx = m.groups()
        if idx is not None:
            segments.append(int(idx))
        elif key:
            segments.append(key)
    return tuple(segments)


def _get_path_segment_alias(seg: str) -> str | None:
    """Return the plural or singular alias for a path segment if one exists.

    Args:
        seg: Path segment string.

    Returns:
        Aliased counterpart string, or None if no alias exists.

    """
    if seg in PLURAL_CONFIG_KEYS:
        return PLURAL_CONFIG_KEYS[seg]
    return next(
        (singular for singular, plural in PLURAL_CONFIG_KEYS.items() if seg == plural),
        None,
    )


def _path_segments_match(seg1: str | int, seg2: str | int) -> bool:
    """Check if two path segments match, accounting for plural/singular aliases.

    Args:
        seg1: First path segment.
        seg2: Second path segment.

    Returns:
        True if segments are identical or plural/singular aliases.

    """
    if seg1 == seg2:
        return True
    return isinstance(seg1, str) and isinstance(seg2, str) and _get_path_segment_alias(seg1) == seg2


def _traverse_config_path(config: object, path: Sequence[object]) -> object | None:
    """Traverse a path through config without path normalization.

    Args:
        config: Nested configuration object to traverse.
        path: Sequence of key strings or integer indices.

    Returns:
        Resolved value at path, or None if path cannot be traversed.

    """
    current = config
    for seg in path:
        if isinstance(current, Mapping):
            if seg in current:
                current = current[seg]
            elif (
                isinstance(seg, str)
                and (alias := _get_path_segment_alias(seg)) is not None
                and alias in current
            ):
                current = current[alias]
            else:
                return None
        elif isinstance(current, (list, tuple)):
            idx: int | None = None
            if isinstance(seg, int):
                idx = seg
            elif isinstance(seg, str) and seg.isdigit():
                idx = int(seg)
            if idx is not None and 0 <= idx < len(current):
                current = current[idx]
            else:
                return None
        else:
            return None
    return current


def normalize_config_path(
    path: Sequence[object],
    config: object = None,
) -> tuple[str | int, ...]:
    """Normalize validation error path by removing artificial schema fallback indices.

    Home Assistant validates parallel actions using:
        vol.Any(_SCRIPT_SEQUENCE_SCHEMA, _parallel_sequence_action)
    where _parallel_sequence_action is:
        vol.All(SCRIPT_SCHEMA, lambda config: {CONF_SEQUENCE: config})
    When validation fails inside an action within an explicit parallel sequence,
    Voluptuous falls back to _parallel_sequence_action, which wraps the sequence dictionary
    into a 1-element list, inserting an artificial index '0' directly after the parallel index
    (e.g. ('parallel', 0, 0, 'sequence', ...) instead of ('parallel', 0, 'sequence', ...)).

    When config is provided, this helper confirms against the surrounding configuration
    structure: it removes the artificial index 0 only if the node at `parallel -> index`
    is a Mapping containing 'sequence'. If the node is a Sequence (list/tuple), the index
    is preserved as a legitimate nested list index.

    Args:
        path: Path sequence of dictionary keys and list indices.
        config: Optional nested configuration object to validate surrounding structure.

    Returns:
        Normalized path tuple matching configuration data structure.

    """
    if not path:
        return ()

    result: list[str | int] = []
    i = 0
    path_len = len(path)
    while i < path_len:
        seg = path[i]
        # Detect artificial Voluptuous wrapper from _parallel_sequence_action fallback:
        # seg is 'parallel' (or alias), followed by an item index (int or digit str),
        # followed by artificial index 0 (or "0"), followed specifically by 'sequence'
        # (CONF_SEQUENCE).
        if seg in (CONF_PARALLEL, "parallel") and i + 3 < path_len:
            cand_zero = path[i + 2]
            key_seg = path[i + 3]
            if cand_zero in (0, "0") and key_seg in (CONF_SEQUENCE, "sequence"):
                next_seg = path[i + 1]
                idx_val: int | None = (
                    next_seg
                    if isinstance(next_seg, int)
                    else (
                        int(next_seg) if isinstance(next_seg, str) and next_seg.isdigit() else None
                    )
                )
                if idx_val is not None:
                    seg_val: str | int = seg if isinstance(seg, (str, int)) else str(seg)
                    if config is not None:
                        prefix = (*result, seg_val, idx_val)
                        target_node = _traverse_config_path(config, prefix)
                        if isinstance(target_node, Mapping) and (
                            CONF_SEQUENCE in target_node or "sequence" in target_node
                        ):
                            result.extend((seg_val, idx_val))
                            # Skip the artificial index 0 (path[i + 2])
                            i += 3
                            continue

        result.append(seg if isinstance(seg, (str, int)) else str(seg))
        i += 1

    return tuple(result)


def _path_starts_with(
    full_path: Sequence[object],
    prefix_path: Sequence[object],
    config: object = None,
) -> bool:
    """Check if full_path begins with prefix_path, allowing plural/singular aliases.

    Args:
        full_path: Traversal path to test.
        prefix_path: Prefix path to match against.
        config: Optional configuration object to validate surrounding structure.

    Returns:
        True if full_path begins with prefix_path.

    """
    norm_full = normalize_config_path(full_path, config=config)
    norm_prefix = normalize_config_path(prefix_path, config=config)
    if len(norm_full) < len(norm_prefix):
        return False
    return all(_path_segments_match(norm_full[i], norm_prefix[i]) for i in range(len(norm_prefix)))


@dataclass(frozen=True)
class SyntheticDummyEntry:
    """Record of a synthetic dummy value generated for a blueprint input.

    Attributes:
        input_name: Blueprint input configuration name.
        paths: Tuple of parsed YAML path tuples where the input is referenced.
        raw_value: The derived dummy value or None for inputs with an explicit None default.
        synthetic_ids: Frozenset of synthetic identifier tokens.
        ordinary_strings: Frozenset of ordinary string values generated for this input.

    """

    input_name: str
    paths: tuple[tuple[str | int, ...], ...]
    raw_value: object
    synthetic_ids: frozenset[str]
    ordinary_strings: frozenset[str]


class SyntheticDummyValues(set[str]):
    """Collection of dummy identifiers and null defaults retaining input metadata.

    Inherits from set[str] for backward compatibility with callers and tests expecting
    a set of synthetic dummy string identifiers, while retaining input names, substituted
    paths, ordinary value mappings, and inputs with explicit null defaults.
    """

    def __init__(
        self,
        synthetic_ids: Iterable[str] = (),
        entries: Iterable[SyntheticDummyEntry] = (),
    ) -> None:
        """Initialize with synthetic identifier strings and per-input dummy entries.

        Args:
            synthetic_ids: Iterable of synthetic dummy string identifiers.
            entries: Iterable of SyntheticDummyEntry records for required or null-default inputs.

        """
        super().__init__(synthetic_ids)
        self.entries: tuple[SyntheticDummyEntry, ...] = tuple(entries)

    def maps_failing_path_to_input(
        self,
        failing_path: Sequence[object],
        resolved_val: object = None,
        config: Mapping[str, object] | None = None,
    ) -> bool:
        """Check if a failing path maps to a dummy or null-default input.

        Args:
            failing_path: Path tuple extracted from the validation error.
            resolved_val: Optional resolved value at the failing path.
            config: Optional substituted configuration mapping to resolve failing_path.

        Returns:
            True if failing_path maps to an input whose dummy value or null default
            produced this error.

        """
        norm_failing = normalize_config_path(failing_path, config=config)
        if resolved_val is None and config is not None:
            resolved_val = _resolve_config_path(config, norm_failing)

        if resolved_val is None:
            for entry in self.entries:
                paths = entry.paths
                if entry.raw_value is None:
                    for inp_path in paths:
                        norm_inp = normalize_config_path(inp_path, config=config)
                        if (
                            len(norm_failing) == len(norm_inp)
                            and _path_starts_with(norm_failing, norm_inp, config=config)
                            and (config is None or _resolve_config_path(config, norm_inp) is None)
                        ):
                            return True
            return False

        for entry in self.entries:
            if not any(
                _path_starts_with(norm_failing, inp_path, config=config) for inp_path in entry.paths
            ):
                continue
            if isinstance(resolved_val, str):
                if (
                    resolved_val in entry.synthetic_ids
                    or resolved_val in entry.ordinary_strings
                    or resolved_val == entry.raw_value
                ):
                    return True
                leaf_strings = extract_leaf_strings(entry.raw_value)
                if resolved_val in leaf_strings:
                    return True
            elif resolved_val == entry.raw_value:
                return True
            leaves = extract_leaf_strings(resolved_val)
            if leaves and all(
                leaf in entry.synthetic_ids or leaf in entry.ordinary_strings for leaf in leaves
            ):
                return True
        return False


def extract_synthetic_dummy_values(
    blueprint_dict: Mapping[str, object],
    include_empty_defaults: bool = False,
) -> SyntheticDummyValues:
    """Extract synthetic dummy values and null defaults retaining input metadata.

    Args:
        blueprint_dict: Parsed blueprint dictionary.
        include_empty_defaults: Whether to also derive synthetic dummy entries for
            inputs with empty or invalid default values.

    Returns:
        SyntheticDummyValues collection retaining each generated dummy's originating
        input name, substituted paths, synthetic identifier tokens, ordinary values,
        and entries for inputs with explicit null defaults.

    """
    bp_meta = blueprint_dict.get("blueprint")
    input_meta = bp_meta.get(CONF_INPUT) if isinstance(bp_meta, Mapping) else None
    input_configs = extract_input_configs(input_meta)

    # Pre-collect all input node YAML paths by input name
    all_input_nodes = _iter_input_nodes(blueprint_dict, "")
    input_paths_map: dict[str, list[tuple[str | int, ...]]] = {}
    for inp, raw_path in all_input_nodes:
        input_paths_map.setdefault(inp.name, []).append(_parse_yaml_path(raw_path))

    entries: list[SyntheticDummyEntry] = []
    all_synthetic_ids: set[str] = set()

    for input_name, input_cfg in input_configs.items():
        if CONF_DEFAULT in input_cfg:
            if input_cfg[CONF_DEFAULT] is None:
                paths = tuple(input_paths_map.get(input_name, ()))
                entries.append(
                    SyntheticDummyEntry(
                        input_name=input_name,
                        paths=paths,
                        raw_value=None,
                        synthetic_ids=frozenset(),
                        ordinary_strings=frozenset(),
                    )
                )
                continue
            if not include_empty_defaults or not is_invalid_for_input_default(
                input_cfg[CONF_DEFAULT], input_cfg
            ):
                continue
        dummy_val = derive_dummy_input_value(input_name, input_cfg, blueprint_dict)
        if dummy_val is None:
            continue

        raw_strings = extract_leaf_strings(dummy_val)
        synthetic_ids = {s for s in raw_strings if is_synthetic_identifier(s)}
        ordinary_strings = {s for s in raw_strings if not is_synthetic_identifier(s)}

        paths = tuple(input_paths_map.get(input_name, ()))
        entry = SyntheticDummyEntry(
            input_name=input_name,
            paths=paths,
            raw_value=dummy_val,
            synthetic_ids=frozenset(synthetic_ids),
            ordinary_strings=frozenset(ordinary_strings),
        )
        entries.append(entry)
        all_synthetic_ids.update(synthetic_ids)

    return SyntheticDummyValues(synthetic_ids=all_synthetic_ids, entries=entries)


def _error_identifies_synthetic_id(
    err_msg: str,
    identifier: str,
    err: Exception | None = None,
) -> bool:
    """Check if an error specifically identifies the failed synthetic identifier.

    Args:
        err_msg: String representation of the validation error.
        identifier: The synthetic dummy string identifier.
        err: Optional original exception to inspect structured attributes.

    Returns:
        True if the error references the identifier as a distinct token.

    """
    if not identifier:
        return False

    # 1. Structural check: a synthetic input value is an input value, never a config schema key.
    # If the identifier appears as a path element in a Voluptuous Invalid error, the error
    # is targeting an author-defined key in the dictionary, not a failed synthetic input value.
    if err is not None:
        err_path = getattr(err, "path", None)
        if isinstance(err_path, (list, tuple)) and any(str(p) == identifier for p in err_path):
            return False

    # 2. Strip Voluptuous key path notation ('@ data[...]' or '@ data['key']') so we only
    # match identifiers referenced in the validator error message itself, not author key names.
    content_msg = err_msg.partition(" @ data")[0]

    # 3. Match identifier as an isolated token (not a substring of e.g. dummy_extra_key,
    # dummy_action, notify.dummy, or light.dummy_author_light). Strip trailing periods
    # and hyphens so sentence punctuation does not prevent synthetic-ID matches.
    return any(
        token.rstrip(".-") == identifier for token in _RE_IDENTIFIER_TOKEN.findall(content_msg)
    )


def _extract_config_path_from_error(
    err: Exception,
    config: object = None,
) -> tuple[str | int, ...] | None:
    """Extract configuration path from structured exception attributes.

    Args:
        err: Validation exception to inspect.
        config: Optional configuration object to validate structure against.

    Returns:
        Tuple of path segments if a structured path was identified, or None.

    """
    for candidate in (
        err,
        getattr(err, "__cause__", None),
        getattr(err, "__context__", None),
    ):
        if candidate is None:
            continue
        path = getattr(candidate, "path", None)
        if isinstance(path, (list, tuple)) and path:
            return normalize_config_path(tuple(path), config=config)
        errors = getattr(candidate, "errors", None)
        if isinstance(errors, (list, tuple)) and errors:
            first_path = getattr(errors[0], "path", None)
            if isinstance(first_path, (list, tuple)) and first_path:
                return normalize_config_path(tuple(first_path), config=config)
    return None


def _resolve_config_path(config: object, path: Sequence[object]) -> object | None:
    """Resolve a path of keys and indices within a nested configuration object.

    Args:
        config: Nested configuration object to traverse.
        path: Sequence of key strings or integer indices.

    Returns:
        Resolved value at path, or None if path cannot be traversed.

    """
    norm_path = normalize_config_path(path, config=config)
    return _traverse_config_path(config, norm_path)


def _exception_identifies_synthetic_id(
    err: Exception,
    identifier: str,
) -> bool:
    """Check if exception message or structured attributes reference the synthetic identifier.

    Args:
        err: Exception raised during baseline validation.
        identifier: The synthetic dummy string identifier.

    Returns:
        True if the exception specifically references the identifier.

    """
    if not identifier:
        return False

    err_msg = str(err)
    if _error_identifies_synthetic_id(err_msg, identifier, err):
        return True

    for arg in getattr(err, "args", ()):
        if isinstance(arg, str) and _error_identifies_synthetic_id(arg, identifier, err):
            return True

    for attr_name in ("device_id", "entity_id", "area_id", "floor_id", "label_id"):
        attr_val = getattr(err, attr_name, None)
        if isinstance(attr_val, str) and attr_val == identifier:
            return True

    placeholders = getattr(err, "translation_placeholders", None)
    if isinstance(placeholders, Mapping):
        for ph_val in placeholders.values():
            if isinstance(ph_val, str) and (
                ph_val == identifier or _error_identifies_synthetic_id(ph_val, identifier, err)
            ):
                return True

    err_dict = getattr(err, "__dict__", None)
    if isinstance(err_dict, dict):
        for attr_val in err_dict.values():
            if isinstance(attr_val, str) and attr_val == identifier:
                return True

    return False


def _is_extra_keys_error(err: Exception) -> bool:
    """Check if an exception represents an extra-keys schema error.

    Args:
        err: Exception to inspect.

    Returns:
        True if the exception indicates extra keys were not allowed.

    """
    for candidate in (
        err,
        getattr(err, "__cause__", None),
        getattr(err, "__context__", None),
    ):
        if candidate is None:
            continue
        errors = getattr(candidate, "errors", None)
        if isinstance(errors, (list, tuple)):
            for sub in errors:
                if isinstance(sub, Exception) and _is_extra_keys_error(sub):
                    return True
            continue

        with contextlib.suppress(IndexError, AttributeError):
            msg = getattr(candidate, "msg", None)
            if isinstance(msg, str) and "extra keys not allowed" in msg.lower():
                return True
        with contextlib.suppress(IndexError, AttributeError):
            error_message = getattr(candidate, "error_message", None)
            if isinstance(error_message, str) and "extra keys not allowed" in error_message.lower():
                return True
        with contextlib.suppress(IndexError, AttributeError):
            err_str = str(candidate)
            if "extra keys not allowed" in err_str.lower():
                return True
        for arg in getattr(candidate, "args", ()):
            if isinstance(arg, str) and "extra keys not allowed" in arg.lower():
                return True
    return False


def _is_failing_path_dummy_error(
    err: Exception,
    synthetic_values: SyntheticDummyValues | set[str] | None = None,
    substituted_config: Mapping[str, object] | None = None,
    error_path: Sequence[object] | None = None,
) -> bool:
    """Determine if a failing configuration path maps to a synthetic dummy or null-default input.

    Args:
        err: Exception raised during baseline validation.
        synthetic_values: Optional set or SyntheticDummyValues generated for the blueprint.
        substituted_config: Optional fully substituted blueprint configuration dictionary.
        error_path: Optional structured path of the failing configuration entry.

    Returns:
        True if the failing path resolves to a dummy device/entity or null-default input.

    """
    failing_path = (
        error_path
        if error_path is not None
        else _extract_config_path_from_error(err, config=substituted_config)
    )
    if substituted_config is not None and failing_path:
        resolved = _resolve_config_path(substituted_config, failing_path)
        if isinstance(synthetic_values, SyntheticDummyValues):
            return synthetic_values.maps_failing_path_to_input(
                failing_path, resolved, substituted_config
            )
        active_synthetic = synthetic_values if synthetic_values is not None else STANDARD_DUMMY_IDS
        return resolved is not None and (
            (isinstance(resolved, str) and resolved in active_synthetic)
            or any(s in active_synthetic for s in extract_leaf_strings(resolved))
        )
    return False


def _extract_failed_device_automation_domains(err: Exception) -> set[str]:
    """Extract candidate integration domains from a device automation exception.

    Inspects structured exception attributes (domain, translation_placeholders,
    cause module name) and traceback execution frames without relying on fragile
    localized error string regexes.

    Args:
        err: Exception raised during device automation validation.

    Returns:
        Set of candidate integration domain names referenced by the error.

    """
    domains: set[str] = set()

    # 1. Direct structured domain attribute
    if isinstance(domain_attr := getattr(err, "domain", None), str) and domain_attr:
        domains.add(domain_attr)

    # 2. Translation placeholders (Home Assistant localized exceptions)
    placeholders = getattr(err, "translation_placeholders", None)
    if isinstance(placeholders, Mapping):
        for key in ("domain", "integration"):
            val = placeholders.get(key)
            if isinstance(val, str) and val:
                domains.add(val)

    # 3. Cause module name on ImportError / ModuleNotFoundError
    cause = getattr(err, "__cause__", None)
    if cause is not None:
        cause_name = getattr(cause, "name", None)
        if not cause_name and isinstance(cause, ImportError):
            msg = str(cause)
            if msg.startswith("No module named '") and msg.endswith("'"):
                cause_name = msg[len("No module named '") : -1]
        if isinstance(cause_name, str) and cause_name:
            parts = cause_name.split(".")
            if len(parts) >= 3 and parts[0] == "homeassistant" and parts[1] == "components":
                domains.add(parts[2])
            else:
                domains.add(parts[0])

    # 4. Traceback frame inspection on err and cause (extract domain from HA frames/locals)
    for candidate in (err, cause):
        if candidate is None:
            continue
        tb = getattr(candidate, "__traceback__", None)
        while tb:
            mod_name = tb.tb_frame.f_globals.get("__name__", "")
            if mod_name.startswith("homeassistant.components."):
                parts = mod_name.split(".")
                if len(parts) >= 3:
                    domains.add(parts[2])
            frame_locals = tb.tb_frame.f_locals
            if (integ := frame_locals.get("integration")) and (
                isinstance(d := getattr(integ, "domain", None), str) and d
            ):
                domains.add(d)
            tb = tb.tb_next

    return domains


def _is_device_automation_domain_tied_to_dummy(
    err: Exception,
    synthetic_values: SyntheticDummyValues | set[str] | None = None,
    substituted_config: Mapping[str, object] | None = None,
    error_path: Sequence[object] | None = None,
) -> bool:
    """Determine if a device automation integration error is tied to synthetic dummy inputs.

    When Home Assistant cannot import a device automation platform for an integration
    (raising an InvalidDeviceAutomationConfig caused by ImportError), check if the
    failing integration domain is either a synthetic identifier itself or is used in
    a substituted device automation block configured with synthetic dummy inputs.

    Args:
        err: Validation exception raised during baseline validation.
        synthetic_values: Optional set or SyntheticDummyValues collection.
        substituted_config: Optional fully substituted blueprint configuration dictionary.
        error_path: Optional structured path of the failing configuration entry.

    Returns:
        True if the device automation failure is tied to a synthetic dummy input.

    """
    active_synthetic = (
        (set(synthetic_values) | STANDARD_DUMMY_IDS)
        if synthetic_values is not None
        else STANDARD_DUMMY_IDS
    )

    if error_path is not None and substituted_config is not None:
        resolved_error = _resolve_config_path(substituted_config, error_path)
        if (
            isinstance(resolved_error, Mapping)
            and isinstance(resolved_domain := resolved_error.get("domain"), str)
            and resolved_domain
            and any(
                value in active_synthetic or is_synthetic_identifier(value)
                for value in extract_leaf_strings(resolved_error)
            )
        ):
            return True

    candidate_domains = _extract_failed_device_automation_domains(err)
    if any(d in active_synthetic or is_synthetic_identifier(d) for d in candidate_domains):
        return True

    # Scan message tokens exclusively for synthetic identifier matches; never use them
    # to select candidate domain mappings in substituted_config.
    cause = getattr(err, "__cause__", None)
    for candidate in (err, cause):
        if candidate is None:
            continue
        err_str = str(candidate).partition(" @ data")[0]
        for token in _RE_IDENTIFIER_TOKEN.findall(err_str):
            if (clean := token.rstrip(".-").strip("'\"")) and (
                clean in active_synthetic or is_synthetic_identifier(clean)
            ):
                return True

    if not candidate_domains:
        return False

    if substituted_config is not None:

        def _iter_mappings(obj: object) -> Iterator[Mapping[str, object]]:
            """Recursively yield all mapping dictionaries in a nested structure."""
            if isinstance(obj, Mapping):
                yield obj
                for v in obj.values():
                    yield from _iter_mappings(v)
            elif isinstance(obj, (list, tuple)):
                for item in obj:
                    yield from _iter_mappings(item)

        for mapping in _iter_mappings(substituted_config):
            domain_val = mapping.get("domain")
            if isinstance(domain_val, str) and domain_val in candidate_domains:
                for k, v in mapping.items():
                    if k == "domain":
                        continue
                    if isinstance(v, str) and (v in active_synthetic or is_synthetic_identifier(v)):
                        return True
                    leaf_strings = extract_leaf_strings(v)
                    if any(
                        s in active_synthetic or is_synthetic_identifier(s) for s in leaf_strings
                    ):
                        return True

    return False


def _unwrap_validation_error_record(error: object) -> Exception:
    """Return the exception wrapped by a Home Assistant validation error record.

    Home Assistant 2026.12 collects validation errors as ``ValidationErrorInfo``
    records. Older releases raise the underlying exceptions directly. Unwrapping
    the record keeps dummy-input classification working on every supported
    release.

    Args:
        error: Validation error or Home Assistant validation error record.

    Returns:
        The underlying exception, or an equivalent exception for the record.

    """
    if isinstance(error, Exception):
        record_exception = getattr(error, "exception", None)
        return record_exception if isinstance(record_exception, Exception) else error
    record_exception = getattr(error, "exception", None)
    if isinstance(record_exception, Exception):
        return record_exception
    return RuntimeError(f"Unsupported validation error record: {error!r}")


def _structured_error_path(record: object) -> tuple[object, ...] | None:
    """Return the structured configuration path carried by a validation record.

    Args:
        record: Validation error record or exception.

    Returns:
        Tuple of path segments when the record carries a location, otherwise
        None. Raw exceptions with an empty path return None so the caller can
        fall back to chained-cause path extraction; structured records keep
        their explicit root path.

    """
    path = getattr(record, "path", None)
    if not isinstance(path, (list, tuple)):
        return None
    if not path and isinstance(record, Exception):
        return None
    return tuple(path)


def is_dummy_validation_error(
    err: Exception,
    synthetic_values: SyntheticDummyValues | set[str] | None = None,
    substituted_config: Mapping[str, object] | None = None,
    *,
    error_path: Sequence[object] | None = None,
) -> bool:
    """Determine if a validation failure was caused by synthetic dummy inputs or null defaults.

    Identifies errors caused by synthetic dummy inputs (such as devices or entities
    that do not exist in the Home Assistant registry) or inputs with explicit null defaults
    without relying on fragile localized English error string regexes.

    Args:
        err: Exception raised during baseline validation.
        synthetic_values: Optional set or SyntheticDummyValues generated for the blueprint.
        substituted_config: Optional fully substituted blueprint configuration dictionary.
        error_path: Optional structured path of the failing configuration entry.

    Returns:
        True if the failure is attributable to dummy device/entity inputs
        or null-default inputs.

    """
    # 0. Template rendering errors are never synthetic dummy input validation failures:
    if isinstance(err, TemplateError):
        return False

    # 1. MultipleInvalid / aggregate errors: all contained errors must be synthetic dummy failures.
    # Voluptuous aggregates errors in MultipleInvalid.errors, but str() and path reflect only
    # the first error. Classify each contained error separately, returning True only when every
    # contained error is attributable to synthetic dummy inputs.
    for candidate in (
        err,
        getattr(err, "__cause__", None),
        getattr(err, "__context__", None),
    ):
        if candidate is None:
            continue
        errors = getattr(candidate, "errors", None)
        if isinstance(errors, (list, tuple)):
            if not errors:
                return False
            return all(
                is_dummy_validation_error(
                    _unwrap_validation_error_record(sub_err),
                    synthetic_values,
                    substituted_config,
                    error_path=_structured_error_path(sub_err),
                )
                for sub_err in errors
            )

    # 2. Extra-key schema errors are never synthetic dummy input validation failures:
    # A dummy input value cannot introduce an unauthorized dictionary key. Even if an
    # extra key points to a path containing a dummy input (e.g. trigger[0].state),
    # the error is caused by an unsupported or removed schema key, not the input value.
    # Guarding here prevents device/entity and path-based branches from
    # suppressing extra-key errors.
    if _is_extra_keys_error(err):
        return False

    # 3. Device automation exception type:
    if _DEVICE_AUTOMATION_EXCEPTIONS and isinstance(err, _DEVICE_AUTOMATION_EXCEPTIONS):
        cause = getattr(err, "__cause__", None)
        if isinstance(cause, ImportError):
            active_synthetic = (
                (set(synthetic_values) | STANDARD_DUMMY_IDS)
                if synthetic_values is not None
                else STANDARD_DUMMY_IDS
            )
            synthetic_tokens = (
                (set(synthetic_values) | STANDARD_DUMMY_IDS)
                if isinstance(synthetic_values, SyntheticDummyValues)
                else {s for s in active_synthetic if is_synthetic_identifier(s)}
            )
            if any(
                _exception_identifies_synthetic_id(err, val)
                or _exception_identifies_synthetic_id(cause, val)
                for val in synthetic_tokens
            ):
                return True
            if _is_failing_path_dummy_error(err, synthetic_values, substituted_config, error_path):
                return True
            return _is_device_automation_domain_tied_to_dummy(
                err, synthetic_values, substituted_config, error_path
            )

        device_ids = (
            {v for v in synthetic_values if "device" in v.lower() or v in STANDARD_DUMMY_IDS}
            if synthetic_values is not None
            else {v for v in STANDARD_DUMMY_IDS if "device" in v.lower()}
        )
        if any(_exception_identifies_synthetic_id(err, dev_id) for dev_id in device_ids):
            return True
        return _is_failing_path_dummy_error(err, synthetic_values, substituted_config, error_path)

    # 4. Entity not found exception type:
    if _ENTITY_NOT_FOUND_EXCEPTIONS and isinstance(err, _ENTITY_NOT_FOUND_EXCEPTIONS):
        active_synthetic = (
            (set(synthetic_values) | STANDARD_DUMMY_IDS)
            if synthetic_values is not None
            else STANDARD_DUMMY_IDS
        )
        synthetic_tokens = (
            synthetic_values
            if isinstance(synthetic_values, SyntheticDummyValues)
            else {s for s in active_synthetic if is_synthetic_identifier(s)}
        )
        if any(_exception_identifies_synthetic_id(err, val) for val in synthetic_tokens):
            return True
        return _is_failing_path_dummy_error(err, synthetic_values, substituted_config, error_path)

    # 5. Exact synthetic value occurrence identifying the failed identifier:
    # Match ONLY synthetic dummy identifiers (e.g. 'dummy_device_id', 'test.dummy', 'dummy'),
    # NOT ordinary strings (e.g. 'on', 'default', 'battery').
    if synthetic_values:
        synthetic_tokens = (
            synthetic_values
            if isinstance(synthetic_values, SyntheticDummyValues)
            else {s for s in synthetic_values if is_synthetic_identifier(s)}
        )
        for val in synthetic_tokens:
            if _exception_identifies_synthetic_id(err, val):
                return True

    # 6. Path-based suppression for ordinary-value errors mapping to a substituted input:
    if isinstance(synthetic_values, SyntheticDummyValues):
        failing_path = (
            error_path if error_path is not None else _extract_config_path_from_error(err)
        )
        if failing_path:
            resolved = (
                _resolve_config_path(substituted_config, failing_path)
                if substituted_config is not None
                else None
            )
            if synthetic_values.maps_failing_path_to_input(
                failing_path, resolved, substituted_config
            ):
                return True

    # 7. Fallback when synthetic_values is None (e.g. standalone checks/tests):
    if synthetic_values is None:
        return any(
            _exception_identifies_synthetic_id(err, dummy_id)
            for dummy_id in get_standard_dummy_ids()
        )

    return False


def _infer_template_macros(
    ast: nodes.Template,
) -> tuple[dict[int, list[nodes.Call]], dict[int, nodes.Macro]]:
    """Infer macro call sites and top-level call-block callback macros."""
    macros = list(ast.find_all(nodes.Macro))
    counts = Counter(macro.name for macro in macros)
    rebound = {name.name for name in ast.find_all(nodes.Name) if name.ctx != "load"}
    rebound.update(node.target for node in ast.find_all(nodes.Import))
    rebound.update(
        item if isinstance(item, str) else item[1]
        for node in ast.find_all(nodes.FromImport)
        for item in node.names
    )
    call_sites = [call for call in ast.find_all(nodes.Call) if isinstance(call.node, nodes.Name)]
    direct_call_name_ids = {id(call.node) for call in call_sites}
    calls_by_name: dict[str, list[nodes.Call]] = {}
    for call in call_sites:
        if isinstance(call.node, nodes.Name):
            calls_by_name.setdefault(call.node.name, []).append(call)
    reused_as_value = {
        name.name
        for name in ast.find_all(nodes.Name)
        if name.ctx == _AST_CTX_LOAD and id(name) not in direct_call_name_ids
    }
    macro_calls: dict[int, list[nodes.Call]] = {}
    for macro in macros:
        if (
            counts[macro.name] == 1
            and macro.name not in rebound
            and macro.name not in reused_as_value
        ):
            macro_calls[id(macro)] = list(calls_by_name.get(macro.name, ()))
    callback_macros: dict[int, nodes.Macro] = {}
    top_level_macros: dict[str, nodes.Macro] = {}
    for node in ast.body:
        if isinstance(node, nodes.Macro) and counts[node.name] == 1 and node.name not in rebound:
            top_level_macros[node.name] = node
        elif (
            isinstance(node, nodes.CallBlock)
            and isinstance(node.call.node, nodes.Name)
            and (macro := top_level_macros.get(node.call.node.name)) is not None
        ):
            callback_macros[id(node)] = macro
    return macro_calls, callback_macros


def _literal_expansion_keyword_names(node: nodes.Node) -> set[str] | None:
    """Return keyword names from a literal ``**`` mapping, or None if unknown."""
    if not isinstance(node, nodes.Dict):
        return None
    names: set[str] = set()
    for pair in node.items:
        key = pair.key
        if not isinstance(key, nodes.Const) or not isinstance(key.value, str):
            return None
        names.add(key.value)
    return names


def _call_supplied_parameter_names(
    call: nodes.Call,
    parameter_names: Sequence[str],
) -> set[str] | None:
    """Return parameter names a call supplies, or None for an unresolved expansion.

    Literal ``*[a, b]`` and ``**{'name': value}`` expansions are resolved so
    callers can recognize arguments that are supplied through them. Any
    non-literal expansion makes the full supplied set unknown.
    """
    names = set(parameter_names)
    supplied = {str(keyword.key) for keyword in call.kwargs} & names
    supplied.update(
        parameter_names[index]
        for index, _argument in enumerate(call.args)
        if index < len(parameter_names)
    )
    if call.dyn_args is not None:
        if not isinstance(call.dyn_args, (nodes.List, nodes.Tuple)):
            return None
        start = len(call.args)
        supplied.update(parameter_names[start : start + len(call.dyn_args.items)])
    if call.dyn_kwargs is not None:
        expanded = _literal_expansion_keyword_names(call.dyn_kwargs)
        if expanded is None:
            return None
        supplied.update(expanded & names)
    return supplied


def _call_explicit_parameter_names(
    call: nodes.Call,
    parameter_names: Sequence[str],
) -> set[str]:
    """Return parameter names a call supplies through explicit arguments only.

    Positional and keyword arguments are always known; unresolved
    ``*args``/``**kwargs`` expansions contribute nothing here, so a name
    is reported only when this call provably supplies it.
    """
    supplied = {str(keyword.key) for keyword in call.kwargs} & set(parameter_names)
    supplied.update(
        parameter_names[index]
        for index, _argument in enumerate(call.args)
        if index < len(parameter_names)
    )
    return supplied


def _default_evaluation_scopes(
    calls: Sequence[nodes.Call],
    parameter_names: Sequence[str],
    index: int,
    arg_name: str | None,
) -> tuple[list[set[str]], bool]:
    """Return known supplied names for calls that evaluate one default.

    The boolean result reports whether an unresolved expansion prevents the
    caller from proving which names are available while the default runs.
    """
    definite: list[set[str]] = []
    uncertain = False
    for call in calls:
        supplied = _call_supplied_parameter_names(call, parameter_names)
        if supplied is None:
            if arg_name not in _call_explicit_parameter_names(call, parameter_names):
                uncertain = True
            continue
        if arg_name is not None and arg_name in supplied:
            continue
        if index < len(call.args) and call.dyn_args is None:
            continue
        definite.append(supplied)
    return definite, uncertain


def _extract_target_names(target: nodes.Node, names: set[str]) -> None:
    """Extract variable names targeted by an assignment or iteration node.

    Args:
        target: Target Jinja AST node.
        names: Set to collect target name strings into.

    """
    if isinstance(target, nodes.Name):
        names.add(target.name)
    elif isinstance(target, (nodes.Tuple, nodes.List)):
        for item in target.items:
            _extract_target_names(item, names)


def _check_math_getattr_usage(
    node: nodes.Getattr,
    env: TemplateEnvironment,
    math_globals_desc: str,
) -> str:
    """Format an error message for an invalid math.<attr> expression.

    Args:
        node: Getattr AST node.
        env: Template environment.
        math_globals_desc: Description string of available math globals.

    Returns:
        Formatted error string.

    """
    attr_name = node.attr
    if attr_name == "log" and attr_name in env.globals:
        return (
            f"line {node.lineno}: {_MATH_UNAVAILABLE_MSG} "
            "Review 'math.log' manually: Home Assistant's 'log' converts its operands to floats."
        )
    if attr_name in env.globals:
        return (
            f"line {node.lineno}: {_MATH_UNAVAILABLE_MSG} "
            f"'{attr_name}' is directly available as a global: use '{attr_name}' instead of "
            f"'{_MATH_MODULE}.{attr_name}'."
        )
    if attr_name in env.filters:
        return (
            f"line {node.lineno}: {_MATH_UNAVAILABLE_MSG} "
            f"'{attr_name}' is available as a filter: use '| {attr_name}' instead of "
            f"'{_MATH_MODULE}.{attr_name}'."
        )
    return (
        f"line {node.lineno}: {_MATH_UNAVAILABLE_MSG} "
        f"Use direct math globals/filters instead{math_globals_desc}."
    )


@dataclass
class _MathSite:
    """One ``math.<attr>`` reference with scope facts at its evaluation point."""

    attr: str
    math_may_bound: bool
    attr_may_bound: bool


@dataclass
class _TemplateScope:
    """Definite and may-bound name sets at one program point."""

    definite: set[str]
    may: set[str]
    local_may: set[str] = field(default_factory=set)

    def copy(self) -> _TemplateScope:
        """Return an independent copy of both sets."""
        return _TemplateScope(set(self.definite), set(self.may), set(self.local_may))

    def child(self) -> _TemplateScope:
        """Inherit visible names and start a fresh lexical binding set."""
        return _TemplateScope(set(self.definite), set(self.may))

    def bind(self, name: str) -> None:
        """Record a name as definitely and possibly bound."""
        self.definite.add(name)
        self.may.add(name)
        self.local_may.add(name)

    def bind_all(self, names: Iterable[str]) -> None:
        """Record every name as definitely and possibly bound."""
        for name in names:
            self.bind(name)


def _target_names(target: nodes.Node) -> set[str]:
    """Return bare names bound by an assignment or iteration target."""
    names: set[str] = set()
    _extract_target_names(target, names)
    return names


def _collect_may_assignment_names(statements: Sequence[nodes.Node], names: set[str]) -> None:
    """Collect names possibly bound by statements, respecting nested scopes."""
    for statement in statements:
        if isinstance(statement, (nodes.Assign, nodes.AssignBlock)):
            names.update(_target_names(statement.target))
        elif isinstance(statement, nodes.If):
            _collect_may_assignment_names(statement.body, names)
            for elif_node in statement.elif_:
                _collect_may_assignment_names(elif_node.body, names)
            _collect_may_assignment_names(statement.else_, names)
        elif isinstance(statement, nodes.Macro):
            names.add(statement.name)
        elif isinstance(statement, nodes.Import):
            if isinstance(statement.target, str):
                names.add(statement.target)
        elif isinstance(statement, nodes.FromImport):
            for item in statement.names:
                names.add(str(item[1]) if isinstance(item, tuple) else str(item))


def _definite_assignment_names(statements: Sequence[nodes.Node]) -> set[str]:
    """Return names bound on every execution path through a statement list."""
    definite: set[str] = set()
    for statement in statements:
        if isinstance(statement, (nodes.Assign, nodes.AssignBlock)):
            definite.update(_target_names(statement.target))
        elif isinstance(statement, nodes.Macro):
            definite.add(statement.name)
        elif isinstance(statement, nodes.Import):
            if isinstance(statement.target, str):
                definite.add(statement.target)
        elif isinstance(statement, nodes.FromImport):
            for item in statement.names:
                definite.add(str(item[1]) if isinstance(item, tuple) else str(item))
        elif isinstance(statement, nodes.If):
            branches = [_definite_assignment_names(statement.body)]
            for elif_node in statement.elif_:
                branches.append(_definite_assignment_names(elif_node.body))
            if statement.else_:
                branches.append(_definite_assignment_names(statement.else_))
            else:
                # No else: the implicit empty branch assigns nothing.
                branches.append(set())
            if branches:
                definite.update(set.intersection(*branches))
    return definite


class _ElseRecordingParser(Parser):
    """Jinja parser recording ``If``/``For`` nodes with an explicit else.

    Jinja's AST cannot distinguish an explicit empty ``else`` from an
    absent one (both yield ``else_ == []``), but textual tag alignment
    counts the ``{% else %}`` tag either way.
    """

    def __init__(
        self,
        environment: TemplateEnvironment,
        source: str,
        name: str | None = None,
        filename: str | None = None,
        state: str | None = None,
    ) -> None:
        """Initialize the recording parser state."""
        super().__init__(environment, source, name, filename, state)
        self.explicit_else_ids: set[int] = set()
        self._else_seen_stack: list[bool] = []
        self.argument_positions: dict[int, int] = {}
        self.print_ids: set[int] = set()
        self._argument_position = 0

    def parse_print(self) -> nodes.Output:
        """Record print statements, which may contain several expressions in one tag."""
        node = super().parse_print()
        self.print_ids.add(id(node))
        return node

    def parse_expression(self, with_condexpr: bool = True) -> nodes.Expr:
        """Record expression order, including interleaved call argument kinds."""
        self._argument_position += 1
        position = self._argument_position
        expression = super().parse_expression(with_condexpr)
        self.argument_positions[id(expression)] = position
        return expression

    def parse_statements(
        self, end_tokens: tuple[str, ...], drop_needle: bool = False
    ) -> list[nodes.Node]:
        """Record when an if/for body terminates at an explicit else tag."""
        result = super().parse_statements(end_tokens, drop_needle=drop_needle)
        if self._else_seen_stack and not drop_needle and self.stream.current.test("name:else"):
            self._else_seen_stack[-1] = True
        return result

    def parse_if(self) -> nodes.If:
        """Parse an if statement, recording explicit-else ownership."""
        self._else_seen_stack.append(False)
        try:
            node = super().parse_if()
        finally:
            has_else = self._else_seen_stack.pop()
        if has_else:
            self.explicit_else_ids.add(id(node))
        return node

    def parse_for(self) -> nodes.For:
        """Parse a for statement, recording explicit-else ownership."""
        self._else_seen_stack.append(False)
        try:
            node = super().parse_for()
        finally:
            has_else = self._else_seen_stack.pop()
        if has_else:
            self.explicit_else_ids.add(id(node))
        return node


class _TemplateScopeWalker:
    """Walk a Jinja AST once, recording math sites per tag and inspector errors.

    Scope semantics mirror Jinja evaluation: ``if`` assignments persist as a
    union, loop/with/macro/call/filter/capture bodies do not leak bindings,
    filter arguments are evaluated after their body, and macro bodies and
    defaults may see later enclosing bindings (call-time evaluation).
    """

    def __init__(
        self,
        env: TemplateEnvironment,
        argument_positions: Mapping[int, int] | None = None,
        print_ids: set[int] | None = None,
    ) -> None:
        """Initialize walker with template environment.

        Args:
            env: Template environment.
            argument_positions: Source order of parsed expressions, when available.
            print_ids: Output nodes produced by print statements.
        """
        self._env = env
        self._tracked_names = _PYTHON_MATH_NAMES | {_MATH_MODULE}
        self._guarded_names: set[str] = set()
        # Older Core omits some filters/tests entirely and has no env.limited.
        self._limited = getattr(env, "limited", False) or self._refused(env.globals.get("states"))
        self._argument_positions = argument_positions or {}
        self._print_ids = print_ids or set()
        ha_math_globals = sorted(_PYTHON_MATH_NAMES & set(env.globals.keys()))
        self._math_globals_desc = (
            f" (available globals: {', '.join(ha_math_globals)})" if ha_math_globals else ""
        )
        self.errors: list[str] = []
        self.reported_math_lines: set[int] = set()
        self.tag_sites: list[list[_MathSite]] = []
        self._owner_stack: list[list[_MathSite]] = []
        self._suppress_errors = 0
        self._explicit_else_ids: set[int] = set()
        self._frame_may_stack: list[set[str]] = []
        self._macro_calls: dict[int, list[nodes.Call]] = {}
        self._unreachable_calls: set[int] = set()
        self._callback_macros: dict[int, nodes.Macro] = {}
        self._call_definite: dict[int, frozenset[str]] = {}
        self._call_may_frames: dict[int, tuple[tuple[int, frozenset[str]], ...]] = {}
        self._call_raw_may: dict[int, frozenset[str]] = {}
        self._call_enclosing_macro: dict[int, int] = {}
        self._deferred_macro_errors: dict[int, list[str]] = {}
        # Errors from one parameter's default, tagged with that parameter
        # so only calls evaluating the default are judged against them.
        self._deferred_default_errors: dict[int, list[tuple[str | None, str]]] = {}
        # Frame ids + live definite sets: macros see only defining frames.
        self._frame_stack: list[tuple[int, set[str]]] = []
        self._lexical_scopes: list[_TemplateScope] = []
        self._next_frame_id = 0
        self._macro_def_frames: dict[int, tuple[int, ...]] = {}
        self._macro_node_by_id: dict[int, nodes.Macro] = {}
        self._macro_id_by_name: dict[str, int] = {}
        self._call_frames: dict[int, tuple[tuple[int, frozenset[str]], ...]] = {}
        # Macro body/default sites with body-local and in-defaults facts.
        self._macro_context_stack: list[tuple[int, frozenset[str], int]] = []
        self._call_checked_macros: dict[int, frozenset[int]] = {}
        self._resolved_call_cache: dict[
            tuple[int, frozenset[int]],
            tuple[dict[int, frozenset[str]], dict[int, frozenset[str]]] | None,
        ] = {}
        self._macro_defaults_depth = 0
        self._macro_sites: dict[int, list[tuple[_MathSite, bool, bool, bool, bool, bool]]] = {}

    def _enclosing_frame_may(self) -> set[str]:
        """Return names possibly bound later in any enclosing lexical frame."""
        names: set[str] = set()
        for frame_names in self._frame_may_stack:
            names.update(frame_names)
        return names

    def run(
        self,
        ast: nodes.Node,
        initial_scope: _TemplateScope | None = None,
        explicit_else_ids: set[int] | None = None,
    ) -> list[str]:
        """Walk the AST, filling ``tag_sites`` and ``errors``.

        Args:
            ast: Root Jinja AST node.
            initial_scope: Scope to start from, or None for an empty scope.
            explicit_else_ids: Ids of If/For nodes with an explicit else tag.

        Returns:
            Collected inspector error strings.
        """
        scope = initial_scope or _TemplateScope(set(), set())
        scope.local_may.update(scope.may)
        if explicit_else_ids is not None:
            self._explicit_else_ids = explicit_else_ids
        if isinstance(ast, nodes.Template):
            self._tracked_names = self._tracked_names.union(
                call.node.name
                for call in ast.find_all(nodes.Call)
                if isinstance(call.node, nodes.Name)
            )
            self._macro_calls, self._callback_macros = _infer_template_macros(ast)
            for macro in ast.find_all(nodes.Macro):
                self._macro_node_by_id[id(macro)] = macro
                if id(macro) in self._macro_calls:
                    self._macro_id_by_name[macro.name] = id(macro)
            self._visit_statements(ast.body, scope)
            # Keep the source walk intact, but exclude dead invocations from
            # both direct and nested call-time binding checks.
            if self._unreachable_calls:
                self._prune_unreachable_macro_calls()
        else:
            self._visit(ast, scope)
        self._resolve_deferred_macro_errors()
        self._resolve_macro_body_sites()
        return self.errors

    def _prune_unreachable_macro_calls(self) -> None:
        """Propagate dead invocations only through macros with known call sites."""
        nested: dict[int, list[int]] = {}
        callee: dict[int, int] = {}
        remaining = {key: len(calls) for key, calls in self._macro_calls.items()}
        for macro_id, calls in self._macro_calls.items():
            for call in calls:
                callee[id(call)] = macro_id
                enclosing = self._call_enclosing_macro.get(id(call))
                if enclosing is not None:
                    nested.setdefault(enclosing, []).append(id(call))
        pending = list(self._unreachable_calls)
        while pending:
            macro_id = callee[pending.pop()]
            remaining[macro_id] -= 1
            if remaining[macro_id]:
                continue
            self._deferred_macro_errors.pop(macro_id, None)
            self._deferred_default_errors.pop(macro_id, None)
            for call_id in nested.get(macro_id, ()):
                if call_id not in self._unreachable_calls:
                    self._unreachable_calls.add(call_id)
                    pending.append(call_id)
        for calls in self._macro_calls.values():
            calls[:] = [call for call in calls if id(call) not in self._unreachable_calls]

    def _call_supplied_names(self, call: nodes.Call, macro_id: int) -> set[str]:
        """Return parameters one call supplies to its macro (explicit if unresolved)."""
        macro = self._macro_node_by_id.get(macro_id)
        if macro is None:
            return set()
        param_names = [arg.name for arg in macro.args if isinstance(arg, nodes.Name)]
        supplied = _call_supplied_parameter_names(call, param_names)
        return _call_explicit_parameter_names(call, param_names) if supplied is None else supplied

    def _call_checked_macro_ids(self, call: nodes.Call) -> frozenset[int]:
        """Return macros whose visiting membership can affect this call."""
        checked: set[int] = set()
        seen_calls: set[int] = set()
        stack: list[nodes.Call] = [call]
        while stack:
            current = stack.pop()
            if id(current) in seen_calls:
                continue
            seen_calls.add(id(current))
            if (cached := self._call_checked_macros.get(id(current))) is not None:
                checked.update(cached)
                continue
            if isinstance(current.node, nodes.Name):
                callee = self._macro_id_by_name.get(current.node.name)
                if callee is not None:
                    checked.add(callee)
            enclosing = self._call_enclosing_macro.get(id(current))
            if enclosing is not None:
                checked.add(enclosing)
                stack.extend(self._macro_calls.get(enclosing) or [])
        result = self._call_checked_macros[id(call)] = frozenset(checked)
        return result

    def _resolved_call_frame_maps(
        self, call: nodes.Call, visiting: frozenset[int] = frozenset()
    ) -> tuple[dict[int, frozenset[str]], dict[int, frozenset[str]]] | None:
        """Return cached resolved maps; key on the visiting subset that matters."""
        if visiting:
            checked = self._call_checked_macros.get(id(call))
            if checked is None:
                checked = self._call_checked_macro_ids(call)
            visiting_key = visiting & checked
        else:
            visiting_key = visiting
        cache_key = (id(call), visiting_key)
        if cache_key in self._resolved_call_cache:
            return self._resolved_call_cache[cache_key]
        resolved = self._resolve_call_frame_maps_uncached(call, visiting)
        self._resolved_call_cache[cache_key] = resolved
        return resolved

    def _resolve_call_frame_maps_uncached(
        self, call: nodes.Call, visiting: frozenset[int] = frozenset()
    ) -> tuple[dict[int, frozenset[str]], dict[int, frozenset[str]]] | None:
        """Return shared-frame definite/may maps for one known macro call."""
        if not isinstance(call.node, nodes.Name) or call.node.ctx != _AST_CTX_LOAD:
            return None
        macro_id = self._macro_id_by_name.get(call.node.name)
        if macro_id is None or macro_id in visiting:
            return None
        def_frames = self._macro_def_frames.get(macro_id)
        if def_frames is None:
            return None
        definite: dict[int, frozenset[str]] = dict(self._call_frames.get(id(call), ()))
        may: dict[int, frozenset[str]] = dict(self._call_may_frames.get(id(call), ()))
        enclosing_id = self._call_enclosing_macro.get(id(call))
        if enclosing_id is not None:
            if enclosing_id == macro_id or enclosing_id in visiting:
                return None
            enclosing_calls = self._macro_calls.get(enclosing_id) or []
            if not enclosing_calls:
                return None
            resolved_enclosing: list[
                tuple[dict[int, frozenset[str]], dict[int, frozenset[str]]]
            ] = []
            for enclosing_call in enclosing_calls:
                resolved = self._resolved_call_frame_maps(enclosing_call, visiting | {macro_id})
                if resolved is None:
                    return None
                resolved_enclosing.append(resolved)
            for frame_id in self._macro_def_frames.get(enclosing_id, ()):
                if frame_id in definite:
                    common = set(resolved_enclosing[0][0].get(frame_id, frozenset()))
                    for item in resolved_enclosing[1:]:
                        common.intersection_update(item[0].get(frame_id, frozenset()))
                    definite[frame_id] = frozenset(common)
                    may[frame_id] = frozenset().union(
                        *(item[1].get(frame_id, frozenset()) for item in resolved_enclosing)
                    )
        shared = set(def_frames)
        return (
            {fid: names for fid, names in definite.items() if fid in shared},
            {fid: names for fid, names in may.items() if fid in shared},
        )

    def _call_shadowed_unsupplied_params(self, call: nodes.Call, macro_id: int) -> set[str]:
        """Return params this call omits without a default, shadowing outer names."""
        macro = self._macro_node_by_id.get(macro_id)
        if macro is None:
            return set()
        param_names = [arg.name for arg in macro.args if isinstance(arg, nodes.Name)]
        supplied = _call_supplied_parameter_names(call, param_names)
        if supplied is None:
            return set()
        defaulted: set[str] = set()
        if macro.defaults:
            defaulted = set(param_names[len(param_names) - len(macro.defaults) :])
        return set(param_names) - supplied - defaulted

    def _call_visible_definite(self, call: nodes.Call) -> frozenset[str] | None:
        """Return names definitely visible to the callee macro at one call point."""
        raw = self._call_definite.get(id(call))
        if not isinstance(call.node, nodes.Name) or call.node.ctx != _AST_CTX_LOAD:
            return raw
        macro_id = self._macro_id_by_name.get(call.node.name)
        if macro_id is None or self._call_frames.get(id(call)) is None:
            return raw
        resolved = self._resolved_call_frame_maps(call)
        if resolved is None:
            return None
        visible: set[str] = set()
        for names in resolved[0].values():
            visible.update(names)
        visible.update(self._call_supplied_names(call, macro_id))
        visible.difference_update(self._call_shadowed_unsupplied_params(call, macro_id))
        return frozenset(visible)

    def _call_visible_may(self, call: nodes.Call) -> frozenset[str] | None:
        """Return names possibly visible to the callee macro at one call point."""
        raw = self._call_raw_may.get(id(call))
        if not isinstance(call.node, nodes.Name) or call.node.ctx != _AST_CTX_LOAD:
            return raw
        macro_id = self._macro_id_by_name.get(call.node.name)
        if macro_id is None or self._call_frames.get(id(call)) is None:
            return raw
        resolved = self._resolved_call_frame_maps(call)
        if resolved is None:
            return None
        visible: set[str] = set()
        for names in resolved[1].values():
            visible.update(names)
        visible.update(self._call_supplied_names(call, macro_id))
        visible.difference_update(self._call_shadowed_unsupplied_params(call, macro_id))
        return frozenset(visible)

    def _resolve_deferred_macro_errors(self) -> None:
        """Publish deferred macro errors not covered by every call site.

        A macro body error (e.g. ``math`` not definite at definition) is
        suppressed only when every known direct call had the flagged name
        definitely bound in a frame shared with the definition; unknown,
        missing, or unbound calls keep the diagnostic. Errors tagged with
        one parameter's default are judged only against calls that omit
        that parameter (and therefore evaluate its default); calls that
        supply it never evaluate the default and cannot affect it.
        """
        if not self._deferred_macro_errors and not self._deferred_default_errors:
            return
        deferred = self._deferred_macro_errors
        self._deferred_macro_errors = {}
        deferred_defaults = self._deferred_default_errors
        self._deferred_default_errors = {}
        macro_ids = set(deferred) | set(deferred_defaults)
        for macro_id in macro_ids:
            calls = self._macro_calls.get(macro_id) or []
            macro = self._macro_node_by_id.get(macro_id)
            param_names = (
                [arg.name for arg in macro.args if isinstance(arg, nodes.Name)]
                if macro is not None
                else []
            )

            def _covered(
                error: str,
                applicable: list[nodes.Call],
                *,
                default_parameter: str | None = None,
                parameters: Sequence[str] = tuple(param_names),
                callee_id: int = macro_id,
            ) -> bool:
                """Return whether every applicable call definitely binds the flagged name."""
                match = _RE_UNAVAILABLE_NAME.search(error)
                name = match.group(1) if match else None
                if name is None or not applicable:
                    return False
                if default_parameter is not None and name in parameters:
                    # Parameters shadow outer names. Earlier defaults were
                    # already accounted for when visiting this expression.
                    return name != default_parameter and all(
                        name in self._call_supplied_names(call, callee_id) for call in applicable
                    )
                snapshots = [self._call_visible_definite(call) for call in applicable]
                return all(snapshot is not None and name in snapshot for snapshot in snapshots)

            for error in deferred.get(macro_id, []):
                if not _covered(error, calls):
                    self.errors.append(error)
            for param_name, error in deferred_defaults.get(macro_id, []):
                if param_name is None:
                    if not _covered(error, calls):
                        self.errors.append(error)
                    continue
                applicable = [
                    call
                    for call in calls
                    if param_name not in self._call_supplied_names(call, macro_id)
                ]
                if calls and not applicable:
                    # Every known call supplies the parameter: its
                    # default is never evaluated, so no diagnostic.
                    continue
                if not _covered(error, applicable, default_parameter=param_name):
                    self.errors.append(error)

    def _resolve_macro_body_sites(self) -> None:
        """Reconcile macro body/default sites with call-time visibility.

        Sites are recorded at definition time against every name that
        may ever be bound in the enclosing frame, which over-approximates
        may-bound for macros invoked before that assignment. Recompute
        each flagged name from the call snapshots instead: a name may be
        bound at invocation iff some known call definitely supplies it
        (directly, through a shared frame, or via a parameter default).
        Macros with no known calls, an unknown snapshot, or an
        unresolved ``*``/``**`` expansion keep their recorded facts
        (the safe direction: no rewrite).
        """
        for macro_id, sites in self._macro_sites.items():
            calls = self._macro_calls.get(macro_id) or []
            macro = self._macro_node_by_id.get(macro_id)
            if not calls or macro is None:
                continue
            param_names = [arg.name for arg in macro.args if isinstance(arg, nodes.Name)]
            if any(_call_supplied_parameter_names(call, param_names) is None for call in calls):
                continue
            snapshots = [self._call_visible_definite(call) for call in calls]
            may_snapshots = [self._call_visible_may(call) for call in calls]
            if any(snapshot is None for snapshot in snapshots) or any(
                snapshot is None for snapshot in may_snapshots
            ):
                continue
            defaulted: set[str] = set()
            if macro.defaults:
                defaulted = set(param_names[len(param_names) - len(macro.defaults) :])

            # Body-local/default-visible binds always; other defaults bind body-only.
            for site, local_math, local_attr, in_defaults, default_math, default_attr in sites:
                site.math_may_bound = (
                    local_math
                    or default_math
                    or _MATH_MODULE in param_names
                    or any(
                        snapshot is not None and _MATH_MODULE in snapshot for snapshot in snapshots
                    )
                    or any(
                        snapshot is not None and _MATH_MODULE in snapshot
                        for snapshot in may_snapshots
                    )
                )
                site.attr_may_bound = (
                    local_attr
                    or default_attr
                    or (site.attr in param_names and site.attr not in defaulted)
                    or (not in_defaults and site.attr in defaulted)
                    or any(snapshot is not None and site.attr in snapshot for snapshot in snapshots)
                    or any(
                        snapshot is not None and site.attr in snapshot for snapshot in may_snapshots
                    )
                )

    def _push_owner(self) -> None:
        """Begin recording sites for the next textual tag."""
        owner: list[_MathSite] = []
        self.tag_sites.append(owner)
        self._owner_stack.append(owner)

    def _pop_owner(self) -> None:
        """Finish recording sites for the current textual tag."""
        if self._owner_stack:
            self._owner_stack.pop()

    def _record_math_getattr(self, node: nodes.Getattr, scope: _TemplateScope) -> None:
        """Record one ``math.<attr>`` site and flag it if math may be unbound."""
        site = _MathSite(
            attr=node.attr,
            math_may_bound=_MATH_MODULE in scope.may,
            attr_may_bound=node.attr in scope.may,
        )
        if self._owner_stack:
            self._owner_stack[-1].append(site)
        if self._macro_context_stack:
            macro_id, param_names, outer_depth = self._macro_context_stack[-1]
            in_defaults = self._macro_defaults_depth > 0

            def _locally_bound(name: str) -> bool:
                """Return whether the macro body itself binds ``name`` (definitely or maybe)."""
                return (
                    not in_defaults
                    and name not in param_names
                    and (
                        name in scope.local_may
                        or any(
                            name in lexical.local_may
                            for lexical in self._lexical_scopes[outer_depth:]
                        )
                    )
                )

            def _default_visible(name: str) -> bool:
                """Return whether an earlier/defaulted parameter binds ``name`` here."""
                return in_defaults and name in param_names and name in scope.may

            if in_defaults and node.attr in param_names:
                # Any parameter named like the attribute shadows it:
                # rewriting would resolve to the parameter, not the global.
                site.attr_may_bound = True

            self._macro_sites.setdefault(macro_id, []).append(
                (
                    site,
                    _locally_bound(_MATH_MODULE),
                    _locally_bound(node.attr),
                    in_defaults,
                    _default_visible(_MATH_MODULE),
                    _default_visible(node.attr) or (in_defaults and node.attr in param_names),
                )
            )
        if (
            self._suppress_errors == 0
            and _MATH_MODULE not in scope.definite
            and _MATH_MODULE not in self._env.globals
        ):
            self.reported_math_lines.add(node.lineno)
            self.errors.append(_check_math_getattr_usage(node, self._env, self._math_globals_desc))

    def _check_bare_math(self, node: nodes.Name, scope: _TemplateScope) -> None:
        """Flag a bare ``math`` load that is not definitely bound."""
        if (
            self._suppress_errors == 0
            and node.ctx == _AST_CTX_LOAD
            and node.name == _MATH_MODULE
            and _MATH_MODULE not in scope.definite
            and _MATH_MODULE not in self._env.globals
            and node.lineno not in self.reported_math_lines
        ):
            self.errors.append(
                f"line {node.lineno}: {_MATH_UNAVAILABLE_MSG} "
                f"Use direct math globals/filters instead{self._math_globals_desc}."
            )
            self.reported_math_lines.add(node.lineno)

    @staticmethod
    def _refused(value: object) -> bool:
        """Identify Core's two limited-template stubs without calling them."""
        return isinstance(value, FunctionType) and (value.__module__, value.__name__) in {
            ("homeassistant.helpers.template", "warn_unsupported"),
            ("homeassistant.helpers.template.extensions.base", "unsupported"),
        }

    @staticmethod
    def _guard_names(test: nodes.Node, truth: bool) -> set[str]:
        """Return names guaranteed defined by this outcome of a Jinja test."""
        if isinstance(test, nodes.Not):
            return _TemplateScopeWalker._guard_names(test.node, not truth)
        if (
            isinstance(test, nodes.Test)
            and isinstance(test.node, nodes.Name)
            and test.name == ("defined" if truth else "undefined")
        ):
            return {test.node.name}
        if isinstance(test, (nodes.And, nodes.Or)):
            left = _TemplateScopeWalker._guard_names(test.left, truth)
            right = _TemplateScopeWalker._guard_names(test.right, truth)
            return left | right if isinstance(test, nodes.And) == truth else left & right
        return set()

    def _check_direct_call(self, node: nodes.Call, scope: _TemplateScope) -> None:
        """Check unbound function calls against HA's active global registry."""
        if self._suppress_errors:
            return
        func_node = node.node
        if (
            isinstance(func_node, nodes.Name)
            and func_node.ctx == _AST_CTX_LOAD
            and func_node.name not in scope.definite
            and func_node.name not in {"caller", "loop", "super"}
        ):
            name = func_node.name
            if self._refused(self._env.globals.get(name)):
                hint = "not supported in limited templates"
            elif name in self._env.globals or name in self._guarded_names:
                return
            elif name in self._env.filters and not self._refused(self._env.filters[name]):
                hint = (
                    f"'{func_node.name}' is registered as a filter: "
                    f"use '| {func_node.name}' instead"
                )
            else:
                hint = f"'{func_node.name}()' is not registered as a global function"
            self.errors.append(
                f"line {func_node.lineno}: '{func_node.name}()' is not available in "
                f"Home Assistant ({hint})."
            )

    def _visit_defaults(
        self,
        node: nodes.Macro | nodes.CallBlock,
        scope: _TemplateScope,
        calls: list[nodes.Call] | None,
        *,
        include_future: bool,
    ) -> None:
        """Visit parameter defaults with the scope visible at evaluation time."""
        params: list[str | None] = [
            arg.name if isinstance(arg, nodes.Name) else None for arg in node.args
        ]
        param_names = [name for name in params if name is not None]
        param_set = set(param_names)
        default_start = len(node.args) - len(node.defaults)
        prior: set[str] = set()
        for index in range(default_start, len(node.args)):
            default = node.defaults[index - default_start]
            arg_name = params[index]
            if calls is None:
                guaranteed: set[str] = set()
                # With unknown calls (including alias call sites) any other
                # parameter may be caller-supplied when this default runs:
                # earlier required parameters are visible just like later
                # ones, so both count as possibly bound here.
                possible = {
                    name
                    for other_index, name in enumerate(params)
                    if name is not None and other_index != index
                }
                evaluating = True
            else:
                definite_list, uncertain = _default_evaluation_scopes(
                    calls, param_names, index, arg_name
                )
                guaranteed = (
                    set.intersection(*definite_list) if definite_list and not uncertain else set()
                )
                possible = set().union(*definite_list) if definite_list else set()
                if uncertain:
                    possible.update(
                        name
                        for other_index, name in enumerate(params)
                        if name is not None and other_index != index and name not in prior
                    )
                evaluating = bool(definite_list or uncertain)
            definite_scope = (set(scope.definite) - param_set) | prior | guaranteed
            may_scope = (
                (
                    (set(scope.may) | (self._enclosing_frame_may() if include_future else set()))
                    - param_set
                )
                | prior
                | possible
            )
            if arg_name is not None:
                definite_scope.discard(arg_name)
                may_scope.discard(arg_name)
            # An unbound parameter still shadows the intended global;
            # report it if needed, but do not rewrite the reference.
            may_scope.update(param_set)
            default_scope = _TemplateScope(definite_scope, may_scope)
            error_start = len(self.errors)
            reported_lines = self.reported_math_lines
            if isinstance(node, nodes.Macro):
                self.reported_math_lines = set()
            try:
                if evaluating:
                    self._visit(default, default_scope)
                else:
                    self._suppress_errors += 1
                    try:
                        self._visit(default, default_scope)
                    finally:
                        self._suppress_errors -= 1
            finally:
                self.reported_math_lines = reported_lines
            if isinstance(node, nodes.Macro) and len(self.errors) > error_start:
                # Tag errors from this default with its parameter; the
                # macro-body deferral then only sees body errors.
                tagged = self._deferred_default_errors.setdefault(id(node), [])
                tagged.extend((arg_name, error) for error in self.errors[error_start:])
                del self.errors[error_start:]
            if arg_name is not None:
                prior.add(arg_name)

    def _caller_calls_for(self, node: nodes.CallBlock) -> list[nodes.Call] | None:
        """Return validated ``caller()`` calls for a call block, or None."""
        macro = self._callback_macros.get(id(node))
        if macro is None:
            return None
        uses = [name for name in macro.find_all(nodes.Name) if name.name == "caller"]
        calls = [
            call
            for call in macro.find_all(nodes.Call)
            if isinstance(call.node, nodes.Name) and call.node.name == "caller"
        ]
        if not calls or {id(name) for name in uses} != {id(call.node) for call in calls}:
            return None
        return calls

    def _visit_filter_and_body(
        self,
        filter_node: nodes.Node | None,
        body: list[nodes.Node],
        scope: _TemplateScope,
    ) -> None:
        """Visit a filtered block: filter args see body assigns, nothing leaks."""
        self._push_owner()
        kept_frame = False
        try:
            # Visit the body first; keep its frame live so filter-arg calls
            # snapshot the body's exit frame, local to this block only.
            body_scope = scope.child()
            kept_frame = self._visit_statements(body, body_scope, keep_frame=True)
            if filter_node is not None:
                self._visit(filter_node, body_scope)
        finally:
            if kept_frame:
                self._frame_may_stack.pop()
                self._frame_stack.pop()
                self._lexical_scopes.pop()
            self._pop_owner()

    def _visit_statements(
        self,
        statements: Sequence[nodes.Node],
        scope: _TemplateScope,
        *,
        new_frame: bool = True,
        keep_frame: bool = False,
    ) -> bool:
        """Visit a statement list in order, mutating ``scope`` bindings.

        ``new_frame`` statement lists (template/macro/for/with bodies)
        open a lexical frame; ``if`` branches share the enclosing frame
        because Jinja ``if`` introduces no scope of its own. With
        ``keep_frame`` the caller owns popping a frame if one was pushed.
        """
        frame_names: set[str] = set()
        _collect_may_assignment_names(statements, frame_names)
        pushed = new_frame or not self._frame_stack
        if pushed:
            self._next_frame_id += 1
            frame_definite = set(scope.definite)
            self._frame_stack.append((self._next_frame_id, frame_definite))
            self._lexical_scopes.append(scope)
        else:
            frame_definite = self._frame_stack[-1][1]
        self._frame_may_stack.append(frame_names)
        previous_scope = self._lexical_scopes[-1]
        if not pushed:
            self._lexical_scopes[-1] = scope
        try:
            for statement in statements:
                self._visit(statement, scope)
                frame_definite.update(scope.definite)
        except BaseException:
            self._frame_may_stack.pop()
            if pushed:
                self._frame_stack.pop()
                self._lexical_scopes.pop()
            raise
        finally:
            if not pushed:
                self._lexical_scopes[-1] = previous_scope
        if pushed and keep_frame:
            return True
        self._frame_may_stack.pop()
        if pushed:
            self._frame_stack.pop()
            self._lexical_scopes.pop()
        return False

    def _visit_children(self, node: nodes.Node, scope: _TemplateScope) -> None:
        """Visit child fields, keeping call-like argument lists in source order."""
        if self._argument_positions and isinstance(node, (nodes.Call, nodes.Filter, nodes.Test)):
            self._visit(node.node, scope)
            arguments = [
                *node.args,
                *(keyword.value for keyword in node.kwargs),
                *(arg for arg in (node.dyn_args, node.dyn_kwargs) if arg is not None),
            ]
            for argument in sorted(
                arguments, key=lambda arg: self._argument_positions.get(id(arg), 0)
            ):
                self._visit(argument, scope)
            return
        for _field, value in node.iter_fields():
            if isinstance(value, list):
                for item in value:
                    self._visit(item, scope)
            elif isinstance(value, nodes.Node):
                self._visit(value, scope)

    def _visit_branch(
        self, node: object, scope: _TemplateScope, test: nodes.Expr, *, truth: bool
    ) -> None:
        """Keep source sites in dead expressions without diagnosing their calls."""
        outer = self._guarded_names
        self._guarded_names = outer | self._guard_names(test, truth)
        unreachable = isinstance(test, nodes.Const) and bool(test.value) != truth
        self._suppress_errors += unreachable
        try:
            self._visit(node, scope)
        finally:
            self._suppress_errors -= unreachable
            self._guarded_names = outer

    def _visit(self, node: object, scope: _TemplateScope) -> None:
        """Recursively walk one node honoring Jinja scope semantics."""
        if not isinstance(node, nodes.Node):
            return
        if not self._suppress_errors and isinstance(node, (nodes.Filter, nodes.Test)):
            registry = self._env.filters if isinstance(node, nodes.Filter) else self._env.tests
            if self._refused(registry.get(node.name)) or (
                self._limited and node.name not in registry
            ):
                self.errors.append(
                    f"line {node.lineno}: '{node.name}' is not supported in limited templates."
                )
        if (
            isinstance(node, nodes.Getattr)
            and isinstance(node.node, nodes.Name)
            and node.node.ctx == _AST_CTX_LOAD
            and node.node.name == _MATH_MODULE
        ):
            self._record_math_getattr(node, scope)
            return
        if isinstance(node, nodes.Name):
            self._check_bare_math(node, scope)
            return
        if isinstance(node, nodes.Call):
            if (
                isinstance(node.node, nodes.Name)
                and node.node.ctx == _AST_CTX_LOAD
                and node.node.name in self._macro_id_by_name
            ):
                if self._suppress_errors:
                    self._unreachable_calls.add(id(node))
                self._call_definite[id(node)] = self._tracked_names & scope.definite
                frames = [
                    (frame_id, self._tracked_names & names) for frame_id, names in self._frame_stack
                ]
                # Attach guard facts only to the caller's frame. The shared-frame
                # join then excludes guards on caller-local shadow bindings.
                if self._guarded_names and frames:
                    frame_id, names = frames[-1]
                    guarded = self._guarded_names.difference(self._env.globals, {_MATH_MODULE})
                    frames[-1] = (frame_id, names | (self._tracked_names & guarded))
                self._call_frames[id(node)] = tuple(frames)
                self._call_may_frames[id(node)] = tuple(
                    (frame_id, self._tracked_names & lexical.local_may)
                    for (frame_id, _), lexical in zip(
                        self._frame_stack, self._lexical_scopes, strict=True
                    )
                )
                self._call_raw_may[id(node)] = self._tracked_names & scope.may
                if self._macro_context_stack:
                    self._call_enclosing_macro[id(node)] = self._macro_context_stack[-1][0]
            self._check_direct_call(node, scope)
            self._visit_children(node, scope)
            return
        if isinstance(node, (nodes.And, nodes.Or)):
            self._visit(node.left, scope)
            self._visit_branch(node.right, scope, node.left, truth=isinstance(node, nodes.And))
            return
        if isinstance(node, nodes.CondExpr):
            # Source order is expr1, then test, then expr2; iter_fields
            # yields test first, which would misalign textual references.
            self._visit_branch(node.expr1, scope, node.test, truth=True)
            self._visit(node.test, scope)
            self._visit_branch(node.expr2, scope, node.test, truth=False)
            return
        if isinstance(node, nodes.Output):
            if id(node) in self._print_ids:
                self._push_owner()
                self._visit_children(node, scope)
                self._pop_owner()
                return
            # Adjacent expression tags merge into one Output node; each
            # non-data child corresponds to its own textual tag.
            for child in node.nodes:
                if isinstance(child, nodes.TemplateData):
                    continue
                self._push_owner()
                self._visit(child, scope)
                self._pop_owner()
        elif isinstance(node, nodes.Assign):
            self._push_owner()
            self._visit(node.node, scope)
            self._pop_owner()
            scope.bind_all(_target_names(node.target))
        elif isinstance(node, nodes.AssignBlock):
            self._visit_filter_and_body(node.filter, node.body, scope)
            self._push_owner()
            self._pop_owner()
            scope.bind_all(_target_names(node.target))
        elif isinstance(node, nodes.FilterBlock):
            self._visit_filter_and_body(node.filter, node.body, scope)
            self._push_owner()
            self._pop_owner()
        elif isinstance(node, nodes.For):
            self._push_owner()
            self._visit(node.iter, scope)
            body_scope = scope.child()
            body_scope.bind_all(_target_names(node.target))
            if node.test is not None:
                self._visit(node.test, body_scope)
            self._pop_owner()
            self._visit_statements(node.body, body_scope)
            if node.else_ or id(node) in self._explicit_else_ids:
                self._push_owner()
                self._pop_owner()
                self._visit_statements(node.else_, scope.child())
            self._push_owner()
            self._pop_owner()
        elif isinstance(node, nodes.If):
            self._visit_if(node, scope)
        elif isinstance(node, nodes.Macro):
            self._macro_def_frames[id(node)] = tuple(
                frame_id for frame_id, _names in self._frame_stack
            )
            scope.bind(node.name)
            error_start = len(self.errors)
            self._macro_context_stack.append(
                (
                    id(node),
                    frozenset(arg.name for arg in node.args if isinstance(arg, nodes.Name)),
                    len(self._lexical_scopes),
                )
            )
            self._macro_defaults_depth += 1
            self._push_owner()
            try:
                self._visit_defaults(
                    node, scope, self._macro_calls.get(id(node)) or None, include_future=True
                )
            finally:
                self._macro_defaults_depth -= 1
            self._pop_owner()
            body_scope = _TemplateScope(
                set(scope.definite), set(scope.may) | self._enclosing_frame_may()
            )
            body_scope.bind_all(arg.name for arg in node.args if isinstance(arg, nodes.Name))
            reported_lines = self.reported_math_lines
            self.reported_math_lines = set()
            try:
                self._visit_statements(node.body, body_scope)
            finally:
                self.reported_math_lines = reported_lines
                self._macro_context_stack.pop()
            # Call-time evaluation: defer scope errors to call sites.
            body_errors = self.errors[error_start:]
            del self.errors[error_start:]
            if body_errors:
                self._deferred_macro_errors[id(node)] = body_errors
            self._push_owner()
            self._pop_owner()
        elif isinstance(node, nodes.CallBlock):
            self._push_owner()
            self._visit_defaults(node, scope, self._caller_calls_for(node), include_future=False)
            self._visit(node.call, scope)
            self._pop_owner()
            body_scope = scope.child()
            body_scope.bind_all(arg.name for arg in node.args if isinstance(arg, nodes.Name))
            self._visit_statements(node.body, body_scope)
            self._push_owner()
            self._pop_owner()
        elif isinstance(node, nodes.With):
            self._push_owner()
            for value in node.values:
                self._visit(value, scope)
            self._pop_owner()
            body_scope = scope.child()
            for target in node.targets:
                body_scope.bind_all(_target_names(target))
            self._visit_statements(node.body, body_scope)
            self._push_owner()
            self._pop_owner()
        elif isinstance(node, nodes.Scope):
            # Autoescape: options on opener tag; body in child scope; closer empty.
            self._push_owner()
            modifier_seen = False
            for child in node.body:
                if isinstance(child, nodes.ScopedEvalContextModifier):
                    modifier_seen = True
                    for option in child.options:
                        self._visit(option, scope)
                    self._pop_owner()
                    self._visit_statements(child.body, scope.child())
                    self._push_owner()
                    self._pop_owner()
                else:
                    self._visit(child, scope.copy())
            if not modifier_seen:
                self._pop_owner()
        elif isinstance(node, nodes.Block):
            self._push_owner()
            self._pop_owner()
            self._visit_statements(node.body, scope.child())
            self._push_owner()
            self._pop_owner()
        elif isinstance(node, nodes.Import):
            self._push_owner()
            self._visit(node.template, scope)
            self._pop_owner()
            if isinstance(node.target, str):
                scope.bind(node.target)
        elif isinstance(node, nodes.FromImport):
            self._push_owner()
            self._visit(node.template, scope)
            self._pop_owner()
            for item in node.names:
                scope.bind(str(item[1]) if isinstance(item, tuple) else str(item))
        elif isinstance(node, nodes.ExprStmt):
            # ``{% do %}``: expression belongs to this tag.
            self._push_owner()
            self._visit(node.node, scope)
            self._pop_owner()
        elif isinstance(node, (nodes.Include, nodes.Extends)):
            self._push_owner()
            self._visit(node.template, scope)
            self._pop_owner()
        elif isinstance(node, (nodes.Break, nodes.Continue)):
            # Loop-control tags own a site-less tag for alignment.
            self._push_owner()
            self._pop_owner()
        else:
            self._visit_children(node, scope)

    def _visit_if(self, node: nodes.If, scope: _TemplateScope) -> None:
        """Visit an if/elif/else chain, merging branch scopes by union/intersection."""
        # Snapshot/restore live frame per branch: no cross-branch leaks.
        frame_snapshot = set(self._frame_stack[-1][1]) if self._frame_stack else None
        pre_definite = set(scope.definite)

        def _reset_live_frame() -> None:
            """Restore the shared frame set to its pre-if snapshot."""
            if frame_snapshot is not None and self._frame_stack:
                live_frame = self._frame_stack[-1][1]
                live_frame.clear()
                live_frame.update(frame_snapshot)

        branch_scopes: list[_TemplateScope] = []
        outer = self._guarded_names
        fallthrough = True
        for branch in (node, *node.elif_):
            _reset_live_frame()
            self._push_owner()
            self._suppress_errors += not fallthrough
            self._visit(branch.test, scope)
            self._suppress_errors -= not fallthrough
            self._pop_owner()
            # Visit every tag for source alignment, but only merge live outcomes.
            test = branch.test
            outcome = bool(test.value) if isinstance(test, nodes.Const) else None
            reachable = fallthrough and outcome is not False
            branch_scope = scope.copy()
            prior = self._guarded_names
            self._guarded_names = prior | self._guard_names(test, True)
            self._suppress_errors += not reachable
            self._visit_statements(branch.body, branch_scope, new_frame=False)
            self._suppress_errors -= not reachable
            branch_scope.definite.update(self._guarded_names.difference(self._env.globals))
            self._guarded_names = prior | self._guard_names(test, False)
            if reachable:
                branch_scopes.append(branch_scope)
            fallthrough = fallthrough and outcome is not True
        else_scope = scope.copy()
        if node.else_ or id(node) in self._explicit_else_ids:
            _reset_live_frame()
            self._push_owner()
            self._pop_owner()
            self._suppress_errors += not fallthrough
            self._visit_statements(node.else_, else_scope, new_frame=False)
            self._suppress_errors -= not fallthrough
        if fallthrough:
            else_scope.definite.update(self._guarded_names.difference(self._env.globals))
            branch_scopes.append(else_scope)
        self._guarded_names = outer
        self._push_owner()
        self._pop_owner()
        scope.may = set().union(*(branch.may for branch in branch_scopes))
        # A fallback assignment can join a path that already proved the name
        # defined. Guard facts alone do not create lexical bindings.
        scope.definite = scope.may.intersection(*(branch.definite for branch in branch_scopes))
        scope.local_may = set().union(*(branch.local_may for branch in branch_scopes))
        if frame_snapshot is not None and self._frame_stack:
            live_frame = self._frame_stack[-1][1]
            live_frame.clear()
            live_frame.update(frame_snapshot)
            live_frame.update(scope.definite - pre_definite)


def _check_math_module_usages(
    ast: nodes.Node,
    env: TemplateEnvironment,
    definite_variable_names: Iterable[str] | None = None,
) -> list[str]:
    """Check math references and filter-only calls with local scopes and shadowing.

    Args:
        ast: Root Jinja AST node.
        env: Template environment.
        definite_variable_names: Names the enclosing blueprint field
            definitely binds at this template's program point (for
            example top-level ``variables:`` keys in a run-time field).
            Only definite bindings suppress a finding; merely possible
            bindings do not, because the receiver may still be unbound.

    Returns:
        List of error strings.
    """
    try:
        walker = _TemplateScopeWalker(env)
        if definite_variable_names:
            definite_names = set(definite_variable_names)
            return walker.run(
                ast,
                initial_scope=_TemplateScope(set(definite_names), set(definite_names)),
            )
        return walker.run(ast)
    except RecursionError:
        # Report instead of propagating: validation must fail closed on
        # templates too deeply nested for the recursive walker.
        line = getattr(ast, "lineno", 1)
        return [f"line {line}: Template is too deeply nested to inspect for math module usage."]


def _check_mutating_method_calls(ast: nodes.Node, env: TemplateEnvironment) -> list[str]:
    """Flag mutating collection methods blocked by Home Assistant's sandboxed environment.

    Args:
        ast: Root Jinja AST node.
        env: Active HA sandbox.

    Returns:
        List of error strings.

    """
    errors: list[str] = []
    for node in ast.find_all(nodes.Call):
        func_node = node.node
        if not isinstance(func_node, nodes.Getattr) or func_node.attr.startswith("_"):
            continue
        targets: tuple[object, ...] = ([], {}, set())
        if any(
            callable(method := getattr(target, func_node.attr, None))
            and not env.is_safe_attribute(target, func_node.attr, method)
            for target in targets
        ):
            errors.append(
                f"line {func_node.lineno}: calling mutating method '.{func_node.attr}()' is not "
                "allowed in Home Assistant templates."
            )
    return errors


def _is_jinja_template_name(tmpl_name: str) -> bool:
    """Check if an imported name targets a Jinja template rather than a Python module.

    Args:
        tmpl_name: The imported template name.

    Returns:
        True if the name has a .jinja extension, False otherwise.

    """
    return (
        tmpl_name.endswith(_ALLOWED_TEMPLATE_EXTENSION) and tmpl_name != _ALLOWED_TEMPLATE_EXTENSION
    )


def _scan_custom_template_paths(jinja_path: str | Path) -> set[str]:
    """Scan the custom templates directory for valid Jinja template paths.

    Args:
        jinja_path: Path to the custom_templates directory.

    Returns:
        Set of relative POSIX template paths within the custom_templates directory.

    """
    if not os.path.isdir(jinja_path):
        return set()
    jinja_root = Path(jinja_path)
    return {
        item.relative_to(jinja_root).as_posix()
        for item in jinja_root.rglob(f"*{_ALLOWED_TEMPLATE_EXTENSION}")
        if item.is_file() and item.stat().st_size <= MAX_CUSTOM_TEMPLATE_SIZE
    }


def _extract_custom_template_paths(env: TemplateEnvironment | None) -> set[str] | None:
    """Extract valid custom template paths recognized by Home Assistant.

    Home Assistant populates custom templates into an in-memory loader dictionary
    (result[path] = content) by scanning custom_templates/**/*.jinja. This helper
    extracts the exact set of relative template paths known to the loader or
    present on disk when outside an event loop.

    Args:
        env: The template environment, potentially containing a loader or hass instance.

    Returns:
        A set of valid relative template paths, or None if no environment/hass context
        is available or if running in an event loop without pre-cached loader sources.

    """
    if env is None:
        return None

    loader = getattr(env, "loader", None)
    hass = getattr(env, "hass", None)
    if loader is None and hass is None:
        return None

    # 1. Extract paths from the loader (e.g. HassLoader.sources or loader.mapping)
    if loader is not None:
        sources = getattr(loader, "sources", None)
        if isinstance(sources, Mapping) and len(sources) > 0:
            return set(sources)
        mapping = getattr(loader, "mapping", None)
        if isinstance(mapping, Mapping) and len(mapping) > 0:
            return set(mapping)

    if loader is None:
        hass_data = getattr(hass, "data", None)
        if isinstance(hass_data, Mapping):
            hass_loader = hass_data.get("template.hass_loader")
            if hass_loader is not None:
                sources = getattr(hass_loader, "sources", None)
                if isinstance(sources, Mapping) and len(sources) > 0:
                    return set(sources)

    # 2. Check if running inside an asyncio event loop
    try:
        asyncio.get_running_loop()
        in_event_loop = True
    except RuntimeError:
        in_event_loop = False

    # Do not execute blocking disk I/O if running inside an asyncio event loop.
    # Return None so callers do not falsely conclude that zero custom templates exist.
    if in_event_loop:
        return None

    if hass is not None and hasattr(hass, "config") and hasattr(hass.config, "path"):
        return _scan_custom_template_paths(hass.config.path(_CUSTOM_TEMPLATES_FOLDER))

    return None


async def async_extract_custom_template_paths(
    env: TemplateEnvironment | None = None,
    hass: HomeAssistant | None = None,
) -> set[str] | None:
    """Asynchronously extract custom template paths without blocking the event loop.

    Inspects loader sources first, then falls back to an executor-backed filesystem
    scan of custom_templates if a HomeAssistant instance is available.

    Args:
        env: Optional TemplateEnvironment instance.
        hass: Optional HomeAssistant instance.

    Returns:
        Set of valid relative template paths, or None if context is unavailable.

    """
    if env is not None:
        loader = getattr(env, "loader", None)
        if loader is not None:
            sources = getattr(loader, "sources", None)
            if isinstance(sources, Mapping) and len(sources) > 0:
                return set(sources)
            mapping = getattr(loader, "mapping", None)
            if isinstance(mapping, Mapping) and len(mapping) > 0:
                return set(mapping)

    target_hass = hass or (getattr(env, "hass", None) if env is not None else None)
    if target_hass is None:
        return None

    hass_data = getattr(target_hass, "data", None)
    if isinstance(hass_data, Mapping):
        hass_loader = hass_data.get("template.hass_loader")
        if hass_loader is not None:
            sources = getattr(hass_loader, "sources", None)
            if isinstance(sources, Mapping) and len(sources) > 0:
                return set(sources)

    if hasattr(target_hass, "config") and hasattr(target_hass.config, "path"):
        jinja_path = target_hass.config.path(_CUSTOM_TEMPLATES_FOLDER)
        if hasattr(target_hass, "async_add_executor_job"):
            return await target_hass.async_add_executor_job(_scan_custom_template_paths, jinja_path)
        return await asyncio.to_thread(_scan_custom_template_paths, jinja_path)

    return None


def _is_custom_template_present(
    tmpl_name: str,
    env: TemplateEnvironment | None,
    available_paths: set[str] | None = None,
) -> bool:
    """Check if an imported custom template exists in the loader or on disk.

    Args:
        tmpl_name: The imported template filename or relative path.
        env: The template environment, potentially containing a loader or hass reference.
        available_paths: Optional pre-extracted set of available custom template paths.

    Returns:
        True if the template exists or context is unavailable; False if known not to exist.

    """
    paths = available_paths if available_paths is not None else _extract_custom_template_paths(env)
    if paths is not None:
        return tmpl_name in paths

    pure_path = PurePosixPath(tmpl_name)
    return not (
        pure_path.is_absolute()
        or tmpl_name.startswith(("/", f"{_CUSTOM_TEMPLATES_FOLDER}/"))
        or ".." in pure_path.parts
    )


def _check_template_imports(
    ast: nodes.Node,
    env: TemplateEnvironment | None = None,
    available_paths: set[str] | None = None,
) -> list[str]:
    """Flag invalid template imports and verify custom template existence.

    Args:
        ast: Root Jinja AST node.
        env: Optional template environment for loader and registry inspection.
        available_paths: Optional pre-extracted set of available custom template paths.

    Returns:
        List of error strings.

    """
    errors: list[str] = []
    import_nodes = tuple(ast.find_all((nodes.Import, nodes.FromImport)))
    if not import_nodes:
        return errors

    paths = available_paths if available_paths is not None else _extract_custom_template_paths(env)

    for node in import_nodes:
        template_node = getattr(node, "template", None)
        if isinstance(template_node, nodes.Const) and isinstance(template_node.value, str):
            tmpl_name = template_node.value
        elif isinstance(template_node, nodes.Name):
            tmpl_name = template_node.name
        else:
            tmpl_name = str(
                getattr(template_node, "value", getattr(template_node, "name", template_node or ""))
            )

        if not _is_jinja_template_name(tmpl_name):
            errors.append(
                f"line {node.lineno}: cannot import Python modules via '{tmpl_name}'; "
                f"only custom templates in '{_CUSTOM_TEMPLATES_FOLDER}' are supported."
            )
            continue

        if paths is None:
            pure_path = PurePosixPath(tmpl_name)
            if (
                pure_path.is_absolute()
                or tmpl_name.startswith(("/", f"{_CUSTOM_TEMPLATES_FOLDER}/"))
                or ".." in pure_path.parts
            ):
                errors.append(
                    f"line {node.lineno}: custom template '{tmpl_name}' does not exist in "
                    f"'{_CUSTOM_TEMPLATES_FOLDER}'."
                )

        elif not _is_custom_template_present(tmpl_name, env, available_paths=paths):
            errors.append(
                f"line {node.lineno}: custom template '{tmpl_name}' does not exist in "
                f"'{_CUSTOM_TEMPLATES_FOLDER}'."
            )
    return errors


def check_ha_template_ast_compatibility(
    ast: nodes.Node,
    env: TemplateEnvironment,
    available_paths: set[str] | None = None,
    definite_variable_names: Iterable[str] | None = None,
) -> list[str]:
    """Inspect Jinja2 AST for structures and math expressions incompatible with Home Assistant.

    Args:
        ast: Root Jinja AST node.
        env: Template environment.
        available_paths: Optional pre-extracted set of available custom template paths.
        definite_variable_names: Names the enclosing blueprint field
            definitely binds at this template's program point.

    Returns:
        List of compatibility error strings.

    """
    errors = _check_math_module_usages(ast, env, definite_variable_names)
    try:
        errors.extend(_check_mutating_method_calls(ast, env))
        errors.extend(_check_template_imports(ast, env, available_paths=available_paths))
    except RecursionError:
        line = getattr(ast, "lineno", 1)
        return [f"line {line}: Template is too deeply nested to inspect for compatibility."]
    return errors


def extract_defined_inputs(input_dict: object) -> set[str]:
    """Extract all input keys defined in blueprint.input (including nested sections).

    Args:
        input_dict: The raw input mapping from the blueprint block.

    Returns:
        A set of all defined input key names.

    """
    keys: set[str] = set()
    if not isinstance(input_dict, Mapping):
        return keys

    for k, v in input_dict.items():
        if isinstance(v, Mapping) and CONF_INPUT in v and isinstance(v[CONF_INPUT], Mapping):
            keys.update(extract_defined_inputs(v[CONF_INPUT]))
        elif isinstance(k, str):
            keys.add(k)
    return keys


def extract_inputs_with_default(input_dict: object) -> set[str]:
    """Recursively extract defined input keys that specify a default value.

    Args:
        input_dict: Parsed input mapping from blueprint metadata.

    Returns:
        A set of input key names that define a default value.

    """
    keys: set[str] = set()
    if not isinstance(input_dict, Mapping):
        return keys

    for k, v in input_dict.items():
        if isinstance(v, Mapping):
            if CONF_INPUT in v and isinstance(v[CONF_INPUT], Mapping):
                keys.update(extract_inputs_with_default(v[CONF_INPUT]))
            elif CONF_DEFAULT in v and isinstance(k, str):
                keys.add(k)
    return keys


def extract_mandatory_inputs(input_dict: object) -> set[str]:
    """Recursively extract defined input keys that do not define a default value.

    Args:
        input_dict: Parsed input mapping from blueprint metadata.

    Returns:
        A set of mandatory input key names.

    """
    keys: set[str] = set()
    if not isinstance(input_dict, Mapping):
        return keys

    for k, v in input_dict.items():
        if isinstance(v, Mapping):
            if CONF_INPUT in v and isinstance(v[CONF_INPUT], Mapping):
                keys.update(extract_mandatory_inputs(v[CONF_INPUT]))
            elif CONF_DEFAULT not in v and isinstance(k, str):
                keys.add(k)
        elif isinstance(k, str):
            keys.add(k)
    return keys


def extract_input_configs(input_dict: object) -> dict[str, dict[str, object]]:
    """Extract input definitions mapping input_name -> config dict.

    Args:
        input_dict: The input mapping from blueprint metadata.

    Returns:
        Dictionary mapping input names to their configuration dicts.

    """
    configs: dict[str, dict[str, object]] = {}
    if not isinstance(input_dict, Mapping):
        return configs

    for k, v in input_dict.items():
        if isinstance(v, Mapping):
            if CONF_INPUT in v and isinstance(v[CONF_INPUT], Mapping):
                configs |= extract_input_configs(v[CONF_INPUT])
            elif isinstance(k, str):
                configs[k] = dict(v)
        elif isinstance(k, str):
            configs[k] = {}
    return configs


def extract_used_inputs(obj: object) -> list[str]:
    """Recursively find all !input references in the parsed structure.

    Args:
        obj: Parsed blueprint YAML data or nested object.

    Returns:
        A list of input names referenced via !input tags.

    """
    used: list[str] = []
    if isinstance(obj, Input):
        used.append(obj.name)
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, Input):
                used.append(k.name)
            elif not isinstance(k, (str, bytes, bytearray)):
                used.extend(extract_used_inputs(k))
            used.extend(extract_used_inputs(v))
    elif isinstance(obj, Sequence) and not isinstance(obj, (str, bytes, bytearray)):
        for item in obj:
            used.extend(extract_used_inputs(item))
    return used


def validate_input_references(data: dict[str, object]) -> str | None:
    """Verify that all !input tags reference defined blueprint inputs.

    Args:
        data: Parsed YAML dictionary of the blueprint.

    Returns:
        An error message if undefined inputs are referenced, or None if valid.

    """
    blueprint_meta = data.get(CONF_BLUEPRINT)
    if not isinstance(blueprint_meta, Mapping):
        return None

    defined = extract_defined_inputs(blueprint_meta.get(CONF_INPUT))
    used = extract_used_inputs(data)

    if undefined := sorted({name for name in used if name not in defined}):
        if len(undefined) == 1:
            return f"Undefined input referenced: '!input {undefined[0]}'"
        formatted = ", ".join(f"'!input {name}'" for name in undefined)
        return f"Undefined inputs referenced: {formatted}"

    return None


def build_template_path(path: str, key: object) -> str:
    """Build a concrete YAML-style path for a mapping entry.

    Args:
        path: Parent path string.
        key: Child dictionary key.

    Returns:
        Dot-delimited or indexed YAML path.

    """
    if not path:
        return str(key)
    if isinstance(key, str) and key.isidentifier():
        return f"{path}.{key}"
    return f"{path}[{key!r}]"


def normalize_content(content: str) -> str:
    r"""Normalize blueprint content for consistent hashing.

    Performs transport-level normalization (strips BOM, normalizes CRLF -> LF).

    Args:
        content: Raw YAML content string.

    Returns:
        Normalized YAML content.

    """
    if _EOL_CR not in content and not content.startswith(_BOM_UTF8):
        return content

    if content.startswith(_BOM_UTF8):
        content = content.removeprefix(_BOM_UTF8)

    return content.replace(_EOL_CRLF, _EOL_LF).replace(_EOL_CR, _EOL_LF)


def canonicalize_source_url(source_url: str) -> str:
    """Canonicalize non-empty string source_url to a stable canonical form.

    Args:
        source_url: Raw URL string.

    Returns:
        Canonicalized URL string.

    """
    clean_url = source_url.strip()
    if not clean_url:
        return ""
    try:
        return registry.canonicalize_url(registry.normalize_url(clean_url))
    except (ValueError, TypeError):
        return clean_url


def get_blueprint_schema(domain: str) -> Callable[[object], object]:
    """Return the appropriate Home Assistant blueprint schema for a given domain.

    Args:
        domain: The blueprint domain (automation, script, or template).

    Returns:
        The corresponding Home Assistant schema (Voluptuous or Probatio).

    """
    if domain == FunctionalDomain.AUTOMATION:
        return AUTOMATION_BLUEPRINT_SCHEMA
    if domain == FunctionalDomain.TEMPLATE:
        if TEMPLATE_BLUEPRINT_SCHEMA is not None:
            return TEMPLATE_BLUEPRINT_SCHEMA
        return BLUEPRINT_SCHEMA
    return BLUEPRINT_SCHEMA


def _deterministic_key_sort(k: object) -> tuple[str, str]:
    """Sort key tuple providing deterministic ordering across distinct types.

    Args:
        k: Dictionary key to sort.

    Returns:
        Tuple of (str representation, type qualname).

    """
    return (str(k), type(k).__qualname__)


def _sort_mapping_recursive(item: object) -> object:
    """Recursively sort dictionary keys in mapping and list structures.

    Args:
        item: The dictionary, list, or primitive object to recursively sort.

    Returns:
        The recursively key-sorted structure.

    """
    if isinstance(item, dict):
        return {
            k: _sort_mapping_recursive(item[k])
            for k in sorted(item.keys(), key=_deterministic_key_sort)
        }
    if isinstance(item, list):
        return [_sort_mapping_recursive(sub_item) for sub_item in item]
    return item


def _normalize_none_selectors(data: object) -> None:
    """Normalize selector configurations that are None to empty mappings.

    Ensures that empty selectors (e.g. text: None) are converted to empty
    mappings (e.g. text: {}) prior to schema validation and serialization.

    Args:
        data: The blueprint data structure or subsection to normalize in place.

    """
    if isinstance(data, dict):
        if CONF_BLUEPRINT in data:
            bp_dict = data.get(CONF_BLUEPRINT)
            if isinstance(bp_dict, dict) and CONF_INPUT in bp_dict:
                _normalize_none_selectors(bp_dict[CONF_INPUT])
            return
        selector_data = data.get(_CONF_SELECTOR)
        if isinstance(selector_data, dict):
            for sel_type, sel_val in list(selector_data.items()):
                if sel_val is None:
                    selector_data[sel_type] = {}
        for value in data.values():
            if isinstance(value, (dict, list)):
                _normalize_none_selectors(value)
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, (dict, list)):
                _normalize_none_selectors(item)


def _sort_selector_keys(data: object) -> None:
    """Sort dictionary keys inside selector definitions deterministically.

    Ensures that permutations of selector options (e.g. multiline vs multiple)
    and nested filter keys produce identical canonical YAML and SHA-256 hashes.

    Args:
        data: The blueprint data structure or subsection to sort in place.

    """
    if isinstance(data, dict):
        if CONF_BLUEPRINT in data:
            bp_dict = data.get(CONF_BLUEPRINT)
            if isinstance(bp_dict, dict) and CONF_INPUT in bp_dict:
                _sort_selector_keys(bp_dict[CONF_INPUT])
            return
        selector_data = data.get(_CONF_SELECTOR)
        if isinstance(selector_data, dict):
            for sel_type, sel_val in list(selector_data.items()):
                if isinstance(sel_val, (dict, list)):
                    selector_data[sel_type] = _sort_mapping_recursive(sel_val)
        for value in data.values():
            if isinstance(value, (dict, list)):
                _sort_selector_keys(value)
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, (dict, list)):
                _sort_selector_keys(item)


def ensure_source_url(
    content: object,
    source_url: object = None,
    *,
    expected_domain: object = None,
    sort_selectors: bool = False,
    core_parity: bool = False,
) -> str:
    """Ensure source_url is present in blueprint metadata and format canonical YAML.

    Replicates the storage format produced by Home Assistant Core's native
    blueprint importer: parses YAML, validates via models.Blueprint with schema,
    updates metadata in place, and serializes using bp.yaml().

    Args:
        content: Raw YAML blueprint content string.
        source_url: Canonical source URL string to ensure in metadata.
        expected_domain: Optional functional domain string.
        sort_selectors: Whether to sort selector keys (default: False).
        core_parity: Whether to emit Home Assistant Core's exact import
            serialization. When False, empty selectors are stabilized so
            repeated serialization converges to the same output on every
            supported Home Assistant version.

    Returns:
        Canonical YAML string aligned with Home Assistant Core on disk.

    Raises:
        HomeAssistantError: If YAML parsing or serialization fails.
        InvalidBlueprint: If blueprint structure or schema validation fails.

    """
    if not isinstance(content, str):
        _LOGGER.debug("Non-string content provided to ensure_source_url")
        return ""

    if not isinstance(source_url, str) or not source_url.strip():
        _LOGGER.debug("Non-string source_url provided to ensure_source_url")
        return normalize_content(content)

    clean_url = source_url.strip()

    try:
        parsed = yaml_util.parse_yaml(content)
    except HomeAssistantError as err:
        _LOGGER.warning("Invalid blueprint structure or YAML parse error: %s", err)
        raise HomeAssistantError(f"Failed to parse blueprint YAML: {err}") from err

    if not isinstance(parsed, dict) or CONF_BLUEPRINT not in parsed:
        _LOGGER.warning("Invalid blueprint structure: missing '%s' mapping", CONF_BLUEPRINT)
        raise InvalidBlueprint(
            str(expected_domain) if expected_domain else None,
            None,
            parsed if isinstance(parsed, dict) else {},
            f"Missing '{CONF_BLUEPRINT}' key",
        )

    bp_meta = parsed.get(CONF_BLUEPRINT)
    if not isinstance(bp_meta, dict):
        _LOGGER.warning(
            "Invalid blueprint structure: '%s' must be a dictionary",
            CONF_BLUEPRINT,
        )
        raise InvalidBlueprint(
            str(expected_domain) if expected_domain else None,
            None,
            parsed,
            f"'{CONF_BLUEPRINT}' must be a dictionary",
        )

    domain_was_absent = CONF_DOMAIN not in bp_meta
    domain = bp_meta.get(CONF_DOMAIN) or (
        str(expected_domain) if expected_domain is not None else FunctionalDomain.AUTOMATION
    )
    if domain_was_absent:
        bp_meta[CONF_DOMAIN] = str(domain)
    if not core_parity:
        _normalize_none_selectors(parsed)
    try:
        bp = models.Blueprint(
            parsed,
            expected_domain=str(domain) if domain else None,
            schema=BLUEPRINT_SCHEMA,
        )
        bp.update_metadata(source_url=clean_url)
        if sort_selectors:
            _sort_selector_keys(bp.data)
        original_data = getattr(bp, "_original_data", None)
        original_meta = (
            original_data.get(CONF_BLUEPRINT) if isinstance(original_data, dict) else None
        )
        if core_parity and isinstance(original_meta, dict):
            original_meta[CONF_SOURCE_URL] = clean_url
        if domain_was_absent:
            bp.data[CONF_BLUEPRINT].pop(CONF_DOMAIN, None)
            if isinstance(original_meta, dict):
                original_meta.pop(CONF_DOMAIN, None)
        if not core_parity:
            canonical_meta = bp.data.get(CONF_BLUEPRINT)
            canonical_input = (
                canonical_meta.get(CONF_INPUT) if isinstance(canonical_meta, dict) else None
            )
            if (
                isinstance(canonical_input, Mapping)
                and not canonical_input
                and isinstance(canonical_meta, dict)
                and CONF_SOURCE_URL in canonical_meta
            ):
                # Home Assistant serializes an empty ``input`` mapping differently
                # depending on whether the source already contained ``source_url``:
                # the schema default is appended before or after the URL. Pin the
                # empty input ahead of ``source_url`` so canonical output and
                # semantic hashes stay identical for raw and Core-imported content.
                canonical_meta[CONF_SOURCE_URL] = canonical_meta.pop(CONF_SOURCE_URL)
            if isinstance(original_data, dict):
                # Home Assistant 2026.12 serializes the original parsed data to
                # preserve formatting, while older releases serialize validated data.
                # Replace the retained original with the canonical mapping so every
                # supported release produces identical normalized output.
                original_data.clear()
                original_data.update(bp.data)
        return bp.yaml()
    except (InvalidBlueprint, vol.Invalid) as err:
        _LOGGER.warning("Invalid blueprint structure or schema validation: %s", err)
        if isinstance(err, InvalidBlueprint):
            raise
        raise InvalidBlueprint(
            str(domain) if domain else None,
            None,
            parsed,
            str(err),
        ) from err
    except Exception as err:
        _LOGGER.error("Failed to serialize blueprint YAML via Home Assistant Core: %s", err)
        raise HomeAssistantError(f"Failed to serialize blueprint YAML: {err}") from err


def hash_content(
    content: str,
    source_url: object = None,
    already_normalized: bool = False,
    *,
    expected_domain: object = None,
) -> str:
    """Calculate a deterministic SHA-256 hash of normalized content.

    Args:
        content: The raw YAML string to hash.
        source_url: Optional source URL to trigger identity-aware hashing.
        already_normalized: If True, bypass normalization steps and hash raw content.
        expected_domain: Optional functional domain string.

    Returns:
        The SHA-256 hex digest of the normalized content.

    """
    if already_normalized:
        return hashlib.sha256(content.encode(_UTF8_ENCODING)).hexdigest()

    if not isinstance(source_url, str) or not source_url.strip():
        return hashlib.sha256(normalize_content(content).encode(_UTF8_ENCODING)).hexdigest()

    canonical_source_url = canonicalize_source_url(source_url)
    try:
        normalized = ensure_source_url(
            content,
            canonical_source_url,
            expected_domain=expected_domain,
            sort_selectors=True,
        )
    except (HomeAssistantError, InvalidBlueprint) as err:
        _LOGGER.debug(
            "Invalid blueprint structure or schema validation for %s: %s",
            redact_url(canonical_source_url),
            err,
        )
        normalized = normalize_content(content)
    return hashlib.sha256(normalized.encode(_UTF8_ENCODING)).hexdigest()


def extract_blueprint_text(content: str) -> str:
    """Extract only the blueprint block text to avoid parsing huge YAMLs.

    Args:
        content: Full YAML file content string.

    Returns:
        Extracted blueprint block string or full content.

    """
    lines = content.splitlines(keepends=True)
    blueprint_lines: list[str] = []
    in_blueprint = False
    for line in lines:
        if line.startswith("blueprint:"):
            in_blueprint = True
            blueprint_lines.append(line)
        elif in_blueprint:
            if line.strip() and line[0] not in (" ", "\t", "#"):
                break
            blueprint_lines.append(line)
    return "".join(blueprint_lines) if in_blueprint else content


def get_blueprint_block(
    path: str,
    content: str | None = None,
    parsed_data: dict[str, object] | None = None,
) -> dict[str, object] | None:
    """Extract the blueprint block from YAML content or pre-parsed data.

    Args:
        path: Path to the blueprint file on disk.
        content: Raw YAML content string (optional).
        parsed_data: Pre-parsed dictionary (optional).

    Returns:
        The blueprint dictionary block, or None if invalid.

    """
    parsed = parsed_data
    if not parsed and content:
        content_to_parse = extract_blueprint_text(content)
        try:
            parsed = yaml_util.parse_yaml(content_to_parse)
        except HomeAssistantError:
            try:
                parsed = yaml_util.parse_yaml(content)
            except HomeAssistantError as err:
                _LOGGER.warning("Failed to parse blueprint at %s", path)
                _LOGGER.debug("Blueprint parse error at %s: %s", path, err)
                return None

    if not isinstance(parsed, dict):
        _LOGGER.debug(
            "Skipping blueprint at %s: parsed YAML is not a mapping (got %s)",
            path,
            type(parsed).__name__,
        )
        return None

    if CONF_BLUEPRINT not in parsed:
        _LOGGER.debug(
            "Skipping blueprint at %s: missing top-level 'blueprint' key",
            path,
        )
        return None

    bp_info = parsed[CONF_BLUEPRINT]
    if not isinstance(bp_info, dict):
        _LOGGER.debug(
            "Skipping blueprint at %s: 'blueprint' key is not a mapping (got %s)",
            path,
            type(bp_info).__name__,
        )
        return None

    return {str(k): v for k, v in bp_info.items()} if isinstance(bp_info, dict) else None


def read_and_diff(
    local_path: str,
    remote_text: str,
    source_url: str,
    expected_domain: object = None,
) -> str:
    """Read and diff local vs remote content with normalization.

    Args:
        local_path: Path to the local blueprint file.
        remote_text: Raw remote content fetched from Git.
        source_url: The source URL to ensure is present in the remote.
        expected_domain: Optional functional domain string.

    Returns:
        A unified diff string.

    """
    with open(local_path, encoding=_UTF8_ENCODING) as f:
        local_text = f.read()

    return diff_blueprint_texts(local_text, local_path, remote_text, source_url, expected_domain)


def diff_blueprint_texts(
    local_text: str | None,
    local_path: str,
    remote_text: str,
    source_url: str,
    expected_domain: object = None,
) -> str:
    """Diff already-read local text against remote content with normalization.

    Callers that must bind the diff to a reviewed revision pass the exact
    text they captured a precondition from, or None for confirmed absence.
    """
    domain = expected_domain
    if domain is None:
        normalized_path = local_path.replace("\\", "/")
        for d in ("automation", "script", "template"):
            if f"/blueprints/{d}/" in normalized_path or normalized_path.startswith(f"{d}/"):
                domain = d
                break

    if local_text is not None:
        local_text = ensure_source_url(local_text, source_url, expected_domain=domain)
    remote_text = ensure_source_url(remote_text, source_url, expected_domain=domain)

    local_lines = local_text.splitlines(keepends=True) if local_text is not None else []
    remote_lines = remote_text.splitlines(keepends=True)
    return "".join(
        difflib.unified_diff(
            local_lines,
            remote_lines,
            fromfile="local",
            tofile="remote",
        )
    )


def get_affected_entities(
    configs: Mapping[str, Mapping[str, object]],
    key: str,
) -> list[str]:
    """Find entities using a specific input key.

    Args:
        configs: Mapping of entity_id -> input mapping.
        key: Input key name.

    Returns:
        List of entity IDs using the input key.

    """
    return [eid for eid, inputs in configs.items() if key in inputs]


def is_input_mandatory(props: object) -> bool:
    """Check if an input schema property dictionary represents a mandatory input.

    Args:
        props: Input schema properties dictionary.

    Returns:
        True if the input is mandatory.

    """
    if not isinstance(props, dict):
        return True
    if _CONF_MANDATORY in props:
        return bool(props.get(_CONF_MANDATORY))
    return CONF_DEFAULT not in props


def detect_new_mandatory_inputs(
    old_schema: Mapping[str, object],
    new_schema: Mapping[str, object],
) -> list[StructuredRisk]:
    """Detect new mandatory inputs introduced in the schema.

    Args:
        old_schema: Previous schema dictionary.
        new_schema: New schema dictionary.

    Returns:
        List of structured risks for new mandatory inputs.

    """
    risks: list[StructuredRisk] = []
    for key, props in new_schema.items():
        if is_input_mandatory(props):
            old_props = old_schema.get(key)
            old_mandatory = is_input_mandatory(old_props) if old_props is not None else False
            if not old_mandatory:
                risks.append({"type": BlueprintRiskType.NEW_MANDATORY, "args": {CONF_INPUT: key}})
    return risks


def detect_missing_inputs(
    new_schema: Mapping[str, Mapping[str, object]],
    configs: Mapping[str, Mapping[str, object]],
) -> list[StructuredRisk]:
    """Detect missing mandatory inputs for existing entities.

    Args:
        new_schema: New schema dictionary.
        configs: Existing entity configurations.

    Returns:
        List of structured risks for missing mandatory inputs.

    """
    risks: list[StructuredRisk] = []
    for entity_id, inputs in configs.items():
        risks.extend(
            {
                "type": BlueprintRiskType.MISSING_INPUT,
                "args": {"entity": entity_id, CONF_INPUT: key},
            }
            for key, props in new_schema.items()
            if is_input_mandatory(props) and key not in inputs
        )
    return risks


def dedupe_risks(risks: Iterable[StructuredRisk]) -> list[StructuredRisk]:
    """De-duplicate risks by type and arguments.

    Args:
        risks: An iterable of structured risks.

    Returns:
        A list of unique structured risks.

    """
    seen: set[tuple[BlueprintRiskType, bytes]] = set()
    unique_risks: list[StructuredRisk] = []
    for risk in risks:
        if not isinstance(risk, dict) or "type" not in risk or "args" not in risk:
            _LOGGER.debug("Skipping malformed risk: %s", risk)
            continue

        key = (
            risk["type"],
            orjson.dumps(risk["args"], option=orjson.OPT_SORT_KEYS),
        )
        if key not in seen:
            seen.add(key)
            unique_risks.append(risk)
    return unique_risks


@dataclass
class _YamlMappingFrame:
    """One collection frame while walking the YAML event stream."""

    kind: str
    path: tuple[str, ...]
    keys: list[tuple[str, str, str, int, str, bool]]
    expecting_key: bool = False
    pending_key: str | None = None
    path_indents: tuple[int, ...] = ()
    pending_indent: int = 0


def _iter_yaml_mappings(
    content: str,
    editable_lines: set[int] | None = None,
    root_sections: dict[int, str] | None = None,
) -> Iterator[tuple[tuple[str, ...], list[tuple[str, str, str, int, str, bool]], tuple[int, ...]]]:
    """Yield ``(ancestor_key_path, key_identities, ancestor_indents)`` per mapping.

    Each key identity is ``(tag, value, style, key_indent, emitter_key, editable)``:
    the decoded value plus its scalar style (so projected identities can
    be re-resolved under the emitted style), the key column after any
    sequence dash and whitespace, the raw inner spelling
    the emitter matches renames against (quotes stripped, escapes intact),
    and whether the emitter's per-line parse sees this key at a rename
    site (same-line colon whose token matches). Yields nothing on bad YAML.
    """
    try:
        events = list(yaml.parse(content))
    except (yaml.YAMLError, RecursionError):
        return
    # Match PyYAML's line breaks so Mark.line indexes these bounds directly.
    lines: list[tuple[int, str | None]] = []
    line_start = 0
    for line_break in re.finditer(r"\r\n|[\r\n\x85\u2028\u2029]|\Z", content):
        line = content[line_start : line_break.start()]
        stripped = line.lstrip()
        after_dash = stripped[2:].lstrip() if stripped.startswith("- ") else stripped
        token, sep, _ = after_dash.partition(":")
        lines.append((len(line) - len(after_dash), token.strip().strip("'\"") if sep else None))
        line_start = line_break.end()
    stack: list[_YamlMappingFrame] = []
    resolver = yaml.resolver.Resolver()

    # Anchored scalar identities, so an alias used as a key resolves to the
    # anchored scalar instead of desyncing key/value slot tracking.
    def _scalar_tag(event: yaml.ScalarEvent) -> str:
        """Resolve quoted and plain scalars just as the composer does."""
        if event.tag not in (None, "!"):
            return str(event.tag)
        return str(
            resolver.resolve(yaml.ScalarNode, str(event.value), event.implicit or (True, True))
        )

    anchors: dict[str, tuple[str, str, str]] = {}
    for event in events:
        if isinstance(event, yaml.ScalarEvent) and getattr(event, "anchor", None):
            anchors[str(event.anchor)] = (
                _scalar_tag(event),
                str(event.value),
                str(event.style or ""),
            )
        if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
            path: tuple[str, ...] = ()
            path_indents: tuple[int, ...] = ()
            if stack:
                parent = stack[-1]
                path = parent.path + ((parent.pending_key,) if parent.pending_key else ())
                path_indents = parent.path_indents + (
                    (parent.pending_indent,) if parent.pending_key else ()
                )
                if parent.kind == "mapping":
                    parent.expecting_key = False
            if getattr(event, "anchor", None):
                anchors[str(event.anchor)] = ("__complex__", str(event.anchor), "")
            if isinstance(event, yaml.MappingStartEvent):
                stack.append(
                    _YamlMappingFrame(
                        "mapping", path, [], expecting_key=True, path_indents=path_indents
                    )
                )
            else:
                stack.append(_YamlMappingFrame("sequence", path, [], path_indents=path_indents))
        elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
            if not stack:
                continue
            frame = stack.pop()
            if frame.kind == "mapping":
                yield frame.path, list(frame.keys), frame.path_indents
            if stack and stack[-1].kind == "mapping":
                stack[-1].expecting_key = True
                stack[-1].pending_key = None
                stack[-1].pending_indent = 0
        elif isinstance(event, yaml.AliasEvent) and stack and stack[-1].kind == "mapping":
            frame = stack[-1]
            if frame.expecting_key:
                anchor = anchors.get(str(event.anchor or ""))
                indent, editable_key = (
                    lines[event.start_mark.line] if event.start_mark is not None else (0, None)
                )
                raw_token = (
                    content[event.start_mark.index : event.end_mark.index]
                    if event.start_mark is not None and event.end_mark is not None
                    else str(event.anchor or "")
                )
                emitter_key = raw_token.strip().strip("'\"")
                if anchor is not None and anchor[0] != "__complex__":
                    identity_tag, key_value, key_style = anchor
                else:
                    identity_tag, key_value, key_style = ("__alias__", str(event.anchor or ""), "")
                frame.keys.append(
                    (
                        str(identity_tag),
                        str(key_value),
                        str(key_style or ""),
                        indent,
                        emitter_key,
                        editable_key == emitter_key,
                    )
                )
                frame.pending_key = key_value if isinstance(key_value, str) else None
                if len(stack) == 1 and root_sections is not None and event.start_mark is not None:
                    root_sections[event.start_mark.line] = frame.pending_key or ""
                frame.pending_indent = indent
                frame.expecting_key = False
            else:
                # Alias value consumed; the next scalar is a key.
                frame.expecting_key = True
                frame.pending_key = None
                frame.pending_indent = 0
        elif isinstance(event, yaml.ScalarEvent) and stack and stack[-1].kind == "mapping":
            frame = stack[-1]
            if frame.expecting_key:
                identity_tag = _scalar_tag(event)
                indent, editable_key = (
                    lines[event.start_mark.line] if event.start_mark is not None else (0, None)
                )
                raw_token = (
                    content[event.start_mark.index : event.end_mark.index]
                    if event.start_mark is not None and event.end_mark is not None
                    else str(event.value)
                )
                emitter_key = raw_token.strip().strip("'\"")
                if (
                    editable_lines is not None
                    and event.start_mark is not None
                    and editable_key == emitter_key
                ):
                    editable_lines.add(event.start_mark.line)
                frame.keys.append(
                    (
                        str(identity_tag),
                        str(event.value),
                        str(event.style or ""),
                        indent,
                        emitter_key,
                        editable_key == emitter_key,
                    )
                )
                # The line emitter recognizes root sections by raw spelling.
                if len(stack) == 1 and root_sections is not None and event.start_mark is not None:
                    root_sections[event.start_mark.line] = emitter_key
                frame.pending_key = emitter_key if len(stack) == 1 else event.value
                frame.pending_indent = indent
                frame.expecting_key = False
            else:
                # Scalar value consumed; the next scalar is a key.
                frame.expecting_key = True
                frame.pending_key = None
                frame.pending_indent = 0
    return


def _yaml_constructed_key(tag: str, value: str) -> object:
    """Construct the Python mapping key the pinned loader builds for a scalar.

    Collisions follow constructed-key semantics (``01``/``0x1``/``1`` are
    all int ``1``; ``on``/``true`` are ``True``) while ``1`` and ``"1"``
    stay distinct. Falls back to the raw ``(tag, value)`` pair when the
    loader cannot construct the scalar.
    """
    try:
        loader = yaml.SafeLoader("")
        return loader.construct_object(yaml.ScalarNode(tag, value), deep=True)
    except Exception:
        return ("__yaml_raw_key__", tag, value)


def _yaml_has_duplicate_keys(content: str) -> bool:
    """Return whether any YAML mapping repeats a constructed key identity."""
    for _path, keys, _indents in _iter_yaml_mappings(content):
        constructed = [
            _yaml_constructed_key(tag, value) for tag, value, _style, _i, _raw, _editable in keys
        ]
        if len(constructed) != len(set(constructed)):
            return True
    return False


def _yaml_rename_collides(
    content: str,
    dynamic_replacements: Mapping[str, str] | None,
    editable_lines: set[int] | None = None,
    root_sections: dict[int, str] | None = None,
) -> bool:
    """Return whether a planned key rename would collide within one mapping.

    Each key is projected through the one-pass rewrite exactly as the
    emitter applies it (dynamic replacement once, then the fixed
    service/data or platform rename for its context); a collision exists
    only when two projected keys in one mapping become identical.
    """
    dynamic = dynamic_replacements or {}
    resolver = yaml.resolver.Resolver()
    for path, keys, path_indents in _iter_yaml_mappings(content, editable_lines, root_sections):
        # Mirror the emitter: a parent renamed into a payload key (e.g.
        # ``custom_data`` -> ``data``) makes its children payload keys.
        projected_path = tuple(
            dynamic[ancestor]
            if ancestor in dynamic and ancestor not in _FIXED_MODERNIZATION_KEYS
            else ancestor
            for ancestor in path
        )
        if any(ancestor in _PAYLOAD_ANCESTOR_KEYS for ancestor in projected_path):
            continue
        # Root-section eligibility mirrors the emitter.
        if not path or (
            path[0] not in _ACTION_PATH_SEGMENTS and path[0] not in _TRIGGER_PATH_SEGMENTS
        ):
            continue
        root_is_trigger = path[0] in _TRIGGER_PATH_SEGMENTS
        root_is_action = path[0] in _ACTION_PATH_SEGMENTS
        emitted: list[object] = []
        for tag, value, style, key_indent, emitter_key, editable in keys:
            # A column-zero dash still introduces an indented key.
            trigger_context = (root_is_trigger and key_indent > 0) or any(
                ancestor in _TRIGGER_PATH_SEGMENTS and ancestor_indent < key_indent
                for ancestor, ancestor_indent in zip(path, path_indents, strict=True)
            )
            action_context = root_is_action and key_indent > 0 and not trigger_context
            projected = value
            if editable and (action_context or trigger_context):
                # Renames key off the emitter's raw spelling, not the
                # decoded value: an escaped spelling is never renamed.
                if emitter_key in dynamic and emitter_key not in _FIXED_MODERNIZATION_KEYS:
                    projected = dynamic[emitter_key]
                if projected != value or emitter_key == value:
                    if trigger_context:
                        if projected == CONF_PLATFORM:
                            projected = CONF_TRIGGER
                    elif projected in (CONF_SERVICE, CONF_SERVICE_TEMPLATE):
                        projected = CONF_ACTION
                    elif projected == "data_template":
                        projected = "data"
            if projected == value:
                # Unchanged keys keep their source tag.
                emitted_tag = tag
            else:
                # Renamed keys re-resolve under emitted style.
                emitted_tag = (
                    "tag:yaml.org,2002:str"
                    if style in ("'", '"')
                    else str(resolver.resolve(yaml.ScalarNode, projected, (True, False)))
                )
            emitted.append(_yaml_constructed_key(emitted_tag, projected))
        if len(emitted) != len(set(emitted)):
            return True
    return False


def inspect_blueprint_yaml_ast(content: str) -> tuple[str | None, set[int]]:
    """Inspect blueprint YAML event stream for unsupported constructs and block scalars.

    Performs a single-pass scan of the PyYAML event stream to:
    1. Reject constructs that cannot be safely restructured via line-oriented preservation
       (anchors '&', aliases '*', and flow-style mappings in action/trigger blocks).
    2. Identify line indices inside literal ('|') and folded ('>') multiline block scalars
       to prevent restructuring within scalar string bodies.

    Args:
        content: Raw YAML blueprint content string.

    Returns:
        Tuple of (unsupported_reason, block_scalar_lines).
        unsupported_reason is None if supported, or a descriptive string if not.
        block_scalar_lines is a set of 0-indexed line numbers inside block scalars.

    """
    try:
        events = list(yaml.parse(content))
    except yaml.error.YAMLError as err:
        return f"Invalid YAML syntax: {err}", set()
    except Exception as err:
        return f"YAML parsing failed: {err}", set()

    current_root_section: str | None = None
    depth = 0
    in_action_or_trigger = False
    unsupported_reason: str | None = None
    scalar_lines: set[int] = set()

    for ev in events:
        if isinstance(ev, yaml.ScalarEvent) and getattr(ev, "style", None) in ("|", ">"):
            end_line = ev.end_mark.line + (1 if ev.end_mark.column > 0 else 0)
            for line_num in range(ev.start_mark.line + 1, end_line):
                scalar_lines.add(line_num)

        if unsupported_reason is not None:
            continue

        if isinstance(ev, yaml.AliasEvent):
            unsupported_reason = (
                "Blueprint contains YAML aliases (*), which cannot be safely modernized "
                "automatically"
            )
            continue

        if getattr(ev, "anchor", None) is not None:
            unsupported_reason = (
                "Blueprint contains YAML anchors (&), which cannot be safely modernized "
                "automatically"
            )
            continue

        if isinstance(ev, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
            depth += 1
        elif isinstance(ev, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
            depth -= 1
            if depth <= 1:
                current_root_section = None
                in_action_or_trigger = False

        if isinstance(ev, yaml.ScalarEvent) and depth == 1:
            current_root_section = ev.value
            in_action_or_trigger = current_root_section in (
                CONF_ACTION,
                "actions",
                "sequence",
                CONF_TRIGGER,
                CONF_TRIGGERS,
            )

        if (
            in_action_or_trigger
            and getattr(ev, "flow_style", None) is True
            and isinstance(ev, yaml.MappingStartEvent)
        ):
            unsupported_reason = (
                f"Blueprint contains flow-style mapping in '{current_root_section}' "
                "section, which cannot be safely modernized automatically"
            )

    return unsupported_reason, scalar_lines


def detect_unsupported_yaml_constructs(content: str) -> str | None:
    """Detect YAML constructs unsupported for safe automated modernization.

    Inspects the PyYAML event stream to reject constructs that cannot be safely
    restructured via line-oriented preservation, including anchors, aliases,
    and flow-style mappings in executable action/trigger blocks.

    Args:
        content: Raw YAML blueprint content string.

    Returns:
        Human-readable reason string if an unsupported construct is detected,
        or None if the YAML structure is supported.

    """
    reason, _ = inspect_blueprint_yaml_ast(content)
    return reason


def modernize_legacy_blueprint_yaml(
    content: str,
    domain: FunctionalDomain | str | None = None,
    dynamic_replacements: Mapping[str, str] | None = None,
    env: TemplateEnvironment | None = None,
) -> str:
    """Modernize legacy blueprint YAML syntax to current Home Assistant standards.

    Applies deterministic structural and AST-safe transformations:
    - Rejects unsupported constructs (anchors, aliases, flow mappings) upfront
    - Constrains key rewrites strictly to parsed action and trigger node contexts
    - Preserves variables, trigger_variables, blueprint metadata, and multiline scalars
    - Handles quoted keys ('service':, "platform":, etc.) consistently
    - Renames legacy 'service_template:' and 'service:' to 'action:'
    - Renames legacy 'data_template:' to 'data:'
    - Replaces deprecated trigger 'platform:' keywords with 'trigger:' dynamically
    - Replaces disallowed Jinja2 math module calls with supported filters/functions
    - Adds missing default arguments to '| float' and '| int' filters
    - Wraps top-level action target parameters under 'target:'
    - Applies dynamic key replacements discovered from structural schema diffs

    Args:
        content: Raw YAML blueprint content string.
        domain: Functional domain (automation, script, template).
        dynamic_replacements: Optional map of old key names to new replacement keys.
        env: Running HA template environment, when available.

    Returns:
        Modernized YAML string.

    """
    unsupported_reason, ast_scalar_lines = inspect_blueprint_yaml_ast(content)
    if unsupported_reason:
        _LOGGER.debug("Safe blueprint YAML modernization skipped: %s", unsupported_reason)
        return content

    try:
        yaml_util.parse_yaml(content)
    except (
        HomeAssistantError,
        ValueError,
        KeyError,
        AttributeError,
        IndexError,
        RecursionError,
    ) as err:
        _LOGGER.debug("Blueprint YAML parsing failed prior to modernization: %s", err)
        return content

    editable_lines: set[int] = set()
    root_sections: dict[int, str] = {}
    if _yaml_rename_collides(content, dynamic_replacements, editable_lines, root_sections):
        _LOGGER.debug("Blueprint YAML rename would collide, reverting to original")
        return content

    lines = content.splitlines(keepends=True)
    res_lines: list[str] = []

    ancestor_indents: list[tuple[int, str]] = []
    current_root_section: str | None = None

    for idx, line in enumerate(lines):
        if idx in root_sections:
            current_root_section = root_sections[idx]
            ancestor_indents.clear()
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            res_lines.append(line)
            continue

        if idx not in editable_lines or idx in ast_scalar_lines:
            res_lines.append(line)
            continue

        in_action_section = current_root_section in _ACTION_PATH_SEGMENTS
        in_trigger_section = current_root_section in _TRIGGER_PATH_SEGMENTS

        raw_l = line.lstrip()
        has_dash = raw_l.startswith("- ")
        after_dash = raw_l[2:].lstrip() if has_dash else raw_l
        key_indent = len(line) - len(after_dash)
        key_token, sep, after_sep = after_dash.partition(":")

        # Pop ancestor indentation levels that have been exited
        while ancestor_indents and key_indent <= ancestor_indents[-1][0]:
            ancestor_indents.pop()

        ancestor_keys = {k for _, k in ancestor_indents}
        is_payload_context = bool(ancestor_keys.intersection(_PAYLOAD_ANCESTOR_KEYS))

        val_clean = after_sep.split("#", 1)[0].strip()
        clean_key = key_token.strip().strip("'\"")

        is_single_quoted = key_token.strip().startswith("'") and key_token.strip().endswith("'")
        is_double_quoted = key_token.strip().startswith('"') and key_token.strip().endswith('"')
        quote_char = "'" if is_single_quoted else ('"' if is_double_quoted else "")

        is_trigger_context = bool(
            (in_trigger_section and key_indent > 0)
            or ancestor_keys.intersection(_TRIGGER_PATH_SEGMENTS)
        )
        is_action_context = bool(in_action_section and key_indent > 0 and not is_trigger_context)

        # Dynamic schema migrations
        if (
            dynamic_replacements
            and (is_action_context or is_trigger_context)
            and not is_payload_context
            and sep
            and clean_key in dynamic_replacements
            and clean_key not in _FIXED_MODERNIZATION_KEYS
        ):
            new_key = dynamic_replacements[clean_key]
            line = f"{line[:key_indent]}{quote_char}{new_key}{quote_char}:{after_sep}"
            raw_l = line.lstrip()
            has_dash = raw_l.startswith("- ")
            after_dash = raw_l[2:].lstrip() if has_dash else raw_l
            key_token, sep, after_sep = after_dash.partition(":")
            clean_key = key_token.strip().strip("'\"")
            is_single_quoted = key_token.strip().startswith("'") and key_token.strip().endswith("'")
            is_double_quoted = key_token.strip().startswith('"') and key_token.strip().endswith('"')
            quote_char = "'" if is_single_quoted else ('"' if is_double_quoted else "")

        # Service / data template modernization (strictly in action context)
        if is_action_context and not is_payload_context and sep:
            if clean_key in ("service_template", CONF_SERVICE):
                line = f"{line[:key_indent]}{quote_char}{CONF_ACTION}{quote_char}:{after_sep}"
                raw_l = line.lstrip()
                has_dash = raw_l.startswith("- ")
                after_dash = raw_l[2:].lstrip() if has_dash else raw_l
                key_token, sep, after_sep = after_dash.partition(":")
                clean_key = key_token.strip().strip("'\"")
                is_single_quoted = key_token.strip().startswith("'") and key_token.strip().endswith(
                    "'"
                )
                is_double_quoted = key_token.strip().startswith('"') and key_token.strip().endswith(
                    '"'
                )
                quote_char = "'" if is_single_quoted else ('"' if is_double_quoted else "")
            elif clean_key == "data_template":
                line = f"{line[:key_indent]}{quote_char}data{quote_char}:{after_sep}"
                raw_l = line.lstrip()
                has_dash = raw_l.startswith("- ")
                after_dash = raw_l[2:].lstrip() if has_dash else raw_l
                key_token, sep, after_sep = after_dash.partition(":")
                clean_key = key_token.strip().strip("'\"")
                is_single_quoted = key_token.strip().startswith("'") and key_token.strip().endswith(
                    "'"
                )
                is_double_quoted = key_token.strip().startswith('"') and key_token.strip().endswith(
                    '"'
                )
                quote_char = "'" if is_single_quoted else ('"' if is_double_quoted else "")

        # Trigger platform modernization (strictly in trigger context)
        if is_trigger_context and not is_payload_context and sep and clean_key == "platform":
            line = f"{line[:key_indent]}{quote_char}{CONF_TRIGGER}{quote_char}:{after_sep}"
            raw_l = line.lstrip()
            has_dash = raw_l.startswith("- ")
            after_dash = raw_l[2:].lstrip() if has_dash else raw_l
            key_token, sep, after_sep = after_dash.partition(":")
            clean_key = key_token.strip().strip("'\"")

        # Record ancestor for child lines
        if sep and val_clean == "" and clean_key:
            ancestor_indents.append((key_indent, clean_key))

        res_lines.append(line)

    wrapped_lines = _wrap_action_target_blocks(
        res_lines, _HA_TARGET_FIELD_KEYS, skipped_line_indices=ast_scalar_lines
    )
    # Jinja per-scalar, action/trigger sections only.
    output = _modernize_yaml_scalar_values("".join(wrapped_lines), domain, env)

    # Round-trip check: valid YAML, no duplicate keys.
    if output != content:
        try:
            yaml_util.parse_yaml(output)
        except (
            HomeAssistantError,
            ValueError,
            KeyError,
            AttributeError,
            IndexError,
            RecursionError,
        ):
            _LOGGER.debug("Modernized YAML candidate failed parsing, reverting to original")
            return content
        if _yaml_has_duplicate_keys(output):
            _LOGGER.debug("Modernized YAML candidate has duplicate keys, reverting")
            return content

    return output
