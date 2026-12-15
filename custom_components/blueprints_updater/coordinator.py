"""Data coordinator for Blueprints Updater."""

import asyncio
import contextlib
import copy
import hashlib
import logging
import os
import random
import re
import secrets
import socket
import stat
import time
import warnings
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Generator,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field, replace
from datetime import timedelta
from difflib import unified_diff
from functools import partial
from http import HTTPStatus
from types import EllipsisType
from typing import Any, Final, Literal, Self, TypedDict, TypeGuard, TypeVar
from urllib.parse import unquote, urlparse
from warnings import WarningMessage

import orjson
from homeassistant.components.automation import EVENT_AUTOMATION_RELOADED, blueprint_in_automation
from homeassistant.components.automation.config import (
    ValidationStatus as AutomationValidationStatus,
)
from homeassistant.components.automation.config import (
    async_validate_config_item as async_validate_automation_config,
)
from homeassistant.components.automation.const import CONF_TRIGGER_VARIABLES
from homeassistant.components.blueprint.const import (
    CONF_BLUEPRINT,
    CONF_INPUT,
)
from homeassistant.components.blueprint.errors import InvalidBlueprint
from homeassistant.components.blueprint.models import Blueprint, BlueprintInputs
from homeassistant.components.script import blueprint_in_script
from homeassistant.components.script.config import (
    ValidationStatus as ScriptValidationStatus,
)
from homeassistant.components.script.config import (
    async_validate_config_item as async_validate_script_config,
)
from homeassistant.components.template.config import (
    async_validate_config_section as async_validate_template_config,
)
from homeassistant.components.template.helpers import blueprint_in_template
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_DOMAIN,
    ATTR_SERVICE,
    CONF_ACTION,
    CONF_CHOOSE,
    CONF_CONDITION,
    CONF_DEFAULT,
    CONF_DESCRIPTION,
    CONF_ENABLED,
    CONF_EVENT_DATA,
    CONF_ID,
    CONF_NAME,
    CONF_PLATFORM,
    CONF_REPEAT,
    CONF_SELECTOR,
    CONF_SEQUENCE,
    CONF_SERVICE,
    CONF_TRIGGER,
    CONF_VARIABLES,
    EVENT_CALL_SERVICE,
    SERVICE_RELOAD,
    STATE_UNAVAILABLE,
)
from homeassistant.core import Context, CoreState, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, TemplateError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import frame
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.helpers.selector import validate_selector
from homeassistant.helpers.template import Template, TemplateEnvironment, is_template_string
from homeassistant.helpers.translation import async_get_translations
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.loader import DATA_INTEGRATIONS
from homeassistant.util import slugify
from homeassistant.util import yaml as yaml_util
from homeassistant.util.hass_dict import HassKey

try:
    from homeassistant.util.ssl import SSL_ALPN_HTTP11_HTTP2
except ImportError:
    SSL_ALPN_HTTP11_HTTP2 = None

from .blueprint_validation import (
    ACTION_PATH_SEGMENTS,
    CONDITION_PATH_SEGMENTS,
    LITERAL_ACTION_FIELDS,
    PAYLOAD_ANCESTOR_KEYS,
    STATE_CONDITION_COMPARISONS,
    STATE_TRIGGER_COMPARISONS,
    TRIGGER_PATH_SEGMENTS,
    StructuredRisk,
    async_extract_custom_template_paths,
    build_template_path,
    check_ha_template_ast_compatibility,
    dedupe_risks,
    derive_dummy_input_value,
    detect_missing_inputs,
    detect_new_mandatory_inputs,
    detect_unsupported_yaml_constructs,
    ensure_source_url,
    extract_blueprint_text,
    extract_input_configs,
    extract_inputs_with_default,
    extract_synthetic_dummy_values,
    get_affected_entities,
    get_blueprint_block,
    get_blueprint_schema,
    hash_content,
    is_dummy_validation_error,
    is_invalid_for_input_default,
    modernize_legacy_blueprint_yaml,
    normalize_config_path,
    normalize_content,
    read_and_diff,
    validate_input_references,
    validate_safe_input_usages,
)
from .const import (
    ALLOWED_RELOAD_DOMAINS,
    ALLOWED_YAML_MIME_TYPES,
    BLUEPRINT_ROUNDTRIP_INVARIANT_KEYS,
    BLUEPRINTS_DATA_DIR,
    CONF_AUTO_UPDATE,
    CONF_CHECK_COMPATIBILITY,
    CONF_CONDITIONS,
    CONF_FILTER_MODE,
    CONF_OPTIONS,
    CONF_SELECTED_BLUEPRINTS,
    CONF_TRIGGERS,
    CURRENT_HASH_ALGORITHM_VERSION,
    DEFAULT_AUTO_UPDATE,
    DEFAULT_CHECK_COMPATIBILITY,
    DEFAULT_MAX_BACKUPS,
    DOMAIN,
    EVENT_BLUEPRINTS_UPDATER_UPDATED,
    HA_CONDITION_SHORTHAND_KEYS,
    HA_RESHAPED_KEYS,
    HA_TRANSIENT_CONFIG_KEYS,
    JINJA_EXPRESSION_MARKERS,
    MAX_CONCURRENT_REQUESTS,
    MAX_RESPONSE_BYTES,
    MAX_RETRIES,
    MAX_SEND_INTERVAL,
    METADATA_STORAGE_FIELDS,
    MIN_SEND_INTERVAL,
    PLURAL_CONFIG_KEYS,
    REQUEST_TIMEOUT,
    RETRY_BACKOFF,
    RISK_TYPE_TRANSLATIONS,
    STORAGE_KEY_DATA,
    STORAGE_KEY_HASH_ALGORITHM_VERSION,
    STORAGE_KEY_LAST_HA_VERSION,
    STORAGE_KEY_LAST_INTEGRATION_VERSION,
    STORAGE_KEY_PENDING_RELOAD_DETAILS,
    STORAGE_KEY_STAGED_METADATA,
    STORAGE_VERSION,
    UNKNOWN_VERSION,
    URL_HA_DOCS_ACTIONS,
    URL_HA_DOCS_BLUEPRINT_DEFAULT,
    URL_HA_DOCS_TARGETING,
    URL_HA_DOCS_TEMPLATING_MATH,
    URL_HA_DOCS_TEMPLATING_NUMERIC,
    YAML_EXTENSIONS,
    BlueprintBlockingReason,
    BlueprintRiskType,
    FilterMode,
    FunctionalDomain,
    IncompatibilitySeverity,
    PinReason,
    RepairIssueType,
    SourceDomain,
    SourceProviderType,
)
from .exceptions import (
    BlueprintFetchPolicyError,
    BlueprintRefreshObsoleteError,
    BlueprintRestoreValidationError,
    FileClaimRollbackIncompleteError,
    FileReplacementVerificationError,
    FileRevisionMismatchError,
)
from .file_store import (
    BlueprintFileStore,
    FileRevisionPrecondition,
    FileTransactionResult,
)
from .ha_compat import Store, httpx, vol
from .network import (
    async_resolve_public_addresses,
    get_guarded_async_client,
    is_special_use_hostname,
    normalize_hostname,
)
from .providers import _normalize_hostname, registry
from .utils import (
    format_diff_block,
    format_error_message,
    get_blueprint_dashboard_url,
    get_blueprint_relative_path,
    get_blueprint_usage_entities,
    get_config_bool,
    get_ha_version,
    get_integration_version,
    get_max_backups,
    get_validated_filter_mode,
    get_validated_selected_blueprints,
    normalize_domain,
    normalize_url,
    read_local_file,
    redact_url,
    retry_async,
    sanitize_error_detail,
    should_include_blueprint,
    split_error_message,
    stringify_keys,
    verify_https_enforcement,
)

_LOGGER = logging.getLogger(__name__)
_EXTERNAL_YAML_INPUT: Final = re.compile(r"!(?:include|env_var|secret|<|[a-z_]*%)|%TAG")
_SHA256_HEX: Final = re.compile(r"[0-9a-f]{64}")
_TRAILING_ACTION_INDEX: Final = re.compile(r"\[\d+\]$")
_ACTION_SEQUENCE_PATH: Final = re.compile(
    r"(?:action|actions|sequence)"
    r"(?:(?:\[\d+\])?\.(?:then|else|default|repeat\.sequence|"
    r"choose\[\d+\]\.sequence|parallel\[\d+\](?:\.sequence)?|sequence))*"
)

JSONDict = Mapping[str, "JSONValue"]
JSONList = Sequence["JSONValue"]
JSONValue = None | bool | int | float | str | JSONDict | JSONList
_T = TypeVar("_T")


class BlueprintUpdateEventPayload(TypedDict):
    """Payload for the blueprint update event."""

    blueprint_name: str
    domain: str
    relative_path: str
    source_url: str | None
    previous_hash: str | None
    new_hash: str
    is_auto_update: bool
    had_breaking_risks: bool


class ParsedBlueprintData(TypedDict):
    """Data extracted from a blueprint YAML file."""

    name: str
    domain: str
    source_url: str
    local_hash: str
    local_file_hash: str


class BlueprintMetadata(ParsedBlueprintData):
    """Augmented blueprint data from file scanning."""

    relative_path: str
    backups_count: int


class _CachedBlueprint(TypedDict):
    """Parsed fields bound to a verified file revision by a checksum."""

    name: str
    domain: str
    source_url: str
    local_hash: str
    checksum: str


def _valid_cache_entry(row: object) -> TypeGuard[_CachedBlueprint]:
    """Reject malformed storage rows before using them in the scanner."""
    return (
        isinstance(row, dict)
        and isinstance(row.get("name"), str)
        and bool(row["name"].strip())
        and isinstance(row.get("domain"), str)
        and row["domain"] in ALLOWED_RELOAD_DOMAINS
        and isinstance(row.get("source_url"), str)
        and isinstance(row.get("local_hash"), str)
        and _SHA256_HEX.fullmatch(row["local_hash"]) is not None
        and isinstance(row.get("checksum"), str)
    )


def _scan_checksum(relative_path: str, data: ParsedBlueprintData) -> str:
    """Bind cached fields to the path and freshly computed raw SHA-256."""
    return hashlib.sha256(
        orjson.dumps(
            (
                relative_path,
                data["local_file_hash"],
                data["name"],
                data["domain"],
                data["source_url"],
                data["local_hash"],
            )
        )
    ).hexdigest()


@dataclass(frozen=True)
class GitDiffResult:
    """Structure for git diff generation results."""

    diff_text: str
    is_semantic_sync: bool


class _ScannedBlueprints(dict[str, BlueprintMetadata]):
    """Scan rows plus paths whose revisions could not be read consistently."""

    def __init__(self) -> None:
        """Start an empty scan."""
        super().__init__()
        self.conflicts: set[str] = set()
        self.scan_cache: dict[str, _CachedBlueprint] = {}


@dataclass(frozen=True)
class BlueprintScanContext:
    """Context and configuration for a blueprint scan operation."""

    hass: HomeAssistant
    real_blueprint_path: str
    filter_mode: FilterMode
    selected_set: set[str]
    max_backups: int
    conflicts: set[str] = field(default_factory=set)
    previous_cache: Mapping[str, _CachedBlueprint] = field(default_factory=dict)
    scan_cache: dict[str, _CachedBlueprint] = field(default_factory=dict)


@dataclass(frozen=True)
class _ReloadAttempt:
    """Ownership of one provisional path, independent of other workers' paths."""

    generation: int
    previous_generation: int | None
    added_path: bool
    added_consumers: frozenset[str]
    added_registered: frozenset[str]


@dataclass(frozen=True)
class _PendingReload:
    """One domain's durable reload recovery state.

    ``paths=None`` means domain-wide recovery (explicit, never inferred
    from a missing entry); otherwise only the listed relative paths are
    checked for unavailable consumers. ``generation`` increments on every
    new commit so a reload cannot clear recovery recorded during it.
    ``explicit_paths`` keeps paths recorded by path-specific requests
    even after a domain-wide request widens ``paths`` to ``None``.
    ``consumer_ids`` remembers consumer ids known before a reload
    dispatch per relative path, so a consumer that vanishes from the
    post-reload lookup keeps recovery pending across attempts (and
    restarts) instead of being forgotten by a fresh empty snapshot.
    ``registered_consumer_ids`` subset-marks ids that had an entity
    registry entry when baselined; only those can later be confirmed
    removed by registry absence (unregistered YAML consumers never
    have entries, so absence proves nothing for them).
    """

    paths: frozenset[str] | None
    generation: int
    explicit_paths: frozenset[str] = frozenset()
    consumer_ids: dict[str, frozenset[str]] = field(default_factory=dict)
    registered_consumer_ids: dict[str, frozenset[str]] = field(default_factory=dict)
    # Only live workers can roll back. After restart all intents need recovery.
    provisional_paths: dict[str, _ReloadAttempt] = field(default_factory=dict)


@dataclass(frozen=True)
class RefreshWorkItem:
    """Immutable ownership token for work spawned by one local scan."""

    generation: int
    path: str
    source_url: object
    local_hash: object
    local_file_hash: object
    relative_path: object
    real_path: str | None = None
    file_revision: int | None = None

    @classmethod
    def capture(
        cls,
        generation: int,
        path: str,
        info: Mapping[str, object],
        real_path: str | None = None,
        file_revision: int | None = None,
    ) -> Self:
        """Capture the fields that make queued refresh work authoritative."""
        return cls(
            generation=generation,
            path=path,
            source_url=info.get("source_url"),
            local_hash=info.get("local_hash"),
            local_file_hash=info.get("local_file_hash"),
            relative_path=info.get("relative_path"),
            real_path=real_path,
            file_revision=file_revision,
        )

    def matches(
        self,
        generation: int,
        data: Mapping[str, Mapping[str, object]],
    ) -> bool:
        """Return whether coordinator state still owns this work item."""
        current = data.get(self.path)
        return bool(
            self.generation == generation
            and current
            and current.get("source_url") == self.source_url
            and current.get("local_hash") == self.local_hash
            and current.get("local_file_hash") == self.local_file_hash
            and current.get("relative_path") == self.relative_path
        )


@dataclass(frozen=True)
class PreparedBlueprintInstall:
    """Validated inputs and resolved metadata for one file installation."""

    real_path: str
    parsed: dict[str, object] | None
    blueprint_block: dict[str, object] | None
    functional_domain: str
    current: dict[str, object] | None
    name: str
    source_url: str | None
    relative_path: str
    content: str


@dataclass
class BlueprintInstallProgress:
    """Mutable progress record for one deferred install transaction."""

    committed: bool = False
    file_result: FileTransactionResult | None = None
    prepared: PreparedBlueprintInstall | None = None
    revision: int | None = None
    pin_snapshot: dict[str, object] | None = None
    auto_fix_intent: dict[str, object] | None = None


@dataclass(frozen=True)
class PreparedBlueprintRestore:
    """Validated backup content and identity for one restoration."""

    real_path: str
    content: str
    domain: str
    tracked_source_url: object
    precondition: FileRevisionPrecondition


MAX_HOSTNAME_CACHE_SIZE = 1024
"""Maximum number of entries in the safe hostname cache per refresh cycle."""

TOP_LEVEL_SELECTOR_PRESENTATION_KEYS = frozenset({CONF_NAME, CONF_DESCRIPTION, "label", "help"})
"""Selector presentation keys excluded from compatibility comparisons."""

_LOCAL_REVISION_MISMATCH_ERROR = "Local blueprint changed; refresh and retry the update"
_RESTORE_REVISION_MISMATCH = "revision_mismatch"
_RESTORE_COMMITTED_UNVERIFIED = "committed_unverified"
_RESTORE_ROLLBACK_INCOMPLETE = "rollback_incomplete"
_POST_UPDATE_GUARD_TIMEOUT: Final[float] = 30.0
"""Maximum timeout in seconds for per-blueprint compatibility validation."""


@dataclass
class CompatibilityReport:
    """Report summarizing blueprint compatibility inspection."""

    severity: IncompatibilitySeverity | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    affected_entities: list[str] = field(default_factory=list)
    breaks_in_ha_version: str | None = None
    renamed_keys: dict[str, str] = field(default_factory=dict)
    learn_more_url: str | None = None
    author_report_url: str | None = None
    ha_docs_url: str | None = None


@dataclass
class ValidationDiagnostics:
    """Captured diagnostics from native validation."""

    reports: list[tuple[tuple[object, ...], dict[str, object]]] = field(default_factory=list)
    warnings: list[WarningMessage] = field(default_factory=list)
    new_issues: list[ir.IssueEntry] = field(default_factory=list)
    renamed_keys: dict[str, str] = field(default_factory=dict)
    deprecated_keys: list[str] = field(default_factory=list)


_DIAGNOSTICS_CAPTURE_LOCK: Final[asyncio.Lock] = asyncio.Lock()


@contextlib.contextmanager
def _patch_attribute(target: object, name: str, replacement: object) -> Generator[None]:
    """Temporarily replace an attribute on a target object for runtime instrumentation.

    Args:
        target: Object or module whose attribute is being replaced.
        name: Name of attribute to patch.
        replacement: Temporary replacement value.

    Yields:
        None while the attribute is patched.

    """
    original = getattr(target, name)
    setattr(target, name, replacement)
    try:
        yield
    finally:
        setattr(target, name, original)


@contextlib.asynccontextmanager
async def capture_structural_validation_diagnostics(
    hass: HomeAssistant,
) -> AsyncGenerator[ValidationDiagnostics]:
    """Capture typed report_usage, IssueRegistry, warnings and structural diffs during validation.

    Args:
        hass: HomeAssistant instance.

    Yields:
        ValidationDiagnostics object collecting all captured diagnostics.

    """
    async with _DIAGNOSTICS_CAPTURE_LOCK:
        diagnostics = ValidationDiagnostics()
        orig_report_usage = frame.report_usage
        orig_create_issue = ir.async_create_issue
        current_task = asyncio.current_task()
        created_issues: list[tuple[str, str]] = []

        def _intercept_report_usage(
            what: str,
            *args: Any,
            **kwargs: Any,
        ) -> None:
            """Intercept frame.report_usage invocations and record structured diagnostics."""
            if current_task is not None and asyncio.current_task() is not current_task:
                forward_kwargs = dict(kwargs)
                ex_int = forward_kwargs.get("exclude_integrations")
                extended = set(ex_int) if ex_int is not None else set()
                extended.add(DOMAIN)
                forward_kwargs["exclude_integrations"] = extended
                orig_report_usage(what, *args, **forward_kwargs)
                return

            diag_kwargs: dict[str, Any] = {
                "what": what,
                "breaks_in_ha_version": kwargs.get("breaks_in_ha_version"),
                "core_behavior": kwargs.get("core_behavior", frame.ReportBehavior.ERROR),
                "core_integration_behavior": kwargs.get(
                    "core_integration_behavior", frame.ReportBehavior.LOG
                ),
                "custom_integration_behavior": kwargs.get(
                    "custom_integration_behavior", frame.ReportBehavior.LOG
                ),
                "exclude_integrations": kwargs.get("exclude_integrations"),
                "integration_domain": kwargs.get("integration_domain"),
                "level": kwargs.get("level", 30),
            }
            diag_kwargs.update(kwargs)
            diagnostics.reports.append(((what, *args), diag_kwargs))
            orig_report_usage(what, *args, **kwargs)

        def _intercept_create_issue(
            hass: HomeAssistant,
            domain: str,
            issue_id: str,
            *args: Any,
            **kwargs: Any,
        ) -> None:
            """Intercept issue creation for the current validation task."""
            if current_task is not None and asyncio.current_task() is current_task:
                created_issues.append((domain, issue_id))

            orig_create_issue(hass, domain, issue_id, *args, **kwargs)

        registry = ir.async_get(hass)
        existing_issues_snapshot = dict(registry.issues)

        try:
            with (
                _patch_attribute(frame, "report_usage", _intercept_report_usage),
                _patch_attribute(ir, "async_create_issue", _intercept_create_issue),
                warnings.catch_warnings(record=True) as recorded_warnings,
            ):
                warnings.simplefilter("always")
                yield diagnostics
                diagnostics.warnings.extend(recorded_warnings)
        finally:
            restored_issues = False
            for domain_name, issue_id_val in dict.fromkeys(created_issues):
                issue_key = (domain_name, issue_id_val)
                if issue_key in existing_issues_snapshot:
                    registry.issues[issue_key] = existing_issues_snapshot[issue_key]
                    restored_issues = True
                    hass.bus.async_fire(
                        ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED,
                        {"action": "update", "domain": domain_name, "issue_id": issue_id_val},
                    )
                elif (issue_entry := registry.issues.get(issue_key)) is not None:
                    diagnostics.new_issues.append(issue_entry)
                    ir.async_delete_issue(hass, domain_name, issue_id_val)
            if restored_issues:
                registry.async_schedule_save()


def _is_relocated_value(source_val: object, target_val: object) -> bool:
    """Check if a source configuration value was relocated into a target value.

    Args:
        source_val: Source configuration value.
        target_val: Candidate target configuration value.

    Returns:
        True if target_val contains or matches source_val.

    """
    source_vars = getattr(source_val, "variables", None)
    if isinstance(source_vars, dict):
        source_val = source_vars
    target_vars = getattr(target_val, "variables", None)
    if isinstance(target_vars, dict):
        target_val = target_vars
    if source_val == target_val or str(source_val) == str(target_val):
        return True
    if isinstance(source_val, dict) and isinstance(target_val, dict) and source_val:
        return all(
            k in target_val
            and (
                target_val[k] == v
                or str(target_val[k]) == str(v)
                or getattr(target_val[k], "template", None) == v
            )
            for k, v in source_val.items()
        )
    return False


def _find_relocated_key_value(
    cfg: object,
    key: str,
    source_val: object,
    input_counterpart: object = None,
) -> bool:
    """Recursively search for a key with matching relocated value in configuration children.

    Args:
        cfg: Configuration dictionary or list to search within.
        key: The key to locate (e.g. 'variables').
        source_val: The original value to match against.
        input_counterpart: Counterpart configuration from input_cfg to detect preexisting values.

    Returns:
        True if the key is found in a child with a matching relocated value that
        did not already exist.

    """
    if isinstance(cfg, dict):
        if key in cfg and _is_relocated_value(source_val, cfg[key]):
            already_existed = (
                isinstance(input_counterpart, dict)
                and key in input_counterpart
                and _is_relocated_value(source_val, input_counterpart[key])
            )
            if not already_existed:
                return True
        return any(
            _find_relocated_key_value(
                v,
                key,
                source_val,
                input_counterpart.get(sub_k) if isinstance(input_counterpart, dict) else None,
            )
            for sub_k, v in cfg.items()
        )
    if isinstance(cfg, list):
        if isinstance(input_counterpart, list):
            return any(
                _find_relocated_key_value(
                    item,
                    key,
                    source_val,
                    input_counterpart[idx] if idx < len(input_counterpart) else None,
                )
                for idx, item in enumerate(cfg)
            )
        if isinstance(input_counterpart, dict):
            return any(
                _find_relocated_key_value(item, key, source_val, input_counterpart) for item in cfg
            )
        return any(_find_relocated_key_value(item, key, source_val, None) for item in cfg)
    return False


def _detect_colliding_keys(cfg: Mapping[object, object], label: str) -> set[str]:
    """Detect keys in configuration mapping that collide when converted to strings.

    Args:
        cfg: Configuration mapping to check for stringified key collisions.
        label: Descriptive label of the configuration for logging.

    Returns:
        Set of stringified keys that collide.

    """
    colliding: set[str] = set()
    try:
        stringify_keys(cfg, preserve_collisions=False)
    except ValueError:
        seen: dict[str, object] = {}
        for k in cfg:
            sk = str(k)
            if sk in seen and seen[sk] != k:
                colliding.add(sk)
            seen[sk] = k
        _LOGGER.warning(
            "Key collision detected in %s configuration for keys %s; rejecting rename collision",
            label,
            colliding,
        )
    return colliding


def _diff_plural_alias(
    k: object,
    v: object,
    input_cfg: dict[object, object],
    validated_cfg: dict[object, object],
    diagnostics: ValidationDiagnostics,
    path: tuple[str | int, ...],
    current_path: tuple[str | int, ...],
) -> bool:
    """Diff top-level singular key against its plural alias in validated configuration.

    Args:
        k: Current configuration key being inspected.
        v: Input configuration value corresponding to key.
        input_cfg: Full input configuration dictionary.
        validated_cfg: Full post-validation configuration dictionary.
        diagnostics: ValidationDiagnostics to record discovered key migrations.
        path: Parent traversal path before the current key.
        current_path: Traversal path including the current key.

    Returns:
        True if the key was handled as a top-level plural alias, False otherwise.

    """
    if path or not isinstance(k, str):
        return False
    plural_k = PLURAL_CONFIG_KEYS.get(k)
    if plural_k is None or plural_k not in validated_cfg or plural_k in input_cfg:
        return False

    val_plural = validated_cfg[plural_k]
    if isinstance(v, dict) and isinstance(val_plural, list) and val_plural:
        diff_structural_configs(v, val_plural[0], diagnostics, (*path, k, 0))
    else:
        diff_structural_configs(v, val_plural, diagnostics, current_path)
    return True


def _is_relocated_ha_key(
    k: object,
    v: object,
    input_cfg: dict[object, object],
    validated_cfg: dict[object, object],
    path: tuple[str | int, ...],
) -> bool:
    """Check if a top-level key's value was relocated into a nested section by HA.

    Args:
        k: Current configuration key being inspected.
        v: Input configuration value corresponding to key.
        input_cfg: Full input configuration dictionary.
        validated_cfg: Full post-validation configuration dictionary.
        path: Traversal path within the configuration hierarchy.

    Returns:
        True if the key was relocated into a nested section, False otherwise.

    """
    if path or not isinstance(k, str) or k not in HA_RESHAPED_KEYS:
        return False

    for domain_k, val_sub in validated_cfg.items():
        in_counterpart = input_cfg.get(domain_k)
        if in_counterpart is None and isinstance(domain_k, str):
            for singular_k, plural_k in PLURAL_CONFIG_KEYS.items():
                if domain_k == plural_k:
                    in_counterpart = input_cfg.get(singular_k)
                    break
        if _find_relocated_key_value(val_sub, k, v, in_counterpart):
            return True
    return False


def _is_transient_schema_key(
    k: object,
    path: tuple[str | int, ...],
    config_obj: dict[object, object],
) -> bool:
    """Check if a key is transient Home Assistant schema metadata stripped by Core.

    Distinguishes transient schema keys ('metadata', 'note') stripped by Core schemas
    at action, trigger, condition, or selector levels from genuine user configuration
    or payload fields within service data, targets, or blueprint inputs.

    Args:
        k: Configuration key being inspected.
        path: Breadcrumb path leading to config_obj.
        config_obj: Configuration dictionary containing k.

    Returns:
        True if k is transient schema metadata at an HA schema level, False otherwise.

    """
    if str(k) not in HA_TRANSIENT_CONFIG_KEYS:
        return False

    str_path = [p for p in path if isinstance(p, str)]

    # Legitimate user payloads inside service data, target, event_data, variables
    if any(p in PAYLOAD_ANCESTOR_KEYS for p in str_path):
        return False

    # Legitimate user blueprint inputs or metadata (unless scoped under a selector)
    if any(p in ("input", "inputs", "blueprint") for p in str_path) and (
        CONF_SELECTOR not in str_path
    ):
        return False

    # Within a selector schema container
    if CONF_SELECTOR in str_path:
        return True

    # Check if immediate parent string segment is an HA schema container
    if str_path:
        last_seg = str_path[-1]
        if (
            last_seg in ACTION_PATH_SEGMENTS
            or last_seg in TRIGGER_PATH_SEGMENTS
            or last_seg in CONDITION_PATH_SEGMENTS
        ):
            return True

    # Standalone schema container evaluated without path context (empty or int-only path)
    return any(
        ident in config_obj
        for ident in (
            CONF_ACTION,
            CONF_SERVICE,
            CONF_PLATFORM,
            CONF_TRIGGER,
            CONF_CONDITION,
            CONF_SELECTOR,
            CONF_SEQUENCE,
            CONF_CHOOSE,
            CONF_REPEAT,
        )
    )


def _is_parallel_sequence_wrapper(
    input_cfg: dict[object, object],
    validated_cfg: dict[object, object],
) -> bool:
    """Check if Core wrapped a shorthand ``parallel`` item as ``{sequence: [item]}``.

    Home Assistant Core validates each ``parallel`` entry that is not already a
    ``sequence`` action into a single-item ``sequence`` wrapper, so the keys of the
    original item only exist one level deeper in the validated configuration.

    Args:
        input_cfg: Input configuration dictionary prior to validation.
        validated_cfg: Post-validation configuration dictionary.

    Returns:
        True if validated_cfg is a Core-generated single-item sequence wrapper.

    """
    sequence = validated_cfg.get(CONF_SEQUENCE)
    return (
        CONF_SEQUENCE not in input_cfg
        and len(validated_cfg) == 1
        and isinstance(sequence, list)
        and len(sequence) == 1
    )


def _is_relocated_to_options(
    k: object,
    input_cfg: dict[object, object],
    validated_cfg: dict[object, object],
) -> bool:
    """Check if Core moved a legacy top-level field of a trigger or condition under options.

    New-style Home Assistant triggers and conditions (for example ``sun`` conditions with
    ``before``/``after`` or ``calendar`` triggers with ``event``/``offset``) validate
    legacy top-level fields into an ``options`` mapping.

    Args:
        k: Input configuration key missing from the validated configuration.
        input_cfg: Input configuration dictionary prior to validation.
        validated_cfg: Post-validation configuration dictionary.

    Returns:
        True if the key now lives under the validated ``options`` mapping.

    """
    if (
        CONF_TRIGGER not in input_cfg
        and CONF_CONDITION not in input_cfg
        and CONF_PLATFORM not in input_cfg
    ):
        return False
    options = validated_cfg.get(CONF_OPTIONS)
    return CONF_OPTIONS not in input_cfg and isinstance(options, dict) and k in options


def _is_expanded_condition_shorthand(
    k: object,
    validated_cfg: dict[object, object],
) -> bool:
    """Check if Core expanded a boolean condition shorthand key.

    Home Assistant Core validates ``{and: [...]}`` (and ``or``/``not``) into
    ``{condition: and, conditions: [...]}``.

    Args:
        k: Input configuration key missing from the validated configuration.
        validated_cfg: Post-validation configuration dictionary.

    Returns:
        True if k is a shorthand key that was expanded into condition/conditions.

    """
    return (
        isinstance(k, str)
        and k in HA_CONDITION_SHORTHAND_KEYS
        and validated_cfg.get(CONF_CONDITION) == k
        and CONF_CONDITIONS in validated_cfg
    )


def _values_match(a: object, b: object) -> bool:
    """Check if two configuration values match, handling template representations.

    Args:
        a: First configuration value.
        b: Second configuration value.

    Returns:
        True if the values are equal or have matching string/template representations.

    """
    if a == b:
        return True
    if str(a) == str(b):
        return True
    a_tmpl = getattr(a, "template", None)
    if isinstance(a_tmpl, str) and a_tmpl == b:
        return True
    b_tmpl = getattr(b, "template", None)
    return isinstance(b_tmpl, str) and b_tmpl == a


def _is_templated_key(key: object) -> bool:
    """Check if a configuration key contains Jinja expression or statement delimiters.

    Args:
        key: Configuration key object to inspect.

    Returns:
        True if key is a string containing Jinja expression delimiters.

    """
    return isinstance(key, str) and any(marker in key for marker in JINJA_EXPRESSION_MARKERS)


def _detect_rename_or_deprecation(
    k: object,
    v: object,
    input_cfg: dict[object, object],
    validated_cfg: dict[object, object],
    colliding_keys: set[str],
    diagnostics: ValidationDiagnostics,
    path: tuple[str | int, ...] = (),
) -> None:
    """Detect renamed key or record deprecation diagnostic for missing key.

    Args:
        k: Missing input configuration key.
        v: Value associated with missing key.
        input_cfg: Full input configuration dictionary.
        validated_cfg: Full post-validation configuration dictionary.
        colliding_keys: Set of stringified keys that had collisions.
        diagnostics: ValidationDiagnostics to record discovered migrations or deprecations.
        path: Traversal path within the configuration hierarchy.

    """
    src_key = str(k)
    if _is_templated_key(k):
        return
    if _is_transient_schema_key(k, path, input_cfg):
        return
    found_rename = False
    is_generic_scalar = v is None or isinstance(v, bool) or v in ("", 0, 1, {}, [])
    if not is_generic_scalar:
        for val_k, val_v in validated_cfg.items():
            if _is_templated_key(val_k):
                continue
            if _is_transient_schema_key(val_k, path, validated_cfg):
                continue
            if val_k not in input_cfg and _values_match(val_v, v):
                target_key = str(val_k)
                if src_key in colliding_keys:
                    _LOGGER.warning(
                        "Rejecting rename diagnostic for colliding source key %r",
                        src_key,
                    )
                    break
                if (
                    src_key in diagnostics.renamed_keys
                    and diagnostics.renamed_keys[src_key] != target_key
                ):
                    _LOGGER.warning(
                        "Rejecting conflicting rename diagnostic for key %r: "
                        "existing %r != candidate %r",
                        src_key,
                        diagnostics.renamed_keys[src_key],
                        target_key,
                    )
                    break
                diagnostics.renamed_keys[src_key] = target_key
                found_rename = True
                break
    if (
        not found_rename
        and src_key not in diagnostics.deprecated_keys
        and src_key not in colliding_keys
    ):
        diagnostics.deprecated_keys.append(src_key)


def _diff_nested_values(
    v: object,
    val_target: object,
    diagnostics: ValidationDiagnostics,
    current_path: tuple[str | int, ...],
) -> None:
    """Recursively diff nested values, unwrapping single-item list/dict mismatches.

    Args:
        v: Input configuration value.
        val_target: Post-validation counterpart configuration value.
        diagnostics: ValidationDiagnostics to record discovered key migrations.
        current_path: Traversal path for the current key.

    """
    if _is_nested_trigger_group(v) and isinstance(val_target, list):
        trigger_key = CONF_TRIGGERS if CONF_TRIGGERS in v else CONF_TRIGGER
        diff_structural_configs(
            v[trigger_key], val_target, diagnostics, (*current_path, trigger_key)
        )
    elif (
        isinstance(v, dict)
        and isinstance(val_target, list)
        and val_target
        and isinstance(val_target[0], dict)
    ):
        diff_structural_configs(v, val_target[0], diagnostics, (*current_path, 0))
    elif isinstance(v, list) and isinstance(val_target, dict) and v and isinstance(v[0], dict):
        diff_structural_configs(v[0], val_target, diagnostics, (*current_path, 0))
    else:
        diff_structural_configs(v, val_target, diagnostics, current_path)


def _is_nested_trigger_group(item: object) -> TypeGuard[Mapping[str, list[object]]]:
    """Check if item is a single-key dictionary containing a list under trigger or triggers.

    Args:
        item: Configuration item being checked.

    Returns:
        True if item is a single-key dict wrapping a list of triggers, False otherwise.

    """
    if not isinstance(item, Mapping) or len(item) != 1:
        return False
    if CONF_TRIGGERS in item:
        return isinstance(item[CONF_TRIGGERS], list)
    return CONF_TRIGGER in item and isinstance(item[CONF_TRIGGER], list)


def _flatten_trigger_list(items: Sequence[object]) -> list[object]:
    """Flatten trigger lists containing nested trigger groups.

    Matches Home Assistant Core's ``_base_trigger_list_flatten`` behavior where
    trigger definitions wrapped in single-key ``{'triggers': [...]}`` mappings
    are unpacked into a single flat list before per-trigger validation.

    Args:
        items: List of trigger definitions which may contain nested trigger groups.

    Returns:
        Flattened list of trigger configuration dictionaries.

    """
    flat: list[object] = []
    for item in items:
        if isinstance(item, Mapping) and len(item) == 1:
            if CONF_TRIGGERS in item and isinstance(item[CONF_TRIGGERS], list):
                flat.extend(_flatten_trigger_list(item[CONF_TRIGGERS]))
                continue
            if CONF_TRIGGER in item and isinstance(item[CONF_TRIGGER], list):
                flat.extend(_flatten_trigger_list(item[CONF_TRIGGER]))
                continue
        flat.append(item)
    return flat


def diff_structural_configs(
    input_cfg: object,
    validated_cfg: object,
    diagnostics: ValidationDiagnostics,
    path: tuple[str | int, ...] = (),
) -> None:
    """Compare input configuration AST with post-validation configuration AST.

    Detects renamed keys (e.g. 'service' -> 'action') and deprecated keys. Keys that Core
    only reshapes during validation (single-item ``parallel`` sequence wrappers, legacy
    trigger/condition fields moved under ``options``, and expanded ``and``/``or``/``not``
    condition shorthand) are not reported as deprecated.

    Args:
        input_cfg: Input configuration dictionary or list prior to validation.
        validated_cfg: Post-validation configuration dictionary or list.
        diagnostics: ValidationDiagnostics to record discovered key migrations.
        path: Current traversal path within the configuration hierarchy.

    """
    input_vars = getattr(input_cfg, CONF_VARIABLES, None)
    if isinstance(input_vars, dict):
        input_cfg = input_vars
    validated_vars = getattr(validated_cfg, CONF_VARIABLES, None)
    if isinstance(validated_vars, dict):
        validated_cfg = validated_vars
    if (
        isinstance(input_cfg, list)
        and isinstance(validated_cfg, dict)
        and len(validated_cfg) == 1
        and isinstance(validated_cfg.get(CONF_SEQUENCE), list)
    ):
        diff_structural_configs(
            input_cfg, validated_cfg[CONF_SEQUENCE], diagnostics, (*path, CONF_SEQUENCE)
        )
        return
    if isinstance(input_cfg, dict) and isinstance(validated_cfg, dict):
        if _is_parallel_sequence_wrapper(input_cfg, validated_cfg):
            diff_structural_configs(
                input_cfg, validated_cfg[CONF_SEQUENCE][0], diagnostics, (*path, CONF_SEQUENCE, 0)
            )
            return
        colliding_keys = _detect_colliding_keys(input_cfg, "input") | _detect_colliding_keys(
            validated_cfg, "validated"
        )

        for k, v in input_cfg.items():
            if _is_templated_key(k):
                continue
            current_path = (*path, k)
            if k not in validated_cfg:
                if _is_transient_schema_key(k, path, input_cfg):
                    continue
                if _is_relocated_to_options(k, input_cfg, validated_cfg):
                    options_dict = validated_cfg.get(CONF_OPTIONS)
                    if isinstance(options_dict, dict) and k in options_dict:
                        _diff_nested_values(
                            v, options_dict[k], diagnostics, (*current_path, CONF_OPTIONS, k)
                        )
                    continue
                if _is_expanded_condition_shorthand(k, validated_cfg):
                    _diff_nested_values(
                        v, validated_cfg[CONF_CONDITIONS], diagnostics, current_path
                    )
                    continue
                if _diff_plural_alias(
                    k, v, input_cfg, validated_cfg, diagnostics, path, current_path
                ):
                    continue
                if _is_relocated_ha_key(k, v, input_cfg, validated_cfg, path):
                    continue
                _detect_rename_or_deprecation(
                    k, v, input_cfg, validated_cfg, colliding_keys, diagnostics, path
                )
            else:
                _diff_nested_values(v, validated_cfg[k], diagnostics, current_path)
    elif isinstance(input_cfg, list) and isinstance(validated_cfg, list):
        str_path = [p for p in path if isinstance(p, str)]
        if str_path and str_path[-1] in TRIGGER_PATH_SEGMENTS:
            if any(_is_nested_trigger_group(item) for item in input_cfg):
                input_cfg = _flatten_trigger_list(input_cfg)
            if any(_is_nested_trigger_group(item) for item in validated_cfg):
                validated_cfg = _flatten_trigger_list(validated_cfg)
        for idx in range(min(len(input_cfg), len(validated_cfg))):
            diff_structural_configs(input_cfg[idx], validated_cfg[idx], diagnostics, (*path, idx))


def format_validation_error(err: Exception, config: object = None) -> str:
    """Format a validation exception or vol.Invalid path into a readable string.

    Args:
        err: Exception raised during schema or domain validation.
        config: Optional configuration object to validate surrounding path structure against.

    Returns:
        Formatted error message including path if applicable.

    """
    if isinstance(err, vol.Invalid):
        if err.path:
            norm_path = normalize_config_path(err.path, config=config)
            path_str = f"At {' -> '.join(str(p) for p in norm_path)}: "
        else:
            path_str = ""
        return f"{path_str}{err.error_message}"
    return str(err)


class _TemplatePathTracker(set[str]):
    """Track queries to available custom template paths to detect missing template dependencies."""

    def __init__(self, elements: Iterable[str] = ()) -> None:
        """Initialize the path tracking set."""
        super().__init__(elements)
        self.had_miss: bool = False

    def __contains__(self, item: object) -> bool:
        """Check membership and record a miss if item is not present."""
        present = super().__contains__(item)
        if not present:
            self.had_miss = True
        return present

    def __eq__(self, other: object) -> bool:
        """Check equality and record a miss if not equal."""
        equal = super().__eq__(other)
        if not equal:
            self.had_miss = True
        return equal

    def __ne__(self, other: object) -> bool:
        """Check inequality and record a miss if not equal."""
        not_equal = super().__ne__(other)
        if not_equal:
            self.had_miss = True
        return not_equal

    def issubset(self, other: Iterable[object]) -> bool:
        """Check subset relationship and record a miss if not subset."""
        res = super().issubset(other)
        if not res:
            self.had_miss = True
        return res

    def issuperset(self, other: Iterable[object]) -> bool:
        """Check superset relationship and record a miss if not superset."""
        res = super().issuperset(other)
        if not res:
            self.had_miss = True
        return res


async def _await_owned_shielded[T](task: asyncio.Future[T]) -> T:
    """Await an owned future/task to completion despite caller cancellation.

    Use this while handling an already-delivered cancellation. Further
    cancellation requests must not interrupt settlement; the calling handler
    propagates the original cancellation after its transaction cleanup.
    """
    while not task.done():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait({task})
    return task.result()


async def _await_owned_task[T](task: asyncio.Future[T]) -> T:
    """Shield an owned operation and settle it before propagating cancellation."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await _await_owned_shielded(task)
        raise


class BlueprintUpdateCoordinator(DataUpdateCoordinator[dict[str, dict[str, object]]]):
    """Class to manage fetching blueprint updates."""

    _client_kwargs_cache: dict[str, tuple[str, ...] | None] | None = None

    @staticmethod
    def generate_unique_id(entry_id: str, relative_path: str) -> str:
        """Generate a deterministic unique ID from an entry ID and a blueprint's relative path.

        Args:
            entry_id: The config entry ID.
            relative_path: The blueprint's relative path.

        Returns:
            The generated unique ID.

        """
        combined = f"{entry_id}_{relative_path}"
        return f"blueprint_{hashlib.sha256(combined.encode()).hexdigest()}"

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        update_interval: timedelta,
    ) -> None:
        """Initialize the coordinator.

        Args:
            hass: HomeAssistant instance.
            entry: Integration configuration entry.
            update_interval: Scan interval.

        Note: After initialization, self.data is always a dictionary and is
        never None, ensuring callers can rely on dictionary semantics.

        """
        self.hass = hass
        self.config_entry = entry
        self.setup_complete = False
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=update_interval,
        )
        self.data: dict[str, dict[str, object]] = {}
        # HA mutates entry.options on the shared ConfigEntry before firing
        # update listeners, so the pre-transition value must be cached
        # here (and refreshed by the options listener) rather than read
        # back from the entry during the listener call.
        self._check_compatibility_cached: bool = self.check_compatibility
        self._compat_cleanup_pending = False
        self._compat_transition_token: int = 0
        self._translations: dict[tuple[str, str], dict[str, str]] = {}
        self._translation_index: dict[str, dict[str, str]] = {}
        self._indexed_translation_keys: set[tuple[str, str]] = set()
        self.hass.data.setdefault(DOMAIN, {}).setdefault("translation_cache", {})
        self._translation_lock = asyncio.Lock()
        self._background_task: asyncio.Task | None = None
        self._refresh_predecessors: set[asyncio.Task] = set()
        self._refresh_generation = 0
        self._refresh_lock = asyncio.Lock()
        self._last_request_times: dict[str, float] = {}
        self._pacing_lock = asyncio.Lock()
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY_DATA, atomic_writes=True)
        self._persisted_metadata: dict[str, dict[str, object]] = {}
        self._scan_cache_version: str | None = None
        self._scan_cache: dict[str, _CachedBlueprint] = {}
        self._saved_scan_cache: dict[str, _CachedBlueprint] = {}
        # Detached load copy; never compare against the live mutated dict.
        self._load_baseline_metadata: dict[str, dict[str, object]] | None = None
        self._persisted_hash_algorithm_version: int | None = CURRENT_HASH_ALGORITHM_VERSION
        self._pending_reloads: dict[str, _PendingReload] = {}
        self._pending_deletions: set[str] = set()
        self._pending_auto_fix_pins: dict[str, dict[str, object]] = {}
        self._pending_recovered_announcements: dict[str, dict[str, object]] = {}
        self._startup_pin_retries: dict[str, dict[str, object]] = {}
        # Monotonic generations; survive rollback pop/restore.
        self._pending_reload_generations: dict[str, int] = {}
        self._unconfirmed_withdrawals: set[tuple[str, str, int]] = set()
        self._staged_sources: dict[str, dict[str, object]] = {}
        self._durable_payload: dict[str, object] | None = None
        self._save_lock = asyncio.Lock()
        self._file_revisions: dict[str, int] = {}
        self._scan_mutation_epochs: dict[str, int] = {}
        self._inflight_counts: dict[str, int] = {}
        self._reload_lock = asyncio.Lock()
        self._reload_dispatch_lock = asyncio.Lock()
        self._safe_hostname_cache: dict[str, bool] = {}
        self._max_hostname_cache_size = MAX_HOSTNAME_CACHE_SIZE
        self._safe_hostname_lock = asyncio.Lock()
        self._blueprint_validate_lock = asyncio.Lock()
        self._file_store = BlueprintFileStore()
        self._first_update_done = False
        self._last_ha_version: str | None = None
        self._persisted_last_ha_version: str | None = None
        self._version_evidence: dict[str, str] | bool | None = None
        self._last_integration_version: str | None = None
        self._persisted_last_integration_version: str | None = None
        self._post_ha_update_task: asyncio.Task | None = None
        self._guard_predecessors: set[asyncio.Task] = set()
        self._guard_cancel_generation = 0
        self._post_ha_update_lock = asyncio.Lock()
        self._guard_pass_incomplete = False
        self._custom_template_paths_cache: set[str] | None = None
        self._custom_template_paths_lock = asyncio.Lock()
        self._custom_template_paths_generation: int = 0
        if self.hass and hasattr(self.hass, "bus") and hasattr(self.hass.bus, "async_listen"):
            unsub_service = self.hass.bus.async_listen(
                EVENT_CALL_SERVICE, self._async_handle_template_service_call
            )
            if self.config_entry and hasattr(self.config_entry, "async_on_unload"):
                self.config_entry.async_on_unload(unsub_service)
        if self.config_entry:
            self.config_entry.async_on_unload(self._async_cancel_background_task)

    @callback
    def _async_handle_template_service_call(self, event: Event[Any]) -> None:
        """Invalidate template paths cache when custom templates are reloaded.

        Args:
            event: The service call event.

        """
        if event.data.get(ATTR_DOMAIN) == "homeassistant" and event.data.get(ATTR_SERVICE) in (
            "reload_custom_templates",
            "reload_all",
        ):
            _LOGGER.debug("Custom templates reload detected; invalidating template paths cache")
            self.invalidate_custom_template_paths_cache()

    def clear_translations(self) -> None:
        """Clear the internal translation cache.

        This method resets the coordinator's translation dictionary, allowing
        it to be re-populated on the next translation request.
        """
        _LOGGER.debug("Clearing translations for Blueprints Updater coordinator")
        self._translations = {}
        self._translation_index = {}
        self._indexed_translation_keys = set()
        self.invalidate_custom_template_paths_cache()

    def invalidate_custom_template_paths_cache(self) -> None:
        """Invalidate the cached custom template paths."""
        self._custom_template_paths_cache = None
        self._custom_template_paths_generation += 1

    async def async_get_custom_template_paths(
        self, *, force_refresh: bool = False
    ) -> set[str] | None:
        """Get available custom template paths, caching results to avoid repeated filesystem scans.

        Args:
            force_refresh: Whether to force a rescan of custom template paths.

        Returns:
            Set of valid relative template paths, or None if context is unavailable.

        """
        hass = getattr(self, "hass", None)
        if hass is not None:
            hass_data = getattr(hass, "data", None)
            if isinstance(hass_data, Mapping):
                hass_loader = hass_data.get("template.hass_loader")
                if hass_loader is not None:
                    sources = getattr(hass_loader, "sources", None)
                    if isinstance(sources, Mapping) and len(sources) > 0:
                        self._custom_template_paths_cache = set(sources)
                        return self._custom_template_paths_cache

        if not force_refresh and self._custom_template_paths_cache is not None:
            return self._custom_template_paths_cache

        async with self._custom_template_paths_lock:
            if not force_refresh and self._custom_template_paths_cache is not None:
                return self._custom_template_paths_cache

            if force_refresh:
                self.invalidate_custom_template_paths_cache()

            scan_generation = self._custom_template_paths_generation
            scanned = await async_extract_custom_template_paths(hass=getattr(self, "hass", None))

            if scan_generation == self._custom_template_paths_generation:
                self._custom_template_paths_cache = scanned
                return self._custom_template_paths_cache

            if self._custom_template_paths_cache is not None:
                return self._custom_template_paths_cache

            return scanned

    async def _async_validate_with_fresh_template_fallback(
        self,
        validate_fn: Callable[[set[str] | None], _T],
    ) -> _T:
        """Execute validation with cached custom template paths, retrying with fresh paths on error.

        Force-refreshes custom template paths and retries only when validation reports a
        missing custom template. Other validation errors are returned immediately without
        rescanning.

        Args:
            validate_fn: Callback taking available template paths and returning a validation result
                (where a truthy value represents a validation error).

        Returns:
            Validation result from the initial run or the fresh-path retry.

        """
        try:
            available_paths = await self.async_get_custom_template_paths()
        except OSError:
            available_paths = None
        tracker: _TemplatePathTracker | None = (
            _TemplatePathTracker(available_paths) if available_paths is not None else None
        )
        result = validate_fn(tracker)
        if result and tracker is not None and tracker.had_miss:
            try:
                fresh_paths = await self.async_get_custom_template_paths(force_refresh=True)
            except OSError:
                return result
            if fresh_paths != available_paths:
                result = validate_fn(fresh_paths)
        return result

    async def _async_validate_blueprint_with_fresh_fallback(
        self,
        blueprint_data: dict[str, object],
        source_url: str,
        expected_domain: str,
    ) -> str | None:
        """Validate blueprint content against schema with automatic fresh template path retry.

        Args:
            blueprint_data: Raw parsed blueprint YAML dictionary.
            source_url: Canonical blueprint source URL or file path.
            expected_domain: Expected functional domain.

        Returns:
            Validation error string if invalid, or None if validation succeeded.

        """
        return await self._async_validate_with_fresh_template_fallback(
            lambda paths: self._validate_blueprint(
                blueprint_data,
                source_url,
                expected_domain,
                available_template_paths=paths,
            )
        )

    async def _async_validate_templates_with_fresh_fallback(
        self,
        blueprint_dict: object,
    ) -> tuple[str, str] | None:
        """Validate blueprint Jinja templates with automatic fresh template path retry.

        Args:
            blueprint_dict: Blueprint dictionary or YAML structure to scan for template expressions.

        Returns:
            Tuple of (config_path, error_message) if invalid, or None if valid.

        """
        return await self._async_validate_with_fresh_template_fallback(
            lambda paths: self._validate_template_value(
                blueprint_dict,
                "",
                skip_blueprint_metadata=True,
                available_template_paths=paths,
            )
        )

    @staticmethod
    def _build_translation_index(loaded: dict[str, str], language: str) -> dict[str, str]:
        """Build a flat key→template index from loaded translations.

        Extracts translation keys from all categories by stripping the
        ``component.{DOMAIN}.{category}.`` prefix (and optional ``.message``
        suffix), yielding a direct O(1) lookup dictionary.

        Args:
            loaded: Raw translation dict from async_get_translations.
            language: Language code (for debug logging).

        Returns:
            A dict mapping translation keys to their template strings.

        """
        index: dict[str, str] = {}
        prefix = f"component.{DOMAIN}."
        for full_key, template in loaded.items():
            if not isinstance(template, str) or not full_key.startswith(prefix):
                continue
            suffix = full_key[len(prefix) :]
            parts = suffix.split(".", 1)
            if len(parts) != 2:
                continue
            category = parts[0]
            key = parts[1]
            if key.endswith(".message"):
                key = key[:-8]
            if key not in index:
                index[key] = template
            else:
                _LOGGER.warning(
                    "Translation key collision for language=%s: key=%r "
                    "already indexed (previous=%r, new=%r in category=%r). "
                    "First-loaded value wins; rename one of the keys to "
                    "avoid ambiguity.",
                    language,
                    key,
                    index[key],
                    template,
                    category,
                )
        _LOGGER.debug(
            "Built translation index for %s with %d keys",
            language,
            len(index),
        )
        return index

    @staticmethod
    def _recover_startup_claims(file_paths: list[str], blueprints_root: str) -> None:
        """Recover orphaned claims for persisted paths, then discovered ones.

        Persisted keys are storage data: resolve each candidate's
        canonical path (parent symlinks included; the file itself need
        not exist) and recover only inside the blueprint root, so a
        crafted key or symlinked parent cannot redirect recovery —
        which links claim bytes into place — outside it.
        """
        root_real = os.path.realpath(blueprints_root)
        contained: list[str] = []
        for file_path in file_paths:
            real_path = os.path.realpath(file_path)
            try:
                inside = os.path.commonpath([root_real, real_path]) == root_real
            except ValueError:
                inside = False
            if inside and real_path != root_real:
                contained.append(real_path)
            else:
                _LOGGER.warning(
                    "Skipping startup claim recovery outside the blueprint root: %s", file_path
                )
        BlueprintFileStore.recover_orphaned_claims(contained)
        BlueprintFileStore.recover_discovered_orphaned_claims(blueprints_root)

    async def async_setup(self) -> None:
        """Load persisted data from storage.

        This method reads the stored metadata from the local filesystem
        to restore the state between restarts.
        """
        storage_data = await self._store.async_load()
        integration_version = await get_integration_version(self.hass)
        if integration_version != UNKNOWN_VERSION:
            self._scan_cache_version = f"{get_ha_version(self.hass)}:{integration_version}"
        self.setup_complete = True

        if isinstance(storage_data, dict) and storage_data:
            persisted_hash_version = storage_data.get(STORAGE_KEY_HASH_ALGORITHM_VERSION)
            self._persisted_hash_algorithm_version = (
                persisted_hash_version if isinstance(persisted_hash_version, int) else None
            )
            hash_version_matches = (
                self._persisted_hash_algorithm_version == CURRENT_HASH_ALGORITHM_VERSION
            )
            cached = storage_data.get("scan_cache")
            if (
                hash_version_matches
                and self._scan_cache_version
                and storage_data.get("scan_cache_version") == self._scan_cache_version
                and isinstance(cached, dict)
            ):
                self._scan_cache = {
                    key: value
                    for key, value in cached.items()
                    if isinstance(key, str) and _valid_cache_entry(value)
                }
                self._saved_scan_cache = self._scan_cache

            deletions = storage_data.get("pending_deletions")
            if isinstance(deletions, list):
                self._pending_deletions = {rel for rel in deletions if isinstance(rel, str)}
            metadata = storage_data.get("metadata") or {}
            if not isinstance(metadata, dict):
                _LOGGER.warning("Malformed metadata storage found, starting fresh")
                metadata = {}

            validated_metadata: dict[str, dict[str, object]] = {}
            for relative_path, entry in metadata.items():
                if isinstance(relative_path, str) and (
                    validated := BlueprintUpdateCoordinator._validate_metadata_entry(entry)
                ):
                    if not hash_version_matches:
                        validated.pop("remote_hash", None)
                        validated.pop("etag", None)
                        validated.pop("last_modified", None)
                    validated_metadata[relative_path] = validated
                else:
                    _LOGGER.warning("Skipping malformed metadata entry for %s", relative_path)

            if not hash_version_matches:
                _LOGGER.info(
                    "Migrated stored metadata to hash algorithm version %s: "
                    "cleared remote hashes and ETags",
                    CURRENT_HASH_ALGORITHM_VERSION,
                )
                self._persisted_hash_algorithm_version = CURRENT_HASH_ALGORITHM_VERSION

            self._persisted_metadata = validated_metadata
            self._load_baseline_metadata = copy.deepcopy(validated_metadata)
            staged_raw = storage_data.get(STORAGE_KEY_STAGED_METADATA) or {}
            if isinstance(staged_raw, dict):
                for staged_rel, staged_entry in staged_raw.items():
                    if isinstance(staged_rel, str) and isinstance(staged_entry, dict):
                        marker = {str(key): value for key, value in staged_entry.items()}
                        # A freshly loaded marker has no live repair owner. Recover
                        # legacy deferred installs using the same proof as new ones.
                        if isinstance(marker.get("local_file_hash"), str):
                            marker["finalize_on_match"] = True
                        self._staged_sources[staged_rel] = marker
            pending_details = storage_data.get(STORAGE_KEY_PENDING_RELOAD_DETAILS) or {}
            legacy_paths = storage_data.get("pending_reload_paths") or {}
            if isinstance(pending_details, dict) and pending_details:
                for domain, detail in pending_details.items():
                    if not isinstance(domain, str) or domain not in ALLOWED_RELOAD_DOMAINS:
                        continue
                    if not isinstance(detail, dict):
                        continue
                    raw_paths = detail.get("paths")
                    paths = (
                        frozenset(p for p in raw_paths if isinstance(p, str))
                        if isinstance(raw_paths, list)
                        else None
                    )
                    generation = detail.get("generation")
                    raw_explicit = detail.get("explicit_paths")
                    explicit_paths = (
                        frozenset(p for p in raw_explicit if isinstance(p, str))
                        if isinstance(raw_explicit, list)
                        else frozenset(paths or ())
                    )
                    raw_consumers = detail.get("consumers")
                    consumer_ids: dict[str, frozenset[str]] = {}
                    if isinstance(raw_consumers, dict):
                        for rel, ids in raw_consumers.items():
                            if isinstance(rel, str) and isinstance(ids, list):
                                consumer_ids[rel] = frozenset(
                                    item for item in ids if isinstance(item, str)
                                )
                    raw_registered = detail.get("registered_consumers")
                    registered_consumer_ids: dict[str, frozenset[str]] = {}
                    if isinstance(raw_registered, dict):
                        for rel, ids in raw_registered.items():
                            if isinstance(rel, str) and isinstance(ids, list):
                                known = consumer_ids.get(rel, frozenset())
                                registered_consumer_ids[rel] = (
                                    frozenset(item for item in ids if isinstance(item, str)) & known
                                )
                    loaded_generation = (
                        generation if isinstance(generation, int) and generation >= 1 else 1
                    )
                    self._pending_reloads[domain] = _PendingReload(
                        paths,
                        loaded_generation,
                        explicit_paths,
                        consumer_ids,
                        registered_consumer_ids,
                    )
                    # Seed allocator from loaded generation.
                    self._pending_reload_generations[domain] = max(
                        self._pending_reload_generations.get(domain, 0), loaded_generation
                    )
            else:
                pending_reload_domains = storage_data.get("pending_reload_domains") or []
                if isinstance(pending_reload_domains, list):
                    for domain in pending_reload_domains:
                        if not isinstance(domain, str) or domain not in ALLOWED_RELOAD_DOMAINS:
                            continue
                        legacy_domain_paths = (
                            legacy_paths.get(domain) if isinstance(legacy_paths, dict) else None
                        )
                        paths = (
                            frozenset(p for p in legacy_domain_paths if isinstance(p, str))
                            if isinstance(legacy_domain_paths, list) and legacy_domain_paths
                            else None
                        )
                        self._pending_reloads[domain] = _PendingReload(paths, 1)

            if STORAGE_KEY_LAST_HA_VERSION in storage_data:
                version_data = storage_data[STORAGE_KEY_LAST_HA_VERSION]
                if isinstance(version_data, str):
                    self._last_ha_version = version_data
                    self._persisted_last_ha_version = version_data
                elif version_data is not None:
                    self._last_ha_version = str(version_data)
                    self._persisted_last_ha_version = self._last_ha_version

            if STORAGE_KEY_LAST_INTEGRATION_VERSION in storage_data:
                integ_version_data = storage_data[STORAGE_KEY_LAST_INTEGRATION_VERSION]
                if isinstance(integ_version_data, str) and integ_version_data != UNKNOWN_VERSION:
                    self._last_integration_version = integ_version_data
                    self._persisted_last_integration_version = integ_version_data
                elif integ_version_data is not None and str(integ_version_data) != UNKNOWN_VERSION:
                    self._last_integration_version = str(integ_version_data)
                    self._persisted_last_integration_version = self._last_integration_version
            evidence = storage_data.get("compatibility_stamp_evidence")
            if evidence is True or storage_data.get("compatibility_stamp_pending") is True:
                self._version_evidence = True
            elif isinstance(evidence, dict):
                self._version_evidence = {
                    path: digest
                    for path, digest in evidence.items()
                    if isinstance(path, str) and isinstance(digest, str)
                }

        # Remove any previously persisted incompatibility issues once when updating from <= 2.16
        if self._persisted_last_integration_version is None:
            self._async_migrate_persistent_incompatibility_issues()

        if not self.check_compatibility:
            self.async_clear_incompatibility_issues()

        # Recover blueprints left only in a .delete claim by an interrupted
        # claim-based mutation before the first scan looks at the paths:
        # persisted paths first, then claims discovered by scanning the
        # tree (a blueprint claimed before its path was ever persisted has
        # no metadata entry to iterate).
        await self.hass.async_add_executor_job(
            BlueprintUpdateCoordinator._recover_startup_claims,
            [
                self.hass.config.path(BLUEPRINTS_DATA_DIR, rel_path)
                for rel_path in self._persisted_metadata
            ],
            self.hass.config.path(BLUEPRINTS_DATA_DIR),
        )
        if isinstance(storage_data, dict):
            # Load pending recovered announcements before any startup save
            # below can rewrite storage without them.
            pending_announcements = storage_data.get("pending_recovered_announcements")
            if isinstance(pending_announcements, dict):
                for rel, record in pending_announcements.items():
                    if not isinstance(rel, str) or not isinstance(record, dict):
                        continue
                    digest = record.get("local_file_hash")
                    identity = record.get("identity")
                    if (
                        not isinstance(digest, str)
                        or not digest
                        or not isinstance(identity, list)
                        or len(identity) != 5
                        or any(
                            not isinstance(value, int) or isinstance(value, bool)
                            for value in identity
                        )
                    ):
                        continue
                    previous_hash = record.get("previous_hash")
                    commit_token = record.get("commit_token")
                    self._pending_recovered_announcements[rel] = {
                        "local_file_hash": digest,
                        "identity": list(identity),
                        "previous_hash": previous_hash if isinstance(previous_hash, str) else None,
                        "had_breaking_risks": record.get("had_breaking_risks") is True,
                        "commit_token": commit_token if isinstance(commit_token, str) else None,
                        "event_fired": record.get("event_fired") is True,
                    }
            pending_pins = storage_data.get("pending_auto_fix_pins")
            evidence = storage_data.get("pin_retirement_evidence")
            if isinstance(evidence, dict):
                rel = evidence.get("relative_path")
                digest = evidence.get("local_file_hash")
                previous_pin = self._validate_metadata_entry(evidence.get("pin_snapshot"))
                if isinstance(rel, str) and isinstance(digest, str) and previous_pin is not None:
                    path = self.hass.config.path(BLUEPRINTS_DATA_DIR, rel)
                    if get_blueprint_relative_path(self.hass, path) != rel or not (
                        await self.hass.async_add_executor_job(
                            self._file_store.confirm_file_commit, path, digest
                        )
                    ):
                        row = self._persisted_metadata.setdefault(rel, {})
                        for field_name in self._current_pin_snapshot(rel):
                            if field_name in previous_pin:
                                row[field_name] = previous_pin[field_name]
                            else:
                                row.pop(field_name, None)
                        intent = evidence.get("auto_fix_intent")
                        if isinstance(intent, dict):
                            pending_pins = (
                                dict(pending_pins) if isinstance(pending_pins, dict) else {}
                            )
                            pending_pins.setdefault(rel, intent)
            retirement = storage_data.get("source_retirement_evidence")
            if isinstance(retirement, dict):
                relative_path = retirement.get("relative_path")
                digest = retirement.get("local_file_hash")
                if isinstance(relative_path, str) and isinstance(digest, str):
                    path = self.hass.config.path(BLUEPRINTS_DATA_DIR, relative_path)
                    if get_blueprint_relative_path(self.hass, path) == relative_path and not (
                        await self.hass.async_add_executor_job(
                            self._file_store.confirm_file_commit, path, digest
                        )
                    ):
                        previous = self._persisted_metadata.setdefault(relative_path, {})
                        rejected_source = retirement.get("source_url", previous.get("source_url"))
                        try:
                            observed = await self.hass.async_add_executor_job(
                                self._file_store.hash_file_if_regular, path
                            )
                        except OSError:
                            observed = None
                        if isinstance(rejected_source, str) and observed and observed != digest:
                            self._staged_sources[relative_path] = {
                                "rejected_source_url": rejected_source,
                                "rejected_local_file_hash": observed,
                                "previous_source_url": retirement.get("previous_source_url"),
                                "previous_local_file_hash": retirement.get(
                                    "previous_local_file_hash"
                                ),
                            }
                        else:
                            # Missing proof is retryable, not evidence of an edit.
                            self._staged_sources[relative_path] = {
                                **retirement,
                                "publishing": True,
                                "finalize_on_match": True,
                            }
                        for name in ("source_url", "local_file_hash"):
                            value = retirement.get(f"previous_{name}")
                            if isinstance(value, str):
                                previous[name] = value
                            else:
                                previous.pop(name, None)
                        for name in ("remote_hash", "etag", "last_modified"):
                            previous.pop(name, None)
            if isinstance(pending_pins, dict):
                await self._async_recover_auto_fix_pins(pending_pins)
        if self._version_evidence is True or (
            isinstance(self._version_evidence, dict)
            and not await self._async_matches_compatibility_evidence(self._version_evidence)
        ):
            self._guard_pass_incomplete = True

        _LOGGER.debug(
            "Loaded metadata for %d blueprints from storage",
            len(self._persisted_metadata),
        )

    async def _async_recover_auto_fix_pins(self, pending: Mapping[object, object]) -> None:
        """Finish interrupted Auto Fix pins only for the reviewed bytes and pin decision."""
        discarded = False
        for rel, marker in pending.items():
            if isinstance(rel, str) and isinstance(marker, dict):
                self._pending_auto_fix_pins[rel] = dict(marker)
            else:
                discarded = True
        # Load all intents before the first save so it cannot erase another repair.
        self._startup_pin_retries = self._pending_auto_fix_pins.copy()
        await self._async_retry_startup_pins(discarded=discarded)

    def release_auto_fix_pin(self, relative: str, progress: BlueprintInstallProgress) -> None:
        """Hand a committed but aborted repair's own intent to refresh recovery."""
        marker = progress.auto_fix_intent
        if (
            progress.committed
            and marker is not None
            and self._pending_auto_fix_pins.get(relative) is marker
        ):
            self._startup_pin_retries[relative] = marker

    async def _async_retry_startup_pins(self, *, discarded: bool = False) -> None:
        """Retry startup and released intents, never an in-progress repair's marker."""
        for rel, marker in list(self._startup_pin_retries.items()):
            path = self.hass.config.path(BLUEPRINTS_DATA_DIR, rel)
            # Wait for any replacement to settle before checking the reviewed digest.
            async with self._file_store.transaction(path):
                try:
                    if self._pending_auto_fix_pins.get(rel) is not marker:
                        continue
                    digest = marker.get("local_file_hash")
                    upstream = marker.get("upstream_hash")
                    if (
                        not isinstance(digest, str)
                        or (upstream is not None and not isinstance(upstream, str))
                        or get_blueprint_relative_path(self.hass, path) != rel
                        or marker.get("pin_snapshot") != self._current_pin_snapshot(rel)
                    ):
                        self._pending_auto_fix_pins.pop(rel)
                        discarded = True
                        continue
                    if not await self.hass.async_add_executor_job(
                        self._file_store.confirm_file_commit, path, digest
                    ):
                        # A failed sync alone does not prove the reviewed bytes changed.
                        observed = await self.hass.async_add_executor_job(
                            self._file_store.hash_file_if_regular, path
                        )
                        if observed != digest:
                            self._pending_auto_fix_pins.pop(rel)
                            discarded = True
                        continue
                    await self._async_pin_blueprint_locked(
                        rel,
                        path,
                        PinReason.USER_APPLIED_AUTO_FIX.value,
                        upstream,
                        raise_errors=True,
                        expected_file=(path, digest),
                    )
                    discarded = False  # The confirmed pin write included earlier removals.
                except (HomeAssistantError, OSError):
                    _LOGGER.warning("Could not recover Auto Fix pin for %s", rel, exc_info=True)
                finally:
                    if (
                        self._pending_auto_fix_pins.get(rel) is not marker
                        and self._startup_pin_retries.get(rel) is marker
                    ):
                        self._startup_pin_retries.pop(rel, None)
        if discarded:
            await self._async_save_metadata(force=True, skip_filter=True)

    async def async_translate(self, key: str, category: str = "common", **kwargs: object) -> str:
        """Translate a key using the current language and category.

        This method builds a unified translation index across all loaded
        categories so every lookup is a single O(1) dict access.  The index
        is built and read inside the translation lock to prevent races
        between concurrent loaders for the same language.

        A tracking set (``_indexed_translation_keys``) eliminates redundant
        per-call index rebuilds: each ``(language, category)`` entry is
        indexed exactly once, on first access.

        Args:
            key: Translation key.
            category: Translation category (common, exceptions, etc.).
            **kwargs: Template arguments for the translation string.

        Returns:
            Translated and formatted string.

        """
        language = getattr(self.hass.config, "language", "en")
        cache_key = (language, category)

        if not self.setup_complete:
            return key

        if cache_key not in self._translations:
            async with self._translation_lock:
                if cache_key not in self._translations:
                    try:
                        loaded = await async_get_translations(
                            self.hass, language, category, [DOMAIN]
                        )
                        self._translations[cache_key] = loaded or {}
                    except (OSError, ValueError, KeyError, HomeAssistantError) as err:
                        _LOGGER.debug(
                            "Could not load translations for %s (%s) for language %s: %s",
                            DOMAIN,
                            category,
                            language,
                            err,
                        )
                        self._translations[cache_key] = {}

                loaded = self._translations[cache_key]
                if loaded and cache_key not in self._indexed_translation_keys:
                    language_index = self._translation_index.setdefault(language, {})
                    language_index.update(self._build_translation_index(loaded, language))
                    self._indexed_translation_keys.add(cache_key)
                    _LOGGER.debug(
                        "Successfully loaded translations for language: %s, category: %s",
                        language,
                        category,
                    )

        language_index = self._translation_index.setdefault(language, {})
        for (lang, _cat), loaded in self._translations.items():
            cache = (lang, _cat)
            if lang == language and loaded and cache not in self._indexed_translation_keys:
                language_index.update(self._build_translation_index(loaded, language))
                self._indexed_translation_keys.add(cache)

        template = language_index.get(key)
        if not template:
            template = key
            _LOGGER.debug("Translation key not found: %s", key)

        try:
            return template.format(**kwargs) if kwargs else template
        except (KeyError, ValueError, IndexError) as err:
            _LOGGER.debug(
                "Error formatting translation for key %s: %s",
                key,
                err,
            )
            return template

    def _get_scan_config(self) -> tuple[FilterMode, list[str]]:
        """Extract and validate filtering configuration from the entry.

        Returns:
            A tuple of (filter_mode, selected_blueprints).

        """
        filter_mode = get_validated_filter_mode(
            self.config_entry.options.get(CONF_FILTER_MODE, FilterMode.ALL)
            if self.config_entry
            else FilterMode.ALL
        )
        selected_blueprints = get_validated_selected_blueprints(
            self.config_entry.options.get(CONF_SELECTED_BLUEPRINTS, []) if self.config_entry else []
        )
        return filter_mode, selected_blueprints

    def _filter_existing_metadata(
        self, root: str, metadata: dict[str, dict[str, object]]
    ) -> dict[str, dict[str, object]]:
        """Filter metadata to only include paths that exist on disk.

        This is a synchronous method intended to be run in an executor.

        Args:
            root: Absolute path to the blueprints directory.
            metadata: Map of relative path to metadata dictionary.

        Returns:
            A filtered metadata dictionary.

        """
        filtered: dict[str, dict[str, object]] = {}
        for relative_path, data in metadata.items():
            abs_path = os.path.join(root, relative_path)
            if get_blueprint_relative_path(self.hass, abs_path) == relative_path:
                # Reload may already have succeeded after deleting the active
                # file. Keep the repair retryable until backup claims settle.
                try:
                    if os.path.isfile(abs_path) or self._file_store.find_backup_claims(abs_path):
                        filtered[relative_path] = data
                        continue
                except OSError:
                    _LOGGER.warning("Could not verify backup cleanup for %s", relative_path)
                    filtered[relative_path] = data
                    continue
            _LOGGER.warning("Invalid or unsafe blueprint path filtered: %s", relative_path)
        return filtered

    @staticmethod
    def _is_staged_source_rejection(marker: dict[str, object]) -> bool:
        """Recognize a source verdict persisted alongside staged installs."""
        return isinstance(marker.get("rejected_source_url"), str) and isinstance(
            marker.get("rejected_local_file_hash"), str
        )

    @staticmethod
    def _requires_commit_proof(marker: Mapping[str, object]) -> bool:
        """Return whether scan recovery must verify or supersede this revision."""
        return marker.get("unverified") is True or marker.get("finalize_on_match") is True

    def _has_pending_staged_source(self, relative_path: object) -> bool:
        """Return whether a path still has an install to publish or recover."""
        if not isinstance(relative_path, str):
            return False
        marker = self._staged_sources.get(relative_path)
        return marker is not None and not self._is_staged_source_rejection(marker)

    def _awaiting_auto_fix_pin(self, relative_path: object, digest: object) -> bool:
        """Protect only the installed revision whose pin has not yet been saved."""
        if not isinstance(relative_path, str) or not isinstance(digest, str):
            return False
        intent = self._pending_auto_fix_pins.get(relative_path)
        return intent is not None and intent.get("local_file_hash") == digest

    @staticmethod
    def _validate_metadata_entry(entry: object) -> dict[str, object] | None:
        """Validate and normalize a single metadata entry.

        Args:
            entry: Raw entry from storage.

        Returns:
            A cleaned metadata dictionary if valid, else None.

        """
        if not isinstance(entry, dict):
            return None

        validated: dict[str, object] = {}
        for storage_field in METADATA_STORAGE_FIELDS:
            val = entry.get(storage_field)
            if val is None:
                continue
            if storage_field == "pinned":
                if not isinstance(val, bool):
                    return None
            elif storage_field == "pinned_at":
                if not isinstance(val, (str, int, float)):
                    return None
            elif storage_field == "dismissed_warning":
                if not isinstance(val, dict):
                    return None
            elif not isinstance(val, str):
                return None
            validated[storage_field] = val
        return validated

    async def _async_prune_stale_metadata(
        self, scanned_paths: set[str], *, verified_relative_paths: set[str] | None = None
    ) -> None:
        """Remove metadata for blueprints that no longer exist on disk.

        This method synchronizes in-memory metadata with the latest scan
        results. We preserve metadata for any path that either returned
        in the current scan or still exists as a file on the disk.

        To prevent blocking the event loop, file existence checks are
        performed in the executor.

        Args:
            scanned_paths: Absolute paths still needing resolution.
            verified_relative_paths: Paths already resolved by the scan executor.

        """
        old_count = len(self._persisted_metadata)
        pruned_recovery = False
        blueprints_root = self.hass.config.path(BLUEPRINTS_DATA_DIR)

        scanned_relative_paths = verified_relative_paths or set()
        for path in scanned_paths:
            try:
                if rel := get_blueprint_relative_path(self.hass, path):
                    scanned_relative_paths.add(rel)
            except (ValueError, TypeError, OSError):
                continue

        if (
            candidate_relative_paths := (
                set(self._persisted_metadata)
                | self._pending_deletions
                | {
                    rel
                    for rel, marker in self._staged_sources.items()
                    if self._is_staged_source_rejection(marker)
                }
            )
            - scanned_relative_paths
        ):
            metadata_to_check = {
                rel: self._persisted_metadata.get(rel, {}) for rel in candidate_relative_paths
            }
            valid_metadata = await self.hass.async_add_executor_job(
                self._filter_existing_metadata, blueprints_root, metadata_to_check
            )
            if getattr(self, "_shutdown_requested", False):
                return

            removed_relative_paths = candidate_relative_paths - set(valid_metadata.keys())
            # Never prune recovery state: staged intents and pending-reload
            # paths must survive until their reload is durable.
            pending_paths: set[str] = set()
            for pending in self._pending_reloads.values():
                pending_paths.update(pending.paths or ())
                pending_paths.update(pending.explicit_paths)
            removed_relative_paths -= pending_paths
            removed_relative_paths = {
                rel for rel in removed_relative_paths if not self._has_pending_staged_source(rel)
            }

            if removed_relative_paths:
                async with self._save_lock:
                    # Recheck ownership under the lock: staged or pending
                    # recovery recorded while the executor checks ran must
                    # survive pruning. The second filesystem check runs in
                    # the executor, never blocking the event loop here.
                    live_pending_paths: set[str] = set()
                    for pending in self._pending_reloads.values():
                        live_pending_paths.update(pending.paths or ())
                        live_pending_paths.update(pending.explicit_paths)
                    live_candidates = {
                        rel: metadata_to_check[rel]
                        for rel in removed_relative_paths - live_pending_paths
                        if not self._has_pending_staged_source(rel)
                    }
                    rejected_paths = live_candidates.keys() & self._staged_sources.keys()

                    def _recheck_retained_paths() -> set[str]:
                        """Keep present files and rejection markers with unresolved claims."""
                        retained = set(
                            self._filter_existing_metadata(blueprints_root, live_candidates)
                        )
                        for rel in self._pending_deletions.intersection(live_candidates) - retained:
                            path = os.path.join(blueprints_root, rel)
                            if get_blueprint_relative_path(
                                self.hass, path
                            ) != rel or not self._file_store.confirm_deletion(path):
                                retained.add(rel)
                        for rel in rejected_paths - retained:
                            path = os.path.join(blueprints_root, rel)
                            if get_blueprint_relative_path(
                                self.hass, path
                            ) == rel and not self._path_absent_without_unresolved_claim(path):
                                retained.add(rel)
                        return retained

                    existing_now = await self.hass.async_add_executor_job(_recheck_retained_paths)
                    if getattr(self, "_shutdown_requested", False):
                        return
                    for rel in list(removed_relative_paths):
                        abs_path = os.path.join(blueprints_root, rel)
                        if (
                            rel not in live_candidates
                            or self._has_pending_staged_source(rel)
                            or rel in existing_now
                            or os.path.realpath(abs_path) in self._inflight_counts
                        ):
                            removed_relative_paths.discard(rel)
                            continue
                        self.data.pop(abs_path, None)
                        self._persisted_metadata.pop(rel, None)
                        if rel in self._pending_deletions:
                            self._pending_deletions.remove(rel)
                            pruned_recovery = True
                        if rel in rejected_paths and self._staged_sources.pop(rel, None):
                            pruned_recovery = True
                        meta = metadata_to_check.get(rel) or {}
                        domain_obj = meta.get("domain")
                        domain = normalize_domain(domain_obj) if domain_obj else None
                        self._async_delete_withdrawn_issue_by_relative_path(rel, domain)

        if (len(self._persisted_metadata) < old_count or pruned_recovery) and not getattr(
            self, "_shutdown_requested", False
        ):
            _LOGGER.debug("Pruned stale blueprint metadata from memory, triggering save")
            self.hass.async_create_background_task(
                self._async_save_metadata(force=True), name=f"{DOMAIN}_prune_save"
            )

    async def _async_initialize_results(
        self, blueprints: dict[str, BlueprintMetadata]
    ) -> dict[str, dict[str, object]]:
        """Create the initial results structure from disk scan.

        Pre-populates basic metadata and local hashes. Remote metadata
        is only restored from disk persistence if this is the first scan
        after startup (triggered by _first_update_done).

        Args:
            blueprints: Metadata mapping from scan_blueprints.

        Returns:
            A results dictionary indexed by path.

        """
        if isinstance(blueprints, _ScannedBlueprints):
            await self._async_prune_stale_metadata(
                blueprints.conflicts,
                verified_relative_paths={row["relative_path"] for row in blueprints.values()},
            )
        else:
            await self._async_prune_stale_metadata(set(blueprints))
        if getattr(self, "_shutdown_requested", False):
            return {}
        hash_version_matches = (
            self._persisted_hash_algorithm_version == CURRENT_HASH_ALGORITHM_VERSION
        )
        results = {}
        for path, info in blueprints.items():
            relative_path = info["relative_path"]
            persisted = self._persisted_metadata.get(relative_path) or {}

            results[path] = {
                "name": info["name"],
                "relative_path": relative_path,
                "domain": normalize_domain(info["domain"]),
                "source_url": info["source_url"],
                "local_hash": info["local_hash"],
                "local_file_hash": info.get("local_file_hash", info["local_hash"]),
                "updatable": False,
                "remote_hash": (
                    persisted.get("remote_hash")
                    if (not self._first_update_done and hash_version_matches)
                    else None
                ),
                "invalid_remote_hash": None,
                "remote_content": None,
                "last_error": None,
                "etag": (
                    persisted.get("etag")
                    if (not self._first_update_done and hash_version_matches)
                    else None
                ),
                "last_modified": (
                    self.data.get(path, {}).get("last_modified")
                    if self._first_update_done
                    else (persisted.get("last_modified") if hash_version_matches else None)
                ),
                "persisted_source_url": persisted.get("source_url"),
                "backups_count": info.get("backups_count", 0),
                "pinned": True if persisted.get("pinned") else None,
                "pinned_reason": persisted.get("pinned_reason"),
                "pinned_at": persisted.get("pinned_at"),
                "upstream_incompatible_hash": persisted.get("upstream_incompatible_hash"),
                "dismissed_warning": persisted.get("dismissed_warning"),
            }
        return results

    def _reconcile_new_path(
        self, path: str, info: dict[str, object], *, staged_verified: bool = False
    ) -> None:
        """Reconcile a newly seen path against persisted and staged state."""
        prev = self._handle_source_url_change(
            path,
            info,
            info,
            prev_url=info.get("persisted_source_url"),
            staged_verified=staged_verified,
        )
        if prev is not info:
            info.update(prev)
        elif remote_hash := info.get("remote_hash"):
            relative_path = str(info.get("relative_path") or "")
            persisted = self._persisted_metadata.get(relative_path, {})
            is_pinned = bool(info.get("pinned") or persisted.get("pinned"))
            if is_pinned:
                info["updatable"] = False
            else:
                is_mismatch = info["local_hash"] != remote_hash
                info["updatable"] = is_mismatch
            if info["updatable"]:
                info["etag"] = None
                info["last_modified"] = None

    def _merge_previous_row(
        self, path: str, info: dict[str, object], *, staged_verified: bool = False
    ) -> None:
        """Reconcile one scan row against live metadata and any staged commit."""
        relative_path = info.get("relative_path")
        pins = self._current_pin_snapshot(relative_path if isinstance(relative_path, str) else "")
        current = self.data.get(path)
        if isinstance(current, dict):
            pins.update({name: current[name] for name in pins if current.get(name)})
        info.update(pins)
        if isinstance(relative_path, str):
            info["dismissed_warning"] = self._persisted_metadata.get(relative_path, {}).get(
                "dismissed_warning"
            )
        if not isinstance(current, dict):
            self._reconcile_new_path(path, info, staged_verified=staged_verified)
            return

        prev = self._handle_source_url_change(path, info, current, staged_verified=staged_verified)
        is_updatable, next_invalid, next_error, next_remote = self._apply_ghost_update_detection(
            path, info, prev
        )
        info.update(
            {
                "updatable": is_updatable,
                "remote_hash": next_remote,
                "invalid_remote_hash": next_invalid,
                "remote_content": prev.get("remote_content"),
                "last_error": next_error,
                "etag": prev.get("etag"),
                "last_modified": prev.get("last_modified"),
                "update_blocking_reason": prev.get("update_blocking_reason")
                if is_updatable
                else None,
                "backups_count": info.get("backups_count", prev.get("backups_count", 0)),
                "breaking_risks": prev.get("breaking_risks", []) if is_updatable else [],
                "dismissed_warning": current.get(
                    "dismissed_warning", info.get("dismissed_warning")
                ),
            }
        )
        if prev is not current:
            # A decided source verdict wins over ghost detection and the declaration.
            if "source_url" in prev:
                info["source_url"] = prev.get("source_url")
            if "updatable" in prev:
                info["updatable"] = bool(prev.get("updatable"))
                if not info["updatable"]:
                    info["update_blocking_reason"] = None
                    info["breaking_risks"] = []

    async def _async_update_data(self) -> dict[str, dict[str, object]]:
        """Fetch and synchronize blueprint update data.

        Performs a fast local disk scan to identify blueprints and
        synchronize them with persisted remote metadata. Results are
        returned immediately for UI responsiveness, while an exhaustive
        remote update is triggered in the background.

        Returns:
            A dictionary containing blueprint information and update status.

        """
        filter_mode, selected = self._get_scan_config()
        selected_set = set(selected)
        # Reconcile committed revisions even when options hide their entities.
        hidden_recoveries = {
            rel
            for rel, marker in self._staged_sources.items()
            if self._requires_commit_proof(marker)
            and not should_include_blueprint(rel, filter_mode, selected_set)
        }
        hidden_recoveries.update(
            rel
            for rel in self._pending_recovered_announcements
            if not should_include_blueprint(rel, filter_mode, selected_set)
        )
        if hidden_recoveries:
            selected = sorted(selected_set ^ hidden_recoveries)
        self.invalidate_custom_template_paths_cache()
        revisions_snapshot = dict(self._file_revisions)
        mutation_epochs_snapshot = dict(self._scan_mutation_epochs)
        inflight_snapshot = {path for path, count in self._inflight_counts.items() if count > 0}

        _LOGGER.debug(
            "Starting fast local blueprint scan (filter_mode=%s)",
            filter_mode,
        )

        try:
            max_backups = get_max_backups(self.config_entry)
            scan_started = time.monotonic()
            blueprints = await self.hass.async_add_executor_job(
                self.scan_blueprints,
                self.hass,
                filter_mode,
                selected,
                max_backups,
                self._scan_cache,
            )
            _LOGGER.debug(
                "Local scan including executor wait: %.1f ms",
                (time.monotonic() - scan_started) * 1000,
            )
        except Exception as err:
            _LOGGER.exception("Blueprint scan failed: %s", err)
            raise HomeAssistantError(f"Blueprint scan failed: {err}") from err

        # A coordinator replaced mid-scan must not publish, prune, or save.
        if getattr(self, "_shutdown_requested", False):
            return self.data

        conflicts = blueprints.conflicts if isinstance(blueprints, _ScannedBlueprints) else set()

        # Single publish checkpoint: rows whose file revision moved or that
        # became unverified during the scan keep their current row (or are
        # dropped entirely) and are not handed to background refresh.
        def _changed_since_snapshot(candidate_path: str) -> bool:
            """Return whether one path changed or is in flight since the snapshot."""
            if candidate_path in conflicts:
                return True
            # No path can match an empty mutation history. Recheck live state
            # at every checkpoint, including after recovery awaits.
            if not (
                inflight_snapshot
                or self._inflight_counts
                or mutation_epochs_snapshot
                or self._scan_mutation_epochs
                or revisions_snapshot
                or self._file_revisions
            ):
                return False
            real_candidate = os.path.realpath(candidate_path)
            return (
                real_candidate in inflight_snapshot
                or real_candidate in self._inflight_counts
                or self._scan_mutation_epochs.get(real_candidate)
                != mutation_epochs_snapshot.get(real_candidate)
                or self._file_revisions.get(real_candidate, 0)
                != revisions_snapshot.get(real_candidate, 0)
            )

        results = await self._async_initialize_results(blueprints)
        # A failed install may have left its only copy under a claim before
        # this scan began. Preserve its entity until recovery settles.
        pending_paths = {
            rel
            for domain in self._pending_reloads
            for rel in self._pending_reload_relative_paths(domain)
        }
        missing = [
            path
            for path, row in self.data.items()
            if path not in results
            and isinstance(rel := row.get("relative_path"), str)
            and should_include_blueprint(rel, filter_mode, selected_set)
            and rel not in self._pending_deletions
            and rel in pending_paths
        ]
        if missing:
            try:
                conflicts.update(
                    await self.hass.async_add_executor_job(
                        self._file_store.find_orphaned_claims, missing
                    )
                )
            except OSError:
                conflicts.update(missing)
        if getattr(self, "_shutdown_requested", False):
            return self.data
        # Obsolete scan rows must not drive reconciliation side effects
        # (staged-marker pops, persisted validator clearing) that the
        # checkpoint below would only mask by keeping the current row.
        verified_candidates: dict[str, str] = {}
        verified_identities: dict[str, tuple[int, int, int, int, int]] = {}
        sealed_announcement_paths: dict[str, str] = {}
        receipt_confirmed: set[str] = set()
        pending_announcements_retired = False

        def _announcement_proven(
            candidate_marker: Mapping[str, object], candidate_path: str
        ) -> bool:
            """Return whether worker evidence attributes the file to this attempt.

            A present commit token must be backed by its durable receipt:
            ``worker_committed`` is only an in-memory observation made
            before finalization, so matching bytes on a replacement inode
            must not borrow it. Without a token, the flag is the only
            available evidence.
            """
            if candidate_path in receipt_confirmed:
                return True
            token = candidate_marker.get("commit_token")
            return candidate_marker.get("worker_committed") is True and not (
                isinstance(token, str) and token
            )

        recovered_updates: list[tuple[str, dict[str, object], dict[str, object]]] = []
        candidates: dict[str, dict[str, object]] = {}

        def _recheck_staged_candidates() -> dict[str, str | None]:
            """Identify recovered revisions that changed during verification."""
            changed: dict[str, str | None] = {}
            for path, digest in verified_candidates.items():
                try:
                    observed = self._file_store.hash_file_if_regular(path)
                except OSError:
                    observed = None
                if observed != digest:
                    changed[path] = observed
            return changed

        async with self._save_lock:
            # Deleted candidates and standalone files have no tracked scan row.
            untracked: dict[str, tuple[str, FileRevisionPrecondition]] = {}
            for relative, marker in self._staged_sources.items():
                if not self._requires_commit_proof(marker):
                    continue
                path = self.hass.config.path(BLUEPRINTS_DATA_DIR, relative)
                if (
                    path not in results
                    and get_blueprint_relative_path(self.hass, path) == relative
                    and not _changed_since_snapshot(path)
                ):
                    revision = await self.hass.async_add_executor_job(
                        self._untracked_retirement_revision, path, marker
                    )
                    if revision is not None:
                        untracked[relative] = (path, revision)
            if untracked:

                def _unchanged_untracked() -> set[str]:
                    """Recheck the exact absence or standalone revision used for retirement."""
                    return {
                        rel
                        for rel, (path, revision) in untracked.items()
                        if self._untracked_retirement_revision(path, self._staged_sources[rel])
                        == revision
                    }

                try:
                    # Keep restart evidence through the first Store barrier.
                    await self._async_save_metadata_locked(
                        force=True, skip_filter=True, raise_errors=True
                    )
                    unchanged = await self.hass.async_add_executor_job(_unchanged_untracked)
                    settled = frozenset(
                        rel for rel in unchanged if not _changed_since_snapshot(untracked[rel][0])
                    )
                    if settled:
                        await self._async_save_metadata_locked(
                            force=True,
                            skip_filter=True,
                            raise_errors=True,
                            sealed_recoveries=settled,
                        )
                        unchanged = await self.hass.async_add_executor_job(_unchanged_untracked)
                        for relative in settled & unchanged:
                            if not _changed_since_snapshot(untracked[relative][0]):
                                self._staged_sources.pop(relative, None)
                        if settled.intersection(self._staged_sources):
                            await self._async_save_metadata_locked(
                                force=True, skip_filter=True, raise_errors=True
                            )
                except HomeAssistantError:
                    _LOGGER.warning("Could not retire untracked blueprint intents", exc_info=True)
            for path, info in results.items():
                if _changed_since_snapshot(path):
                    continue
                relative_path = info.get("relative_path")
                marker = (
                    self._staged_sources.get(relative_path)
                    if isinstance(relative_path, str)
                    else None
                )
                if marker and self._requires_commit_proof(marker):
                    # Recovery can rotate the backups after this scan. Wait for
                    # a fresh snapshot rather than sealing a partial restore.
                    try:
                        if await self.hass.async_add_executor_job(
                            self._file_store._find_orphaned_claims, path
                        ):
                            conflicts.add(path)
                            continue
                    except OSError:
                        conflicts.add(path)
                        continue
                    digest = marker.get("local_file_hash")
                    if (
                        isinstance(digest, str)
                        and digest == info.get("local_file_hash")
                        and await self.hass.async_add_executor_job(
                            self._file_store.confirm_file_commit, path, digest
                        )
                    ):
                        verified_candidates[path] = digest
                        # Capture the verified identity and receipt proof in
                        # one synchronous pass. The worker's receipt survives
                        # a stop before the coordinator could record
                        # worker_committed; matching bytes alone do not prove
                        # who wrote them.
                        commit_token = marker.get("commit_token")
                        # Always bind a present token to its receipt, even
                        # when worker success was already observed in this
                        # process: the flag carries no file identity.
                        receipt_token = (
                            commit_token if isinstance(commit_token, str) and commit_token else None
                        )
                        identity, receipt_ok = await self.hass.async_add_executor_job(
                            self._file_store.confirm_recovered_identity,
                            path,
                            digest,
                            receipt_token,
                        )
                        if identity is None:
                            del verified_candidates[path]
                            continue
                        verified_identities[path] = identity
                        if receipt_ok:
                            receipt_confirmed.add(path)
            if verified_candidates:
                for path, digest in list(verified_candidates.items()):
                    info = results[path]
                    relative = str(info["relative_path"])
                    marker = self._staged_sources[relative]
                    source = marker.get("source_url")
                    declared = info.get("source_url")
                    if _changed_since_snapshot(path) or (
                        isinstance(declared, str)
                        and declared
                        and not (
                            isinstance(source, str) and registry.are_same_source(declared, source)
                        )
                    ):
                        del verified_candidates[path]
                        verified_identities.pop(path, None)
                        receipt_confirmed.discard(path)
                        continue
                    candidates[relative] = {
                        "local_file_hash": digest,
                        "etag": None,
                        "remote_hash": None,
                        "last_modified": None,
                    }
                    if isinstance(source, str):
                        candidates[relative]["source_url"] = source
            # Each compensating write removes at least one candidate from
            # verification. Recheck the survivors after every awaited save.
            while candidates:
                try:
                    await self._async_save_metadata_locked(
                        force=True,
                        skip_filter=True,
                        raise_errors=True,
                        candidate_overrides=candidates,
                        recovering=True,
                    )
                except HomeAssistantError:
                    _LOGGER.warning("Staged blueprint recovery save failed", exc_info=True)
                    verified_candidates.clear()
                    verified_identities.clear()
                    receipt_confirmed.clear()
                    break
                if not verified_candidates:
                    break
                changed = await self.hass.async_add_executor_job(_recheck_staged_candidates)
                rejected = False
                for path, observed in changed.items():
                    del verified_candidates[path]
                    verified_identities.pop(path, None)
                    receipt_confirmed.discard(path)
                    info = results[path]
                    relative = str(info["relative_path"])
                    # Never carry a failed candidate into another path's seal.
                    candidates.pop(relative)
                    if observed and not _changed_since_snapshot(path):
                        # Apply the same rejection as a restart from the
                        # confirmed publishing record. Never publish stale bytes.
                        self._handle_source_url_change(
                            path, {**info, "local_file_hash": observed}, self.data.get(path)
                        )
                        if relative not in self._staged_sources:
                            conflicts.add(path)
                            continue
                        rejected = True
                        previous = self._persisted_metadata.get(relative, {})
                        candidates[relative] = {
                            "source_url": previous.get("source_url"),
                            "local_file_hash": previous.get("local_file_hash"),
                            "etag": None,
                            "remote_hash": None,
                            "last_modified": None,
                        }
                    conflicts.add(path)
                if not rejected:
                    break
            if verified_candidates:
                # Seal the batch together: a later restart must not roll a
                # published source back on a subsequent, unrelated body edit.
                # Record recoverable announcements in the same sealed write
                # so a stop before dispatch can retry them after restart.
                for path, digest in list(verified_candidates.items()):
                    relative = str(results[path]["relative_path"])
                    marker = self._staged_sources.get(relative) or {}
                    identity = verified_identities.get(path)
                    if (
                        marker.get("is_auto_update") is not True
                        or identity is None
                        or not _announcement_proven(marker, path)
                    ):
                        continue
                    commit_token = marker.get("commit_token")
                    previous_hash = marker.get("previous_hash")
                    self._pending_recovered_announcements[relative] = {
                        "local_file_hash": digest,
                        "identity": list(identity),
                        "commit_token": commit_token if isinstance(commit_token, str) else None,
                        "previous_hash": previous_hash if isinstance(previous_hash, str) else None,
                        "had_breaking_risks": marker.get("had_breaking_risks") is True,
                        "event_fired": False,
                    }
                    sealed_announcement_paths[relative] = path
                sealed = frozenset(
                    str(results[path]["relative_path"]) for path in verified_candidates
                )
                try:
                    await self._async_save_metadata_locked(
                        force=True,
                        skip_filter=True,
                        raise_errors=True,
                        candidate_overrides=candidates,
                        sealed_recoveries=sealed,
                    )
                except HomeAssistantError:
                    _LOGGER.warning("Could not seal recovered blueprint sources", exc_info=True)
                    for relative in sealed_announcement_paths:
                        self._pending_recovered_announcements.pop(relative, None)
                    sealed_announcement_paths.clear()
                    verified_candidates.clear()
                    verified_identities.clear()
                    receipt_confirmed.clear()
                else:
                    changed = await self.hass.async_add_executor_job(_recheck_staged_candidates)
                    for path in verified_candidates:
                        # A waiting install can defer publication without
                        # replacing the file. Keep its predecessor's marker
                        # for rollback and notification on the next scan.
                        if path in changed:
                            relative = str(results[path]["relative_path"])
                            self._staged_sources.pop(relative, None)
                            self._pending_recovered_announcements.pop(relative, None)
                            sealed_announcement_paths.pop(relative, None)
                            verified_identities.pop(path, None)
                            receipt_confirmed.discard(path)
                            if path in self.data:
                                self._invalidate_sealed_row(
                                    self.data[path], candidates[relative].get("source_url")
                                )
                            conflicts.add(path)
                    for sealed_path in list(verified_candidates):
                        sealed_relative = str(results[sealed_path]["relative_path"])
                        if sealed_relative in sealed_announcement_paths:
                            # Retired at the announcement boundary, after the
                            # final identity recheck.
                            continue
                        try:
                            await self.hass.async_add_executor_job(
                                self._file_store.discard_commit_receipt, sealed_path
                            )
                        except OSError:
                            _LOGGER.warning(
                                "Could not discard commit receipt for %s",
                                sealed_path,
                                exc_info=True,
                            )
            if getattr(self, "_shutdown_requested", False):
                return self.data
            for path, info in results.items():
                if not _changed_since_snapshot(path):
                    # A readable replacement supersedes any earlier deletion.
                    relative = str(info.get("relative_path"))
                    self._pending_deletions.discard(relative)
                    marker = self._staged_sources.get(relative)
                    self._merge_previous_row(
                        path, info, staged_verified=path in verified_candidates
                    )
                    if (
                        path in verified_candidates
                        and marker
                        and marker.get("is_auto_update") is True
                        and _announcement_proven(marker, path)
                        and relative not in self._staged_sources
                    ):
                        recovered_updates.append((path, info, marker))
            # Retry announcements sealed by an earlier scan that stopped
            # before dispatch. The boundary recheck below re-verifies the
            # recorded identity before anything is emitted. A blueprint
            # deleted or renamed after sealing can never be announced:
            # retire its record once absence without an unresolved claim
            # is proven, instead of persisting it on every save forever.
            recovered_paths = {path for path, _row, _marker in recovered_updates}
            for relative, record in list(self._pending_recovered_announcements.items()):
                if relative in sealed_announcement_paths:
                    continue
                path = self.hass.config.path(BLUEPRINTS_DATA_DIR, relative)
                if path in recovered_paths or _changed_since_snapshot(path):
                    continue
                if path not in results:
                    if (
                        relative not in self._staged_sources
                        and get_blueprint_relative_path(self.hass, path) == relative
                        and await self.hass.async_add_executor_job(
                            self._path_absent_without_unresolved_claim, path
                        )
                    ):
                        self._pending_recovered_announcements.pop(relative, None)
                        pending_announcements_retired = True
                    continue
                recovered_updates.append((path, results[path], record))
                recovered_paths.add(path)

        for scanned_path in list(results):
            if _changed_since_snapshot(scanned_path):
                blueprints.pop(scanned_path, None)
                if scanned_path in self.data:
                    results[scanned_path] = self.data[scanned_path]
                else:
                    results.pop(scanned_path, None)

        # Paths changed during the scan but missed by it are not in
        # results at all: preserve their current row instead of dropping
        # it in the wholesale publish. A path a newer operation deleted
        # has no current row and is never restored.
        for current_path, current_row in self.data.items():
            if (
                current_path not in results
                and _changed_since_snapshot(current_path)
                and isinstance(relative := current_row.get("relative_path"), str)
                and should_include_blueprint(relative, filter_mode, selected_set)
            ):
                results[current_path] = current_row
                blueprints.pop(current_path, None)

        if hidden_recoveries:
            results = {
                path: row
                for path, row in results.items()
                if row.get("relative_path") not in hidden_recoveries
            }
        self._refresh_generation += 1
        generation = self._refresh_generation
        self.data = results
        if isinstance(blueprints, _ScannedBlueprints) and self._scan_cache_version:
            # Replace rather than mutate: concurrent scans and saves own their snapshots.
            self._scan_cache = blueprints.scan_cache
        self._first_update_done = True
        self._mark_pending_reload_state()
        pending_flag_changed = False
        if recovered_updates or pending_announcements_retired:
            # Dispatch each announcement at its own final check: finish the
            # awaited receipt cleanup first, then recheck identity and fire
            # synchronously, so no replacement can land between the check
            # and the event for this or any earlier path. Matching bytes on
            # a replacement inode must not be announced as the worker's
            # install; metadata recovery above is unaffected. A temporary
            # confirmation failure keeps the pending record for the next
            # scan (its recorded identity is the durable proof); only a
            # confirmed mismatch or a completed dispatch retires it.
            # Records stay pending until the notification itself has been
            # dispatched below: popping them in the loop would let a
            # concurrent save during a later path's awaits durably drop a
            # record whose notification was never queued. Fired records
            # retire only on accepted dispatch; a failed notification
            # keeps them pending with `event_fired` set on the record so
            # the retry notifies without firing the event again.
            names: list[str] = []
            fired: list[str] = []
            superseded: list[str] = []
            for path, row, marker in recovered_updates:
                digest = verified_candidates.get(path) or marker.get("local_file_hash")
                expected_identity = verified_identities.get(path)
                if expected_identity is None:
                    raw_identity = marker.get("identity")
                    if (
                        isinstance(raw_identity, (list, tuple))
                        and len(raw_identity) == 5
                        and all(
                            isinstance(value, int) and not isinstance(value, bool)
                            for value in raw_identity
                        )
                    ):
                        expected_identity = (
                            int(raw_identity[0]),
                            int(raw_identity[1]),
                            int(raw_identity[2]),
                            int(raw_identity[3]),
                            int(raw_identity[4]),
                        )
                try:
                    await self.hass.async_add_executor_job(
                        self._file_store.discard_commit_receipt, path
                    )
                except OSError:
                    _LOGGER.warning("Could not discard commit receipt for %s", path, exc_info=True)
                fresh_identity = None
                unconfirmed = False
                if isinstance(digest, str) and expected_identity is not None:
                    try:
                        fresh_identity = await self.hass.async_add_executor_job(
                            self._file_store.confirm_file_commit_identity, path, digest
                        )
                    except OSError:
                        _LOGGER.warning(
                            "Could not confirm recovered announcement for %s",
                            path,
                            exc_info=True,
                        )
                        unconfirmed = True
                if unconfirmed:
                    continue
                if fresh_identity is not None and fresh_identity == expected_identity:
                    if _changed_since_snapshot(path):
                        # Scan ownership moved during dispatch; retry the
                        # announcement against the current row next scan.
                        continue
                    names.append(str(row["name"]))
                    relative = str(row["relative_path"])
                    # The flag lives on the pending record, not the loop
                    # marker: for freshly sealed entries the marker is the
                    # staged-source dict, which is never persisted.
                    record = self._pending_recovered_announcements.get(relative)
                    if record is None or record.get("event_fired") is not True:
                        previous_hash = marker.get("previous_hash")
                        self._fire_update_event(
                            blueprint_name=str(row["name"]),
                            domain=str(row["domain"]),
                            relative_path=relative,
                            source_url=str(row["source_url"]) if row.get("source_url") else None,
                            previous_hash=previous_hash if isinstance(previous_hash, str) else None,
                            new_hash=str(row["local_hash"]),
                            is_auto_update=True,
                            had_breaking_risks=marker.get("had_breaking_risks") is True,
                        )
                        if record is not None:
                            record["event_fired"] = True
                            pending_flag_changed = True
                    fired.append(relative)
                else:
                    # Confirmed supersession retires without a notification.
                    superseded.append(str(row["relative_path"]))
            # Retire superseded records regardless; fired records only
            # once dispatch was accepted. A stop before the save below
            # replays the announcement once.
            dispatched = True
            if names:
                dispatched = await self._async_notify_auto_updates(names) is not False
            for relative in superseded:
                self._pending_recovered_announcements.pop(relative, None)
                pending_announcements_retired = True
            if dispatched:
                for relative in fired:
                    self._pending_recovered_announcements.pop(relative, None)
                    pending_announcements_retired = True
        # A failed checkpoint leaves the durable flag behind the live
        # one; compare still-pending fired records against the last
        # confirmed payload so the next scan retries the checkpoint
        # instead of never writing it again. This runs even when the
        # dispatch above was skipped because the scan could not read the
        # blueprint consistently; the write is skipped once confirmed.
        confirmed_announcements = (self._durable_payload or {}).get(
            "pending_recovered_announcements"
        )
        pending_flag_unconfirmed = False
        for relative, record in self._pending_recovered_announcements.items():
            if record.get("event_fired") is not True:
                continue
            confirmed = (
                confirmed_announcements.get(relative)
                if isinstance(confirmed_announcements, dict)
                else None
            )
            confirmed_identity = confirmed.get("identity") if isinstance(confirmed, dict) else None
            live_identity = record.get("identity")
            if (
                isinstance(confirmed, dict)
                and confirmed.get("event_fired") is True
                and confirmed.get("local_file_hash") == record.get("local_file_hash")
                and isinstance(confirmed_identity, (list, tuple))
                and isinstance(live_identity, (list, tuple))
                and list(confirmed_identity) == list(live_identity)
            ):
                continue
            pending_flag_unconfirmed = True
            break
        # A retirement write that failed after the live record was popped
        # leaves the key durable; retry it on the next scan even though
        # no live record remains to compare.
        retirement_unconfirmed = isinstance(confirmed_announcements, dict) and bool(
            set(confirmed_announcements) - set(self._pending_recovered_announcements)
        )
        if (
            pending_announcements_retired
            or pending_flag_changed
            or pending_flag_unconfirmed
            or retirement_unconfirmed
        ):
            try:
                async with self._save_lock:
                    # Shutdown may have completed while this scan waited
                    # for the lock; a replaced coordinator must not write.
                    if not getattr(self, "_shutdown_requested", False) and self.setup_complete:
                        await self._async_save_metadata_locked(
                            force=True, skip_filter=True, raise_errors=True
                        )
            except HomeAssistantError:
                _LOGGER.warning("Could not retire recovered announcements", exc_info=True)
        # Queue work from the reconciled rows (not the raw scan dict, whose
        # source may have been superseded by reconciliation), and keep
        # rows with a pending staged install out of background work until
        # publication decides them.
        queue_blueprints = {
            scanned_path: row
            for scanned_path, row in results.items()
            if scanned_path in blueprints
            and not self._has_pending_staged_source(row.get("relative_path"))
            and not self._awaiting_auto_fix_pin(
                row.get("relative_path"), row.get("local_file_hash")
            )
        }
        self._start_background_refresh(
            queue_blueprints, generation, file_revisions_snapshot=revisions_snapshot
        )
        # An incomplete guard pass left findings unpublished; rerun forced
        # on this successful refresh instead of waiting for a version change.
        if (
            self._guard_pass_incomplete
            and self.check_compatibility
            and (self._post_ha_update_task is None or self._post_ha_update_task.done())
        ):
            self.async_schedule_post_update_compatibility_guard(force=True)

        _LOGGER.debug("Instant setup complete with %d blueprints", len(results))
        return results

    def _is_semantically_equal(
        self,
        content: object,
        target_hash: object,
        source_url: str,
        expected_domain: object = None,
    ) -> bool:
        """Check if content is semantically equal to a target hash.

        Args:
            content: Raw or normalized YAML content to compare.
            target_hash: Hash of the target blueprint (from normalized YAML).
            source_url: The source URL to use for identity-aware hashing.
            expected_domain: Optional functional domain string.

        Returns:
            True if the content matches the target hash, False otherwise.

        """
        if not isinstance(content, str) or not isinstance(target_hash, str):
            return False

        try:
            content_hash = hash_content(content, source_url, expected_domain=expected_domain)
        except (ValueError, TypeError, HomeAssistantError) as err:
            _LOGGER.debug("Semantic comparison failed: %s", err)
            return False

        return content_hash == target_hash

    def _handle_source_url_change(
        self,
        path: str,
        info: dict[str, object],
        prev: dict[str, object] | None,
        prev_url: object = None,
        *,
        staged_verified: bool = False,
    ) -> dict[str, object]:
        """Reconcile one scanned blueprint with confirmed and staged sources.

        Staged intent matching the file stays hidden behind the confirmed
        source until publication; a genuine edit to a different declared
        source retires the marker; any other hash drift invalidates saved
        validators while keeping the confirmed source.

        Args:
            path: Local path of the blueprint.
            info: Newly scanned blueprint info.
            prev: Previous metadata dictionary.
            prev_url: Explicit previous source URL to compare against.
                Defaults to prev["source_url"].
            staged_verified: Whether file durability and digest were rechecked.

        Returns:
            Updated (possibly invalidated) metadata dictionary.
        """
        prev_source = prev.get("source_url") if isinstance(prev, dict) else None
        # The scanned row itself (``prev is info``) is never a prior
        # confirmation: its declared source is the claim being checked,
        # not evidence for itself.
        resolved_prev_url: str | None = (
            prev_url
            if isinstance(prev_url, str)
            else (prev_source if isinstance(prev_source, str) and prev is not info else None)
        )
        curr_url = info.get("source_url")
        declared_url = curr_url if isinstance(curr_url, str) else None
        base_row = prev if isinstance(prev, dict) else info

        relative_path = info.get("relative_path") or (
            prev.get("relative_path") if isinstance(prev, dict) else None
        )
        if not isinstance(relative_path, str) or not relative_path:
            relative_path = get_blueprint_relative_path(self.hass, path) or (
                None if os.path.isabs(path) else path
            )
        persisted = (
            self._persisted_metadata.get(relative_path, {})
            if isinstance(relative_path, str)
            else {}
        )
        persisted_url = persisted.get("source_url")
        confirmed_url: str | None = (
            persisted_url if isinstance(persisted_url, str) else resolved_prev_url
        )
        scanned_hash = info.get("local_file_hash")
        scanned_hash_str = scanned_hash if isinstance(scanned_hash, str) else None

        staged = self._staged_sources.get(relative_path) if relative_path else None
        staged_hash = staged.get("local_file_hash") if staged else None
        if staged is not None:
            # A retained rejection binds one observed revision to its
            # rejected source: the unchanged declaration must not be
            # re-accepted as a new source on the next scan. A different
            # revision or a deliberate source change supersedes it.
            rejected_source = staged.get("rejected_source_url")
            rejected_hash = staged.get("rejected_local_file_hash")
            if isinstance(rejected_source, str) and isinstance(rejected_hash, str):
                if (
                    scanned_hash_str == rejected_hash
                    and declared_url is not None
                    and registry.are_same_source(declared_url, rejected_source)
                ):
                    previous_rejected_source = staged.get("previous_source_url")
                    return {
                        **base_row,
                        "source_url": (
                            previous_rejected_source
                            if isinstance(previous_rejected_source, str)
                            else confirmed_url
                        ),
                        "etag": None,
                        "remote_hash": None,
                        "last_modified": None,
                        "remote_content": None,
                        "invalid_remote_hash": None,
                        "last_error": None,
                        "updatable": False,
                    }
                if relative_path:
                    self._staged_sources.pop(relative_path, None)
            # Retain intent only on exact staged match or unchanged awaiting op.
            staged_source = staged.get("source_url")
            persisted_hash = persisted.get("local_file_hash")
            declared_is_staged = (
                declared_url is not None
                and isinstance(staged_source, str)
                and registry.are_same_source(declared_url, staged_source)
            )
            unchanged_confirmed = (
                isinstance(persisted_hash, str)
                and scanned_hash_str is not None
                and scanned_hash_str == persisted_hash
            )
            content_is_staged = (
                scanned_hash_str is not None
                and isinstance(staged_hash, str)
                and scanned_hash_str == staged_hash
            )
            exact_staged = content_is_staged and (declared_is_staged or not declared_url)
            if staged.get("publishing") is True and not exact_staged:
                # Candidate never re-verified: restore previous association.
                if relative_path and relative_path in self._persisted_metadata:
                    restored_entry = self._persisted_metadata[relative_path]
                    for marker_field, field_name in (
                        ("previous_source_url", "source_url"),
                        ("previous_local_file_hash", "local_file_hash"),
                    ):
                        previous_value = staged.get(marker_field)
                        if isinstance(previous_value, str):
                            restored_entry[field_name] = previous_value
                        else:
                            restored_entry.pop(field_name, None)
                    for field_name in ("etag", "last_modified", "remote_hash"):
                        restored_entry.pop(field_name, None)
                previous_source = staged.get("previous_source_url")
                confirmed_url = previous_source if isinstance(previous_source, str) else None
                if relative_path:
                    # Keep the rejection tied to the observed revision and
                    # source so the next ordinary scan cannot re-accept the
                    # unchanged declaration. A verified candidate or a
                    # deliberate source change supersedes the marker.
                    rejected_declared = (
                        staged_source if isinstance(staged_source, str) else declared_url
                    )
                    if isinstance(rejected_declared, str) and scanned_hash_str is not None:
                        rejected_marker: dict[str, object] = {
                            "rejected_source_url": rejected_declared,
                            "rejected_local_file_hash": scanned_hash_str,
                        }
                        if isinstance(previous_source, str):
                            rejected_marker["previous_source_url"] = previous_source
                        previous_hash = staged.get("previous_local_file_hash")
                        if isinstance(previous_hash, str):
                            rejected_marker["previous_local_file_hash"] = previous_hash
                        self._staged_sources[relative_path] = rejected_marker
                    elif scanned_hash_str is not None:
                        self._staged_sources.pop(relative_path, None)
                # Rejected candidate: never fall through to ordinary handling.
                return {
                    **base_row,
                    "source_url": confirmed_url,
                    "etag": None,
                    "remote_hash": None,
                    "last_modified": None,
                    "remote_content": None,
                    "invalid_remote_hash": None,
                    "last_error": None,
                    "updatable": False,
                }
            # Readable non-candidate bytes supersede the unverified
            # candidate; unreadable files keep its marker.
            requires_commit_proof = self._requires_commit_proof(staged)
            if (
                relative_path
                and requires_commit_proof
                and scanned_hash_str is not None
                and not content_is_staged
            ):
                self._staged_sources.pop(relative_path, None)
            if exact_staged:
                can_promote = (
                    staged_verified if requires_commit_proof else staged.get("publishing") is True
                )
                if not can_promote:
                    if staged.get("publishing") is True:
                        previous_source = staged.get("previous_source_url")
                        confirmed_url = (
                            previous_source if isinstance(previous_source, str) else None
                        )
                    return {
                        **base_row,
                        "source_url": confirmed_url,
                        "updatable": False,
                        "etag": None,
                        "remote_hash": None,
                        "last_modified": None,
                        "remote_content": None,
                        "invalid_remote_hash": None,
                        "last_error": None,
                    }
                if relative_path:
                    self._staged_sources.pop(relative_path, None)
                    promoted = self._persisted_metadata.setdefault(relative_path, {})
                    if isinstance(staged_source, str):
                        promoted["source_url"] = staged_source
                    promoted["local_file_hash"] = staged_hash
                    for field_name in ("etag", "last_modified", "remote_hash"):
                        promoted.pop(field_name, None)
                    # Record pending reload defensively at promotion.
                    promote_domain = base_row.get("domain")
                    if isinstance(promote_domain, str) and promote_domain:
                        self._record_pending_reload_locked(promote_domain, relative_path)
                return {
                    **base_row,
                    "source_url": (
                        staged_source if isinstance(staged_source, str) else confirmed_url
                    ),
                    "updatable": False,
                    # New source: clear stale remote fields, keep scanned local hashes.
                    "remote_hash": None,
                    "etag": None,
                    "last_modified": None,
                    "remote_content": None,
                    "invalid_remote_hash": None,
                    "last_error": None,
                    "local_hash": info.get("local_hash"),
                    "local_file_hash": scanned_hash_str,
                }
            # Transient read or drift under the confirmed declaration: keep intent.
            declared_matches_confirmed = (
                declared_url is not None
                and confirmed_url is not None
                and registry.are_same_source(declared_url, confirmed_url)
            )
            keep_marker = scanned_hash_str is None or (
                declared_matches_confirmed and not unchanged_confirmed
            )
            if relative_path and not keep_marker:
                self._staged_sources.pop(relative_path, None)

        persisted_hash = persisted.get("local_file_hash")
        if (
            isinstance(persisted_hash, str)
            and scanned_hash_str
            and scanned_hash_str != persisted_hash
        ):
            # Local edit: saved validators no longer describe this file,
            # including on legacy rows without a recorded source URL.
            _LOGGER.debug(
                "Local blueprint edit detected for %s; clearing saved validators",
                path,
            )
            if relative_path and relative_path in self._persisted_metadata:
                entry = self._persisted_metadata[relative_path]
                for field_name in ("etag", "last_modified", "remote_hash", "local_file_hash"):
                    entry.pop(field_name, None)
            if (
                declared_url
                and confirmed_url is not None
                and not registry.are_same_source(declared_url, confirmed_url)
            ):
                return self._invalidate_blueprint_metadata(
                    path, confirmed_url, declared_url, base_row
                )
            return {
                **base_row,
                "source_url": confirmed_url or declared_url,
                "etag": None,
                "remote_hash": None,
                "last_modified": None,
                "remote_content": None,
                "invalid_remote_hash": None,
                "last_error": None,
                "updatable": False,
            }

        if (
            isinstance(resolved_prev_url, str)
            and declared_url
            and not registry.are_same_source(resolved_prev_url, declared_url)
        ):
            return self._invalidate_blueprint_metadata(
                path, resolved_prev_url, declared_url, base_row
            )
        return base_row

    def _invalidate_blueprint_metadata(
        self, path: str, prev_url: str, curr_url: str, prev: dict[str, object]
    ) -> dict[str, object]:
        """Invalidate all remote-derived metadata for a blueprint.

        This is called when the source URL changes, ensuring that old ETags,
        hashes, and content are cleared from memory. Persistence happens on
        the next save (scan-end or publish).

        Args:
            path: Local path of the blueprint.
            prev_url: The previous source URL.
            curr_url: The new source URL.
            prev: The current metadata dictionary to be invalidated.

        Returns:
            The invalidated metadata dictionary.
        """
        _LOGGER.info(
            "Source URL changed for %s (%s -> %s); clearing remote cache",
            path,
            redact_url(prev_url),
            redact_url(curr_url),
        )
        if not (relative_path := prev.get("relative_path")):
            relative_path = get_blueprint_relative_path(self.hass, path)

        if relative_path and isinstance(relative_path, str):
            prev_entry = self._persisted_metadata.get(relative_path)
            if (
                isinstance(prev_entry, dict)
                and prev_entry.get("pinned_reason") == PinReason.MANUAL.value
            ):
                prev_entry["remote_hash"] = None
                prev_entry["source_url"] = curr_url
            else:
                self._persisted_metadata.pop(relative_path, None)

        return {
            **prev,
            "source_url": curr_url,
            "remote_hash": None,
            "invalid_remote_hash": None,
            "remote_content": None,
            "last_error": None,
            "etag": None,
            "last_modified": None,
            "updatable": False,
        }

    def _apply_ghost_update_detection(
        self, path: str, info: dict[str, object], prev_data: dict[str, object]
    ) -> tuple[bool, str | None, str | None, str | None]:
        """Apply ghost update detection to a blueprint.

        If a ghost update is detected, updatable is set to False and the
        remote_hash is synced to the local_hash.

        Args:
            path: Local path of the blueprint.
            info: Newly scanned blueprint info.
            prev_data: Previous metadata dictionary.

        Returns:
            A tuple of (is_updatable, next_invalid_remote_hash, next_last_error, next_remote_hash).

        """
        local_hash = info["local_hash"]
        remote_hash = info.get("remote_hash") or prev_data.get("remote_hash")
        is_updatable = bool(remote_hash and local_hash != remote_hash)
        next_invalid = prev_data.get("invalid_remote_hash")
        next_error = prev_data.get("last_error")

        relative_path = str(info.get("relative_path") or "")
        persisted = self._persisted_metadata.get(relative_path, {})
        is_pinned = bool(info.get("pinned") or prev_data.get("pinned") or persisted.get("pinned"))
        # Only remote validation followed by a confirmed unpin releases the pin.
        if is_pinned:
            _LOGGER.debug("Pinned blueprint %s: suppressing update", path)
            return (
                False,
                str(next_invalid) if isinstance(next_invalid, str) else None,
                str(next_error) if isinstance(next_error, str) else None,
                str(remote_hash) if isinstance(remote_hash, str) else None,
            )

        if is_updatable and self._is_ghost_update(local_hash, prev_data):
            _LOGGER.debug("Ghost update detected for %s; forcing updatable=False", path)
            return False, None, None, str(local_hash) if local_hash else None

        return (
            is_updatable,
            str(next_invalid) if isinstance(next_invalid, str) else None,
            str(next_error) if isinstance(next_error, str) else None,
            str(remote_hash) if isinstance(remote_hash, str) else None,
        )

    def _is_ghost_update(self, current_local_hash: object, prev_data: dict[str, object]) -> bool:
        """Check if a detected update is actually a 'ghost update'.

        A ghost update occurs when the content is effectively identical
        to the local version after transport-level normalization, but
        the previous hashes were out of sync.

        Args:
            current_local_hash: The hash of the freshly scanned local file.
            prev_data: Previous metadata dictionary for this path.

        Returns:
            True if the cached remote content matches the local hash.

        """
        remote_content = prev_data.get("remote_content")
        source_url = prev_data.get("source_url")
        if (
            not isinstance(remote_content, str)
            or not isinstance(current_local_hash, str)
            or not isinstance(source_url, str)
        ):
            return False
        domain = prev_data.get("domain")
        expected_domain = str(domain) if domain else None
        return self._is_semantically_equal(
            remote_content,
            current_local_hash,
            source_url,
            expected_domain=expected_domain,
        )

    def _start_background_refresh(
        self,
        blueprints: Mapping[str, Mapping[str, object]],
        generation: int | None = None,
        file_revisions_snapshot: Mapping[str, int] | None = None,
    ) -> None:
        """Start background work for the newest local scan generation.

        Args:
            blueprints: Dictionary of blueprints to scan remotely.
            generation: Identity of the local scan that produced the snapshot.
            file_revisions_snapshot: File revisions captured at scan start;
                queued work is validated against these, not live revisions
                read after awaits in the worker.

        """
        if getattr(self, "_shutdown_requested", False):
            return
        if generation is None:
            generation = self._refresh_generation
        if self._background_task and not self._background_task.done():
            _LOGGER.debug("Cancelling obsolete background refresh generation")
            self._refresh_predecessors.add(self._background_task)
            self._background_task.add_done_callback(self._refresh_predecessors.discard)
            self._background_task.cancel()

        self._background_task = self.hass.async_create_background_task(
            self._async_background_refresh(
                blueprints, generation, file_revisions_snapshot=file_revisions_snapshot
            ),
            name=f"{DOMAIN}_background_refresh",
        )

    @callback
    def _async_cancel_background_task(self) -> None:
        """Cancel the background task on unload."""
        self._guard_cancel_generation = getattr(self, "_guard_cancel_generation", 0) + 1
        self._refresh_generation += 1
        if self._background_task and not self._background_task.done():
            _LOGGER.debug("Cancelling background refresh task on unload")
            self._background_task.cancel()
        if self._post_ha_update_task and not self._post_ha_update_task.done():
            _LOGGER.debug("Cancelling post HA update task on unload")
            self._post_ha_update_task.cancel()

    def _is_current_refresh_item(
        self,
        work_item: RefreshWorkItem | None,
    ) -> bool:
        """Return whether work is direct or still owned by the authoritative scan."""
        if work_item is None:
            return True
        if work_item.file_revision is not None:
            real_path = work_item.real_path or os.path.realpath(work_item.path)
            if (
                real_path in self._inflight_counts
                or self._file_revisions.get(real_path, 0) != work_item.file_revision
            ):
                return False
        return work_item.matches(self._refresh_generation, self.data)

    async def _async_background_refresh(
        self,
        blueprints: Mapping[str, Mapping[str, object]],
        generation: int | None = None,
        file_revisions_snapshot: Mapping[str, int] | None = None,
    ) -> None:
        """Fetch remote updates in the background using a task queue.

        This method initializes a pool of background workers to process
        blueprint updates concurrently. It ensures that workers are cleaned up
        gracefully by enqueuing a sentinel (None) for each worker and waiting
        for them to terminate using asyncio.gather, even if the task is canceled
        while awaiting the queue to join.

        Args:
            blueprints: Dictionary of blueprints to check for updates.
            generation: Identity of the authoritative local scan, when owned.
            file_revisions_snapshot: Revisions captured at scan checkpoint
                time; queued work validates against these captured values.

        """

        def should_stop() -> bool:
            """Recheck shutdown and scan ownership across recovery awaits."""
            return (
                getattr(self, "_shutdown_requested", False)
                or self.hass.state is CoreState.stopping
                or (generation is not None and generation != self._refresh_generation)
            )

        rescan_restore = False
        session = None
        try:
            if should_stop():
                return

            async with self._refresh_lock:
                if should_stop():
                    return
                try:
                    rescan_restore = await self._async_retry_pending_reloads()
                except HomeAssistantError as err:
                    _LOGGER.warning("Deferring pending reload recovery: %s", err)
                if rescan_restore or should_stop():
                    return
                async with self._safe_hostname_lock:
                    self._safe_hostname_cache.clear()
                self.invalidate_custom_template_paths_cache()
                results_to_notify: list[str] = []
                updated_domains: set[str] = set()
                queue: asyncio.Queue[
                    tuple[str, dict[str, object], RefreshWorkItem | None] | None
                ] = asyncio.Queue()

                for path, info in blueprints.items():
                    info_dict = dict(info)
                    captured_real_path = os.path.realpath(path)
                    # Ownership is validated against the revision captured
                    # at scan checkpoint time, never a live read taken
                    # after awaiting reload recovery above.
                    captured_revision = (
                        file_revisions_snapshot.get(captured_real_path, 0)
                        if file_revisions_snapshot is not None
                        else self._file_revisions.get(captured_real_path, 0)
                    )
                    work_item = (
                        RefreshWorkItem.capture(
                            generation,
                            path,
                            info_dict,
                            real_path=captured_real_path,
                            file_revision=captured_revision,
                        )
                        if generation is not None
                        else None
                    )
                    queue.put_nowait((path, info_dict, work_item))

                session = get_guarded_async_client(self.hass, **self._get_client_kwargs())

                async def _worker() -> None:
                    """Process blueprints from the queue."""
                    while True:
                        item = await queue.get()
                        if item is None:
                            queue.task_done()
                            break

                        blueprint_path, blueprint_info, work_item = item
                        try:
                            if not self._is_current_refresh_item(work_item):
                                continue
                            await self._async_update_blueprint_in_place(
                                session,
                                blueprint_path,
                                blueprint_info,
                                results_to_notify,
                                updated_domains,
                                refresh_work=work_item,
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            _LOGGER.exception("Error in background worker for %s", blueprint_path)
                        finally:
                            queue.task_done()

                workers = [
                    self.hass.async_create_background_task(_worker(), name=f"{DOMAIN}_worker_{i}")
                    for i in range(MAX_CONCURRENT_REQUESTS)
                ]

                cancellation: asyncio.CancelledError | None = None
                try:
                    if workers:
                        await queue.join()
                except asyncio.CancelledError as err:
                    cancellation = err
                    for worker in workers:
                        worker.cancel()
                finally:
                    if cancellation is None:
                        for _ in workers:
                            await queue.put(None)
                    if workers:
                        await asyncio.gather(*workers, return_exceptions=True)

                if cancellation is not None:
                    if results_to_notify:
                        await asyncio.shield(self.async_reconcile_reload_services(updated_domains))
                    raise cancellation

                if not queue.empty():
                    _LOGGER.warning(
                        "Background refresh finished with %d unprocessed items in queue",
                        queue.qsize(),
                    )

                _LOGGER.debug("Background refresh complete")
                if results_to_notify:
                    await self._async_handle_notifications(results_to_notify, updated_domains)
                elif generation is None or generation == self._refresh_generation:
                    await self._async_save_metadata()
                if generation is None or generation == self._refresh_generation:
                    self.async_set_updated_data(self.data)
        finally:
            if asyncio.current_task() is self._background_task:
                self._background_task = None
            # A new scan replaces this generation. Release refresh ownership
            # first so starting its background work cannot cancel this task.
            if rescan_restore and not should_stop():
                await self.async_request_refresh()

    async def _async_save_metadata(
        self,
        force: bool = False,
        skip_filter: bool = False,
        raise_errors: bool = False,
        version_overrides: tuple[str | None, str | None] | None = None,
    ) -> None:
        """Save current metadata under the save lock.

        Args:
            force: If True, bypass equality checks and write to disk.
            skip_filter: If True, bypass os.path.isfile checks on candidate paths.
            raise_errors: If True, raise HomeAssistantError unless the write
                is confirmed complete.
            version_overrides: Staged (HA, integration) stamps for this save.
        """
        if not self.setup_complete:
            if raise_errors:
                raise HomeAssistantError("Blueprint metadata storage is not ready")
            return
        async with self._save_lock:
            await self._async_save_metadata_locked(
                force=force,
                skip_filter=skip_filter,
                raise_errors=raise_errors,
                version_overrides=version_overrides,
            )

    async def _async_save_metadata_locked(
        self,
        force: bool = False,
        skip_filter: bool = False,
        raise_errors: bool = False,
        candidate_overrides: Mapping[str, Mapping[str, object]] | None = None,
        version_overrides: tuple[str | None, str | None] | None = None,
        excluded_pending_domains: frozenset[str] = frozenset(),
        excluded_staged_path: str | None = None,
        retirement_complete: bool = False,
        version_evidence: dict[str, str] | bool | EllipsisType | None = ...,
        stamp_phase: Literal["provisional", "publishing"] | None = None,
        pending_reload_overrides: Mapping[str, _PendingReload] | None = None,
        recovering: bool = False,
        sealed_recoveries: frozenset[str] = frozenset(),
        adopt_metadata: bool = True,
        pin_evidence: dict[str, object] | None = None,
    ) -> None:
        """Build one payload and adopt it as durable only on a confirmed write."""
        if raise_errors and self.hass.state is CoreState.stopping:
            raise HomeAssistantError("Home Assistant is stopping; metadata write refused")
        effective_ha_version = (
            version_overrides[0] if version_overrides is not None else self._last_ha_version
        )
        effective_integration_version = (
            version_overrides[1]
            if version_overrides is not None
            else self._last_integration_version
        )

        persisted_snapshot = copy.deepcopy(self._persisted_metadata)
        all_relative_paths = set(self._persisted_metadata.keys())
        if candidate_overrides is not None:
            all_relative_paths.update(candidate_overrides)
        for _, info in self.data.items():
            if (relative_path := info.get("relative_path")) and isinstance(relative_path, str):
                all_relative_paths.add(relative_path)

        blueprints_root = self.hass.config.path(BLUEPRINTS_DATA_DIR)
        current_data_map = {
            i["relative_path"]: i for i in self.data.values() if i.get("relative_path")
        }
        candidate_metadata: dict[str, dict[str, object]] = {}
        for relative_path in all_relative_paths:
            existing = dict(self._persisted_metadata.get(relative_path, {}))
            if info := current_data_map.get(relative_path):
                for field_name in (
                    "remote_hash",
                    "etag",
                    "last_modified",
                    "source_url",
                    "local_file_hash",
                ):
                    existing[field_name] = info.get(field_name)
                for field_name in (
                    "pinned",
                    "pinned_reason",
                    "pinned_at",
                    "upstream_incompatible_hash",
                    "dismissed_warning",
                ):
                    if field_name in info:
                        value = info.get(field_name)
                        if value is not None and value is not False:
                            existing[field_name] = value
                        else:
                            existing.pop(field_name, None)
            if candidate_overrides is not None and (
                override := candidate_overrides.get(relative_path)
            ):
                # Candidate overrides win over the live-row merge.
                for field_name, value in override.items():
                    existing[field_name] = value
            candidate_metadata[relative_path] = existing

        if not skip_filter:
            valid_metadata = await self.hass.async_add_executor_job(
                self._filter_existing_metadata, blueprints_root, candidate_metadata
            )
            # Paths under staged/pending recovery may be transiently absent
            # during a claim commit; keep their confirmed metadata.
            protected_paths = {
                rel for rel in self._staged_sources if self._has_pending_staged_source(rel)
            }
            protected_paths.update(self._pending_deletions)
            for pending in self._pending_reloads.values():
                protected_paths.update(pending.paths or ())
                protected_paths.update(pending.explicit_paths)
            for inflight_path in self._inflight_counts:
                if inflight_rel := get_blueprint_relative_path(self.hass, inflight_path):
                    protected_paths.add(inflight_rel)
            final_metadata = {
                k: v
                for k, v in candidate_metadata.items()
                if (k in valid_metadata or k in protected_paths)
                and self._has_meaningful_metadata(v)
            }
        else:
            final_metadata = {
                k: v for k, v in candidate_metadata.items() if self._has_meaningful_metadata(v)
            }

        visible_pending = {
            domain: pending
            for domain, pending in self._pending_reloads.items()
            if domain not in excluded_pending_domains
        }
        if pending_reload_overrides is not None:
            visible_pending.update(pending_reload_overrides)
        save_payload: dict[str, object] = {
            "metadata": final_metadata,
            "pending_reload_domains": sorted(visible_pending),
            STORAGE_KEY_PENDING_RELOAD_DETAILS: {
                domain: {
                    "paths": sorted(pending.paths) if pending.paths is not None else None,
                    "generation": pending.generation,
                    **(
                        {"explicit_paths": sorted(pending.explicit_paths)}
                        if pending.paths is None and pending.explicit_paths
                        else {}
                    ),
                    **(
                        {
                            "consumers": {
                                rel: sorted(ids)
                                for rel, ids in sorted(pending.consumer_ids.items())
                                if ids
                            }
                        }
                        if pending.consumer_ids
                        else {}
                    ),
                    **(
                        {
                            "registered_consumers": {
                                rel: sorted(ids)
                                for rel, ids in sorted(pending.registered_consumer_ids.items())
                                if ids
                            }
                        }
                        if pending.registered_consumer_ids
                        else {}
                    ),
                }
                for domain, pending in sorted(visible_pending.items())
            },
            STORAGE_KEY_HASH_ALGORITHM_VERSION: CURRENT_HASH_ALGORITHM_VERSION,
        }
        scan_cache = self._scan_cache
        if scan_cache:
            save_payload["scan_cache_version"] = self._scan_cache_version
            save_payload["scan_cache"] = scan_cache
        if self._pending_deletions:
            save_payload["pending_deletions"] = sorted(self._pending_deletions)
        if self._pending_auto_fix_pins:
            save_payload["pending_auto_fix_pins"] = copy.deepcopy(self._pending_auto_fix_pins)
        if self._pending_recovered_announcements:
            save_payload["pending_recovered_announcements"] = copy.deepcopy(
                self._pending_recovered_announcements
            )
        if pin_evidence is not None:
            save_payload["pin_retirement_evidence"] = pin_evidence
        staged_sources = {
            rel: marker
            for rel, marker in self._staged_sources.items()
            if rel != excluded_staged_path and rel not in sealed_recoveries
        }
        if recovering and candidate_overrides:
            # Keep restart evidence in the detached write until the scan's
            # final file recheck. Only the publish checkpoint adopts these rows.
            for rel in candidate_overrides:
                marker = staged_sources[rel]
                if (
                    not self._is_staged_source_rejection(marker)
                    and marker.get("publishing") is not True
                ):
                    previous = self._persisted_metadata.get(rel, {})
                    staged_sources[rel] = {
                        **marker,
                        "publishing": True,
                        "previous_source_url": previous.get("source_url"),
                        "previous_local_file_hash": previous.get("local_file_hash"),
                    }
        if staged_sources:
            save_payload[STORAGE_KEY_STAGED_METADATA] = copy.deepcopy(staged_sources)
        if (
            excluded_staged_path
            and not retirement_complete
            and (retiring := self._staged_sources.get(excluded_staged_path))
        ):
            # The write can land before the last file check. Keep enough
            # evidence for startup to reject it even if compensation fails.
            save_payload["source_retirement_evidence"] = {
                **retiring,
                "relative_path": excluded_staged_path,
            }
        if effective_ha_version is not None:
            save_payload[STORAGE_KEY_LAST_HA_VERSION] = effective_ha_version
        if (
            effective_integration_version is not None
            and effective_integration_version != UNKNOWN_VERSION
        ):
            save_payload[STORAGE_KEY_LAST_INTEGRATION_VERSION] = effective_integration_version
        # Ordinary metadata writes inherit evidence; a version-only stamp clears it.
        evidence = (
            self._version_evidence
            if isinstance(version_evidence, EllipsisType)
            else version_evidence
        )
        if evidence is not None:
            save_payload["compatibility_stamp_evidence"] = evidence
        if stamp_phase == "provisional" and isinstance(evidence, dict):
            save_payload["compatibility_stamp_pending"] = True

        if not force and (
            save_payload == self._durable_payload
            or (
                self._durable_payload is None
                and self._load_baseline_metadata is not None
                and final_metadata == self._load_baseline_metadata
                and scan_cache == self._saved_scan_cache
                and not self._pending_reloads
                and not self._pending_deletions
                and not self._staged_sources
                and effective_ha_version == self._persisted_last_ha_version
                and effective_integration_version == self._persisted_last_integration_version
                and self._persisted_hash_algorithm_version == CURRENT_HASH_ALGORITHM_VERSION
                and evidence == self._version_evidence
            )
        ):
            return

        _LOGGER.debug(
            "Saving metadata for %d blueprints to storage",
            len(final_metadata),
        )

        async def _write() -> bool:
            """Read the Core backend confirmation in the task that performed the save."""
            await self._store.async_save(save_payload)
            return self._store.last_write_succeeded is True

        try:
            # Core dispatches the filesystem write to an executor. Keep the save
            # lock until it settles, even if the caller is cancelled mid-write.
            confirmed = await _await_owned_task(asyncio.create_task(_write()))
        except Exception as err:
            _LOGGER.exception("Failed to save metadata to storage")
            if raise_errors:
                raise HomeAssistantError(f"Failed to save blueprint metadata: {err}") from err
            return
        # async_save awaits the backend write unless HA is stopping (then
        # it queues a final write) or the store is read-only (then it
        # returns without invoking the backend at all: see HA's
        # ``_async_handle_write_data``). In both cases the Store shim
        # never confirms, so only an explicitly confirmed write may be
        # adopted as durable.
        if not confirmed:
            _LOGGER.warning("Blueprint metadata write was not confirmed; keeping it retryable")
            if raise_errors:
                raise HomeAssistantError("Blueprint metadata write was not confirmed")
            return

        if adopt_metadata and not recovering and self._persisted_metadata == persisted_snapshot:
            self._persisted_metadata = final_metadata
        if recovering and candidate_overrides:
            for rel in candidate_overrides:
                self._staged_sources[rel] = staged_sources[rel]
        self._durable_payload = copy.deepcopy(save_payload)
        self._saved_scan_cache = scan_cache
        self._unconfirmed_withdrawals.clear()
        self._load_baseline_metadata = copy.deepcopy(final_metadata)
        # The guard adopts its stamp only after checking the publishing write.
        if stamp_phase is None and version_overrides is not None:
            self._last_ha_version, self._last_integration_version = version_overrides
        self._persisted_last_ha_version = effective_ha_version
        self._persisted_last_integration_version = effective_integration_version
        self._version_evidence = evidence if stamp_phase is None else True
        self._persisted_hash_algorithm_version = CURRENT_HASH_ALGORITHM_VERSION

    async def _async_save_pin_locked(
        self,
        rel_path: str,
        fields: Mapping[str, object],
        expected_file: tuple[str, str] | None,
        publish: Callable[[], None],
    ) -> None:
        """Compensate an uncertain pin write while the original rows are still live."""
        pending = self._pending_auto_fix_pins.get(rel_path)
        evidence: dict[str, object] | None = None
        if expected_file is None:
            self._pending_auto_fix_pins.pop(rel_path, None)
        else:
            evidence = {
                "relative_path": rel_path,
                "local_file_hash": expected_file[1],
                "pin_snapshot": self._current_pin_snapshot(rel_path),
            }

        async def _verify_revision(path: str, digest: str) -> None:
            """A Store write can yield to a filesystem editor."""
            if (
                await self.hass.async_add_executor_job(self._file_store.hash_file_if_regular, path)
                != digest
            ):
                raise FileRevisionMismatchError("Blueprint changed during pin save")

        try:
            await self._async_save_metadata_locked(
                force=True,
                skip_filter=True,
                raise_errors=True,
                candidate_overrides={rel_path: fields},
                adopt_metadata=expected_file is None,
                pin_evidence=evidence,
            )
            if expected_file is not None and evidence is not None:
                path, digest = expected_file
                await _verify_revision(path, digest)
                # Until the final write is checked, restart must still be able
                # to undo the decision and retry a transient sync failure.
                if pending is not None:
                    self._pending_auto_fix_pins.pop(rel_path)
                    evidence = {**evidence, "auto_fix_intent": pending}
                await self._async_save_metadata_locked(
                    force=True,
                    skip_filter=True,
                    raise_errors=True,
                    candidate_overrides={rel_path: fields},
                    adopt_metadata=False,
                    pin_evidence=evidence,
                )
                await _verify_revision(path, digest)
                # The seal can race an edit too. Keep the previous pin recoverable
                # until the post-write check accepts this revision.
                await self._async_save_metadata_locked(
                    force=True,
                    skip_filter=True,
                    raise_errors=True,
                    candidate_overrides={rel_path: fields},
                    adopt_metadata=False,
                    pin_evidence=evidence,
                )
                await _verify_revision(path, digest)
                # Acceptance seal: clear the rollback evidence only in a
                # confirmed write, and publish the live pin only after that
                # write and a final revision check pass. A failed seal
                # therefore leaves the previous live pin in place so the
                # repair stays retryable instead of reporting success that
                # a later edit and restart could still undo.
                await self._async_save_metadata_locked(
                    force=True,
                    skip_filter=True,
                    raise_errors=True,
                    candidate_overrides={rel_path: fields},
                    adopt_metadata=False,
                )
                await _verify_revision(path, digest)
        except (HomeAssistantError, OSError) as err:
            if isinstance(err, FileRevisionMismatchError):
                self._pending_auto_fix_pins.pop(rel_path, None)
            elif pending is not None:
                self._pending_auto_fix_pins[rel_path] = pending
            if self.hass.state is CoreState.stopping:
                raise
            try:
                await self._async_save_metadata_locked(
                    force=True, skip_filter=True, raise_errors=True
                )
            except HomeAssistantError as rollback_error:
                self._durable_payload = None
                self._load_baseline_metadata = None
                if isinstance(err, FileRevisionMismatchError):
                    _LOGGER.exception("Could not roll back rejected pin for %s", rel_path)
                    raise err from rollback_error
                raise HomeAssistantError(
                    f"{err}; rollback of pin state was not confirmed"
                ) from rollback_error
            raise
        publish()

    async def async_finalize_repair_pin(
        self,
        rel_path: str,
        path: str,
        progress: BlueprintInstallProgress,
        *,
        pin: bool,
        upstream_hash: str | None = None,
    ) -> None:
        """Apply a repair's pin decision only while it still owns the installed file."""
        real_path = os.path.realpath(path)
        async with self._file_store.transaction(real_path):
            if (
                self._shutdown_requested
                or progress.revision is None
                or self._file_revisions.get(real_path) != progress.revision
                or progress.file_result is None
                or await self.hass.async_add_executor_job(
                    self._file_store.hash_file_if_regular, real_path
                )
                != progress.file_result.content_hash
            ):
                raise FileRevisionMismatchError("Repair superseded during reload")
            if progress.pin_snapshot != self._current_pin_snapshot(rel_path):
                raise HomeAssistantError("The blueprint pin changed during reload")
            if pin:
                await self._async_pin_blueprint_locked(
                    rel_path,
                    path,
                    PinReason.USER_APPLIED_AUTO_FIX.value,
                    upstream_hash,
                    raise_errors=True,
                    expected_file=(real_path, progress.file_result.content_hash),
                )
            elif not await self._async_unpin_blueprint_locked(
                rel_path,
                path,
                progress.pin_snapshot,
                None,
                raise_errors=True,
                expected_file=(real_path, progress.file_result.content_hash),
            ):
                raise HomeAssistantError("The blueprint pin changed during reload")

    async def async_pin_blueprint(
        self,
        rel_path: str,
        full_path: str,
        reason: str,
        upstream_incompatible_hash: str | None = None,
        *,
        raise_errors: bool = False,
    ) -> None:
        """Pin a blueprint under its per-path transaction.

        Manual pin changes serialize with installs on the same path
        transaction, so an auto-update cannot commit over a pin that
        lands while it is in flight.
        """
        async with self._file_store.transaction(os.path.realpath(full_path)):
            await self._async_pin_blueprint_locked(
                rel_path, full_path, reason, upstream_incompatible_hash, raise_errors=raise_errors
            )

    async def _async_pin_blueprint_locked(
        self,
        rel_path: str,
        full_path: str,
        reason: str,
        upstream_incompatible_hash: str | None = None,
        *,
        raise_errors: bool = False,
        expected_file: tuple[str, str] | None = None,
    ) -> None:
        """Pin a blueprint locally, persisting reason and incompatible upstream hash.

        Args:
            rel_path: Relative path of the blueprint.
            full_path: Full filesystem path of the blueprint.
            reason: Reason identifier for pinning.
            upstream_incompatible_hash: Optional upstream remote hash
                that triggered incompatibility.
            raise_errors: Require a confirmed metadata write.
            expected_file: Installed path and digest to verify before publishing.
        """
        async with self._save_lock:
            if expected_file is not None and self._shutdown_requested:
                raise FileRevisionMismatchError("Repair superseded during shutdown")
            pin: dict[str, object] = {
                "pinned": True,
                "pinned_reason": reason,
                "pinned_at": time.time(),
            }
            upstream_hash = upstream_incompatible_hash or self._persisted_metadata.get(
                rel_path, {}
            ).get("upstream_incompatible_hash")
            if upstream_hash is not None:
                pin["upstream_incompatible_hash"] = upstream_hash

            def _publish_pin() -> None:
                """Publish the pin to both metadata views."""
                self._pending_auto_fix_pins.pop(rel_path, None)
                self._persisted_metadata.setdefault(rel_path, {}).update(pin)
                if (live := self.data.get(full_path)) is not None:
                    live.update(pin)
                    live["updatable"] = False

            if raise_errors:

                async def _save_and_pin() -> None:
                    """Complete the strict pin even if the caller cancels."""
                    await self._async_save_pin_locked(rel_path, pin, expected_file, _publish_pin)

                await _await_owned_task(asyncio.ensure_future(_save_and_pin()))
            else:
                _publish_pin()
                await self._async_save_metadata_locked(force=True, skip_filter=True)

    def _current_pin_snapshot(self, rel_path: str) -> dict[str, object]:
        """Return the pin fields currently recorded for one blueprint."""
        persisted = self._persisted_metadata.get(rel_path, {})
        return {
            # An explicit False and an absent field both mean unpinned;
            # canonicalize so a rollback save that drops the field still
            # matches the snapshot taken before the attempt.
            "pinned": persisted.get("pinned") or None,
            "pinned_reason": persisted.get("pinned_reason"),
            "pinned_at": persisted.get("pinned_at"),
            "upstream_incompatible_hash": persisted.get("upstream_incompatible_hash"),
        }

    async def async_unpin_blueprint(
        self,
        rel_path: str,
        full_path: str | None = None,
        expected_pin: Mapping[str, object] | None = None,
        refresh_work: RefreshWorkItem | None = None,
        *,
        raise_errors: bool = False,
    ) -> bool:
        """Unpin a blueprint under its per-path transaction.

        Args:
            rel_path: Relative path of the blueprint.
            full_path: Optional full filesystem path. If omitted, resolved
                from runtime data.
            expected_pin: Pin snapshot that must still match, or None to
                unpin unconditionally.
            refresh_work: Refresh work item that must still own the
                refresh, or None for unconditional ownership.
            raise_errors: Require a confirmed metadata write.

        Returns:
            True when the unpin was applied, False when a newer pin or a
            superseded refresh won.
        """
        target_path = full_path
        if not target_path and self.data:
            for candidate_path, entry in self.data.items():
                if entry.get("relative_path") == rel_path:
                    target_path = candidate_path
                    break
        if target_path:
            async with self._file_store.transaction(os.path.realpath(target_path)):
                return await self._async_unpin_blueprint_locked(
                    rel_path, target_path, expected_pin, refresh_work, raise_errors=raise_errors
                )
        return await self._async_unpin_blueprint_locked(
            rel_path, None, expected_pin, refresh_work, raise_errors=raise_errors
        )

    async def _async_unpin_blueprint_locked(
        self,
        rel_path: str,
        full_path: str | None,
        expected_pin: Mapping[str, object] | None,
        refresh_work: RefreshWorkItem | None,
        *,
        raise_errors: bool = False,
        expected_file: tuple[str, str] | None = None,
    ) -> bool:
        """Unpin a blueprint unless its pin changed since ``expected_pin``."""
        async with self._save_lock:
            if expected_file is not None and self._shutdown_requested:
                raise FileRevisionMismatchError("Repair superseded during shutdown")
            if not self._is_current_refresh_item(refresh_work):
                return False
            if expected_pin is not None and any(
                value is not None and value != expected_pin.get(field_name)
                for field_name, value in self._current_pin_snapshot(rel_path).items()
            ):
                return False
            target_path = full_path
            if not target_path and self.data:
                for p, entry in self.data.items():
                    if entry.get("relative_path") == rel_path:
                        target_path = p
                        break

            pin_fields = self._current_pin_snapshot(rel_path)

            def _clear_pin() -> None:
                """Publish the unpin to both metadata views."""
                persisted = self._persisted_metadata.get(rel_path)
                live = self.data.get(target_path) if target_path else None
                for field_name in pin_fields:
                    if persisted is not None:
                        persisted.pop(field_name, None)
                    if live is not None:
                        live.pop(field_name, None)

            async def _save_and_clear() -> None:
                """Complete the unpin even if the caller cancels."""
                await self._async_save_pin_locked(
                    rel_path, dict.fromkeys(pin_fields, None), expected_file, _clear_pin
                )

            try:
                await _await_owned_task(asyncio.ensure_future(_save_and_clear()))
            except HomeAssistantError:
                if raise_errors:
                    raise
                return False
            return True

    async def async_set_dismissed_warning(
        self,
        rel_path: str,
        full_path: str | None = None,
        dismissed_data: dict[str, object] | None = None,
        *,
        expected_dismissal: Mapping[str, object] | None = None,
        expected_file_hash: str | None = None,
        expected_cancel_generation: int | None = None,
    ) -> object:
        """Update or clear a dismissal, guarded by snapshot and file hash.

        On the clear path, when ``expected_dismissal`` is given the stored
        dismissal must still match it, and when ``expected_file_hash`` is
        given the file on disk must still hash to it; otherwise the current
        dismissal is kept and returned.

        Args:
            rel_path: Relative path of the blueprint.
            full_path: Optional full filesystem path. If omitted, resolved
                from runtime data.
            dismissed_data: Dismissal data dict, or None to clear dismissal.
            expected_dismissal: Snapshot the stored dismissal must match.
            expected_file_hash: Raw file hash that must still match on clear.
            expected_cancel_generation: Compatibility guard that owns this clear.

        Returns:
            The dismissal remaining in persistence, if any.
        """
        async with self._save_lock:
            target_path = full_path
            if not target_path and self.data:
                for p, entry in self.data.items():
                    if entry.get("relative_path") == rel_path:
                        target_path = p
                        break

            if dismissed_data is not None:
                persisted = self._persisted_metadata.setdefault(rel_path, {})
                persisted["dismissed_warning"] = dismissed_data
                if target_path and self.data and target_path in self.data:
                    self.data[target_path]["dismissed_warning"] = dismissed_data
            else:
                persisted = self._persisted_metadata.get(rel_path, {})
                runtime = self.data.get(target_path, {}) if target_path and self.data else {}
                current = persisted.get("dismissed_warning")
                if expected_dismissal is not None and any(
                    value is not None and value != expected_dismissal
                    for value in (current, runtime.get("dismissed_warning"))
                ):
                    return runtime.get("dismissed_warning") or current
                if expected_file_hash is not None:
                    revision_path = full_path or target_path
                    if not revision_path:
                        return runtime.get("dismissed_warning") or current
                    try:
                        current_hash = await self.hass.async_add_executor_job(
                            self._file_store.hash_file_if_regular,
                            revision_path,
                        )
                    except FileRevisionMismatchError:
                        current_hash = None
                    if current_hash != expected_file_hash:
                        return runtime.get("dismissed_warning") or current
                if (
                    expected_cancel_generation is not None
                    and expected_cancel_generation != self._guard_cancel_generation
                ):
                    return runtime.get("dismissed_warning") or current
                if expected_file_hash is not None:
                    # A scan may have replaced the runtime row during the
                    # hash read: re-read the current row and compare its
                    # dismissal against the expected snapshot before
                    # clearing, so a replaced row cannot resurrect it.
                    current_runtime = (
                        self.data.get(target_path, {}) if target_path and self.data else {}
                    )
                    if expected_dismissal is not None and any(
                        value is not None and value != expected_dismissal
                        for value in (
                            persisted.get("dismissed_warning"),
                            current_runtime.get("dismissed_warning"),
                        )
                    ):
                        return current_runtime.get("dismissed_warning") or current
                    persisted.pop("dismissed_warning", None)
                    current_runtime.pop("dismissed_warning", None)
                    runtime.pop("dismissed_warning", None)
                persisted.pop("dismissed_warning", None)
                runtime.pop("dismissed_warning", None)

            await self._async_save_metadata_locked(force=True, skip_filter=True)
            return dismissed_data

    async def async_shutdown(self) -> None:
        """Shutdown the coordinator and cancel tasks."""
        await super().async_shutdown()
        self._refresh_generation += 1
        await self.async_cancel_post_update_compatibility_guard()
        draining = set(self._refresh_predecessors)
        if self._background_task and not self._background_task.done():
            _LOGGER.debug("Cancelling background refresh task due to shutdown")
            draining.add(self._background_task)
            if not self._background_task.cancelling():
                self._background_task.cancel()
        if draining:
            await _await_owned_task(asyncio.gather(*draining, return_exceptions=True))
        self._background_task = None
        # A repair may already have passed its ownership check when unload
        # started. Let its locked write settle before a replacement can load.
        async with self._save_lock:
            self.setup_complete = False

    def _mark_pending_reload_state(self) -> None:
        """Expose pending reload state on affected coordinator entries."""
        for info in self.data.values():
            pending = self._pending_reloads.get(str(info.get("domain")))
            if pending is None:
                info["reload_pending"] = False
            elif pending.paths is None:
                info["reload_pending"] = True
            else:
                info["reload_pending"] = info.get("relative_path") in pending.paths

    def _record_pending_reload_locked(
        self, domain: str, relative_path: str | None = None, *, provisional: bool = False
    ) -> None:
        """Record pending reload recovery; caller must hold ``_save_lock``.

        A domain-wide (``paths=None``) entry stays domain-wide when a
        specific path is added later; the path is still remembered.
        """
        existing = self._pending_reloads.get(domain)
        # Allocate from counter, not current entry (rollback-safe).
        generation = (
            max(
                self._pending_reload_generations.get(domain, 0),
                existing.generation if existing is not None else 0,
            )
            + 1
        )
        self._pending_reload_generations[domain] = generation
        consumer_ids = dict(existing.consumer_ids) if existing is not None else {}
        registered_ids = dict(existing.registered_consumer_ids) if existing is not None else {}
        prior_consumers = (
            consumer_ids.get(relative_path, frozenset()) if relative_path else frozenset()
        )
        prior_registered = (
            registered_ids.get(relative_path, frozenset()) if relative_path else frozenset()
        )
        # Template usage comes from live entities. After a restart a broken
        # consumer may never instantiate, so capture it before mutation.
        if (
            relative_path
            and domain == FunctionalDomain.TEMPLATE
            and (consumers := self._get_blueprint_consumers(relative_path))
        ):
            consumer_ids[relative_path] = prior_consumers | frozenset(consumers)
            registered_ids[relative_path] = prior_registered | self._registered_consumer_snapshot(
                consumers
            )
        # Explicitly recorded paths survive widening to domain-wide scope.
        explicit_paths = (
            set(existing.explicit_paths | (existing.paths or frozenset())) if existing else set()
        )
        owners = dict(existing.provisional_paths) if existing else {}
        if relative_path:
            if provisional:
                owners[relative_path] = _ReloadAttempt(
                    generation,
                    existing.generation if existing else None,
                    relative_path not in explicit_paths,
                    consumer_ids.get(relative_path, frozenset()) - prior_consumers,
                    registered_ids.get(relative_path, frozenset()) - prior_registered,
                )
            else:
                owners.pop(relative_path, None)
            explicit_paths.add(relative_path)
        paths = (
            None
            if not relative_path or (existing and existing.paths is None)
            else frozenset(explicit_paths)
        )
        self._pending_reloads[domain] = _PendingReload(
            paths,
            generation,
            frozenset(explicit_paths),
            consumer_ids,
            registered_ids,
            owners,
        )

    def _discard_reload_attempt_locked(self, domain: str, relative: str, generation: int) -> bool:
        """Roll back only the path still owned by this failed worker."""
        pending = self._pending_reloads.get(domain)
        if pending is None or not (owner := pending.provisional_paths.get(relative)):
            return False
        if owner.generation != generation:
            return False
        self._unconfirmed_withdrawals.add((domain, relative, generation))
        restored_generation = (
            owner.previous_generation
            if pending.generation == generation and owner.previous_generation is not None
            else pending.generation
        )
        owners = dict(pending.provisional_paths)
        del owners[relative]
        paths = pending.paths
        explicit = pending.explicit_paths
        if owner.added_path:
            explicit = explicit - {relative}
            if paths is not None:
                paths = paths - {relative}
        if paths == frozenset():
            del self._pending_reloads[domain]
        else:
            # A domain-wide reload can already have a baseline for a path
            # that this attempt was the first to name explicitly.
            consumers = dict(pending.consumer_ids)
            registered = dict(pending.registered_consumer_ids)
            for baseline, added in (
                (consumers, owner.added_consumers),
                (registered, owner.added_registered),
            ):
                if added and relative in baseline:
                    baseline[relative] -= added
                    if not baseline[relative]:
                        del baseline[relative]
            self._pending_reloads[domain] = replace(
                pending,
                paths=paths,
                explicit_paths=explicit,
                generation=restored_generation,
                provisional_paths=owners,
                consumer_ids=consumers,
                registered_consumer_ids=registered,
            )
        self._mark_pending_reload_state()
        return True

    async def async_record_pending_reload(
        self,
        domain: str,
        relative_path: str | None = None,
        *,
        raise_errors: bool = False,
        deleting: bool | None = None,
        provisional: bool = False,
    ) -> int:
        """Record reload recovery and return the generation owned by this attempt."""
        async with self._save_lock:
            if relative_path and deleting is not None:
                if deleting:
                    self._pending_deletions.add(relative_path)
                else:
                    self._pending_deletions.discard(relative_path)
            self._record_pending_reload_locked(domain, relative_path, provisional=provisional)
            generation = self._pending_reloads[domain].generation
            self._mark_pending_reload_state()
            try:
                await self._async_save_metadata_locked(
                    force=True, skip_filter=True, raise_errors=raise_errors or provisional
                )
            except HomeAssistantError:
                if (
                    provisional
                    and relative_path
                    and self._discard_reload_attempt_locked(domain, relative_path, generation)
                ):
                    # The backend may have replaced the file before reporting failure.
                    await self._async_save_metadata_locked(force=True, skip_filter=True)
                raise
            return generation

    async def async_discard_reload_attempt(
        self,
        domain: str,
        relative_path: str,
        generation: int,
        *,
        require_present: str | None = None,
    ) -> None:
        """Withdraw a pre-mutation request unless a newer commit owns it."""

        async def _still_present() -> bool:
            """Keep recovery when the reviewed file may have disappeared."""
            return require_present is None or (
                await self.hass.async_add_executor_job(
                    BlueprintFileStore._path_presence, require_present
                )
                == "present"
            )

        async with self._save_lock:
            if not await _still_present():
                return
            self._discard_reload_attempt_locked(domain, relative_path, generation)
            if (domain, relative_path, generation) in self._unconfirmed_withdrawals:
                try:
                    await self._async_save_metadata_locked(
                        force=True, skip_filter=True, raise_errors=True
                    )
                finally:
                    if not await _still_present():
                        self._record_pending_reload_locked(domain, relative_path)
                        self._mark_pending_reload_state()
                        await self._async_save_metadata_locked(
                            force=True, skip_filter=True, raise_errors=True
                        )

    def _bump_file_revision(self, real_path: str) -> int:
        """Advance and return the in-memory revision counter for one path."""
        revision = self._file_revisions.get(real_path, 0) + 1
        self._file_revisions[real_path] = revision
        return revision

    def _begin_scan_mutation(self, real_path: str) -> None:
        """Invalidate overlapping scans even if the filesystem worker rolls back."""
        self._scan_mutation_epochs[real_path] = self._scan_mutation_epochs.get(real_path, 0) + 1

    @contextlib.asynccontextmanager
    async def _async_inflight_registration(self, real_path: str) -> AsyncGenerator[None]:
        """Register one in-flight path against scan publication and reload checks.

        Registration is atomic under the reload dispatch lock, mirroring
        install. Unlike ``defer_blueprint_scan_publication`` this does not
        bump the file revision, preserving the install revision identity
        that staged-source discard compares against.
        """
        async with self._reload_dispatch_lock:
            self._inflight_counts[real_path] = self._inflight_counts.get(real_path, 0) + 1
        try:
            yield
        finally:
            remaining = self._inflight_counts.get(real_path, 0) - 1
            if remaining > 0:
                self._inflight_counts[real_path] = remaining
            else:
                self._inflight_counts.pop(real_path, None)

    @contextlib.asynccontextmanager
    async def defer_blueprint_scan_publication(self, real_path: str) -> AsyncGenerator[None]:
        """Block scan publication for one path while a repair verifies it."""
        canonical = os.path.realpath(real_path)
        self._bump_file_revision(canonical)
        self._begin_scan_mutation(canonical)
        async with self._hold_scan_publication(canonical):
            yield

    @contextlib.asynccontextmanager
    async def _hold_scan_publication(self, canonical: str) -> AsyncGenerator[None]:
        """Extend ownership without yielding to a scan or changing the revision."""
        self._inflight_counts[canonical] = self._inflight_counts.get(canonical, 0) + 1
        try:
            yield
        finally:
            remaining = self._inflight_counts.get(canonical, 0) - 1
            if remaining > 0:
                self._inflight_counts[canonical] = remaining
            else:
                self._inflight_counts.pop(canonical, None)

    @contextlib.asynccontextmanager
    async def async_repair_reload_window(self, domain: str) -> AsyncGenerator[None]:
        """Serialize repair install+publish against reload dispatch."""
        del domain
        async with self._reload_lock:
            yield

    async def _async_is_blueprint_pinned(self, relative_path: str) -> bool:
        """Return whether persisted or runtime state pins one blueprint."""
        async with self._save_lock:
            if self._persisted_metadata.get(relative_path, {}).get("pinned"):
                return True
            return any(
                entry.get("relative_path") == relative_path and entry.get("pinned")
                for entry in self.data.values()
            )

    def _pending_reload_mutation_inflight(self, domain: str) -> bool:
        """Return whether a full domain reload could intersect a file mutation."""
        if not self._inflight_counts:
            return False
        if any(
            (relative := get_blueprint_relative_path(self.hass, path)) is not None
            and relative.startswith(f"{domain}/")
            for path in self._inflight_counts
        ):
            return True
        # Keep coverage for known rows whose canonical paths resolve elsewhere.
        covered = self._pending_reload_relative_paths(domain)
        for full_path, info in (self.data or {}).items():
            if not isinstance(info, dict) or info.get("relative_path") not in covered:
                continue
            if os.path.realpath(str(full_path)) in self._inflight_counts:
                return True
        # Covered paths without a data row resolve directly by path.
        try:
            blueprints_root = self.hass.config.path(BLUEPRINTS_DATA_DIR)
        except Exception:
            return False
        return any(
            os.path.realpath(os.path.join(blueprints_root, rel_path)) in self._inflight_counts
            for rel_path in covered
            if isinstance(rel_path, str) and rel_path
        )

    async def async_reconcile_reload_services(
        self,
        domains: Iterable[str | FunctionalDomain] | None = None,
        *,
        pending_only: bool = False,
    ) -> set[str]:
        """Reload domains while durably retaining failures for later retry."""
        async with self._reload_lock:
            targets = (
                set(ALLOWED_RELOAD_DOMAINS)
                if domains is None
                else {domain for domain in domains if domain in ALLOWED_RELOAD_DOMAINS}
            )
            try:
                async with self._save_lock:
                    if pending_only:
                        targets.intersection_update(self._pending_reloads)
                    if not targets:
                        return set()
                    for domain in targets:
                        if domain not in self._pending_reloads:
                            self._record_pending_reload_locked(domain)
                    self._mark_pending_reload_state()
                    await self._async_save_metadata_locked(
                        force=True, skip_filter=True, raise_errors=True
                    )
            except Exception:
                _LOGGER.exception(
                    "Pending reload record could not be saved; skipping reload dispatch"
                )
                return set(targets)
            generations = {
                domain: self._pending_reloads[domain].generation
                for domain in targets
                if domain in self._pending_reloads
            }

            unreloaded: set[str] = set()
            retired: dict[str, _PendingReload] = {}
            for domain in sorted(targets):
                if self._pending_reload_mutation_inflight(domain):
                    # Pre-worker intent: reloading now would retire the
                    # request before the committed file is final; retain.
                    unreloaded.add(domain)
                    _LOGGER.debug(
                        "%s reload retained while a blueprint mutation is in flight",
                        domain,
                    )
                    continue
                try:
                    if await self._async_pending_reload_has_claims(domain):
                        unreloaded.add(domain)
                        continue
                    reloaded = await self.async_reload_services([domain])
                except Exception:
                    unreloaded.add(domain)
                    _LOGGER.exception(
                        "Blueprint files were committed, but %s.reload failed; "
                        "the reload remains pending",
                        domain,
                    )
                else:
                    current = self._pending_reloads.get(domain)
                    if (
                        domain in reloaded
                        and current is not None
                        and current.generation == generations.get(domain)
                        and not self._pending_reload_mutation_inflight(domain)
                    ):
                        # Retirement becomes visible only after the confirming
                        # save below; newer requests keep their own entry.
                        retired[domain] = current
                    else:
                        unreloaded.add(domain)
                        _LOGGER.debug(
                            "%s.reload is unavailable or superseded; the reload remains pending",
                            domain,
                        )

            async with self._save_lock:
                # Keep live records during the confirming save; the payload
                # excludes them instead, so lock-free readers never observe
                # an unconfirmed retirement.
                candidates: dict[str, _PendingReload] = {}
                for domain, pending in retired.items():
                    if self._pending_reloads.get(domain) is pending:
                        candidates[domain] = pending
                    elif domain in self._pending_reloads:
                        # Replacement landed after capture: still unreloaded.
                        unreloaded.add(domain)
                save_task: asyncio.Future[None] = asyncio.ensure_future(
                    self._async_save_metadata_locked(
                        force=True,
                        skip_filter=True,
                        raise_errors=bool(candidates),
                        excluded_pending_domains=frozenset(candidates),
                    )
                )
                try:
                    await _await_owned_task(save_task)
                except BaseException as err:
                    if _ := (
                        save_task.done()
                        and not save_task.cancelled()
                        and save_task.exception() is None
                    ):
                        for domain, pending in candidates.items():
                            if self._pending_reloads.get(domain) is pending:
                                self._pending_reloads.pop(domain, None)
                            else:
                                unreloaded.add(domain)
                        self._mark_pending_reload_state()
                    else:
                        unreloaded.update(candidates)
                    if isinstance(err, asyncio.CancelledError):
                        raise
                    _LOGGER.exception(
                        "Pending reload retirement could not be saved; retaining domains"
                    )
                else:
                    for domain, pending in candidates.items():
                        if self._pending_reloads.get(domain) is pending:
                            self._pending_reloads.pop(domain, None)
                        else:
                            unreloaded.add(domain)
                    self._mark_pending_reload_state()
            return unreloaded

    async def _async_retry_pending_reloads(self) -> bool:
        """Retry pending reloads and report whether a restore needs a fresh scan."""
        rescan_restore = False
        if self._startup_pin_retries:
            await self._async_retry_startup_pins()
        if self._unconfirmed_withdrawals:
            # Retry the current snapshot, never replay a removal against newer requests.
            await self._async_save_metadata(force=True, skip_filter=True, raise_errors=True)
        domains = set(self._pending_reloads)
        for domain in tuple(domains):
            if self._pending_reload_mutation_inflight(domain):
                domains.discard(domain)
                continue
            try:
                claimed = await self._async_pending_reload_claims(domain)
            except OSError:
                domains.discard(domain)
                continue
            for path in claimed:
                canonical = os.path.realpath(path)
                async with (
                    self._file_store.transaction(canonical),
                    self._reload_dispatch_lock,
                    self._hold_scan_publication(canonical),
                ):
                    self._begin_scan_mutation(canonical)
                    recovery = asyncio.ensure_future(
                        self.hass.async_add_executor_job(
                            BlueprintFileStore.recover_orphaned_claims, [path]
                        )
                    )
                    await _await_owned_task(recovery)
                    relative = get_blueprint_relative_path(self.hass, path)
                    marker = self._staged_sources.get(relative or "", {})
                    if marker.get("restore_pending") is not True or not self._requires_commit_proof(
                        marker
                    ):
                        continue
                    # Recovery is best effort. Never loop on a retained or
                    # unreadable claim that would block the next scan too.
                    try:
                        remaining = await self.hass.async_add_executor_job(
                            self._file_store._find_orphaned_claims, path
                        )
                    except OSError:
                        continue
                    if not remaining:
                        rescan_restore = True
        if domains:
            await self.async_reconcile_reload_services(domains, pending_only=True)
        return rescan_restore

    async def _async_pending_reload_claims(self, domain: str) -> set[str]:
        """Locate covered paths with recovery work before taking path locks."""
        paths: list[str] = []
        for relative_path in self._pending_reload_relative_paths(domain):
            path = self.hass.config.path(BLUEPRINTS_DATA_DIR, relative_path)
            if isinstance(path, str) and self._is_safe_path(path):
                paths.append(path)
        if not paths:
            return set()
        claims = await self.hass.async_add_executor_job(
            self._file_store.find_orphaned_claims, paths
        )
        return set(claims)

    async def _async_pending_reload_has_claims(self, domain: str) -> bool:
        """Keep reload recovery pending until retained file claims are settled."""
        if any(
            self._requires_commit_proof(self._staged_sources.get(relative, {}))
            for relative in self._pending_reload_relative_paths(domain)
        ):
            return True
        try:
            return bool(await self._async_pending_reload_claims(domain))
        except OSError:
            return True

    async def _async_reload_dispatch_ready(
        self, domain: str, expected_generation: int | None
    ) -> bool:
        """Check claim and reload ownership while holding the dispatch lock."""
        if self._pending_reload_mutation_inflight(
            domain
        ) or await self._async_pending_reload_has_claims(domain):
            return False
        pending = self._pending_reloads.get(domain)
        return (
            pending.generation if pending is not None else None
        ) == expected_generation and not self._pending_reload_mutation_inflight(domain)

    def _pending_reload_relative_paths(self, domain: str) -> set[str]:
        """Return blueprint paths covered by the pending reload for a domain."""
        pending = self._pending_reloads.get(domain)
        if pending is None:
            return set()
        # Wide requests still check explicitly recorded paths in addition
        # to whatever current domain rows exist.
        relative_paths: set[str] = set(pending.paths or ()) | set(pending.explicit_paths)
        if pending.paths is None:
            for info in (self.data or {}).values():
                if info.get("domain") != domain:
                    continue
                relative_path = info.get("relative_path")
                if isinstance(relative_path, str) and relative_path:
                    relative_paths.add(relative_path)
            # Filter-hidden rows are absent from ``data`` but covered by
            # a domain-wide reload: include durable baseline paths.
            baseline = self._load_baseline_metadata or self._persisted_metadata or {}
            for relative_path in baseline.keys() | pending.consumer_ids.keys():
                if isinstance(relative_path, str) and relative_path.startswith(f"{domain}/"):
                    relative_paths.add(relative_path)
        return relative_paths

    def _snapshot_blueprint_consumers(
        self, relative_paths: Iterable[str]
    ) -> dict[str, tuple[str, ...] | None]:
        """Snapshot known consumer ids per path before a reload dispatch."""
        snapshot: dict[str, tuple[str, ...] | None] = {}
        for relative_path in relative_paths:
            consumers = self._get_blueprint_consumers(relative_path)
            snapshot[relative_path] = tuple(consumers) if consumers is not None else None
        return snapshot

    async def _has_unavailable_reload_consumers(
        self,
        domain: str,
        previously_known: Mapping[str, Iterable[str] | None] | None = None,
    ) -> bool:
        """Return whether a pending blueprint consumer is unavailable/unconfirmed."""
        pending = self._pending_reloads.get(domain)
        if pending is None:
            return False
        for relative_path in self._pending_reload_relative_paths(domain):
            known_snapshot = (previously_known or {}).get(relative_path)
            stored = pending.consumer_ids.get(relative_path)
            if known_snapshot is None:
                # Fall back to stored baseline on unknown snapshot.
                known = stored
            else:
                # Union the stored baseline; an empty snapshot never clears it.
                known = frozenset(known_snapshot) | frozenset(stored or ())
            if await self._has_unavailable_consumers_for_path(
                relative_path,
                previously_known_consumers=known,
            ):
                return True
        return False

    def _untracked_retirement_revision(
        self, path: str, marker: Mapping[str, object]
    ) -> FileRevisionPrecondition | None:
        """Prove absence, a standalone commit, or a readable untracked replacement."""
        try:
            if self._file_store._find_orphaned_claims(path):
                return None
            content, revision = self._file_store.read_revision_snapshot(path, allow_missing=True)
            if not revision.must_exist:
                return revision
            digest = marker.get("local_file_hash")
            if not isinstance(digest, str):
                return None
            if revision.content_hash == digest:
                if marker.get("source_url") or not self._file_store.confirm_file_commit(
                    path, digest
                ):
                    return None
            else:
                block = get_blueprint_block(path, content)
                if (
                    block is not None
                    and self._scan_source_url(path, block.get("source_url")) is not None
                ):
                    return None
            return revision
        except (OSError, UnicodeDecodeError):
            return None

    def _path_absent_without_unresolved_claim(self, deleted_path: str) -> bool:
        """Executor probe: absent with no orphaned claim awaiting restoration."""
        if not self._file_store.path_is_absent(deleted_path):
            return False
        try:
            if self._file_store._find_orphaned_claims(deleted_path):
                return False
            # An external editor can recreate the file during the claim walk.
            return self._file_store.path_is_absent(deleted_path)
        except OSError:
            return False

    async def _has_unavailable_consumers_for_path(
        self,
        relative_path: str,
        *,
        previously_known_consumers: Iterable[str] | None = None,
    ) -> bool:
        """Return whether any known consumer of one blueprint is unavailable.

        An unknown consumer lookup (None) counts as unavailable so pending
        recovery is never cleared on an unconfirmed search. A blueprint
        whose file is gone with no unresolved claim is exempt: its
        consumers are expected to be unavailable after the deletion reload.
        A consumer known before
        the reload that vanished from the lookup while the file remains
        (for example a template consumer that failed to instantiate)
        also counts as unavailable. Filesystem probes run in the
        executor; consumer/state lookups stay on the event loop.
        """
        try:
            deleted_path = self.hass.config.path(BLUEPRINTS_DATA_DIR, relative_path)
        except Exception:
            deleted_path = None
        normalized_relative = relative_path.replace("\\", "/").strip("/")
        normalized_deleted = (
            deleted_path.replace("\\", "/") if isinstance(deleted_path, str) else ""
        )
        if (
            isinstance(deleted_path, str)
            and normalized_deleted
            and normalized_relative
            and (
                normalized_deleted == normalized_relative
                or normalized_deleted.endswith(f"/{normalized_relative}")
            )
            and os.path.realpath(deleted_path) not in self._inflight_counts
            and await self.hass.async_add_executor_job(
                self._file_store.path_is_absent, deleted_path
            )
        ):
            # Absent: exempt only with no unresolved claim; a claim
            # keeps recovery pending regardless of the consumer lookup.
            return not await self.hass.async_add_executor_job(
                self._path_absent_without_unresolved_claim, deleted_path
            )
        consumers = self._get_blueprint_consumers(relative_path)
        if consumers is None:
            return True
        if previously_known_consumers and (set(previously_known_consumers) - set(consumers)):
            # Missing known consumer keeps recovery pending.
            return True
        for entity_id in consumers:
            state = self.hass.states.get(entity_id)
            # Template discovery already proves the entity instantiated.
            # Its availability expression may legitimately evaluate false.
            if state is None or (
                state.state == STATE_UNAVAILABLE and not normalized_relative.startswith("template/")
            ):
                return True
        return False

    def _registered_consumer_snapshot(self, ids: Iterable[str]) -> frozenset[str]:
        """Return ids that have an entity registry entry right now."""
        try:
            registry = er.async_get(self.hass)
        except Exception:
            return frozenset()
        found: set[str] = set()
        for consumer_id in ids:
            try:
                if registry.async_get(consumer_id) is not None:
                    found.add(consumer_id)
            except Exception:
                continue
        return frozenset(found)

    async def _async_merge_reload_consumer_baseline(
        self,
        domain: str,
        previously_known: Mapping[str, Iterable[str] | None],
    ) -> dict[str, Iterable[str] | None]:
        """Union a consumer snapshot into the durable baseline; never shrink it.

        Raises HomeAssistantError when the merged baseline cannot be
        confirmed persisted, so callers must not dispatch the reload.
        """
        pending = self._pending_reloads.get(domain)
        if pending is None:
            return dict(previously_known)
        merged: dict[str, frozenset[str]] = dict(pending.consumer_ids)
        merged_registered: dict[str, frozenset[str]] = dict(pending.registered_consumer_ids)
        effective: dict[str, Iterable[str] | None] = {}
        changed = False
        for rel_path, ids in previously_known.items():
            stored = pending.consumer_ids.get(rel_path, frozenset())
            if ids is None:
                effective[rel_path] = stored or None
                continue
            union = stored | frozenset(ids)
            effective[rel_path] = union
            if union != stored:
                merged[rel_path] = union
                changed = True
            registered_union = merged_registered.get(rel_path, frozenset()) | (
                self._registered_consumer_snapshot(ids) & union
            )
            if registered_union != merged_registered.get(rel_path, frozenset()):
                merged_registered[rel_path] = registered_union
                changed = True
        for rel_path, ids in pending.consumer_ids.items():
            effective.setdefault(rel_path, ids)
        # An earlier unconfirmed merge must be retried against the last
        # confirmed payload, not suppressed by the in-memory baseline.
        confirmed_consumers: dict[str, frozenset[str]] = {}
        durable = self._durable_payload
        details = (
            durable.get(STORAGE_KEY_PENDING_RELOAD_DETAILS) if isinstance(durable, dict) else None
        )
        domain_details = details.get(domain) if isinstance(details, dict) else None
        consumers_map = (
            domain_details.get("consumers") if isinstance(domain_details, dict) else None
        )
        if isinstance(consumers_map, dict):
            for confirmed_rel, confirmed_ids in consumers_map.items():
                if isinstance(confirmed_ids, (list, tuple, set, frozenset)):
                    confirmed_consumers[str(confirmed_rel)] = frozenset(
                        str(item) for item in confirmed_ids
                    )
        confirmed_registered: dict[str, frozenset[str]] = {}
        registered_map = (
            domain_details.get("registered_consumers") if isinstance(domain_details, dict) else None
        )
        if isinstance(registered_map, dict):
            for confirmed_rel, confirmed_ids in registered_map.items():
                if isinstance(confirmed_ids, (list, tuple, set, frozenset)):
                    confirmed_registered[str(confirmed_rel)] = frozenset(
                        str(item) for item in confirmed_ids
                    )
        unconfirmed = (
            any(
                merged.get(rel_path, frozenset()) != ids
                for rel_path, ids in confirmed_consumers.items()
            )
            or any(
                ids != confirmed_consumers.get(rel_path, frozenset())
                for rel_path, ids in merged.items()
                if ids
            )
            or any(
                merged_registered.get(rel_path, frozenset()) != ids
                for rel_path, ids in confirmed_registered.items()
            )
            or any(
                ids != confirmed_registered.get(rel_path, frozenset())
                for rel_path, ids in merged_registered.items()
                if ids
            )
        )
        if changed or unconfirmed:
            async with self._save_lock:
                current = self._pending_reloads.get(domain)
                if current is not None:
                    latest: dict[str, frozenset[str]] = dict(current.consumer_ids)
                    for rel_path, ids in merged.items():
                        latest[rel_path] = latest.get(rel_path, frozenset()) | ids
                    latest_registered: dict[str, frozenset[str]] = dict(
                        current.registered_consumer_ids
                    )
                    for rel_path, ids in merged_registered.items():
                        latest_registered[rel_path] = (
                            latest_registered.get(rel_path, frozenset()) | ids
                        ) & latest.get(rel_path, frozenset())
                    self._pending_reloads[domain] = replace(
                        current, consumer_ids=latest, registered_consumer_ids=latest_registered
                    )
                    await self._async_save_metadata_locked(
                        force=True, skip_filter=True, raise_errors=True
                    )
        return effective

    async def _async_prune_confirmed_removed_consumers(
        self, domain: str, expected_generation: int | None
    ) -> bool:
        """Retire baseline ids whose entities were confirmed removed or reassigned.

        A baseline id missing from a successful lookup is pruned only when
        it was registry-backed at baseline time and the registry now has
        no entry for it, distinguishing intentional removal from a
        consumer that failed to instantiate. Unregistered YAML consumers
        never had entries, so registry absence cannot confirm their
        removal and recovery stays pending for them.
        A loaded entity that now runs inline no longer needs the blueprint.
        Raises HomeAssistantError when the pruned baseline cannot be saved.
        """
        pending = self._pending_reloads.get(domain)
        if pending is None or pending.generation != expected_generation:
            return False
        try:
            registry = er.async_get(self.hass)
        except Exception:
            return False
        removed_by_path: dict[str, set[str]] = {}
        association_lookup = {
            FunctionalDomain.AUTOMATION: blueprint_in_automation,
            FunctionalDomain.SCRIPT: blueprint_in_script,
            FunctionalDomain.TEMPLATE: blueprint_in_template,
        }.get(normalize_domain(domain))
        # Both Core components are stored under their domain (HassKey is a str).
        component = (
            self.hass.data.get(domain)
            if domain in (FunctionalDomain.AUTOMATION, FunctionalDomain.SCRIPT)
            else None
        )
        for rel_path in self._pending_reload_relative_paths(domain):
            baseline = pending.consumer_ids.get(rel_path)
            if not baseline:
                continue
            consumers = self._get_blueprint_consumers(rel_path)
            if consumers is None:
                continue
            removed = set()
            registered = pending.registered_consumer_ids.get(rel_path, frozenset())
            for consumer_id in baseline - set(consumers):
                state = self.hass.states.get(consumer_id)
                if state is not None and association_lookup is not None:
                    try:
                        association = association_lookup(self.hass, consumer_id)
                        if association and association != rel_path.removeprefix(f"{domain}/"):
                            removed.add(consumer_id)
                        elif (
                            association is None
                            and state.state != STATE_UNAVAILABLE
                            and (
                                (
                                    isinstance(component, EntityComponent)
                                    and component.get_entity(consumer_id) is not None
                                )
                                or (
                                    domain == FunctionalDomain.TEMPLATE
                                    and any(
                                        getattr(
                                            platform.entities.get(consumer_id),
                                            "referenced_blueprint",
                                            ...,
                                        )
                                        is None
                                        for platform in async_get_platforms(self.hass, domain)
                                    )
                                )
                            )
                        ):
                            # Core returns None for both inline and missing entities.
                            removed.add(consumer_id)
                    except Exception:
                        continue
                    continue
                if consumer_id not in registered:
                    continue
                try:
                    entry = registry.async_get(consumer_id)
                except Exception:
                    continue
                # Disabled entities never appear in usage or states; treat
                # them like removed (re-enabling re-snapshots them later).
                if state is None and (entry is None or bool(getattr(entry, "disabled", False))):
                    removed.add(consumer_id)
            if removed:
                removed_by_path[rel_path] = removed
        if not removed_by_path:
            return False
        async with self._save_lock:
            current = self._pending_reloads.get(domain)
            if current is not pending:
                return False
            latest = dict(pending.consumer_ids)
            latest_registered = dict(pending.registered_consumer_ids)
            for rel_path, removed in removed_by_path.items():
                if rel_path in latest:
                    latest[rel_path] = latest[rel_path] - removed
                if rel_path in latest_registered:
                    latest_registered[rel_path] = latest_registered[rel_path] - removed
            candidate = replace(
                pending, consumer_ids=latest, registered_consumer_ids=latest_registered
            )

            async def _save_pruned_baseline() -> None:
                """Publish the pruned baseline only after the write is confirmed."""
                await self._async_save_metadata_locked(
                    force=True,
                    skip_filter=True,
                    raise_errors=True,
                    pending_reload_overrides={domain: candidate},
                )
                self._pending_reloads[domain] = candidate

            await _await_owned_task(asyncio.ensure_future(_save_pruned_baseline()))
        return True

    async def _async_reload_with_confirmation(
        self,
        domain: str,
        event_type: str,
        previously_known: Mapping[str, Iterable[str] | None] | None = None,
    ) -> bool:
        """Return whether Core confirmed a full reload for this call."""
        pending = self._pending_reloads.get(domain)
        expected_generation = pending.generation if pending is not None else None
        if previously_known is None:
            previously_known = self._snapshot_blueprint_consumers(
                self._pending_reload_relative_paths(domain)
            )
        try:
            previously_known = await self._async_merge_reload_consumer_baseline(
                domain, previously_known
            )
        except HomeAssistantError:
            # Baseline unconfirmed: keep pending, skip dispatch this attempt.
            _LOGGER.warning(
                "%s reload consumer baseline could not be saved; keeping recovery pending",
                domain,
            )
            return False
        for _attempt in range(2):
            context = Context()
            confirmed = False

            @callback
            def _configuration_reloaded(event: Event, call_context: Context = context) -> None:
                """Confirm completion for the dispatched full reload."""
                nonlocal confirmed
                targeted = isinstance(event.data, Mapping) and bool(event.data.get(CONF_ID))
                if targeted:
                    return
                event_context = event.context
                # Core emits the service call context, and automation
                # targeted reloads emit the same event without target data.
                if event_context.id != call_context.id:
                    return
                confirmed = True

            unsubscribe = self.hass.bus.async_listen(event_type, _configuration_reloaded)
            try:
                async with self._reload_dispatch_lock:
                    if not await self._async_reload_dispatch_ready(domain, expected_generation):
                        return False
                    await self.hass.services.async_call(
                        domain, SERVICE_RELOAD, blocking=True, context=context
                    )
            finally:
                unsubscribe()
            if confirmed:
                try:
                    pruned = await self._async_prune_confirmed_removed_consumers(
                        domain, expected_generation
                    )
                except HomeAssistantError:
                    _LOGGER.warning(
                        "%s reload consumer baseline prune could not be saved; "
                        "keeping recovery pending",
                        domain,
                    )
                    return False
                if await self._has_unavailable_reload_consumers(
                    domain, None if pruned else previously_known
                ):
                    _LOGGER.warning(
                        "%s.reload completed but a pending blueprint consumer is "
                        "unavailable; keeping reload recovery pending",
                        domain,
                    )
                    return False
                return True
        return False

    @staticmethod
    def _has_meaningful_metadata(entry: dict[str, object]) -> bool:
        """Return True if this metadata entry has any meaningful value set.

        Uses ``is not None`` checks rather than truthiness so that falsy-but-
        meaningful values (empty strings, 0, False) are not discarded.
        """
        return any(entry.get(field) is not None for field in METADATA_STORAGE_FIELDS)

    @staticmethod
    def _get_client_kwargs() -> dict[str, tuple[str, ...] | None]:
        """Get the default httpx client kwargs with ALPN support if available."""
        if BlueprintUpdateCoordinator._client_kwargs_cache is not None:
            return BlueprintUpdateCoordinator._client_kwargs_cache

        client_kwargs: dict[str, tuple[str, ...] | None] = (
            {"alpn_protocols": SSL_ALPN_HTTP11_HTTP2} if SSL_ALPN_HTTP11_HTTP2 is not None else {}
        )

        BlueprintUpdateCoordinator._client_kwargs_cache = client_kwargs
        return client_kwargs

    async def _async_handle_notifications(
        self, auto_updated_names: list[str], domains: set[str] | None = None
    ) -> None:
        """Handle services reload and persistent notifications.

        Args:
            auto_updated_names: List of blueprint names that were updated.
            domains: Set of domains affected (e.g., automation, script).

        """
        await self.async_reconcile_reload_services(domains)
        await self._async_notify_auto_updates(auto_updated_names)

    async def _async_notify_auto_updates(self, auto_updated_names: list[str]) -> bool:
        """Announce confirmed automatic installations, including scan recovery.

        Returns whether the notification dispatch was accepted, so scan
        recovery can keep announcements pending when creation failed
        instead of losing them after the update event already fired.
        """
        auto_updated_names.sort()
        _LOGGER.info("Auto-updated %d blueprints: %s", len(auto_updated_names), auto_updated_names)
        try:
            title = await self.async_translate("auto_update_title")
            message_template = await self.async_translate("auto_update_message")

            blueprints_list = "\n".join(f"- {name}" for name in auto_updated_names)
            message = message_template.format(blueprints=blueprints_list)

            await self.hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": title,
                    "message": message,
                    "notification_id": f"{DOMAIN}_auto_update",
                },
            )
        except Exception:
            _LOGGER.exception("Failed to send auto-update notification")
            return False
        return True

    @staticmethod
    def _format_validation_failure(
        error_key: str,
        log_message: str,
        source_url: str,
        detail: object,
    ) -> str:
        """Log a validation failure and return a formatted error message.

        Args:
            error_key: Key identifying the error type.
            log_message: Log message format string expecting URL and error string.
            source_url: Source URL of the blueprint.
            detail: Error details or sequence of error strings.

        Returns:
            Formatted structured error message.

        """
        error_str = (
            "; ".join(str(e) for e in detail) if isinstance(detail, (list, tuple)) else str(detail)
        )
        _LOGGER.warning(log_message, redact_url(source_url), error_str)
        return format_error_message(error_key, error_str)

    def _validate_blueprint(
        self,
        data: dict[str, object],
        source_url: str,
        expected_domain: str,
        *,
        available_template_paths: set[str] | None = None,
    ) -> str | None:
        """Validate blueprint data using HA Core's Blueprint class.

        Performs basic structure check, structural validation,
        min_version compatibility check, and Jinja2 syntax validation.

        Args:
            data: Parsed YAML dictionary of the blueprint.
            source_url: The URL the blueprint was loaded from (for logging).
            expected_domain: The expected domain (automation/script/template) based on folder.
            available_template_paths: Optional pre-extracted set of available custom template paths.

        Returns:
            An error string key if validation fails, or None if valid.

        """
        if (
            not isinstance(data, dict)
            or "blueprint" not in data
            or not isinstance(data["blueprint"], dict)
        ):
            _LOGGER.warning(
                "Remote content from %s is not a valid blueprint (missing 'blueprint' key)",
                redact_url(source_url),
            )
            return "invalid_blueprint"

        if input_error := validate_input_references(data):
            return self._format_validation_failure(
                "blueprint_validation_error",
                "Blueprint input validation failed for %s: %s",
                source_url,
                input_error,
            )

        blueprint_meta = data.get("blueprint")
        input_dict = blueprint_meta.get(CONF_INPUT) if isinstance(blueprint_meta, Mapping) else None
        input_configs = extract_input_configs(input_dict)
        empty_default_inputs: dict[str, object] = {
            k: v[CONF_DEFAULT]
            for k, v in input_configs.items()
            if CONF_DEFAULT in v and is_invalid_for_input_default(v[CONF_DEFAULT], v)
        }
        if empty_default_inputs and (
            usage_errors := validate_safe_input_usages(data, empty_default_inputs)
        ):
            # Home Assistant loads these blueprints without errors, so this finding must
            # not block installs or updates. Keep it visible as a warning instead.
            _LOGGER.warning(
                "Blueprint unsafe input usage in %s: %s. Continuing because Home Assistant "
                "accepts this blueprint.",
                redact_url(source_url),
                "; ".join(usage_errors),
            )

        schema = get_blueprint_schema(expected_domain)

        try:
            bp = Blueprint(data, expected_domain=expected_domain, schema=schema)
            if errors := bp.validate():
                return self._format_validation_failure(
                    "incompatible",
                    "Blueprint from %s is incompatible: %s",
                    source_url,
                    errors,
                )
        except InvalidBlueprint as err:
            return self._format_validation_failure(
                "blueprint_validation_error",
                "Blueprint validation failed for %s: %s",
                source_url,
                err,
            )

        if template_error := self._validate_template_value(
            data,
            "",
            skip_blueprint_metadata=True,
            available_template_paths=available_template_paths,
        ):
            path, error = template_error
            return self._format_validation_failure(
                "blueprint_validation_error",
                "Blueprint template validation failed for %s: %s",
                source_url,
                sanitize_error_detail(f"Invalid template at {path}: {error}"),
            )

        return None

    def _template_environment(
        self, template: Template, *, limited: bool = False
    ) -> TemplateEnvironment:
        """Use HA's shared registries, including additions from custom integrations."""
        if limited:
            key: HassKey[TemplateEnvironment] = HassKey("template.environment_limited")
            env = self.hass.data.get(key)
        else:
            env = getattr(template, "_env", None)
        if isinstance(env, TemplateEnvironment):
            return env
        return TemplateEnvironment(self.hass, limited=limited)

    def _validate_template_value(
        self,
        value: object,
        path: str,
        *,
        skip_blueprint_metadata: bool = False,
        available_template_paths: set[str] | None = None,
        _root_variable_names: tuple[str, ...] = (),
        _root_trigger_variable_names: tuple[str, ...] = (),
        _action_names: frozenset[str] = frozenset(),
        _limited: bool = False,
    ) -> tuple[str, str] | None:
        """Validate one value and recursively inspect nested YAML structures.

        Args:
            value: The object or YAML structure to validate.
            path: Dot-notation or indexed YAML path for reporting.
            skip_blueprint_metadata: Whether to skip inspecting the 'blueprint' metadata mapping.
            available_template_paths: Optional pre-extracted set of available custom template paths.

        Returns:
            A tuple of (path, error_message) if invalid, or None if valid.

        """
        if not path and isinstance(value, Mapping):

            def _variable_keys(block: object) -> tuple[str, ...]:
                """Return concrete mapping keys of a top-level variables block."""
                if not isinstance(block, Mapping):
                    return ()
                return tuple(key for key in block if isinstance(key, str))

            _root_variable_names = _variable_keys(value.get(CONF_VARIABLES))
            _root_trigger_variable_names = _variable_keys(value.get(CONF_TRIGGER_VARIABLES))
        if isinstance(value, str):
            if not is_template_string(value):
                return None
            try:
                tmpl = Template(value, self.hass)
                tmpl.ensure_valid()
            except TemplateError as err:
                return path, str(err)

            try:
                env = self._template_environment(tmpl, limited=_limited)
                ast = env.parse(value)
                # Definite blueprint bindings are field-specific: run-time
                # top-level ``variables:`` keys are bound in action and
                # condition fields, only ``trigger_variables:`` keys are
                # bound at trigger attach, and each ``variables:`` entry
                # sees preceding entries only. Merely possible bindings
                # (for example ``!input`` mappings) never suppress a
                # finding, because the receiver may still be unbound.
                root_segment = path.split(".", 1)[0].split("[", 1)[0] if path else ""

                def _preceding_names(order: tuple[str, ...]) -> frozenset[str]:
                    """Return names defined before this variables entry."""
                    rest = path[len(root_segment) :]
                    if rest.startswith("."):
                        segment = rest[1:].split(".", 1)[0].split("[", 1)[0]
                    elif rest.startswith("["):
                        segment = rest[1:].split("]", 1)[0].strip("'\"")
                    else:
                        return frozenset()
                    if segment not in order:
                        return frozenset()
                    return frozenset(order[: order.index(segment)])

                if root_segment in TRIGGER_PATH_SEGMENTS:
                    definite_names: frozenset[str] = frozenset(_root_trigger_variable_names)
                elif root_segment == CONF_VARIABLES:
                    definite_names = frozenset(_root_trigger_variable_names) | _preceding_names(
                        _root_variable_names
                    )
                elif root_segment == CONF_TRIGGER_VARIABLES:
                    definite_names = _preceding_names(_root_trigger_variable_names)
                elif (
                    root_segment in ACTION_PATH_SEGMENTS or root_segment in CONDITION_PATH_SEGMENTS
                ):
                    definite_names = frozenset(_root_trigger_variable_names) | frozenset(
                        _root_variable_names
                    )
                else:
                    definite_names = frozenset()
                if ast_errors := check_ha_template_ast_compatibility(
                    ast,
                    env,
                    available_paths=available_template_paths,
                    definite_variable_names=(definite_names | _action_names) or None,
                ):
                    return path, "; ".join(ast_errors)
            except TemplateError as err:
                return path, str(err)
            except Exception as err:
                _LOGGER.debug(
                    "Skipping template AST compatibility inspection for '%s' at %s: %s",
                    value,
                    path,
                    err,
                )

            return None

        if isinstance(value, Mapping):
            initializer = path.endswith(".variables") and _ACTION_SEQUENCE_PATH.fullmatch(
                _TRAILING_ACTION_INDEX.sub("", path.removesuffix(".variables"))
            )
            segments = [part.partition("[")[0] for part in path.split(".")]
            action_context = segments[0] in (
                ACTION_PATH_SEGMENTS | TRIGGER_PATH_SEGMENTS | CONDITION_PATH_SEGMENTS
            ) and not PAYLOAD_ANCESTOR_KEYS.intersection(segments)
            # Only these trigger arguments are rendered at attachment. In
            # particular, a template trigger's value_template runs in full.
            trigger = action_context and segments[-1] in TRIGGER_PATH_SEGMENTS
            platform = value.get(CONF_TRIGGER, value.get(CONF_PLATFORM))
            for key, child in value.items():
                if skip_blueprint_metadata and key == "blueprint":
                    continue
                if action_context and (
                    key in LITERAL_ACTION_FIELDS
                    or (key in STATE_CONDITION_COMPARISONS and value.get(CONF_CONDITION) == "state")
                    or (trigger and platform == "state" and key in STATE_TRIGGER_COMPARISONS)
                ):
                    continue
                child_path = build_template_path(path, key)
                limited = _limited or (not path and key == CONF_TRIGGER_VARIABLES)
                if trigger:
                    limited |= (
                        key == CONF_ENABLED
                        or (
                            platform == "event"
                            and key in ("event_type", CONF_EVENT_DATA, "context")
                        )
                        or (platform == "mqtt" and key == "topic")
                        or (platform == "time" and key == "at")
                    )
                if (
                    key == CONF_ENABLED
                    and segments[-1] in CONDITION_PATH_SEGMENTS
                    and not PAYLOAD_ANCESTOR_KEYS.intersection(segments)
                ):
                    limited = True
                if isinstance(key, str) and (
                    template_error := self._validate_template_value(
                        key,
                        child_path,
                        available_template_paths=available_template_paths,
                        _root_variable_names=_root_variable_names,
                        _root_trigger_variable_names=_root_trigger_variable_names,
                        _action_names=_action_names,
                        _limited=limited,
                    )
                ):
                    return template_error
                if template_error := self._validate_template_value(
                    child,
                    child_path,
                    available_template_paths=available_template_paths,
                    _root_variable_names=_root_variable_names,
                    _root_trigger_variable_names=_root_trigger_variable_names,
                    _action_names=_action_names,
                    _limited=limited,
                ):
                    return template_error
                if initializer and isinstance(key, str):
                    _action_names = _action_names | {key}
            return None

        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            # Only executable lists run sequentially. A payload list or a
            # conditional branch cannot grant names to later sibling actions.
            sequential = _ACTION_SEQUENCE_PATH.fullmatch(path)
            for index, child in enumerate(value):
                if template_error := self._validate_template_value(
                    child,
                    f"{path}[{index}]",
                    available_template_paths=available_template_paths,
                    _root_variable_names=_root_variable_names,
                    _root_trigger_variable_names=_root_trigger_variable_names,
                    _action_names=_action_names,
                    _limited=_limited,
                ):
                    return template_error
                if (
                    sequential
                    and isinstance(child, Mapping)
                    and child.get(CONF_ENABLED, True) is True
                    and child.get("continue_on_error", False) is False
                    and isinstance(variables := child.get(CONF_VARIABLES), Mapping)
                ):
                    _action_names = _action_names.union(
                        key for key in variables if isinstance(key, str)
                    )

        return None

    def _get_functional_domain(
        self,
        path: str,
        content: str | None = None,
        parsed_data: dict[str, object] | None = None,
    ) -> str:
        """Determine the functional domain for a blueprint path.

        Priority:
        1. Cached domain in self.data (normalized and validated).
        2. Directory structure parsing from path.
        3. Metadata parsing from content or pre-parsed data.
        4. Default to 'automation'.

        Args:
            path: Local path to the blueprint.
            content: Raw YAML content.
            parsed_data: Pre-parsed YAML content dictionary.

        Returns:
            The determined domain string.

        """
        if self.data and (cached_info := self.data.get(path)):
            cached_domain = cached_info.get("domain")
            if isinstance(cached_domain, str):
                normalized_domain = cached_domain.strip().lower()
                if normalized_domain in ALLOWED_RELOAD_DOMAINS:
                    return normalized_domain

        if relative_path := get_blueprint_relative_path(self.hass, path):
            domain = relative_path.split("/", 1)[0]
            if domain in ALLOWED_RELOAD_DOMAINS:
                return domain

        bp_block = get_blueprint_block(path, content, parsed_data=parsed_data)
        if bp_block:
            return normalize_domain(bp_block.get("domain"))

        return FunctionalDomain.AUTOMATION

    async def async_reload_services(
        self,
        domains: list[str] | set[str] | None = None,
    ) -> set[str]:
        """Reload specific domains or default ones if they are allowed.

        Allowed domains are limited to automation, script, and template
        to prevent malicious blueprints from triggering unintended reloads.

        Args:
            domains: List of domains to reload. If None, reloads all allowed.

        Returns:
            Domains whose registered reload service completed successfully.

        """
        if domains:
            targets = [d for d in domains if d in ALLOWED_RELOAD_DOMAINS]
        else:
            targets = list(ALLOWED_RELOAD_DOMAINS)

        reloaded: set[str] = set()
        for domain in targets:
            if not self.hass.services.has_service(domain, SERVICE_RELOAD):
                continue
            if domain == FunctionalDomain.TEMPLATE:
                event_type = "event_template_reloaded"
            elif domain == FunctionalDomain.AUTOMATION:
                event_type = EVENT_AUTOMATION_RELOADED
            else:
                event_type = ""
            if event_type:
                if await self._async_reload_with_confirmation(domain, event_type):
                    reloaded.add(domain)
            else:
                pending = self._pending_reloads.get(domain)
                expected_generation = pending.generation if pending is not None else None
                previously_known = self._snapshot_blueprint_consumers(
                    self._pending_reload_relative_paths(domain)
                )
                try:
                    previously_known = await self._async_merge_reload_consumer_baseline(
                        domain, previously_known
                    )
                except HomeAssistantError:
                    _LOGGER.warning(
                        "%s reload consumer baseline could not be saved; keeping recovery pending",
                        domain,
                    )
                    continue
                async with self._reload_dispatch_lock:
                    if not await self._async_reload_dispatch_ready(domain, expected_generation):
                        continue
                    await self.hass.services.async_call(domain, SERVICE_RELOAD, blocking=True)
                try:
                    pruned = await self._async_prune_confirmed_removed_consumers(
                        domain, expected_generation
                    )
                except HomeAssistantError:
                    _LOGGER.warning(
                        "%s reload consumer baseline prune could not be saved; "
                        "keeping recovery pending",
                        domain,
                    )
                    continue
                if await self._has_unavailable_reload_consumers(
                    domain, None if pruned else previously_known
                ):
                    _LOGGER.warning(
                        "%s.reload completed but a pending blueprint consumer is "
                        "unavailable; keeping reload recovery pending",
                        domain,
                    )
                else:
                    reloaded.add(domain)
        return reloaded

    @staticmethod
    def _gist_filename_from_url(url: str, files: Mapping[str, object]) -> str | None:
        """Return the Gist file key matching the decoded raw URL filename."""
        path_parts = [part for part in urlparse(url).path.split("/") if part]
        if not path_parts:
            return None
        filename = unquote(path_parts[-1])
        if filename in files and filename.lower().endswith(YAML_EXTENSIONS):
            return filename
        return None

    @classmethod
    def _select_gist_blueprint_filename(
        cls,
        files: Mapping[str, object],
        fetched_content: str,
        fetched_url: str,
    ) -> str | None:
        """Select the Gist file whose content matches the fetched revision.

        When the resolved raw URL identifies a file in the API list, that file
        key is used. Otherwise the API file list is matched against the fetched
        content so an edited or multi-file Gist cannot assign the wrong name
        to the downloaded blueprint.
        """
        if filename := cls._gist_filename_from_url(fetched_url, files):
            return filename

        normalized_content = normalize_content(fetched_content)
        for file_name, file_info in files.items():
            if not isinstance(file_name, str) or not file_name.lower().endswith(YAML_EXTENSIONS):
                continue
            if not isinstance(file_info, Mapping):
                continue
            file_content = file_info.get("content")
            if (
                isinstance(file_content, str)
                and normalize_content(file_content) == normalized_content
            ):
                return file_name.rsplit("/", 1)[-1]
        return None

    async def _async_fetch_import_data(self, url: str) -> tuple[str, str, str, str, httpx.Response]:
        """Fetch blueprint content, canonical url, and validate basic metadata."""
        if not await self._is_safe_url(url):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unsafe_blueprint_url",
                translation_placeholders={"url": redact_url(url)},
            )

        provider = registry.get_provider(url)
        if not provider:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unsupported_source",
            )

        canonical_url = provider.normalize_url(url)
        if not await self._is_safe_url(canonical_url):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unsafe_blueprint_url",
                translation_placeholders={"url": redact_url(canonical_url)},
            )

        session = get_guarded_async_client(self.hass, **self._get_client_kwargs())
        try:
            response = await self._execute_with_redirect_guard(session, canonical_url, {})

            if provider.provider_type == SourceProviderType.GENERIC:
                content_type_raw = response.headers.get("Content-Type", "").lower()
                media_type = content_type_raw.split(";")[0].strip()
                allowed = ALLOWED_YAML_MIME_TYPES
                if media_type not in allowed:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="invalid_content_type",
                        translation_placeholders={"content_type": content_type_raw},
                    )

            content = await self._parse_provider_response(response, canonical_url)
            if not content:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="empty_blueprint_content",
                )
        except (httpx.HTTPError, httpx.InvalidURL, HomeAssistantError) as err:
            if isinstance(err, ServiceValidationError):
                raise
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="fetch_blueprint_error",
                translation_placeholders={"error": sanitize_error_detail(str(err))},
            ) from err

        metadata_url = (
            str(response.url)
            if provider.provider_type == SourceProviderType.GIST
            else canonical_url
        )
        try:
            metadata = provider.get_metadata(
                metadata_url,
                content=self._decode_response_text(response, canonical_url),
            )
            author = metadata["author"]
            name = metadata["name"]
        except (KeyError, TypeError, ValueError) as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="fetch_blueprint_error",
                translation_placeholders={"error": f"Malformed metadata: {err}"},
            ) from err

        if provider.provider_type == SourceProviderType.GIST:
            parsed_url = urlparse(url)
            hostname = _normalize_hostname(parsed_url.hostname)
            gist_path_parts = [part for part in parsed_url.path.split("/") if part]
            is_bare_gist = hostname == SourceDomain.GIST and len(gist_path_parts) in {1, 2}
            if is_bare_gist:
                gist_metadata_url = f"https://api.github.com/gists/{gist_path_parts[-1]}"
                try:
                    gist_response = await self._execute_with_redirect_guard(
                        session,
                        gist_metadata_url,
                        {},
                    )
                    gist_data = orjson.loads(
                        self._decode_response_text(gist_response, gist_metadata_url)
                    )
                    if isinstance(gist_data, dict):
                        owner = gist_data.get("owner")
                        if isinstance(owner, dict) and isinstance(owner.get("login"), str):
                            author = owner["login"]

                        files = gist_data.get("files")
                        if isinstance(files, dict):
                            filename = self._select_gist_blueprint_filename(
                                files,
                                content,
                                str(response.url),
                            )
                            if filename:
                                name = filename.rsplit(".", 1)[0]
                except (
                    httpx.HTTPError,
                    httpx.InvalidURL,
                    HomeAssistantError,
                    TypeError,
                    ValueError,
                ) as err:
                    _LOGGER.debug(
                        "Failed to retrieve guarded gist metadata from %s: %s",
                        redact_url(gist_metadata_url),
                        sanitize_error_detail(str(err)),
                    )

        return content, canonical_url, author, name, response

    @staticmethod
    def _read_import_source_url(full_path: str) -> object:
        """Read an existing import target's source URL off the event loop."""
        try:
            with open(full_path, encoding="utf-8") as file:
                content_on_disk = file.read()
            parsed_disk = yaml_util.parse_yaml(content_on_disk)
            if isinstance(parsed_disk, dict):
                blueprint_section = parsed_disk.get("blueprint")
                if isinstance(blueprint_section, dict):
                    return blueprint_section.get("source_url")
        except (OSError, UnicodeDecodeError, HomeAssistantError) as err:
            _LOGGER.debug(
                "Failed to read existing blueprint file %s to determine source_url: %s",
                full_path,
                err,
            )
        return None

    async def _check_import_path_conflicts(
        self, full_path: str, rel_path: str, canonical_url: str
    ) -> FileRevisionPrecondition:
        """Check import conflicts and capture the target revision for commit."""
        if not self._is_safe_path(full_path):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unsafe_blueprint_path",
                translation_placeholders={"path": rel_path},
            )

        try:
            precondition = await self.hass.async_add_executor_job(
                BlueprintFileStore.capture_precondition,
                full_path,
            )
        except FileRevisionMismatchError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="import_path_conflict",
                translation_placeholders={"existing_url": rel_path},
            ) from err

        existing_url = None
        if full_path in self.data:
            existing_url = self.data[full_path].get("source_url")
        elif precondition.must_exist:
            existing_url = await self.hass.async_add_executor_job(
                self._read_import_source_url,
                full_path,
            )

        if existing_url:
            if not isinstance(existing_url, str):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="import_invalid_source_type",
                    translation_placeholders={"type": type(existing_url).__name__},
                )
            norm_existing = registry.normalize_url(existing_url)
            if norm_existing != canonical_url:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="import_path_conflict",
                    translation_placeholders={"existing_url": redact_url(existing_url)},
                )
        elif precondition.must_exist:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="import_path_conflict",
                translation_placeholders={"existing_url": rel_path},
            )
        return precondition

    async def async_import_blueprint(self, url: str, confirm: bool = False) -> None:
        """Import a new blueprint from a URL.

        This method fetches, validates, and installs a blueprint. It uses raw components
        (author/name) for the destination path instead of slugifying them. This is a
        deliberate design choice to maintain 100% parity with Home Assistant Core's
        internal blueprint importer (see homeassistant/components/blueprint/importer.py).

        By avoiding slugification, we ensure that:
        1. Hostnames (e.g., 'pastebin.com') or platform usernames remain as-is in the
           folder structure, matching exactly how HA Core stores them.
        2. Blueprints imported via this service will resolve to the exact same file
           system path as those imported via the Home Assistant UI, preventing
           duplicate entries and ensuring seamless update management.
        """
        if not confirm:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="confirmation_required",
            )

        content, canonical_url, author, name, response = await self._async_fetch_import_data(url)

        try:
            parsed = yaml_util.parse_yaml(content)
            if not isinstance(parsed, dict) or "blueprint" not in parsed:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="invalid_yaml",
                )
            functional_domain = self._get_functional_domain(
                "imported.yaml", content=content, parsed_data=parsed
            )
            domain = functional_domain
        except HomeAssistantError as err:
            if isinstance(err, ServiceValidationError):
                raise
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_yaml",
            ) from err

        rel_path = f"{domain}/{author}/{name}.yaml"
        full_path = self.hass.config.path(BLUEPRINTS_DATA_DIR, rel_path)

        file_precondition = await self._check_import_path_conflicts(
            full_path,
            rel_path,
            canonical_url,
        )

        validation_error = await self._async_validate_blueprint_with_fresh_fallback(
            parsed,
            canonical_url,
            domain,
        )

        if validation_error:
            error_parts = split_error_message(validation_error)
            error_key, error_detail = error_parts or (validation_error, validation_error)
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key=error_key,
                translation_placeholders={"error": error_detail},
            )

        func_domain = normalize_domain(domain)
        if func_domain is not None and isinstance(parsed, dict):
            try:
                schema = get_blueprint_schema(domain)
                bp = Blueprint(parsed, expected_domain=domain, schema=schema)
                await self._async_validate_baseline_candidate(parsed, bp, rel_path, func_domain)
            except (HomeAssistantError, vol.Invalid) as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="blueprint_validation_error",
                    translation_placeholders={"error": sanitize_error_detail(str(err))},
                ) from err

        await self.async_install_blueprint(
            full_path,
            content,
            source_url=url.strip(),
            etag=response.headers.get("ETag"),
            last_modified=response.headers.get("Last-Modified"),
            file_precondition=file_precondition,
        )

        await self.async_request_refresh()

    async def async_fetch_blueprint(self, path: str, force: bool = False) -> None:
        """Fetch content for a single blueprint if needed.

        Args:
            path: Path to the blueprint.
            force: If True, bypass ETag and force a full download.

        """
        if not self.data or path not in self.data:
            return

        info = self.data[path]
        if not info.get("source_url"):
            return

        session = get_guarded_async_client(self.hass, **self._get_client_kwargs())
        results_to_notify: list[str] = []
        updated_domains: set[str] = set()

        await self._async_update_blueprint_in_place(
            session, path, info, results_to_notify, updated_domains, force=force
        )
        self.async_set_updated_data(self.data)

    async def async_install_blueprint(
        self,
        path: str,
        remote_content: str,
        reload_services: bool = True,
        backup: bool = True,
        remote_hash: str | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
        is_auto_update: bool = False,
        source_url: str | None = None,
        file_precondition: FileRevisionPrecondition | None = None,
        refresh_work: RefreshWorkItem | None = None,
        defer_finalization: bool = False,
        prefer_source_url: bool = False,
        install_progress: BlueprintInstallProgress | None = None,
        auto_fix_upstream: str | EllipsisType | None = ...,
    ) -> str | None:
        """Serialize and install a blueprint as one per-path transaction."""
        current = self.data.get(path)
        if file_precondition is None and current:
            current_file_hash = current.get("local_file_hash")
            if isinstance(current_file_hash, str):
                file_precondition = FileRevisionPrecondition.existing(current_file_hash)
        real_path = os.path.realpath(path)
        async with self._file_store.transaction(real_path):
            async with self._reload_dispatch_lock:
                if not self._is_current_refresh_item(refresh_work):
                    raise BlueprintRefreshObsoleteError(
                        "Blueprint refresh became obsolete before installation"
                    )
                # Register atomically with respect to the final reload check.
                self._inflight_counts[real_path] = self._inflight_counts.get(real_path, 0) + 1
            try:
                domain = await self._async_install_blueprint_locked(
                    path,
                    remote_content,
                    reload_services=reload_services,
                    backup=backup,
                    remote_hash=remote_hash,
                    etag=etag,
                    last_modified=last_modified,
                    is_auto_update=is_auto_update,
                    source_url=source_url,
                    file_precondition=file_precondition,
                    defer_finalization=defer_finalization,
                    prefer_source_url=prefer_source_url,
                    install_progress=install_progress,
                    auto_fix_upstream=auto_fix_upstream,
                )
            finally:
                remaining = self._inflight_counts.get(real_path, 0) - 1
                if remaining > 0:
                    self._inflight_counts[real_path] = remaining
                else:
                    self._inflight_counts.pop(real_path, None)
        if reload_services and not defer_finalization and domain:
            # Reload outside transaction; shielded.
            reload_task = self.hass.async_create_background_task(
                self.async_reconcile_reload_services([domain]),
                name=f"{DOMAIN}_install_reload",
            )
            await asyncio.shield(reload_task)
        return domain

    def _build_staged_source_entry(
        self,
        prepared: PreparedBlueprintInstall,
        etag: str | None,
        last_modified: str | None,
        *,
        finalize_on_match: bool = False,
        unverified: bool = False,
        is_auto_update: bool = False,
    ) -> dict[str, object]:
        """Build the persisted intent marker for an install attempt.

        ``finalize_on_match`` lets recovery promote the intent if the on-disk
        revision is confirmed after the install owner is gone. During a repair,
        its publication window keeps the in-flight path out of reconciliation.
        """
        entry: dict[str, object] = {
            "local_file_hash": hashlib.sha256(prepared.content.encode("utf-8")).hexdigest()
        }
        if prepared.source_url:
            entry["source_url"] = prepared.source_url
        if etag is not None:
            entry["etag"] = etag
        if last_modified is not None:
            entry["last_modified"] = last_modified
        if finalize_on_match:
            entry["finalize_on_match"] = True
        if unverified:
            entry["unverified"] = True
            entry["worker_committed"] = True
        if is_auto_update and finalize_on_match and not unverified:
            # Bound to the worker's durable receipt at commit time; unique
            # per attempt so a stale receipt can never announce this one.
            entry["commit_token"] = secrets.token_hex(16)
        if is_auto_update:
            previous = prepared.current or {}
            entry.update(
                is_auto_update=True,
                previous_hash=previous.get("local_hash"),
                had_breaking_risks=bool(previous.get("breaking_risks")),
            )
        return entry

    async def _async_install_blueprint_locked(
        self,
        path: str,
        remote_content: str,
        reload_services: bool = True,
        backup: bool = True,
        remote_hash: str | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
        is_auto_update: bool = False,
        source_url: str | None = None,
        file_precondition: FileRevisionPrecondition | None = None,
        defer_finalization: bool = False,
        prefer_source_url: bool = False,
        install_progress: BlueprintInstallProgress | None = None,
        auto_fix_upstream: str | EllipsisType | None = ...,
    ) -> str | None:
        """Install a blueprint while its canonical path lock is held.

        Fires EVENT_BLUEPRINTS_UPDATER_UPDATED only after the metadata
        write is confirmed. Deferred installs persist staged intent and
        pending reload before replacing the file and return without
        finalizing.
        """
        prepared: PreparedBlueprintInstall | None = None
        previous_staged_entry: dict[str, object] | None = None
        previous_auto_fix: dict[str, object] | None = None
        attempt_pending_generation: int | None = None
        staged_attempt_recorded = False
        staged_entry: dict[str, object] = {}
        # Track commit locally; install_progress is reporting only.
        committed_local = False

        async def _restore_staged_after_precommit_failure(*, recover_claim: bool = False) -> None:
            """Restore pre-attempt staged/pending state after a pre-commit failure."""
            if prepared is None:
                return
            if not staged_attempt_recorded:
                if recover_claim:
                    await self._async_record_committed_pending_reload(prepared, best_effort=True)
                return
            async with self._save_lock:
                changed = False
                current_staged = self._staged_sources.get(prepared.relative_path)
                attempt_hash = hashlib.sha256(prepared.content.encode("utf-8")).hexdigest()
                if (
                    current_staged is not None
                    and current_staged.get("source_url") == prepared.source_url
                    and current_staged.get("local_file_hash") == attempt_hash
                ):
                    if previous_staged_entry is None:
                        self._staged_sources.pop(prepared.relative_path, None)
                    else:
                        self._staged_sources[prepared.relative_path] = previous_staged_entry
                    if not defer_finalization:
                        if previous_auto_fix is None:
                            self._pending_auto_fix_pins.pop(prepared.relative_path, None)
                        else:
                            self._pending_auto_fix_pins[prepared.relative_path] = previous_auto_fix
                    changed = True
                if recover_claim:
                    # Never persist an intermediate withdrawal: the active path
                    # may exist only under the claim until recovery runs.
                    self._record_pending_reload_locked(
                        prepared.functional_domain, prepared.relative_path
                    )
                    self._mark_pending_reload_state()
                    changed = True
                elif attempt_pending_generation is not None:
                    changed |= self._discard_reload_attempt_locked(
                        prepared.functional_domain,
                        prepared.relative_path,
                        attempt_pending_generation,
                    )
                if not changed:
                    return
                try:
                    await self._async_save_metadata_locked(
                        force=True, skip_filter=True, raise_errors=True
                    )
                except Exception:
                    _LOGGER.exception(
                        "Failed to persist staged marker restoration for %s",
                        prepared.relative_path,
                    )

        try:
            prepared = self._prepare_blueprint_install(
                path,
                remote_content,
                remote_hash=remote_hash,
                source_url=source_url,
                prefer_source_url=prefer_source_url,
            )
            if install_progress is not None:
                install_progress.prepared = prepared
            if is_auto_update and prepared.relative_path:
                # Final manual-pin recheck inside the per-path transaction,
                # immediately before the install commits: a pin recorded
                # after the caller's fast check cannot be overwritten.
                async with self._save_lock:
                    persisted_pin = self._persisted_metadata.get(prepared.relative_path, {})
                    runtime_pin = self.data.get(path, {}) if self.data else {}
                    if self._awaiting_auto_fix_pin(
                        prepared.relative_path,
                        file_precondition.content_hash
                        if file_precondition
                        else runtime_pin.get("local_file_hash"),
                    ):
                        raise BlueprintRefreshObsoleteError("Auto Fix pin is still pending")
                    manually_pinned = (
                        persisted_pin.get("pinned_reason") == PinReason.MANUAL.value
                        or runtime_pin.get("pinned_reason") == PinReason.MANUAL.value
                    )
                if manually_pinned:
                    raise BlueprintRefreshObsoleteError(
                        "Blueprint became manually pinned before auto-update"
                    )
            if defer_finalization:
                staged_entry = self._build_staged_source_entry(
                    prepared, etag, last_modified, finalize_on_match=True
                )
                async with self._save_lock:
                    if prepared.relative_path:
                        previous_staged_entry = copy.deepcopy(
                            self._staged_sources.get(prepared.relative_path)
                        )
                        self._staged_sources[prepared.relative_path] = staged_entry
                        staged_attempt_recorded = True
                    self._record_pending_reload_locked(
                        prepared.functional_domain, prepared.relative_path or None, provisional=True
                    )
                    attempt_pending_generation = self._pending_reloads[
                        prepared.functional_domain
                    ].generation
                    self._mark_pending_reload_state()
                    # Shield-from-start: cancellation during the owned
                    # write settles it, then the outer cancel handler
                    # restores the prior staged/pending state.
                    await _await_owned_task(
                        asyncio.ensure_future(
                            self._async_save_metadata_locked(
                                force=True, skip_filter=True, raise_errors=True
                            )
                        )
                    )
            elif prepared.relative_path:
                # Normal install: persist a revision-bound intent before
                # the worker starts, so a crash after commit but before
                # finalization is distinguishable at startup from an
                # unrelated edit.
                staged_entry = self._build_staged_source_entry(
                    prepared,
                    etag,
                    last_modified,
                    finalize_on_match=True,
                    is_auto_update=is_auto_update,
                )
                async with self._save_lock:
                    previous_staged_entry = copy.deepcopy(
                        self._staged_sources.get(prepared.relative_path)
                    )
                    self._staged_sources[prepared.relative_path] = staged_entry
                    staged_attempt_recorded = True
                    # Persist the pin intent before committing the file. None means
                    # an Auto Fix without an upstream digest; ... is a regular install.
                    # Leave a prior intent durable until the worker commits. Startup
                    # already checks its digest against the recovered active file.
                    previous_auto_fix = self._pending_auto_fix_pins.get(prepared.relative_path)
                    if auto_fix_upstream is not ...:
                        self._pending_auto_fix_pins[prepared.relative_path] = {
                            "local_file_hash": staged_entry["local_file_hash"],
                            "pin_snapshot": self._current_pin_snapshot(prepared.relative_path),
                            "upstream_hash": auto_fix_upstream,
                        }
                        if install_progress is not None:
                            install_progress.auto_fix_intent = self._pending_auto_fix_pins[
                                prepared.relative_path
                            ]
                    # Pending reload durable with intent, pre-worker.
                    self._record_pending_reload_locked(
                        prepared.functional_domain, prepared.relative_path, provisional=True
                    )
                    attempt_pending_generation = self._pending_reloads[
                        prepared.functional_domain
                    ].generation
                    self._mark_pending_reload_state()
                    await _await_owned_task(
                        asyncio.ensure_future(
                            self._async_save_metadata_locked(
                                force=True, skip_filter=True, raise_errors=True
                            )
                        )
                    )
            self._begin_scan_mutation(prepared.real_path)
            commit_token = staged_entry.get("commit_token")
            concurrent_future = asyncio.get_running_loop().run_in_executor(
                None,
                partial(
                    self._file_store.install,
                    prepared.real_path,
                    prepared.content,
                    get_max_backups(self.config_entry),
                    backup,
                    file_precondition,
                    commit_token=commit_token if isinstance(commit_token, str) else None,
                ),
            )
            wrapped_future = asyncio.wrap_future(concurrent_future)
            try:
                file_result = await asyncio.shield(wrapped_future)
            except asyncio.CancelledError:
                # Settle worker under shield; record or restore; propagate.
                current_task = asyncio.current_task()
                if current_task is not None:
                    current_task.uncancel()
                committed_result: FileTransactionResult | None = None
                committed_unverified = False
                rollback_incomplete = False
                try:
                    committed_result = await _await_owned_shielded(wrapped_future)
                except FileReplacementVerificationError:
                    # Record recovery under shield; propagate caller cancellation.
                    committed_unverified = True
                except FileClaimRollbackIncompleteError:
                    # Nothing landed; the claim alone carries recovery.
                    rollback_incomplete = True
                except Exception:
                    committed_result = None
                if rollback_incomplete:
                    await _await_owned_shielded(
                        asyncio.ensure_future(
                            _restore_staged_after_precommit_failure(recover_claim=True)
                        )
                    )
                elif committed_result is not None or committed_unverified:
                    committed_local = True
                    revision = self._bump_file_revision(prepared.real_path)
                    if install_progress is not None:
                        install_progress.committed = True
                        install_progress.file_result = committed_result
                        install_progress.revision = revision
                    if committed_unverified:
                        await _await_owned_shielded(
                            asyncio.ensure_future(
                                self._async_record_committed_unverified(
                                    prepared, best_effort=True, is_auto_update=is_auto_update
                                )
                            )
                        )
                    else:
                        # Only the worker receipt proves who wrote the matching bytes.
                        if is_auto_update:
                            staged_entry["worker_committed"] = True
                        await _await_owned_shielded(
                            asyncio.ensure_future(
                                self._async_record_committed_pending_reload(
                                    prepared, best_effort=True
                                )
                            )
                        )
                elif staged_attempt_recorded:
                    await _await_owned_shielded(
                        asyncio.ensure_future(_restore_staged_after_precommit_failure())
                    )
                raise
            committed_local = True
            if is_auto_update:
                staged_entry["worker_committed"] = True
            revision = self._bump_file_revision(prepared.real_path)
            if install_progress is not None:
                install_progress.committed = True
                install_progress.file_result = file_result
                install_progress.revision = revision
            if defer_finalization:
                return prepared.functional_domain
            if previous_auto_fix is not None and auto_fix_upstream is ...:
                self._pending_auto_fix_pins.pop(prepared.relative_path, None)
            await self._async_finalize_blueprint_install(
                path,
                prepared,
                file_result,
                etag=etag,
                last_modified=last_modified,
                is_auto_update=is_auto_update,
            )
            if install_progress is not None:
                install_progress.pin_snapshot = self._current_pin_snapshot(prepared.relative_path)
            return prepared.functional_domain
        except FileReplacementVerificationError as err:
            _LOGGER.warning("Blueprint replacement committed but unverified at %s: %s", path, err)
            if prepared is not None:
                committed_local = True
                revision = self._bump_file_revision(prepared.real_path)
                if install_progress is not None:
                    install_progress.committed = True
                    install_progress.revision = revision
                await self._async_record_committed_unverified(
                    prepared, best_effort=True, is_auto_update=is_auto_update
                )
            raise HomeAssistantError(
                "Blueprint replacement committed but could not be verified"
            ) from err
        except FileClaimRollbackIncompleteError as err:
            # Nothing committed: restore prior intent, keep reload pending
            # for the preserved claim's recovery; never mark committed.
            _LOGGER.warning("Blueprint install rollback incomplete at %s: %s", path, err)
            await _await_owned_task(
                asyncio.ensure_future(_restore_staged_after_precommit_failure(recover_claim=True))
            )
            raise HomeAssistantError(
                "Blueprint install rollback was incomplete; "
                "the claimed revision is preserved for recovery"
            ) from err
        except FileRevisionMismatchError as err:
            if committed_local:
                # The worker already committed: the staged intent and
                # pending reload recorded before it are the recovery
                # record, so pre-commit rollback must not remove them.
                _LOGGER.warning(
                    "Blueprint replacement committed but finalization failed at %s: %s",
                    path,
                    err,
                )
                raise HomeAssistantError(
                    "Blueprint replacement committed but install finalization failed"
                ) from err
            _LOGGER.warning("Rejected stale blueprint update at %s: %s", path, err)
            if staged_attempt_recorded:
                await _restore_staged_after_precommit_failure()
            raise HomeAssistantError(_LOCAL_REVISION_MISMATCH_ERROR) from err
        except OSError as err:
            # Plain OSError = pre-commit failure; restore marker.
            if staged_attempt_recorded and not committed_local:
                await _restore_staged_after_precommit_failure()
            raise HomeAssistantError(str(err)) from err
        except HomeAssistantError:
            # Pre-commit save failure: restore prior marker.
            if staged_attempt_recorded and not committed_local:
                await _restore_staged_after_precommit_failure()
            raise
        except asyncio.CancelledError:
            # Shielded pre-commit restore, then propagate.
            if staged_attempt_recorded and not committed_local:
                await _await_owned_shielded(
                    asyncio.ensure_future(_restore_staged_after_precommit_failure())
                )
            raise
        except Exception:
            _LOGGER.exception("Failed to update blueprint at %s", path)
            if staged_attempt_recorded and not committed_local:
                await _restore_staged_after_precommit_failure()
            raise

    async def _async_record_committed_unverified(
        self,
        prepared: PreparedBlueprintInstall,
        *,
        best_effort: bool = False,
        is_auto_update: bool = False,
    ) -> None:
        """Record staged intent and pending reload for a committed file."""
        try:
            async with self._save_lock:
                if prepared.relative_path:
                    # Require a verified scan before promotion or reload.
                    # Preserve the attempt's commit token: the worker's
                    # receipt on disk is bound to it, and the unverified
                    # builder would otherwise drop the only durable proof
                    # that this attempt wrote the matching bytes.
                    entry = self._build_staged_source_entry(
                        prepared, None, None, unverified=True, is_auto_update=is_auto_update
                    )
                    existing = self._staged_sources.get(prepared.relative_path) or {}
                    if entry.get("local_file_hash") == existing.get("local_file_hash"):
                        token = existing.get("commit_token")
                        if isinstance(token, str) and token:
                            entry["commit_token"] = token
                    self._staged_sources[prepared.relative_path] = entry
                self._record_pending_reload_locked(
                    prepared.functional_domain, prepared.relative_path or None
                )
                self._mark_pending_reload_state()
                await self._async_save_metadata_locked(
                    force=True, skip_filter=True, raise_errors=not best_effort
                )
        except Exception:
            if not best_effort:
                raise
            _LOGGER.exception("Failed to record committed-but-unverified install recovery")

    async def _async_record_committed_pending_reload(
        self, prepared: PreparedBlueprintInstall, *, best_effort: bool = False
    ) -> None:
        """Record pending reload recovery without touching staged intent."""
        try:
            async with self._save_lock:
                self._record_pending_reload_locked(
                    prepared.functional_domain, prepared.relative_path or None
                )
                self._mark_pending_reload_state()
                await self._async_save_metadata_locked(
                    force=True, skip_filter=True, raise_errors=not best_effort
                )
        except Exception:
            if not best_effort:
                raise
            _LOGGER.exception("Failed to record committed install reload recovery")

    async def _async_record_restore_unverified(
        self, prepared: PreparedBlueprintRestore, relative_path: str | None, domain: str
    ) -> None:
        """Overwrite the restore intent as unverified and record reload recovery."""
        async with self._save_lock:
            if relative_path:
                entry: dict[str, object] = {
                    "local_file_hash": hashlib.sha256(prepared.content.encode("utf-8")).hexdigest(),
                    "unverified": True,
                    "restore_pending": True,
                }
                if isinstance(prepared.tracked_source_url, str):
                    entry["source_url"] = prepared.tracked_source_url
                self._staged_sources[relative_path] = entry
            self._record_pending_reload_locked(domain, relative_path)
            self._mark_pending_reload_state()
            await self._async_save_metadata_locked(force=True, skip_filter=True)

    async def _async_publish_source_locked(
        self,
        path: str,
        relative_path: str,
        source_url: str,
        expected_file_hash: str,
        remote_hash: str | None = None,
        *,
        semantic_hash: str | None = None,
        prepared: PreparedBlueprintInstall | None = None,
    ) -> str:
        """Verify, durably publish a source association, and re-verify.

        Caller must hold the per-path file transaction. On a readable
        mismatch after the durable publish, the previous confirmed entry
        and staged marker are restored before raising.
        """
        real_path = os.path.realpath(path)
        current_hash = await self.hass.async_add_executor_job(
            self._file_store.hash_file_if_regular, real_path
        )
        if current_hash is None:
            raise HomeAssistantError(
                "Blueprint file could not be verified before publishing its source"
            )
        if current_hash != expected_file_hash:
            raise FileRevisionMismatchError(
                "Blueprint file changed before its source was published"
            )
        domain = normalize_domain(self._get_functional_domain(path)) or str(
            (self.data.get(path) or {}).get("domain") or ""
        )
        previous_entry = copy.deepcopy(self._persisted_metadata.get(relative_path))
        previous_staged = copy.deepcopy(self._staged_sources.get(relative_path))
        runtime_row = self.data.get(path)
        previous_row = copy.deepcopy(runtime_row) if runtime_row is not None else None
        candidate_entry: dict[str, object] = {}
        _missing = object()

        def _restore_attempt_fields() -> None:
            """Revert only fields this attempt owns that still hold its values.

            Newer changes to other fields (a manual pin or dismissal made
            while verification ran) are preserved.
            """
            entry_now = self._persisted_metadata.get(relative_path)
            if entry_now is not None:
                for field_name in (
                    "source_url",
                    "local_file_hash",
                    "etag",
                    "last_modified",
                    "remote_hash",
                ):
                    if entry_now.get(field_name) != candidate_entry.get(field_name):
                        continue
                    previous_value = (previous_entry or {}).get(field_name, _missing)
                    if previous_value is _missing:
                        entry_now.pop(field_name, None)
                    else:
                        entry_now[field_name] = previous_value
                if previous_entry is None and not entry_now:
                    self._persisted_metadata.pop(relative_path, None)
            # Restore exact pre-publish marker; publishing flags are attempt-local.
            if previous_staged is not None:
                self._staged_sources[relative_path] = previous_staged
            elif (marker := self._staged_sources.get(relative_path)) is not None and marker.get(
                "publishing"
            ):
                self._staged_sources.pop(relative_path, None)
            # Restore onto the live row re-read under the save lock, not
            # the row captured before verification: a scan may have
            # published a fresh row object meanwhile, and editing the
            # captured object would leave the candidate on the live row.
            live_row = self.data.get(path) if isinstance(self.data, dict) else None
            if live_row is not None and previous_row is not None:
                for field_name in (
                    "source_url",
                    "local_file_hash",
                    "etag",
                    "last_modified",
                    "remote_hash",
                    "remote_content",
                    "_cached_git_diff",
                    "local_hash",
                ):
                    if live_row.get(field_name) != candidate_entry.get(field_name):
                        continue
                    previous_value = previous_row.get(field_name, _missing)
                    if previous_value is _missing:
                        live_row.pop(field_name, None)
                    else:
                        live_row[field_name] = previous_value
                if live_row.get("pinned") is not True:
                    live_row["updatable"] = previous_row.get("updatable", False)

        async def _rollback_locked(publishing_marker: dict[str, object] | None = None) -> None:
            """Restore the prior association while holding the save lock."""
            _restore_attempt_fields()
            if publishing_marker is not None:
                self._staged_sources[relative_path] = publishing_marker
            try:
                await self._async_save_metadata_locked(
                    force=True,
                    skip_filter=True,
                    raise_errors=True,
                    candidate_overrides={
                        relative_path: {
                            name: (previous_entry or {}).get(name) for name in candidate_entry
                        }
                    },
                )
            except Exception:
                _LOGGER.exception("Failed to persist publication rollback for %s", relative_path)

        async def _rollback_and_persist() -> None:
            """Serialize a rollback initiated outside the save lock."""
            async with self._save_lock:
                await _rollback_locked()

        async with self._save_lock:
            entry = dict(self._persisted_metadata.get(relative_path, {}))
            previous_source = entry.get("source_url")
            source_changed = not (
                isinstance(previous_source, str)
                and registry.are_same_source(previous_source, source_url)
            )
            entry["source_url"] = source_url
            entry["local_file_hash"] = expected_file_hash
            # Trust staged validators only on exact hash match.
            staged = self._staged_sources.get(relative_path)
            staged_validators_usable = (
                staged is not None
                and staged.get("local_file_hash") == expected_file_hash
                and registry.are_same_source(str(staged.get("source_url") or ""), source_url)
            )
            if staged_validators_usable and staged is not None:
                for field_name in ("etag", "last_modified"):
                    staged_value = staged.get(field_name)
                    if isinstance(staged_value, str):
                        entry[field_name] = staged_value
                    else:
                        entry.pop(field_name, None)
                if remote_hash is not None:
                    entry["remote_hash"] = remote_hash
                elif source_changed:
                    # The old source's remote hash must not survive next
                    # to the new source's validators.
                    entry.pop("remote_hash", None)
            elif source_changed or staged is not None:
                for field_name in ("etag", "last_modified", "remote_hash"):
                    entry.pop(field_name, None)
                if remote_hash is not None:
                    entry["remote_hash"] = remote_hash
            # Keep marker + previous association until re-verification.
            publishing_entry = staged
            if publishing_entry is None:
                publishing_entry = {}
                self._staged_sources[relative_path] = publishing_entry
            publishing_entry["publishing"] = True
            publishing_entry.pop("unverified", None)
            publishing_entry["source_url"] = source_url
            publishing_entry["local_file_hash"] = expected_file_hash
            for marker_field, previous_field in (
                ("previous_source_url", "source_url"),
                ("previous_local_file_hash", "local_file_hash"),
            ):
                previous_value = (previous_entry or {}).get(previous_field)
                if isinstance(previous_value, str):
                    publishing_entry[marker_field] = previous_value
                else:
                    publishing_entry.pop(marker_field, None)
            self._record_pending_reload_locked(domain, relative_path)
            self._mark_pending_reload_state()
            # Candidate in payload only; live row stays confirmed until verified.
            candidate_overrides = {
                relative_path: {
                    field_name: entry.get(field_name)
                    for field_name in (
                        "remote_hash",
                        "etag",
                        "last_modified",
                        "source_url",
                        "local_file_hash",
                    )
                }
            }
            # Normalize to the override values actually written (absent == None).
            candidate_entry = {
                field_name: entry.get(field_name)
                for field_name in (
                    "remote_hash",
                    "etag",
                    "last_modified",
                    "source_url",
                    "local_file_hash",
                )
            }

            async def _compensate_failed_save() -> None:
                """Restore fields and confirm the rollback in the owned task.

                A failed write may still have landed on disk (failure
                after the storage rename), so the outcome is unknown:
                attempt a compensating write and confirm it. When that
                cannot be confirmed, reinstate the publishing marker so
                in-memory recovery matches the possible on-disk state.
                """
                _restore_attempt_fields()
                try:
                    await self._async_save_metadata_locked(
                        force=True, skip_filter=True, raise_errors=True
                    )
                except Exception:
                    _LOGGER.exception(
                        "Failed to confirm publication rollback for %s", relative_path
                    )
                    marker = copy.deepcopy(publishing_entry)
                    marker["publishing"] = True
                    marker.pop("unverified", None)
                    marker["source_url"] = source_url
                    marker["local_file_hash"] = expected_file_hash
                    self._staged_sources[relative_path] = marker

            save_task: asyncio.Future[None] = asyncio.ensure_future(
                self._async_save_metadata_locked(
                    force=True,
                    skip_filter=True,
                    raise_errors=True,
                    candidate_overrides=candidate_overrides,
                )
            )
            try:
                await _await_owned_task(save_task)
            except asyncio.CancelledError:
                # Owned write settled; rollback + shielded confirm, then propagate.
                await _await_owned_shielded(asyncio.ensure_future(_compensate_failed_save()))
                raise
            except Exception:
                await _await_owned_task(asyncio.ensure_future(_compensate_failed_save()))
                raise

        # Withhold the updated-data notification until the second hash
        # verifies: listeners must never observe the candidate source
        # before the file content is confirmed.
        try:
            verified_hash = await self.hass.async_add_executor_job(
                self._file_store.hash_file_if_regular, real_path
            )
        except asyncio.CancelledError:
            try:
                await _await_owned_shielded(asyncio.ensure_future(_rollback_and_persist()))
            except Exception:
                _LOGGER.exception(
                    "Publication rollback after cancellation failed for %s", relative_path
                )
            raise
        except Exception:
            verified_hash = None
        if verified_hash != expected_file_hash:
            await _rollback_and_persist()
            raise FileRevisionMismatchError(
                "Blueprint file changed while its source was being published"
            )

        # Verified: retire the recovery record durably before publishing.
        async def _verify_active() -> None:
            """Require the candidate revision to still be active."""
            active_hash = await self.hass.async_add_executor_job(
                self._file_store.hash_file_if_regular, real_path
            )
            if active_hash != expected_file_hash:
                raise FileRevisionMismatchError(
                    "Blueprint file changed while its source was being published"
                )

        def _apply_candidate() -> None:
            """Publish the verified candidate to the live row."""
            live_row = self.data.get(path)
            if live_row is not None:
                live_row.update(candidate_entry)
                live_row["updatable"] = False
                live_row["remote_content"] = None
                live_row["_cached_git_diff"] = None
                if semantic_hash is None:
                    live_row.pop("local_hash", None)
                else:
                    live_row["local_hash"] = semantic_hash
            self.async_set_updated_data(self.data)
            if prepared is not None and semantic_hash is not None:
                previous_hash = (prepared.current or {}).get("local_hash")
                self._fire_update_event(
                    blueprint_name=prepared.name,
                    domain=domain,
                    relative_path=relative_path,
                    source_url=source_url,
                    previous_hash=str(previous_hash) if previous_hash is not None else None,
                    new_hash=semantic_hash,
                    is_auto_update=False,
                    had_breaking_risks=bool((prepared.current or {}).get("breaking_risks")),
                )

        async def _recover_retirement() -> None:
            """Keep the revision-bound marker if retirement cannot be verified."""
            await _rollback_locked(self._staged_sources.get(relative_path))

        retiring = False
        try:
            async with self._save_lock:
                # Recheck under the lock: an external edit may have landed
                # after the second verification unlocked.
                await _verify_active()
                # Keep the publishing marker through the confirming save
                # and a post-save hash check; retire it only after both.
                await _await_owned_task(
                    asyncio.ensure_future(
                        self._async_save_metadata_locked(
                            force=True,
                            skip_filter=True,
                            raise_errors=True,
                            candidate_overrides=candidate_overrides,
                        )
                    )
                )
                await _verify_active()
                retiring = True
                await self._async_retire_staged_source_locked(
                    relative_path,
                    candidate_overrides,
                    _verify_active,
                    _apply_candidate,
                    _recover_retirement,
                )
        except asyncio.CancelledError:
            if not retiring:
                await _await_owned_shielded(asyncio.ensure_future(_rollback_and_persist()))
            raise
        except Exception:
            if not retiring:
                await _rollback_and_persist()
            raise
        return domain

    async def async_publish_verified_blueprint_install(
        self,
        path: str,
        relative_path: str,
        source_url: str,
        expected_file_hash: str,
        *,
        prepared: PreparedBlueprintInstall | None = None,
    ) -> str:
        """Publish a deferred install's source after verifying its file."""
        real_path = os.path.realpath(path)
        semantic_hash = None
        if prepared is not None:
            if hashlib.sha256(prepared.content.encode("utf-8")).hexdigest() != expected_file_hash:
                raise FileRevisionMismatchError("Prepared blueprint does not match the install")
            semantic_hash = hash_content(
                prepared.content, source_url, expected_domain=prepared.functional_domain
            )
        async with (
            self._file_store.transaction(real_path),
            self._async_inflight_registration(real_path),
        ):
            return await self._async_publish_source_locked(
                path,
                relative_path,
                source_url,
                expected_file_hash,
                semantic_hash=semantic_hash,
                prepared=prepared,
            )

    async def async_discard_rejected_staged_source(
        self,
        path: str,
        relative_path: str,
        expected_source_url: str,
        expected_revision: int | None,
    ) -> None:
        """Discard a staged source superseded by a confirmed different source."""
        if expected_revision is None:
            return
        real_path = os.path.realpath(path)
        if self._file_revisions.get(real_path, 0) != expected_revision:
            return
        try:
            content, snapshot = await self.hass.async_add_executor_job(
                self._file_store.read_revision_snapshot, path
            )
        except (OSError, UnicodeDecodeError):
            return
        parsed = (
            self._parse_blueprint_data(path, content, relative_path, snapshot.content_hash)
            if content
            else None
        )
        current_source = parsed.get("source_url") if parsed else None
        discard_confirmed = isinstance(current_source, str) and not registry.are_same_source(
            current_source, expected_source_url
        )
        async with self._save_lock:
            if discard_confirmed:
                try:
                    observed = await self.hass.async_add_executor_job(
                        self._file_store.hash_file_if_regular, path
                    )
                except OSError:
                    return
                # Re-verify ownership under the lock: a newer install may
                # have replaced the marker while we waited.
                staged = self._staged_sources.get(relative_path)
                staged_source = staged.get("source_url") if staged else None
                still_expected = (
                    observed == snapshot.content_hash
                    and self._file_revisions.get(real_path, 0) == expected_revision
                    and isinstance(staged_source, str)
                    and registry.are_same_source(staged_source, expected_source_url)
                )
                if still_expected and parsed is not None:
                    self._staged_sources.pop(relative_path, None)
                    if path in self.data:
                        self.data[path].update(
                            {
                                **parsed,
                                "relative_path": relative_path,
                                "etag": None,
                                "last_modified": None,
                                "remote_hash": None,
                                "remote_content": None,
                                "invalid_remote_hash": None,
                                "_cached_git_diff": None,
                                "last_error": None,
                                "updatable": False,
                            }
                        )
                    persisted = self._persisted_metadata.get(relative_path, {})
                    for field_name in (
                        "source_url",
                        "etag",
                        "last_modified",
                        "remote_hash",
                        "local_file_hash",
                    ):
                        persisted.pop(field_name, None)
                    if not self._has_meaningful_metadata(persisted):
                        self._persisted_metadata.pop(relative_path, None)
            try:
                await self._async_save_metadata_locked(
                    force=True, skip_filter=True, raise_errors=True
                )
            except Exception:
                _LOGGER.exception("Failed to discard rejected staged source for %s", path)
            self.async_set_updated_data(self.data)

    def _prepare_blueprint_install(
        self,
        path: str,
        remote_content: str,
        remote_hash: str | None,
        source_url: str | None,
        prefer_source_url: bool = False,
    ) -> PreparedBlueprintInstall:
        """Validate and normalize one blueprint installation."""
        real_path = os.path.realpath(path)
        self._validate_blueprint_install_request(path, real_path, remote_content)
        parsed = self._parse_blueprint_install_content(path, remote_content)
        functional_domain = self._get_functional_domain(
            path,
            content=remote_content if parsed else None,
            parsed_data=parsed,
        )
        blueprint_block = get_blueprint_block(path, parsed_data=parsed) if parsed else None
        metadata = self._resolve_blueprint_metadata(
            path,
            blueprint_block,
            real_path,
            source_url=source_url,
            prefer_source_url=prefer_source_url,
        )
        final_source_url_val = metadata.get("source_url")
        final_source_url = (
            str(final_source_url_val).strip()
            if isinstance(final_source_url_val, str) and final_source_url_val.strip()
            else None
        )
        if final_source_url:
            content = ensure_source_url(
                remote_content,
                final_source_url,
                expected_domain=functional_domain,
                core_parity=True,
            )
            serialized_source = self._parse_blueprint_data(path, content, "")
            declared_source = serialized_source.get("source_url") if serialized_source else None
            if not isinstance(declared_source, str) or not registry.are_same_source(
                declared_source, final_source_url
            ):
                raise HomeAssistantError(
                    "Serialized blueprint does not declare the resolved source URL"
                )
        else:
            content = normalize_content(remote_content)
        expected_hash = hash_content(
            content,
            final_source_url,
            expected_domain=functional_domain,
        )
        if remote_hash is not None and remote_hash != expected_hash:
            raise HomeAssistantError("Remote hash does not match validated install content")

        current_val = metadata.get("current")
        current_dict: dict[str, object] | None = (
            {str(k): v for k, v in current_val.items()} if isinstance(current_val, dict) else None
        )
        name_val = metadata.get("name")
        name_str = str(name_val) if name_val is not None else ""
        rel_val = metadata.get("relative_path")
        rel_str = str(rel_val) if rel_val is not None else ""

        return PreparedBlueprintInstall(
            real_path=real_path,
            parsed=parsed,
            blueprint_block=blueprint_block,
            functional_domain=functional_domain,
            current=current_dict,
            name=name_str,
            source_url=final_source_url,
            relative_path=rel_str,
            content=content,
        )

    def _validate_blueprint_install_request(
        self,
        path: str,
        real_path: str,
        remote_content: str,
    ) -> None:
        """Reject unsafe paths and empty blueprint content."""
        if not self._is_safe_path(real_path):
            _LOGGER.error("Security violation: Attempted to install to unsafe path: %s", real_path)
            raise HomeAssistantError(
                "Security violation: Attempted to install to an unsafe location"
            )
        if not remote_content:
            _LOGGER.error("Cannot install blueprint at %s: content is empty or None", path)
            raise HomeAssistantError("Blueprint content is missing or empty")

    @staticmethod
    def _parse_blueprint_install_content(
        path: str,
        remote_content: str,
    ) -> dict[str, object] | None:
        """Parse install content, retaining the existing permissive fallback."""
        try:
            parsed = yaml_util.parse_yaml(remote_content)
        except HomeAssistantError as err:
            _LOGGER.warning("Failed to parse blueprint at %s", path)
            _LOGGER.debug("Blueprint YAML parse error at %s: %s", path, err, exc_info=err)
            return None
        return parsed if isinstance(parsed, dict) else None

    @staticmethod
    def _warn_if_blueprint_domain_mismatches(
        path: str,
        parsed: dict[str, object] | None,
        functional_domain: str,
    ) -> None:
        """Warn when YAML metadata conflicts with the path-derived domain."""
        blueprint_meta = parsed.get("blueprint") if parsed else None
        declared_domain_raw = (
            blueprint_meta.get("domain") if isinstance(blueprint_meta, dict) else None
        )
        declared_domain = (
            declared_domain_raw.strip().lower() if isinstance(declared_domain_raw, str) else None
        )
        if declared_domain and declared_domain != functional_domain:
            _LOGGER.warning(
                "Blueprint at %s has declared domain '%s' that does "
                "not match functional domain '%s'; falling back to "
                "functional domain",
                path,
                declared_domain,
                functional_domain,
            )

    @staticmethod
    def _build_installed_blueprint_metadata(
        prepared: PreparedBlueprintInstall,
        file_result: FileTransactionResult,
        etag: str | None,
        last_modified: str | None,
    ) -> dict[str, object]:
        """Build the synchronized coordinator state for an installation."""
        current = prepared.current or {}
        current_source = current.get("source_url")
        # Validators describe one source only; reuse solely on equivalence.
        same_source = (
            isinstance(current_source, str)
            and isinstance(prepared.source_url, str)
            and registry.are_same_source(current_source, prepared.source_url)
        )
        final_etag = etag if etag is not None else (current.get("etag") if same_source else None)
        final_last_modified = (
            last_modified
            if last_modified is not None
            else (current.get("last_modified") if same_source else None)
        )
        semantic_hash = (
            hash_content(prepared.content, prepared.source_url)
            if prepared.source_url
            else file_result.content_hash
        )
        return {
            "name": prepared.name,
            "domain": prepared.functional_domain,
            "source_url": prepared.source_url,
            "relative_path": prepared.relative_path,
            "updatable": False,
            "local_hash": semantic_hash,
            "local_file_hash": file_result.content_hash,
            "remote_hash": semantic_hash,
            "last_error": None,
            "auto_update_last_error": None,
            "remote_content": None,
            "invalid_remote_hash": None,
            "breaking_risks": [],
            "update_blocking_reason": None,
            "etag": final_etag,
            "last_modified": final_last_modified,
            "backups_count": file_result.backups_count,
            "_cached_git_diff": None,
        }

    async def _async_store_installed_blueprint_metadata(
        self,
        path: str,
        blueprint_block: dict[str, object] | None,
        metadata: dict[str, object],
        persist: bool = True,
        expected_active_hash: str | None = None,
        active_path: str | None = None,
        on_published: Callable[[], None] | None = None,
    ) -> None:
        """Record pending reload, update rows, and confirm the metadata write."""
        domain_value = metadata.get("domain")
        domain = domain_value if isinstance(domain_value, str) else ""
        relative_value = metadata.get("relative_path")
        relative_path = relative_value if isinstance(relative_value, str) else ""
        candidate = {
            name: metadata.get(name)
            for name in ("source_url", "local_file_hash", "remote_hash", "etag", "last_modified")
        }

        async def _verify_active_unchanged() -> None:
            """Rehash the active file; raise when it no longer matches."""
            if active_path is None or expected_active_hash is None:
                return
            try:
                current_hash = await self.hass.async_add_executor_job(
                    self._file_store.hash_file_if_regular, active_path
                )
            except FileRevisionMismatchError as err:
                raise HomeAssistantError(
                    "Blueprint file changed while finalizing the install"
                ) from err
            if current_hash != expected_active_hash:
                raise HomeAssistantError("Blueprint file changed while finalizing the install")

        def _apply_candidate() -> None:
            """Publish the detached candidate to the live and persisted rows."""
            if path in self.data:
                self.data[path].update(metadata)
            elif blueprint_block:
                self.data[path] = metadata
            if relative_path:
                entry = self._persisted_metadata.setdefault(relative_path, {})
                for field_name, value in candidate.items():
                    if value is not None:
                        entry[field_name] = value
                    else:
                        entry.pop(field_name, None)
            self._mark_pending_reload_state()
            self.async_set_updated_data(self.data)
            if on_published is not None:
                on_published()

        async with self._save_lock:
            await _verify_active_unchanged()
            if path not in self.data and not blueprint_block:
                return
            if domain:
                self._record_pending_reload_locked(domain, relative_path or None)
            self._mark_pending_reload_state()
            if not persist:
                _apply_candidate()
            else:
                await self._async_save_file_candidate_locked(
                    relative_path,
                    candidate,
                    _verify_active_unchanged,
                    _apply_candidate,
                )

    async def _async_save_file_candidate_locked(
        self,
        relative_path: str | None,
        candidate: dict[str, object],
        verify_active: Callable[[], Awaitable[None]],
        apply_candidate: Callable[[], None],
    ) -> None:
        """Save a detached file candidate with restart recovery until verified."""
        previous = dict(self._persisted_metadata.get(relative_path or "", {}))
        intent: dict[str, object] | None = None
        if relative_path and isinstance(candidate.get("local_file_hash"), str):
            intent = {
                "finalize_on_match": True,
                **self._staged_sources.get(relative_path, {}),
                "local_file_hash": candidate["local_file_hash"],
            }
            source = candidate.get(
                "source_url", intent.get("source_url", previous.get("source_url"))
            )
            if isinstance(source, str):
                intent["source_url"] = source
            marker = {**intent, "publishing": True}
            for name in ("source_url", "local_file_hash"):
                if isinstance(previous.get(name), str):
                    marker[f"previous_{name}"] = previous[name]
                else:
                    marker.pop(f"previous_{name}", None)
            self._staged_sources[relative_path] = marker

        async def _restore_candidate(marker: dict[str, object]) -> None:
            """Restore the prior association and keep a revision-bound marker."""
            if not relative_path:
                return
            self._staged_sources[relative_path] = marker
            self._persisted_metadata[relative_path] = previous
            try:
                await self._async_save_metadata_locked(
                    force=True,
                    skip_filter=True,
                    raise_errors=True,
                    candidate_overrides={
                        relative_path: {name: previous.get(name) for name in candidate}
                    },
                )
            except Exception:
                _LOGGER.exception("Could not save prior metadata for %s", relative_path)

        try:
            await _await_owned_task(
                asyncio.ensure_future(
                    self._async_save_metadata_locked(
                        force=True,
                        skip_filter=True,
                        raise_errors=True,
                        candidate_overrides={relative_path: candidate} if relative_path else None,
                    )
                )
            )
            await verify_active()
        except BaseException:
            if intent is not None:
                await _await_owned_shielded(asyncio.ensure_future(_restore_candidate(intent)))
            raise
        if relative_path and intent is not None:
            publishing_marker = self._staged_sources[relative_path]
            await self._async_retire_staged_source_locked(
                relative_path,
                {relative_path: candidate},
                verify_active,
                apply_candidate,
                lambda: _restore_candidate(publishing_marker),
            )
        else:
            apply_candidate()

    @staticmethod
    def _invalidate_sealed_row(row: dict[str, object], source: object) -> None:
        """Keep the sealed association without advertising a superseded revision."""
        row["source_url"] = source
        row["updatable"] = False
        for name in (
            "local_hash",
            "local_file_hash",
            "remote_hash",
            "invalid_remote_hash",
            "remote_content",
            "etag",
            "last_modified",
            "_cached_git_diff",
        ):
            row.pop(name, None)

    async def _async_retire_staged_source_locked(
        self,
        relative_path: str,
        candidate_overrides: dict[str, dict[str, object]],
        verify_active: Callable[[], Awaitable[None]],
        apply_candidate: Callable[[], None],
        recover: Callable[[], Awaitable[None]],
    ) -> None:
        """Settle retirement, verification and publication as one owned operation."""

        async def _retire() -> None:
            """Complete the confirmed transition or compensate an uncertain write."""
            try:
                await self._async_save_metadata_locked(
                    force=True,
                    skip_filter=True,
                    raise_errors=True,
                    candidate_overrides=candidate_overrides,
                    excluded_staged_path=relative_path,
                )
                await verify_active()
                # This seal commits the source decision. Once recovery evidence
                # is gone, edits must be treated as post-publication changes.
                await self._async_save_metadata_locked(
                    force=True,
                    skip_filter=True,
                    raise_errors=True,
                    candidate_overrides=candidate_overrides,
                    excluded_staged_path=relative_path,
                    retirement_complete=True,
                )
            except Exception:
                await recover()
                raise
            self._staged_sources.pop(relative_path, None)
            # The seal commits the source, but an edit during that write
            # invalidates the revision we are about to announce.
            try:
                await verify_active()
            except (HomeAssistantError, OSError):
                # Ordinary saves merge the live row over persisted metadata.
                # Keep the sealed association without advertising stale hashes.
                for row in self.data.values():
                    if row.get("relative_path") == relative_path:
                        self._invalidate_sealed_row(
                            row, candidate_overrides[relative_path].get("source_url")
                        )
                self.async_update_listeners()
                raise
            apply_candidate()

        await _await_owned_task(asyncio.ensure_future(_retire()))

    async def _async_finalize_blueprint_install(
        self,
        path: str,
        prepared: PreparedBlueprintInstall,
        file_result: FileTransactionResult,
        etag: str | None = None,
        last_modified: str | None = None,
        is_auto_update: bool = False,
    ) -> None:
        """Confirm installed state durably, then announce it.

        Reload dispatch is the caller's job (outside the file transaction).
        """
        self._warn_if_blueprint_domain_mismatches(
            path,
            prepared.parsed,
            prepared.functional_domain,
        )
        current = prepared.current
        prev_hash_val = current.get("local_hash") if current else None
        previous_hash = str(prev_hash_val) if prev_hash_val is not None else None
        had_breaking_risks = bool(current.get("breaking_risks")) if current else False
        metadata = self._build_installed_blueprint_metadata(
            prepared,
            file_result,
            etag,
            last_modified,
        )
        # Recheck the active bytes before announcing this revision: an
        # external edit after the worker verified must not be confirmed.
        # A hash read racing that edit raises a revision mismatch; report
        # it like the digest comparison below so callers see the
        # HomeAssistantError finalization contract either way.
        try:
            active_hash = await self.hass.async_add_executor_job(
                self._file_store.hash_file_if_regular, prepared.real_path
            )
        except FileRevisionMismatchError as err:
            raise HomeAssistantError(
                "Blueprint file changed before install finalization completed"
            ) from err
        if active_hash != file_result.content_hash:
            raise HomeAssistantError("Blueprint file changed before install finalization completed")

        def _announce_install() -> None:
            """Announce publication even if the caller cancelled during retirement."""
            self._fire_update_event(
                blueprint_name=prepared.name,
                domain=prepared.functional_domain,
                relative_path=prepared.relative_path,
                source_url=prepared.source_url,
                previous_hash=previous_hash,
                new_hash=str(metadata["local_hash"]),
                is_auto_update=is_auto_update,
                had_breaking_risks=had_breaking_risks,
            )
            _LOGGER.info("Blueprint at %s updated successfully", prepared.real_path)

        await self._async_store_installed_blueprint_metadata(
            path,
            prepared.blueprint_block,
            metadata,
            persist=True,
            expected_active_hash=file_result.content_hash,
            active_path=prepared.real_path,
            on_published=_announce_install,
        )
        try:
            await self.hass.async_add_executor_job(
                self._file_store.discard_commit_receipt, prepared.real_path
            )
        except OSError:
            _LOGGER.warning(
                "Could not discard commit receipt for %s", prepared.real_path, exc_info=True
            )

    def _resolve_blueprint_metadata(
        self,
        path: str,
        bp_block: dict[str, object] | None,
        real_path: str,
        source_url: str | None = None,
        prefer_source_url: bool = False,
    ) -> dict[str, object]:
        """Resolve blueprint metadata merging new content with cached data.

        This method merges newly parsed content with existing cache. It:
        1. Resolves the blueprint name, preferring the new content.
        2. Resolves ``source_url`` by precedence: by default the current
           row's source wins over the supplied ``source_url`` argument,
           which wins over the declared blueprint source; with
           ``prefer_source_url=True`` the supplied argument wins instead.
        3. Resolves the relative path based on the actual file location.
        """
        current = self.data.get(path) if self.data else None

        name = (
            (bp_block.get("name") if bp_block else None)
            or (current.get("name") if current else None)
            or "Unknown"
        )

        current_source_url = current.get("source_url") if current else None
        raw_source_url = (
            (source_url or current_source_url or (bp_block.get("source_url") if bp_block else None))
            if prefer_source_url
            else (
                current_source_url
                or source_url
                or (bp_block.get("source_url") if bp_block else None)
            )
        )

        if isinstance(raw_source_url, str):
            final_source_url = raw_source_url
        elif raw_source_url is None:
            final_source_url = None
        else:
            _LOGGER.warning(
                "Blueprint metadata for %s contains non-string source_url (%r); ignoring it",
                path,
                raw_source_url,
            )
            final_source_url = None

        relative_path = get_blueprint_relative_path(self.hass, real_path) or (
            str(current.get("relative_path")) if (current and current.get("relative_path")) else ""
        )

        current_dict: dict[str, object] | None = (
            {str(k): v for k, v in current.items()} if isinstance(current, Mapping) else None
        )

        return {
            "name": str(name),
            "source_url": final_source_url,
            "relative_path": relative_path,
            "current": current_dict,
        }

    def _fire_update_event(
        self,
        blueprint_name: str,
        domain: str,
        relative_path: str,
        new_hash: str,
        is_auto_update: bool,
        had_breaking_risks: bool,
        source_url: str | None = None,
        previous_hash: str | None = None,
    ) -> None:
        """Fire a standardized update event for external consumers."""
        payload: BlueprintUpdateEventPayload = {
            "blueprint_name": blueprint_name,
            "domain": domain,
            "relative_path": relative_path,
            "source_url": source_url,
            "previous_hash": previous_hash,
            "new_hash": new_hash,
            "is_auto_update": is_auto_update,
            "had_breaking_risks": had_breaking_risks,
        }
        self.hass.bus.async_fire(EVENT_BLUEPRINTS_UPDATER_UPDATED, payload)

    async def _is_safe_url(self, url: str) -> bool:
        """Check if the URL is safe (not an internal network address).

        Args:
            url: The URL to validate.

        Returns:
            True if the URL points to a safe public hostname.

        """
        try:
            httpx.URL(url)
            parsed = urlparse(url)
            raw_hostname = parsed.hostname
        except (ValueError, httpx.InvalidURL):
            return False
        if parsed.scheme.lower() != "https":
            return False
        if not raw_hostname:
            return False

        hostname = normalize_hostname(raw_hostname)
        if hostname is None or is_special_use_hostname(hostname):
            return False

        if hostname in self._safe_hostname_cache:
            return self._safe_hostname_cache[hostname]

        async with self._safe_hostname_lock:
            if hostname in self._safe_hostname_cache:
                return self._safe_hostname_cache[hostname]

            result = await self._perform_safe_hostname_check(hostname)
            if len(self._safe_hostname_cache) < self._max_hostname_cache_size:
                self._safe_hostname_cache[hostname] = result
            return result

    async def _perform_safe_hostname_check(self, hostname: str) -> bool:
        """Perform the actual DNS lookup and safety validation.

        Args:
            hostname: The hostname or IP to check.

        Returns:
            True if the destination is a safe public IP.

        """
        return bool(await async_resolve_public_addresses(self.hass, hostname, 443))

    def _is_safe_path(self, path: str) -> bool:
        """Check if the path is within the blueprints' directory.

        Args:
            path: Filesystem path to validate.

        Returns:
            True if the path is safely contained within blueprints folder.

        """
        blueprint_path = self.hass.config.path(BLUEPRINTS_DATA_DIR)
        try:
            real_path = os.path.realpath(path)
            real_blueprints = os.path.realpath(blueprint_path)
            return os.path.commonpath([real_path, real_blueprints]) == real_blueprints
        except (ValueError, OSError):
            return False

    async def async_restore_blueprint(self, path: str, version: int = 1) -> dict[str, object]:
        """Serialize and restore a validated backup as one per-path transaction."""
        real_path = os.path.realpath(path)
        async with self._file_store.transaction(real_path):
            result = await self._async_restore_blueprint_locked(path, version)
        if (
            result.get("success")
            or result.get("finalization_pending")
            or result.get("verification_pending")
        ):
            domain = normalize_domain(self._get_functional_domain(path)) or ""

            async def _reload_and_refresh() -> None:
                """Reload the restored domain and refresh outside the transaction."""
                if domain and not result.get("verification_pending"):
                    await self.async_reconcile_reload_services([domain])
                try:
                    await self.async_request_refresh()
                except Exception:
                    _LOGGER.exception(
                        "Blueprint restore committed, but the immediate refresh failed"
                    )

            reload_task = self.hass.async_create_background_task(
                _reload_and_refresh(), name=f"{DOMAIN}_restore_reload"
            )
            await asyncio.shield(reload_task)
        return result

    async def _async_restore_blueprint_locked(
        self, path: str, version: int = 1
    ) -> dict[str, object]:
        """Restore a blueprint from a numbered backup file.

        The current blueprint is preserved as a new backup before the
        restore, making the operation reversible.

        Args:
            path: Local path of the blueprint file to restore.
            version: Which backup version to restore (1 = newest).

        Returns:
            A dictionary with 'success' (bool) and 'translation_key' (str).

        """
        real_path = os.path.realpath(path)
        max_backups = get_max_backups(self.config_entry)
        if validation_result := self._validate_blueprint_restore_request(
            real_path,
            version,
            max_backups,
        ):
            return validation_result

        # Mark in flight before intent recording.
        async with self._reload_dispatch_lock:
            self._inflight_counts[real_path] = self._inflight_counts.get(real_path, 0) + 1
        try:
            self._begin_scan_mutation(real_path)
            intent_relative = get_blueprint_relative_path(self.hass, real_path)
            marker = self._staged_sources.get(intent_relative or "", {})
            rotated = await _await_owned_task(
                asyncio.ensure_future(
                    self.hass.async_add_executor_job(
                        BlueprintFileStore.recover_before_restore, real_path
                    )
                )
            )
            if rotated or marker.get("restore_pending") is True:
                # A pending intent alone does not prove the numbered slots changed.
                key = "previous_restore_recovered" if rotated else "restore_verification_pending"
                return {
                    **self._blueprint_restore_result(False, key),
                    "finalization_pending": True,
                }
            prepared = await self._async_prepare_blueprint_restore(
                path,
                real_path,
                version,
            )
            if prepared is None:
                return self._blueprint_restore_result(False, "missing_backup")

            # Persist intent pre-worker for crash recovery.
            intent_domain = normalize_domain(prepared.domain) or prepared.domain
            intent_recorded = False
            previous_staged: dict[str, object] | None = None
            attempt_generation: int | None = None

            async def _discard_restore_intent() -> None:
                """Restore pre-attempt staged/pending state after a failed restore."""
                if not intent_recorded or not intent_relative:
                    return
                async with self._save_lock:
                    changed = False
                    current = self._staged_sources.get(intent_relative)
                    if (
                        current is not None
                        and current.get("finalize_on_match") is True
                        and current.get("local_file_hash")
                        == hashlib.sha256(prepared.content.encode("utf-8")).hexdigest()
                    ):
                        if previous_staged is None:
                            self._staged_sources.pop(intent_relative, None)
                        else:
                            self._staged_sources[intent_relative] = previous_staged
                        changed = True
                    if attempt_generation is not None:
                        changed |= self._discard_reload_attempt_locked(
                            intent_domain, intent_relative, attempt_generation
                        )
                    if not changed:
                        return
                    try:
                        await self._async_save_metadata_locked(
                            force=True, skip_filter=True, raise_errors=True
                        )
                    except Exception:
                        _LOGGER.exception(
                            "Failed to persist restore intent discard for %s", intent_relative
                        )

            try:
                async with self._save_lock:
                    if intent_relative:
                        previous_staged = copy.deepcopy(self._staged_sources.get(intent_relative))
                        intent_entry: dict[str, object] = {
                            "restore_pending": True,
                            "local_file_hash": hashlib.sha256(
                                prepared.content.encode("utf-8")
                            ).hexdigest(),
                            "finalize_on_match": True,
                        }
                        if isinstance(prepared.tracked_source_url, str):
                            intent_entry["source_url"] = prepared.tracked_source_url
                        self._staged_sources[intent_relative] = intent_entry
                        intent_recorded = True
                    self._record_pending_reload_locked(
                        intent_domain, intent_relative, provisional=True
                    )
                    attempt_generation = self._pending_reloads[intent_domain].generation
                    self._mark_pending_reload_state()
                    await _await_owned_task(
                        asyncio.ensure_future(
                            self._async_save_metadata_locked(
                                force=True, skip_filter=True, raise_errors=True
                            )
                        )
                    )
            except asyncio.CancelledError:
                await _await_owned_shielded(asyncio.ensure_future(_discard_restore_intent()))
                raise
            except Exception as err:
                await _discard_restore_intent()
                return self._blueprint_restore_result(False, "system_error", error=str(err))

            self._begin_scan_mutation(real_path)
            restore_task = asyncio.ensure_future(
                self.hass.async_add_executor_job(
                    BlueprintUpdateCoordinator._execute_restore_file,
                    real_path,
                    version,
                    max_backups,
                    prepared.content,
                    prepared.precondition,
                )
            )
            try:
                success, message, new_backups_count = await asyncio.shield(restore_task)
            except asyncio.CancelledError:
                # Settle the executor inside this transaction before
                # propagating: releasing the path lock under a running
                # restore worker would let another install recover its
                # live claim as an orphan.
                current_task = asyncio.current_task()
                if current_task is not None:
                    current_task.uncancel()
                settled: tuple[bool, str, int] | None = None
                try:
                    settled = await _await_owned_shielded(restore_task)
                except Exception:
                    settled = None
                if settled is not None and (
                    settled[0] or settled[1] == _RESTORE_COMMITTED_UNVERIFIED
                ):
                    self._bump_file_revision(real_path)
                    restored_rel = get_blueprint_relative_path(self.hass, real_path)
                    restore_domain = normalize_domain(prepared.domain) or prepared.domain
                    if settled[0]:
                        await _await_owned_shielded(
                            asyncio.ensure_future(
                                self.async_record_pending_reload(restore_domain, restored_rel)
                            )
                        )
                    else:
                        await _await_owned_shielded(
                            asyncio.ensure_future(
                                self._async_record_restore_unverified(
                                    prepared, restored_rel, restore_domain
                                )
                            )
                        )
                elif settled is not None and settled[1] == _RESTORE_ROLLBACK_INCOMPLETE:
                    pass  # Keep intent: preserved claim remains recoverable.
                else:
                    await _await_owned_shielded(asyncio.ensure_future(_discard_restore_intent()))
                raise
            if not success:
                _LOGGER.error(
                    "Failed to restore blueprint at %s: %s",
                    real_path,
                    message,
                )
                if message == _RESTORE_COMMITTED_UNVERIFIED:
                    self._bump_file_revision(real_path)
                    restored_rel = get_blueprint_relative_path(self.hass, real_path)
                    await self._async_record_restore_unverified(
                        prepared,
                        restored_rel,
                        normalize_domain(prepared.domain) or prepared.domain,
                    )
                    return {
                        **self._blueprint_restore_result(False, "restore_verification_pending"),
                        "verification_pending": True,
                    }
                if message == _RESTORE_REVISION_MISMATCH:
                    await _discard_restore_intent()
                    return self._blueprint_restore_result(
                        False,
                        "system_error",
                        error=_LOCAL_REVISION_MISMATCH_ERROR,
                    )
                if message == _RESTORE_ROLLBACK_INCOMPLETE:
                    # Keep intent + pending reload: the preserved claim is
                    # the recovery source; a retry recovers it first.
                    return self._blueprint_restore_result(
                        False,
                        "system_error",
                        error=(
                            "Blueprint restore rollback was incomplete; "
                            "the claimed revision is preserved for recovery"
                        ),
                    )
                await _discard_restore_intent()
                error = "Filesystem error during restoration" if message == "system_error" else None
                return self._blueprint_restore_result(False, message, error=error)

            self._bump_file_revision(real_path)
            try:
                await self._async_finalize_blueprint_restore(path, prepared, new_backups_count)
            except (HomeAssistantError, OSError):
                # The worker already rotated the backups. The staged digest
                # lets the next scan retry publication without restoring again.
                _LOGGER.exception("Restore committed; finalization pending for %s", real_path)
                return {
                    **self._blueprint_restore_result(True, "restore_finalization_pending"),
                    "finalization_pending": True,
                }
            return self._blueprint_restore_result(True, message)
        except BlueprintRestoreValidationError as err:
            _LOGGER.warning(
                "Rejected invalid backup for %s: %s",
                real_path,
                err.result_translation_key,
            )
            return self._blueprint_restore_result(
                False,
                err.result_translation_key,
                **err.translation_kwargs,
            )
        except FileRevisionMismatchError as err:
            _LOGGER.warning("Rejected stale blueprint restore at %s: %s", real_path, err)
            return self._blueprint_restore_result(
                False,
                "system_error",
                error=_LOCAL_REVISION_MISMATCH_ERROR,
            )
        except Exception as err:
            _LOGGER.exception("Failed to restore blueprint at %s", real_path)
            return self._blueprint_restore_result(False, "system_error", error=str(err))
        finally:
            remaining = self._inflight_counts.get(real_path, 0) - 1
            if remaining > 0:
                self._inflight_counts[real_path] = remaining
            else:
                self._inflight_counts.pop(real_path, None)

    @staticmethod
    def _blueprint_restore_result(
        success: bool,
        translation_key: str,
        error: str | None = None,
        **translation_kwargs: str,
    ) -> dict[str, object]:
        """Build the translated service result for a restore attempt."""
        if error is not None:
            translation_kwargs["error"] = error
        return {
            "success": success,
            "translation_key": translation_key,
            "translation_kwargs": translation_kwargs,
        }

    def _validate_blueprint_restore_request(
        self,
        real_path: str,
        version: int,
        max_backups: int,
    ) -> dict[str, object] | None:
        """Return an error result for an unsafe or invalid restore request."""
        if not self._is_safe_path(real_path):
            _LOGGER.error("Security violation: Attempted to restore unsafe path: %s", real_path)
            return self._blueprint_restore_result(
                False,
                "system_error",
                error="Security violation: Attempted to restore unsafe path",
            )
        if version < 1 or version > max_backups:
            _LOGGER.error(
                "Invalid backup version %s requested for %s (current limit: %s)",
                version,
                real_path,
                max_backups,
            )
            return self._blueprint_restore_result(
                False,
                "invalid_version",
                version=str(version),
                max_backups=str(max_backups),
            )
        return None

    async def _async_prepare_blueprint_restore(
        self,
        path: str,
        real_path: str,
        version: int,
    ) -> PreparedBlueprintRestore | None:
        """Read and validate a backup before allowing filesystem mutation."""
        precondition = await self.hass.async_add_executor_job(
            self._file_store.capture_precondition,
            real_path,
        )
        try:
            backup_content = await self.hass.async_add_executor_job(
                self._file_store.read_backup,
                real_path,
                version,
            )
        except FileNotFoundError:
            _LOGGER.error(
                "Backup version %s requested for %s does not exist on disk",
                version,
                real_path,
            )
            return None

        parsed_backup = self._parse_blueprint_backup(backup_content)
        domain = self._get_functional_domain(real_path)
        source_info = self.data.get(path) or self.data.get(real_path) or {}
        tracked_source_url = source_info.get("source_url")
        parsed_dict: dict[str, object] | None = (
            {str(k): v for k, v in parsed_backup.items()}
            if isinstance(parsed_backup, dict)
            else None
        )
        bp_block = (
            get_blueprint_block(
                real_path,
                parsed_data=parsed_dict,
            )
            if parsed_dict
            else None
        )
        backup_source_url = bp_block.get("source_url") if bp_block else None
        if tracked_source_url and backup_source_url != tracked_source_url:
            raise BlueprintRestoreValidationError(
                "blueprint_validation_error",
                error="Backup source URL does not match the tracked blueprint",
            )

        src_url = tracked_source_url or backup_source_url or real_path
        src_url_str = str(src_url) if src_url else real_path
        bp_dict: dict[str, object] = (
            {str(k): v for k, v in parsed_backup.items()} if isinstance(parsed_backup, dict) else {}
        )
        validation_error = await self._async_validate_blueprint_with_fresh_fallback(
            bp_dict,
            src_url_str,
            domain,
        )

        if validation_error:
            error_parts = split_error_message(validation_error)
            raise BlueprintRestoreValidationError(
                "blueprint_validation_error",
                error=(error_parts[1] if error_parts else validation_error.replace("_", " ")),
            )

        func_domain = normalize_domain(domain)
        if func_domain is not None and isinstance(bp_dict, dict):
            try:
                schema = get_blueprint_schema(domain)
                bp = Blueprint(bp_dict, expected_domain=domain, schema=schema)
                await self._async_validate_baseline_candidate(bp_dict, bp, real_path, func_domain)
            except (HomeAssistantError, vol.Invalid) as err:
                raise BlueprintRestoreValidationError(
                    "blueprint_validation_error",
                    error=sanitize_error_detail(str(err)),
                ) from err

        return PreparedBlueprintRestore(
            real_path=real_path,
            content=backup_content,
            domain=domain,
            tracked_source_url=tracked_source_url,
            precondition=precondition,
        )

    @staticmethod
    def _parse_blueprint_backup(backup_content: str) -> object:
        """Parse backup YAML and present a sanitized validation error."""
        try:
            return yaml_util.parse_yaml(backup_content)
        except HomeAssistantError as err:
            _LOGGER.warning(
                "Backup content is not valid YAML: %s",
                sanitize_error_detail(str(err)),
            )
            raise BlueprintRestoreValidationError("invalid_yaml") from err

    async def _async_finalize_blueprint_restore(
        self,
        path: str,
        prepared: PreparedBlueprintRestore,
        new_backups_count: int,
    ) -> None:
        """Synchronize restored state and confirm it durably (no reload here)."""
        relative_path = get_blueprint_relative_path(self.hass, prepared.real_path)
        restored_hash = hash_content(
            prepared.content,
            (prepared.tracked_source_url if isinstance(prepared.tracked_source_url, str) else None),
        )
        restored_file_hash = hashlib.sha256(prepared.content.encode("utf-8")).hexdigest()
        # Recheck the active bytes before announcing this revision.
        active_hash = await self.hass.async_add_executor_job(
            self._file_store.hash_file_if_regular, prepared.real_path
        )
        if active_hash != restored_file_hash:
            raise HomeAssistantError("Blueprint file changed before restore finalization completed")
        data_path = path if path in self.data else prepared.real_path

        async def _verify_active_unchanged() -> None:
            """Rehash the active file; raise when it no longer matches."""
            current_hash = await self.hass.async_add_executor_job(
                self._file_store.hash_file_if_regular, prepared.real_path
            )
            if current_hash != restored_file_hash:
                raise HomeAssistantError("Blueprint file changed while finalizing the restore")

        def _apply_candidate() -> None:
            """Publish the detached restore candidate to the live rows."""
            if relative_path:
                entry = self._persisted_metadata.setdefault(relative_path, {})
                entry.pop("etag", None)
                entry.pop("remote_hash", None)
                entry.pop("last_modified", None)
                entry["local_file_hash"] = restored_file_hash
            if data_path in self.data:
                self.data[data_path].update(
                    {
                        "etag": None,
                        "last_modified": None,
                        "local_hash": restored_hash,
                        "local_file_hash": restored_file_hash,
                        "remote_hash": None,
                        "remote_content": None,
                        "updatable": False,
                        "backups_count": new_backups_count,
                        "_cached_git_diff": None,
                    }
                )
            self._mark_pending_reload_state()
            self.async_set_updated_data(self.data)

        async with self._save_lock:
            await _verify_active_unchanged()
            self._record_pending_reload_locked(
                normalize_domain(prepared.domain) or prepared.domain,
                relative_path,
            )
            self._mark_pending_reload_state()
            await self._async_save_file_candidate_locked(
                relative_path,
                {
                    "source_url": prepared.tracked_source_url,
                    "etag": None,
                    "remote_hash": None,
                    "last_modified": None,
                    "local_file_hash": restored_file_hash,
                },
                _verify_active_unchanged,
                _apply_candidate,
            )

    def get_cached_git_diff(
        self, path: str, local_hash: str | None, remote_hash: str | None
    ) -> GitDiffResult | None:
        """Get cached git diff.

        Returns:
            GitDiffResult if cached, else None.
        """
        info = self.data.get(path, {})
        cached = info.get("_cached_git_diff")
        if cached and isinstance(cached, dict):
            c_local = cached.get("local")
            c_remote = cached.get("remote")
            c_diff = cached.get("diff")
            c_semantic = cached.get("semantic_sync", False)
            if local_hash == c_local and remote_hash == c_remote and isinstance(c_diff, str):
                c_semantic_bool = bool(c_semantic)
                return GitDiffResult(diff_text=c_diff, is_semantic_sync=c_semantic_bool)
        return None

    @staticmethod
    def _extract_inputs_schema(
        content: str,
    ) -> tuple[dict[str, dict[str, object]], str | None]:
        """Extract input schema from blueprint YAML content.

        Args:
            content: Raw YAML content of the blueprint.

        Returns:
            A dictionary mapping input names to their properties (mandatory, selector).
        """
        try:
            content_to_parse = extract_blueprint_text(content)
            try:
                data = yaml_util.parse_yaml(content_to_parse)
            except HomeAssistantError:
                data = yaml_util.parse_yaml(content)
            if (
                not isinstance(data, dict)
                or "blueprint" not in data
                or not isinstance(data["blueprint"], dict)
            ):
                return {}, None
            inputs = data["blueprint"].get("input")
            if not isinstance(inputs, dict):
                return {}, None

            schema: dict[str, dict[str, object]] = {}

            def _process_inputs(input_dict: dict[str, object], *, top_level: bool = True) -> None:
                """Flatten inputs, recursing into sections (HA 2024.6+)."""
                for key, val in input_dict.items():
                    if top_level and key in TOP_LEVEL_SELECTOR_PRESENTATION_KEYS:
                        continue
                    if isinstance(val, dict):
                        if "input" in val:
                            input_val = val.get("input")
                            if isinstance(input_val, dict) and input_val:
                                _process_inputs(
                                    {str(k): v for k, v in input_val.items()},
                                    top_level=False,
                                )
                            continue
                        sel = val.get("selector")
                        if isinstance(sel, dict) and sel:
                            selector_name = str(next(iter(sel.keys())))
                            selector_value = sel.get(selector_name)
                            try:
                                validated_selector = validate_selector(sel)
                                selector_config = (
                                    BlueprintUpdateCoordinator._normalize_selector_config(
                                        validated_selector.get(selector_name) or {}
                                    )
                                )
                            except vol.Invalid:
                                selector_config = (
                                    BlueprintUpdateCoordinator._normalize_selector_config(
                                        selector_value
                                    )
                                )
                        else:
                            selector_name = None
                            selector_config = None
                        mandatory = "default" not in val
                        schema[key] = {
                            "mandatory": mandatory,
                            "selector": selector_name,
                            "selector_config": selector_config,
                        }
                    else:
                        schema[key] = {"mandatory": True, "selector": None, "selector_config": None}

            _process_inputs({str(k): v for k, v in inputs.items()})
            return schema, None
        except HomeAssistantError as err:
            _LOGGER.warning("Failed to extract inputs schema from blueprint")
            _LOGGER.debug("Failed to extract inputs schema from blueprint: %s", err)
            return {}, str(err)

    @staticmethod
    def _normalize_selector_config(value: object, *, top_level: bool = True) -> JSONValue:
        """Return a stable selector contract without cosmetic presentation keys."""
        if isinstance(value, dict):
            return {
                str(key): BlueprintUpdateCoordinator._normalize_selector_config(
                    item,
                    top_level=False,
                )
                for key, item in sorted(value.items(), key=lambda entry: str(entry[0]))
                if not top_level or key not in TOP_LEVEL_SELECTOR_PRESENTATION_KEYS
            }
        if isinstance(value, list):
            return [
                BlueprintUpdateCoordinator._normalize_selector_config(
                    item,
                    top_level=False,
                )
                for item in value
            ]
        if value is None or isinstance(value, bool | int | float | str):
            return value
        return str(value)

    def _get_entities_configs(self, entity_ids: list[str]) -> dict[str, dict[str, object]]:
        """Get input configurations for blueprint-based entities.

        Args:
            entity_ids: List of entity IDs to fetch configs for.

        Returns:
            A dictionary mapping entity IDs to their configured input values.

        """
        configs: dict[str, dict[str, object]] = {}
        remaining_ids = set(entity_ids)

        for domain in (FunctionalDomain.AUTOMATION, FunctionalDomain.SCRIPT):
            if not remaining_ids:
                break

            domain_ids = {eid for eid in remaining_ids if eid.startswith(f"{domain}.")}
            if not domain_ids:
                continue

            remaining_ids -= domain_ids

            if domain not in self.hass.data:
                continue

            component = self.hass.data[domain]
            get_entity = getattr(component, "get_entity", None)

            if callable(get_entity):
                for entity_id in domain_ids:
                    if entity := get_entity(entity_id):
                        self._populate_config_from_entity(entity, entity_id, configs)
            else:
                entities_attr = getattr(component, "entities", [])
                entity_map = {
                    getattr(e, "entity_id", None): e
                    for e in entities_attr
                    if getattr(e, "entity_id", None)
                }
                for entity_id in domain_ids:
                    if entity := entity_map.get(entity_id):
                        self._populate_config_from_entity(entity, entity_id, configs)

        if remaining_ids:
            for platform in async_get_platforms(self.hass, FunctionalDomain.TEMPLATE):
                for entity_id, entity in platform.entities.items():
                    if entity_id in remaining_ids:
                        self._populate_config_from_entity(entity, entity_id, configs)
                        remaining_ids.remove(entity_id)
                        if not remaining_ids:
                            return configs

        return configs

    @staticmethod
    def _populate_config_from_entity(
        entity: object, entity_id: str, configs: dict[str, dict[str, object]]
    ) -> None:
        """Extract and validate blueprint configuration from a HA entity.

        Attempts to recover blueprint inputs from available entity attributes.
        Prefers the public ``raw_blueprint_inputs`` attribute used by Home
        Assistant 2026.12 and later, then falls back to the legacy private
        ``_blueprint_inputs`` and ``_raw_blueprint_inputs`` attributes used by
        older releases.

        Args:
            entity: The Home Assistant entity object.
            entity_id: The entity ID of the consumer.
            configs: Dictionary to store the extracted configurations.

        """
        candidates = (
            getattr(entity, "raw_blueprint_inputs", None),
            getattr(entity, "_blueprint_inputs", None),
            getattr(entity, "_raw_blueprint_inputs", None),
            getattr(entity, "raw_config", None),
            getattr(entity, "config", None),
        )
        for candidate in candidates:
            if isinstance(candidate, dict) and "use_blueprint" in candidate:
                configs[entity_id] = candidate
                return

    def _detect_selector_mismatches(
        self,
        old_schema: Mapping[str, Mapping[str, object]],
        new_schema: Mapping[str, Mapping[str, object]],
        configs: Mapping[str, Mapping[str, object]],
    ) -> list[StructuredRisk]:
        """Detect changes in selectors for existing inputs."""
        risks: list[StructuredRisk] = []
        for key in old_schema:
            if key in new_schema:
                old_val = old_schema[key]
                new_val = new_schema[key]
                old_props = old_val if isinstance(old_val, dict) else {}
                new_props = new_val if isinstance(new_val, dict) else {}
                old_selector = old_props.get("selector")
                new_selector = new_props.get("selector")
                old_config = old_props.get("selector_config")
                new_config = new_props.get("selector_config")
                if (old_selector != new_selector or old_config != new_config) and (
                    affected := get_affected_entities(configs, key)
                ):
                    if old_selector != new_selector:
                        risks.append(
                            {
                                "type": BlueprintRiskType.SELECTOR_MISMATCH,
                                "args": {
                                    "input": key,
                                    "old_type": str(old_selector) if old_selector else "none",
                                    "new_type": str(new_selector) if new_selector else "none",
                                    "count": len(affected),
                                },
                            }
                        )
                    else:
                        risks.append(
                            {
                                "type": BlueprintRiskType.SELECTOR_CONFIG_CHANGED,
                                "args": {
                                    "input": key,
                                    "type": str(old_selector) if old_selector else "unknown",
                                    "count": len(affected),
                                },
                            }
                        )
        return risks

    def _detect_removed_inputs(
        self,
        old_schema: Mapping[str, Mapping[str, object]],
        new_schema: Mapping[str, Mapping[str, object]],
        configs: Mapping[str, Mapping[str, object]],
    ) -> list[StructuredRisk]:
        """Detect inputs that were removed but are still used."""
        risks: list[StructuredRisk] = []
        for key in old_schema:
            if key not in new_schema and (affected := get_affected_entities(configs, key)):
                risks.append(
                    {
                        "type": BlueprintRiskType.REMOVED_INPUT,
                        "args": {"input": key, "count": len(affected)},
                    }
                )
        return risks

    def _detect_breaking_changes(
        self,
        old_content: str,
        new_content: str,
        configs: Mapping[str, Mapping[str, object]],
    ) -> list[StructuredRisk]:
        """Detect potential breaking changes between two versions of a blueprint.

        Args:
            old_content: Current local YAML content.
            new_content: Remote YAML content from update.
            configs: Precomputed map of entity_id -> input_map.

        Returns:
            A list of structured risks describing the detected changes and potential issues.

        """
        old_schema, old_error = self._extract_inputs_schema(old_content)
        if old_error:
            return [
                {
                    "type": BlueprintRiskType.VALIDATION_FAILED,
                    "args": {"error": old_error},
                }
            ]
        new_schema, new_error = self._extract_inputs_schema(new_content)
        if new_error:
            return [
                {
                    "type": BlueprintRiskType.VALIDATION_FAILED,
                    "args": {"error": new_error},
                }
            ]

        risks = []
        risks.extend(detect_new_mandatory_inputs(old_schema, new_schema))
        risks.extend(detect_missing_inputs(new_schema, configs))
        risks.extend(self._detect_selector_mismatches(old_schema, new_schema, configs))
        risks.extend(self._detect_removed_inputs(old_schema, new_schema, configs))

        return dedupe_risks(risks)

    def _get_blueprint_consumers(self, relative_path: str) -> list[str] | None:
        """Return unique entity IDs referencing this blueprint.

        Consumer discovery is resilient to non-standard or missing domain prefixes.

        """
        parts = relative_path.split("/", 1)
        domain = parts[0] if len(parts) > 1 else None
        bp_id = parts[-1] if len(parts) > 1 else relative_path
        return get_blueprint_usage_entities(self.hass, domain, bp_id)

    async def _async_validate_blueprint_consumers(
        self,
        relative_path: str,
        blueprint_content: str,
        configs: dict[str, dict[str, object]],
    ) -> list[StructuredRisk]:
        """Validate blueprint consumers, default fallbacks, and proactive baseline candidates.

        This uses Home Assistant's native input substitution and domain validators
        without publishing candidate content to the shared hub.

        In addition to validating existing consumer configurations, this method evaluates:
        - Proactive default-fallback simulation: For existing consumers that explicitly
          configure inputs with blueprint defaults, omitting those inputs is simulated to
          ensure that default fallback values pass domain schema validation.
        - Proactive baseline candidate simulation: When no consumers exist and the
          blueprint defines no mandatory inputs, a baseline candidate with empty inputs is
          validated against Home Assistant Core if the blueprint provides a self-contained
          executable structure.

        Args:
            relative_path: Relative path of the blueprint.
            blueprint_content: Raw YAML content for validation.
            configs: Current configurations of all affected entities, or empty if none exist.

        Returns:
            A list of compatibility risks or system errors if validation fails.

        """
        risks: list[StructuredRisk] = []
        try:
            blueprint_dict = yaml_util.parse_yaml(blueprint_content)
            if not isinstance(blueprint_dict, dict):
                return [
                    {
                        "type": BlueprintRiskType.VALIDATION_FAILED,
                        "args": {"error": f"{relative_path}: Not a dictionary"},
                    }
                ]

            parts = relative_path.split("/", 1)
            if len(parts) < 2:
                return [
                    {
                        "type": BlueprintRiskType.SYSTEM_ERROR,
                        "args": {
                            "error": (
                                f"Malformed blueprint path: missing domain "
                                f"folder in '{relative_path}'"
                            ),
                            "path": relative_path,
                        },
                    }
                ]
            domain = normalize_domain(parts[0])
            schema = get_blueprint_schema(domain)

            blueprint_obj = Blueprint(
                blueprint_dict, expected_domain=domain, path=relative_path, schema=schema
            )
        except HomeAssistantError as err:
            return [
                {
                    "type": BlueprintRiskType.VALIDATION_FAILED,
                    "args": {"error": sanitize_error_detail(str(err))},
                }
            ]
        except Exception as err:
            safe_error = sanitize_error_detail(str(err))
            _LOGGER.exception("Unexpected error during blueprint validation for %s", relative_path)
            return [
                {
                    "type": BlueprintRiskType.SYSTEM_ERROR,
                    "args": {"error": safe_error, "path": relative_path},
                }
            ]

        blueprint_meta = blueprint_dict.get("blueprint")
        input_meta = blueprint_meta.get("input") if isinstance(blueprint_meta, Mapping) else None
        optional_keys = extract_inputs_with_default(input_meta)

        template_error = await self._async_validate_templates_with_fresh_fallback(blueprint_dict)

        if template_error:
            path_err, err_msg = template_error
            return [
                {
                    "type": BlueprintRiskType.COMPATIBILITY,
                    "args": {
                        "entity": relative_path,
                        "error": sanitize_error_detail(
                            f"Invalid template at {path_err}: {err_msg}"
                        ),
                    },
                }
            ]

        async with self._blueprint_validate_lock:
            for entity_id, config in configs.items():
                try:
                    blueprint_inputs = BlueprintInputs(blueprint_obj, config)
                    blueprint_inputs.validate()
                    substituted_config = blueprint_inputs.async_substitute()
                    await self._async_run_domain_validator(domain, entity_id, substituted_config)
                except (HomeAssistantError, vol.Invalid) as err:
                    risks.append(
                        {
                            "type": BlueprintRiskType.COMPATIBILITY,
                            "args": {
                                "entity": entity_id,
                                "error": sanitize_error_detail(str(err)),
                            },
                        }
                    )
                    continue

                # Proactive default-fallback simulation: if the consumer explicitly configured
                # inputs that have defaults in the blueprint, verify that omitting them still passes
                # native HA Core domain schema validation.
                use_bp = config.get("use_blueprint") if isinstance(config, Mapping) else None
                if isinstance(use_bp, Mapping):
                    configured_inputs = use_bp.get("input")
                    if isinstance(configured_inputs, Mapping) and any(
                        k in optional_keys for k in configured_inputs
                    ):
                        fallback_inputs = {
                            k: v for k, v in configured_inputs.items() if k not in optional_keys
                        }
                        fallback_config = {
                            **config,
                            "use_blueprint": {
                                **use_bp,
                                "input": fallback_inputs,
                            },
                        }
                        try:
                            fallback_bp_inputs = BlueprintInputs(blueprint_obj, fallback_config)
                            fallback_bp_inputs.validate()
                            substituted_fallback = fallback_bp_inputs.async_substitute()
                            await self._async_run_domain_validator(
                                domain, entity_id, substituted_fallback
                            )
                        except (HomeAssistantError, vol.Invalid) as err:
                            risks.append(
                                {
                                    "type": BlueprintRiskType.COMPATIBILITY,
                                    "args": {
                                        "entity": entity_id,
                                        "error": sanitize_error_detail(str(err)),
                                    },
                                }
                            )

            # Proactive baseline candidate simulation: when no consumers exist,
            # if the blueprint provides self-contained executable structure,
            # validate the baseline against HA Core using minimal valid inputs.
            if not configs:
                try:
                    await self._async_validate_baseline_candidate(
                        blueprint_dict, blueprint_obj, relative_path, domain
                    )
                except (HomeAssistantError, vol.Invalid) as err:
                    risks.append(
                        {
                            "type": BlueprintRiskType.COMPATIBILITY,
                            "args": {
                                "entity": relative_path,
                                "error": sanitize_error_detail(str(err)),
                            },
                        }
                    )

        return risks

    async def _async_validate_baseline_candidate(
        self,
        blueprint_dict: dict[str, object],
        blueprint_obj: Blueprint,
        relative_path: str,
        domain: FunctionalDomain,
    ) -> None:
        """Validate blueprint baseline against Home Assistant Core using dummy inputs.

        Args:
            blueprint_dict: Parsed blueprint dictionary.
            blueprint_obj: Instantiated Blueprint object.
            relative_path: Relative path of the blueprint.
            domain: Functional domain of the blueprint.

        Raises:
            HomeAssistantError: If substituted configuration fails Core validation.
            vol.Invalid: If substituted configuration fails voluptuous schema validation.

        """
        substituted_baseline = self._derive_substituted_baseline_config(
            blueprint_dict, blueprint_obj, relative_path, domain
        )
        if substituted_baseline is None:
            return
        synthetic_values = extract_synthetic_dummy_values(
            blueprint_dict, include_empty_defaults=True
        )
        try:
            await self._async_run_domain_validator(domain, relative_path, substituted_baseline)
        except (HomeAssistantError, vol.Invalid) as err:
            if is_dummy_validation_error(err, synthetic_values, substituted_baseline):
                _LOGGER.debug(
                    "Baseline candidate validation for %s ignored synthetic input error: %s",
                    relative_path,
                    err,
                )
                return
            raise

    async def _async_run_domain_validator(
        self,
        domain: FunctionalDomain,
        config_key: str,
        substituted_config: dict[str, object],
    ) -> object | None:
        """Run Home Assistant Core domain validator and return validated config.

        Args:
            domain: Functional domain (automation, script, template).
            config_key: Entity ID or path label for error reporting.
            substituted_config: Config dictionary after input substitution.

        Returns:
            Validated configuration object returned by Core validator, or None
            when the Home Assistant integration loader is unavailable.

        Raises:
            HomeAssistantError: If configuration fails domain validation.
            vol.Invalid: If configuration fails schema validation.

        """
        try:
            return await self._async_run_domain_validator_inner(
                domain, config_key, substituted_config
            )
        except KeyError as err:
            if err.args and str(err.args[0]) == str(DATA_INTEGRATIONS):
                _LOGGER.debug(
                    "Skipping %s domain validation for %s: Home Assistant "
                    "integration loader is not initialized",
                    domain,
                    config_key,
                )
                return None
            raise

    async def _async_run_domain_validator_inner(
        self,
        domain: FunctionalDomain,
        config_key: str,
        substituted_config: dict[str, object],
    ) -> object:
        """Run Home Assistant Core domain validator without environment guards."""
        if domain == FunctionalDomain.AUTOMATION:
            validated = await async_validate_automation_config(
                self.hass,
                config_key=config_key,
                config=substituted_config,
            )
            status = getattr(validated, "validation_status", None)
            if (
                isinstance(status, AutomationValidationStatus)
                and status != AutomationValidationStatus.OK
            ):
                err_msg = (
                    getattr(validated, "validation_error", None)
                    or f"Automation validation failed with status {status}"
                )
                raise HomeAssistantError(str(err_msg))
            return validated
        if domain == FunctionalDomain.TEMPLATE:
            return await async_validate_template_config(
                self.hass,
                config=substituted_config,
            )
        if config_key.startswith("script."):
            object_id = config_key.split(".", 1)[1]
        else:
            object_id = slugify(f"{domain}_{config_key}")
        validated = await async_validate_script_config(
            self.hass,
            object_id=object_id,
            config=substituted_config,
        )
        status = getattr(validated, "validation_status", None)
        if isinstance(status, ScriptValidationStatus) and status != ScriptValidationStatus.OK:
            err_msg = (
                getattr(validated, "validation_error", None)
                or f"Script validation failed with status {status}"
            )
            raise HomeAssistantError(str(err_msg))
        return validated

    async def async_summarize_risks(self, risks: Iterable[Mapping[str, object]]) -> str:
        """Create a localized newline-separated string of risks.

        This shared helper provides a consistent formatting and translation
        path for risks displayed in both UI release notes and persistent
        notifications.

        Args:
            risks: List of structured risks to summarize.

        Returns:
            A formatted string with bullet points for each risk.
        """

        async def _translate_risk(risk: Mapping[str, object]) -> str:
            """Translate a single risk to a bullet-point string."""
            rtype_raw = risk.get("type")
            if isinstance(rtype_raw, BlueprintRiskType):
                rtype: object = rtype_raw
            elif isinstance(rtype_raw, str):
                try:
                    rtype = BlueprintRiskType(rtype_raw)
                except ValueError:
                    rtype = rtype_raw
            else:
                rtype = BlueprintRiskType.SYSTEM_ERROR

            rargs_raw = risk.get("args")
            rargs = dict(rargs_raw) if isinstance(rargs_raw, dict) else {}

            translation_key = (
                RISK_TYPE_TRANSLATIONS.get(rtype) if isinstance(rtype, BlueprintRiskType) else None
            )

            if translation_key is None:
                translation_key = "risk_unknown"
                rargs.pop("type", None)
                rargs.setdefault("error", str(rtype or risk))
                rargs_str = {k: str(v) for k, v in rargs.items()}
                if rtype:
                    translated = await self.async_translate(
                        translation_key, type=str(rtype), **rargs_str
                    )
                    return f"- {translated}"
                translated = await self.async_translate(translation_key, **rargs_str)
                return f"- {translated}"

            rargs_str = {k: str(v) for k, v in rargs.items()}
            return f"- {await self.async_translate(translation_key, **rargs_str)}"

        lines = await asyncio.gather(*[_translate_risk(r) for r in risks])
        return "\n".join(lines)

    async def async_format_blueprint_notes(
        self,
        path: str,
        domain: FunctionalDomain,
        source_url: str | None = None,
        relative_path: str | None = None,
        breaking_risks: Iterable[Mapping[str, object]] | None = None,
        diff_text: str | None = None,
        is_semantic_sync: bool = False,
        include_header: bool = True,
        include_safety_message: bool = True,
    ) -> str:
        """Format comprehensive localized release notes / safety preview.

        Args:
            path: Local path to the blueprint.
            domain: Functional domain (automation, script, template).
            source_url: Upstream source URL.
            relative_path: Relative blueprint path.
            breaking_risks: Optional iterable of detected risks.
            diff_text: Optional generated unified diff text.
            is_semantic_sync: Whether changes are only semantic sync.
            include_header: If True, prepend the 'update_available' source header.
            include_safety_message: If True, include the backup recommendation message.

        Returns:
            Formatted localized Markdown notes string.

        """
        notes_parts: list[str] = []

        if include_header:
            notes_parts.append(
                await self.async_translate("update_available", source_url=source_url or "<unknown>")
            )

        rel = (
            relative_path
            if relative_path is not None
            else self.data.get(path, {}).get("relative_path")
        )
        bp_id = str(rel).split("/", 1)[-1] if (rel and "/" in str(rel)) else str(rel or "")

        usage_entities = (
            get_blueprint_usage_entities(self.hass, domain, bp_id) if bp_id else []
        ) or []
        total_usage = len(usage_entities)

        if total_usage > 0 and bp_id:
            usage_url = get_blueprint_dashboard_url(domain, bp_id)
            usage_warning = await self.async_translate(
                "usage_warning", count=total_usage, domain=domain.value, usage_url=usage_url
            )
            notes_parts.append(usage_warning)

        risks_list = list(breaking_risks) if breaking_risks else []
        if risks_list:
            risks_title = await self.async_translate("breaking_risks_title")
            risk_summary = await self.async_summarize_risks(risks_list)
            notes_parts.append(f"{risks_title}\n{risk_summary}")

        if include_safety_message:
            notes_parts.append(await self.async_translate("update_safety_message"))
        else:
            notes_parts.append(await self.async_translate("backup_automatic_notice"))

        if is_semantic_sync:
            notes_parts.append(await self.async_translate("semantic_sync_notice"))

        if diff_text and isinstance(diff_text, str):
            diff_title = await self.async_translate("git_diff_title")
            if diff_block := format_diff_block(diff_text, diff_title):
                notes_parts.append(diff_block.lstrip("\n"))

        return "\n\n".join(notes_parts)

    def set_cached_git_diff(
        self,
        path: str,
        local_hash: str | None,
        remote_hash: str | None,
        diff_text: str,
        is_semantic_sync: bool = False,
    ) -> None:
        """Set cached git diff.

        If the coordinator's data is not yet initialized or
        the path is not in the data, this method does nothing.

        Args:
            path: Local path of the blueprint.
            local_hash: Hash of the local file.
            remote_hash: Hash of the remote content.
            diff_text: Generated unified diff string.
            is_semantic_sync: Whether the diff is empty due to semantic sync.
        """
        if path in self.data:
            self.data[path]["_cached_git_diff"] = {
                "local": local_hash,
                "remote": remote_hash,
                "diff": diff_text,
                "semantic_sync": is_semantic_sync,
            }

    async def async_fetch_diff_content(self, path: str) -> str | None:
        """Fetch and validate remote content for diff generation.

        This method mutates the blueprint's `info` dictionary by setting
        the `remote_content` key ONLY if the URL is safe and the content
        passes blueprint validation. This prevents unvalidated content
        from being used in the installation flow.
        """
        info = self.data.get(path)
        if not info or not info.get("updatable"):
            return None

        source_url_val = info.get("source_url")
        source_url = source_url_val if isinstance(source_url_val, str) else ""
        normalized_url = normalize_url(source_url)
        if not normalized_url:
            return None

        if not await self._is_safe_url(normalized_url):
            _LOGGER.warning("Blocking diff fetch from unsafe URL: %s", redact_url(normalized_url))
            self._update_error_state(path, "unsafe_url", source_url)
            return None

        session = get_guarded_async_client(self.hass, **self._get_client_kwargs())
        remote_content, _, _ = await self._async_fetch_content(
            session,
            normalized_url,
            etag=None,
            last_modified=None,
            force=True,
        )

        if not remote_content:
            return None

        remote_content_with_url = remote_content
        expected_domain = self._get_functional_domain(path)
        try:
            remote_content_with_url = ensure_source_url(
                remote_content,
                source_url,
                expected_domain=expected_domain,
            )
            remote_parsed = yaml_util.parse_yaml(remote_content_with_url)
            blueprint_dict: dict[str, object] = (
                {str(k): v for k, v in remote_parsed.items()}
                if isinstance(remote_parsed, dict)
                else {}
            )
            try:
                available_template_paths = await self.async_get_custom_template_paths(
                    force_refresh=True
                )
            except OSError:
                available_template_paths = None
            last_error = self._validate_blueprint(
                blueprint_dict,
                source_url,
                expected_domain=expected_domain,
                available_template_paths=available_template_paths,
            )
        except (HomeAssistantError, InvalidBlueprint) as err:
            error_code = (
                "invalid_blueprint" if isinstance(err, InvalidBlueprint) else "yaml_syntax_error"
            )
            last_error = format_error_message(error_code, err)

        if last_error:
            _LOGGER.warning("Remote content for diff at %s is invalid: %s", path, last_error)
            info["last_error"] = last_error
            return None

        info["last_error"] = None
        info["remote_content"] = remote_content_with_url
        return remote_content_with_url

    async def async_get_git_diff(self, path: str) -> GitDiffResult | None:
        """Get or generate git diff for a blueprint.

        This method orchestrates the entire diff generation process:
        1. Checks for a valid cached diff.
        2. Fetches remote content if missing (mutates state).
        3. Generates the diff in an executor job.
        4. Updates and returns the cached diff.

        Returns:
            GitDiffResult or None if it cannot be generated.
        """
        if path not in self.data:
            return None

        info = self.data[path]
        local_hash = info.get("local_hash")
        remote_hash = info.get("remote_hash")
        source_url = info.get("source_url")
        expected_domain = self._get_functional_domain(path)

        if remote_hash is None and info.get("updatable"):
            _LOGGER.error(
                "Internal error: Attempted to generate diff for updatable "
                "blueprint with None remote_hash at %s",
                path,
            )
            return None

        source_url_str = str(source_url) if source_url else ""
        local_hash_str = str(local_hash) if local_hash else None
        remote_hash_str = str(remote_hash) if remote_hash else None
        if (result := self.get_cached_git_diff(path, local_hash_str, remote_hash_str)) is not None:
            return result

        remote_content = info.get("remote_content")
        if remote_content is None and info.get("updatable"):
            try:
                remote_content = await self.async_fetch_diff_content(path)
            except Exception as err:
                _LOGGER.warning(
                    "Context fetch failed for diff at %s: %s",
                    path,
                    sanitize_error_detail(str(err)),
                )
                return None

        if not isinstance(remote_content, str) or not remote_content:
            return None

        try:
            diff_text = await self.hass.async_add_executor_job(
                read_and_diff,
                path,
                remote_content,
                source_url_str,
                expected_domain,
            )
        except Exception as err:
            _LOGGER.warning("Failed to generate diff for %s: %s", path, err)
            return None

        remote_content_str = remote_content if isinstance(remote_content, str) else ""
        is_semantic_sync = self._is_semantically_equal(
            remote_content_str,
            local_hash_str or "",
            source_url_str,
            expected_domain=expected_domain,
        )
        self.set_cached_git_diff(
            path, local_hash_str, remote_hash_str, diff_text or "", is_semantic_sync
        )
        return GitDiffResult(diff_text=diff_text or "", is_semantic_sync=is_semantic_sync)

    def is_auto_update_enabled(self) -> bool:
        """Return whether auto-update is enabled.

        Checks configuration options and falls back to the system default.

        Returns:
            Boolean indicating auto-update preference.

        """
        return get_config_bool(self.config_entry, CONF_AUTO_UPDATE, DEFAULT_AUTO_UPDATE)

    @classmethod
    def get_coordinator_for_flow(
        cls,
        hass: HomeAssistant,
        config_entry_id: str | None = None,
    ) -> Self | None:
        """Find the relevant coordinator instance for a repair or options flow."""
        domain_data = hass.data.get(DOMAIN)
        if not isinstance(domain_data, dict):
            return None
        coordinators_map = domain_data.get("coordinators")
        if not isinstance(coordinators_map, dict):
            return None

        if config_entry_id:
            candidate = coordinators_map.get(config_entry_id)
            return candidate if isinstance(candidate, cls) else None

        coordinators = list(coordinators_map.values())
        if len(coordinators) == 1 and isinstance(coordinators[0], cls):
            return coordinators[0]
        return None

    @staticmethod
    def get_withdrawn_issue_id(
        relative_path: str, domain: str | FunctionalDomain | None = None
    ) -> str:
        """Return the deterministic repair issue ID for a withdrawn blueprint."""
        normalized_rel = relative_path.replace("\\", "/").strip("/")
        norm_domain: str | None = None
        if isinstance(domain, FunctionalDomain):
            norm_domain = domain.value
        elif isinstance(domain, str) and domain.strip():
            norm_domain = domain.strip().lower()

        if norm_domain and not normalized_rel.startswith(f"{norm_domain}/"):
            normalized_rel = f"{norm_domain}/{normalized_rel}"
        path_hash = hashlib.sha256(normalized_rel.encode("utf-8")).hexdigest()[:16]
        return f"{RepairIssueType.WITHDRAWN_BLUEPRINT}_{path_hash}"

    def _async_create_withdrawn_issue(
        self,
        path: str,
        info: Mapping[str, object],
        status_code: int = 404,
    ) -> None:
        """Raise a Home Assistant repair issue for a withdrawn blueprint."""
        relative_path_obj = info.get("relative_path")
        relative_path = (
            str(relative_path_obj)
            if relative_path_obj
            else get_blueprint_relative_path(self.hass, path)
        )
        if not relative_path:
            return

        name = str(info.get("name") or relative_path)
        source_url = str(info.get("source_url") or "")
        domain_obj = info.get("domain")
        domain = normalize_domain(domain_obj) if domain_obj else None
        domain_str = domain.value if domain else ""

        issue_id = self.get_withdrawn_issue_id(relative_path, domain)
        ir.async_create_issue(
            hass=self.hass,
            domain=DOMAIN,
            issue_id=issue_id,
            is_fixable=True,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=RepairIssueType.WITHDRAWN_BLUEPRINT,
            translation_placeholders={
                "name": name,
                "path": relative_path,
                "source_url": redact_url(source_url),
                "domain": domain_str,
                "status_code": str(status_code),
            },
            data={
                "config_entry_id": self.config_entry.entry_id if self.config_entry else None,
                "path": path,
                "relative_path": relative_path,
                "domain": domain_str,
                "name": name,
                "source_url": source_url,
            },
        )

    def _async_delete_withdrawn_issue(self, path: str) -> None:
        """Delete any repair issue for the given blueprint path."""
        info = self.data.get(path, {})
        relative_path_obj = info.get("relative_path")
        domain_obj = info.get("domain")
        domain = normalize_domain(domain_obj) if domain_obj else None
        relative_path = (
            str(relative_path_obj)
            if relative_path_obj
            else get_blueprint_relative_path(self.hass, path)
        )
        if relative_path:
            self._async_delete_withdrawn_issue_by_relative_path(relative_path, domain)

    def _async_delete_withdrawn_issue_by_relative_path(
        self, relative_path: str, domain: str | FunctionalDomain | None = None
    ) -> None:
        """Delete repair issue by relative path and optional domain."""
        if (
            domain is None
            and relative_path in self._persisted_metadata
            and (domain_val := self._persisted_metadata[relative_path].get("domain"))
        ):
            domain = normalize_domain(domain_val)
        issue_id = self.get_withdrawn_issue_id(relative_path, domain)
        ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _update_error_state(
        self, path: str, error_type: str, detail: object, clear_etag: bool = False
    ) -> None:
        """Update the blueprint state with a specific error.

        Args:
            path: Local path of the blueprint.
            error_type: Category of the error (e.g., 'fetch_error').
            detail: Detailed error information or exception.
            clear_etag: If True, clear the stored ETag for this blueprint.

        """
        if path in self.data:
            update_data = {
                "remote_hash": None,
                "remote_content": None,
                "updatable": False,
                "last_error": format_error_message(error_type, detail),
                "invalid_remote_hash": None,
                "update_blocking_reason": None,
                "breaking_risks": [],
            }
            if clear_etag:
                update_data["etag"] = None

            self.data[path].update(update_data)
        else:
            _LOGGER.warning("Attempted to update error state for missing blueprint path: %s", path)

    async def _async_update_blueprint_in_place(
        self,
        session: httpx.AsyncClient,
        path: str,
        info: Mapping[str, object],
        results_to_notify: list[str],
        updated_domains: set[str],
        force: bool = False,
        refresh_work: RefreshWorkItem | None = None,
    ) -> None:
        """Update a single blueprint directly in self.data."""
        if not self._is_current_refresh_item(refresh_work):
            return
        source_url_obj = info.get("source_url")
        if not isinstance(source_url_obj, str) or not source_url_obj:
            return
        source_url = source_url_obj

        if not await self._is_safe_url(source_url):
            if not self._is_current_refresh_item(refresh_work):
                return
            _LOGGER.warning("Blocking update from untrusted URL: %s", redact_url(source_url))
            self._update_error_state(path, "unsafe_url", source_url, clear_etag=True)
            return

        normalized_url = normalize_url(source_url)
        if not normalized_url:
            return

        if not await self._is_safe_url(normalized_url):
            if not self._is_current_refresh_item(refresh_work):
                return
            _LOGGER.warning("Blocking update from untrusted URL: %s", redact_url(normalized_url))
            self._update_error_state(path, "unsafe_url", source_url, clear_etag=True)
            return

        stored_etag = self.data.get(path, {}).get("etag")
        stored_last_modified = self.data.get(path, {}).get("last_modified")
        stored_remote_hash = self.data.get(path, {}).get("remote_hash")

        etag = str(stored_etag) if (stored_remote_hash and not force and stored_etag) else None
        last_modified = (
            str(stored_last_modified)
            if (stored_remote_hash and not force and stored_last_modified)
            else None
        )

        try:
            remote_content, new_etag, new_last_modified = await self._async_fetch_content(
                session,
                normalized_url,
                etag=etag,
                last_modified=last_modified,
                force=force,
            )

            if remote_content is None:
                remote_content, new_etag, new_last_modified = await self._handle_not_modified_case(
                    session,
                    path,
                    info,
                    normalized_url,
                    new_etag,
                    new_last_modified,
                    refresh_work,
                )
        except (TimeoutError, httpx.HTTPError, httpx.InvalidURL, HomeAssistantError) as err:
            _LOGGER.warning(
                "Failed to fetch blueprint from %s: %s",
                redact_url(source_url),
                sanitize_error_detail(str(err)),
            )
            if self._is_current_refresh_item(refresh_work):
                if isinstance(err, httpx.HTTPStatusError) and err.response.status_code in (
                    HTTPStatus.NOT_FOUND,
                    HTTPStatus.GONE,
                ):
                    self._async_create_withdrawn_issue(
                        path, info, status_code=err.response.status_code
                    )
                    self._update_error_state(
                        path, "withdrawn_blueprint_error", err, clear_etag=True
                    )
                else:
                    self._update_error_state(path, "fetch_error", err)
            return

        if not self._is_current_refresh_item(refresh_work):
            return
        if remote_content is None:
            return

        if remote_content == "":
            self._update_error_state(path, "empty_content", "", clear_etag=True)
            return

        try:
            await self._process_blueprint_content(
                path,
                info,
                remote_content,
                source_url,
                results_to_notify,
                updated_domains,
                new_etag=new_etag,
                new_last_modified=new_last_modified,
                refresh_work=refresh_work,
            )
        except Exception as err:
            _LOGGER.exception(
                "Error processing blueprint from %s: %s",
                redact_url(source_url),
                sanitize_error_detail(str(err)),
            )
            if self._is_current_refresh_item(refresh_work):
                self._update_error_state(path, "processing_error", err, clear_etag=True)
            return

    async def _handle_not_modified_case(
        self,
        session: httpx.AsyncClient,
        path: str,
        info: Mapping[str, object],
        normalized_url: str,
        new_etag: str | None = None,
        new_last_modified: str | None = None,
        refresh_work: RefreshWorkItem | None = None,
    ) -> tuple[str | None, str | None, str | None]:
        """Handle the 304 Not Modified case for a blueprint."""
        if not self._is_current_refresh_item(refresh_work):
            return None, new_etag, new_last_modified
        _LOGGER.debug("[304] '%s' is up to date on server", info.get("name"))
        if not (self.data and path in self.data):
            return None, new_etag, new_last_modified

        self._async_delete_withdrawn_issue(path)

        if new_etag:
            self.data[path]["etag"] = new_etag

        if new_last_modified:
            self.data[path]["last_modified"] = new_last_modified

        remote_hash = self.data[path].get("remote_hash")
        if not remote_hash:
            return None, new_etag, new_last_modified

        rel_path = str(info.get("relative_path") or self.data[path].get("relative_path") or "")
        persisted = self._persisted_metadata.get(rel_path, {}) if rel_path else {}
        is_pinned = bool(
            info.get("pinned") or self.data[path].get("pinned") or persisted.get("pinned")
        )
        pinned_reason = (
            info.get("pinned_reason")
            or self.data[path].get("pinned_reason")
            or persisted.get("pinned_reason")
        )
        upstream_bad_hash = (
            info.get("upstream_incompatible_hash")
            or self.data[path].get("upstream_incompatible_hash")
            or persisted.get("upstream_incompatible_hash")
        )

        if is_pinned and (
            pinned_reason == PinReason.MANUAL.value
            or (upstream_bad_hash and remote_hash == upstream_bad_hash)
        ):
            _LOGGER.debug(
                "Pinned blueprint %s: remote matches incompatible hash or manually pinned; "
                "suppressing update on 304 response",
                path,
            )
            self.data[path]["updatable"] = False
        else:
            local_hash = info.get("local_hash")
            self.data[path]["updatable"] = local_hash != remote_hash

        if self.data[path]["updatable"] and self.is_auto_update_enabled():
            _LOGGER.debug(
                "Auto-update enabled for '%s', fetching on-demand",
                info.get("name"),
            )
            return await self._async_fetch_content(
                session,
                normalized_url,
                etag=None,
                last_modified=None,
                force=True,
            )

        return None, new_etag, new_last_modified

    async def _process_blueprint_content(
        self,
        path: str,
        info: Mapping[str, object],
        remote_content: str,
        source_url: str,
        results_to_notify: list[str],
        updated_domains: set[str],
        new_etag: str | None = None,
        new_last_modified: str | None = None,
        refresh_work: RefreshWorkItem | None = None,
    ) -> None:
        """Process and validate newly fetched blueprint content."""
        if not self._is_current_refresh_item(refresh_work):
            return
        real_path = os.path.realpath(path)
        source_url_str = source_url if isinstance(source_url, str) else ""
        remote_content_with_url = remote_content
        upstream_valid = False
        expected_domain = self._get_functional_domain(real_path)
        try:
            remote_content_with_url = ensure_source_url(
                remote_content,
                source_url_str,
                expected_domain=expected_domain,
            )
            remote_parsed = yaml_util.parse_yaml(remote_content_with_url)
            blueprint_dict: dict[str, object] = (
                {str(k): v for k, v in remote_parsed.items()}
                if isinstance(remote_parsed, dict)
                else {}
            )
            validation_error = await self._async_validate_blueprint_with_fresh_fallback(
                blueprint_dict,
                source_url_str,
                expected_domain,
            )
            if validation_error:
                updatable = False
                remote_hash = None
                last_error = validation_error
            else:
                remote_hash = hash_content(
                    remote_content,
                    source_url_str,
                    expected_domain=expected_domain,
                )
                local_hash = info.get("local_hash")
                updatable = bool(remote_hash and remote_hash != local_hash)
                last_error = None

                # Compatibility Guard: Auto-pin and Auto-unpin state machine
                rel_path_val = str(info.get("relative_path") or "")
                pin_snapshot = self._current_pin_snapshot(rel_path_val) if rel_path_val else None
                persisted_entry = (
                    self._persisted_metadata.get(rel_path_val) if rel_path_val else None
                ) or {}
                if pin_snapshot is not None and pin_snapshot.get("pinned"):
                    is_pinned = True
                    pinned_reason = pin_snapshot.get("pinned_reason")
                    upstream_bad_hash = pin_snapshot.get("upstream_incompatible_hash")
                else:
                    is_pinned = bool(info.get("pinned") or persisted_entry.get("pinned"))
                    pinned_reason = info.get("pinned_reason") or persisted_entry.get(
                        "pinned_reason"
                    )
                    upstream_bad_hash = info.get(
                        "upstream_incompatible_hash"
                    ) or persisted_entry.get("upstream_incompatible_hash")

                if is_pinned and updatable and remote_hash:
                    if pinned_reason == PinReason.MANUAL.value:
                        _LOGGER.debug(
                            "Blueprint %s is manually pinned; suppressing auto-update",
                            path,
                        )
                        updatable = False
                    elif remote_hash == upstream_bad_hash:
                        updatable = False
                    else:
                        comp_report = await self.async_validate_local_blueprint_compatibility(
                            rel_path_val, path, remote_content
                        )
                        pin_unchanged = (
                            pin_snapshot is None
                            or self._current_pin_snapshot(rel_path_val) == pin_snapshot
                        )
                        if comp_report.severity is not None:
                            updatable = False
                            if rel_path_val and pin_unchanged:
                                # Recheck refresh ownership and the pin
                                # snapshot atomically before mutating, so
                                # stale work cannot stamp incompatibility
                                # over a newer pin or refresh.
                                async with self._save_lock:
                                    if self._is_current_refresh_item(
                                        refresh_work
                                    ) and self._current_pin_snapshot(rel_path_val) == (
                                        pin_snapshot
                                    ):
                                        persisted_record = self._persisted_metadata.setdefault(
                                            rel_path_val, {}
                                        )
                                        persisted_record["upstream_incompatible_hash"] = remote_hash
                                        if self.data and path in self.data:
                                            self.data[path]["upstream_incompatible_hash"] = (
                                                remote_hash
                                            )
                                            self.data[path]["updatable"] = False
                                        await self._async_save_metadata_locked(
                                            force=True, skip_filter=True
                                        )
                        else:
                            try:
                                unpinned = await self.async_unpin_blueprint(
                                    rel_path_val,
                                    path,
                                    expected_pin=pin_snapshot,
                                    refresh_work=refresh_work,
                                    raise_errors=True,
                                )
                            except HomeAssistantError as err:
                                # Fetch this clean revision again to retry the unpin.
                                new_etag = new_last_modified = None
                                last_error = format_error_message("processing_error", err)
                                remote_hash = None
                                unpinned = False
                                _LOGGER.warning(
                                    "Could not save automatic unpin for %s", path, exc_info=True
                                )
                            if unpinned:
                                self._async_delete_incompatibility_issue(path)
                            else:
                                # A changed or unconfirmed pin still blocks updates.
                                updatable = False
                upstream_valid = True
        except (HomeAssistantError, InvalidBlueprint) as err:
            _LOGGER.warning(
                "Invalid blueprint content from %s: %s",
                redact_url(source_url_str),
                sanitize_error_detail(str(err)),
            )
            updatable = False
            remote_hash = None
            error_code = (
                "invalid_blueprint" if isinstance(err, InvalidBlueprint) else "yaml_syntax_error"
            )
            last_error = format_error_message(error_code, err)
        except Exception as err:
            _LOGGER.exception("Unexpected error processing blueprint for %s", path)
            updatable = False
            remote_hash = None
            last_error = format_error_message("processing_error", err)

        risks = await self._detect_risks_for_update(path, info, remote_content)
        if not self._is_current_refresh_item(refresh_work):
            return
        if upstream_valid:
            # A local pin save failure does not mean upstream is still withdrawn.
            self._async_delete_withdrawn_issue(path)
        if self.data and path in self.data:
            self.data[path]["breaking_risks"] = risks

        if updatable and not last_error and self.is_auto_update_enabled():
            auto_update_handled = await self._handle_auto_update_step(
                path,
                info,
                remote_content,
                risks or [],
                results_to_notify,
                updated_domains,
                remote_hash=remote_hash,
                new_etag=new_etag,
                new_last_modified=new_last_modified,
                source_url=source_url_str,
                refresh_work=refresh_work,
            )
            if auto_update_handled or (
                self.data and path in self.data and self.data[path].get("update_blocking_reason")
            ):
                return

        self._update_coordinator_status_data(
            path,
            updatable,
            remote_content_with_url,
            risks=risks,
            last_error=last_error,
            remote_hash=remote_hash,
            new_etag=new_etag,
            new_last_modified=new_last_modified,
        )

    async def _detect_risks_for_update(
        self,
        path: str,
        info: Mapping[str, object],
        remote_content: str,
        session: httpx.AsyncClient | None = None,
        local_content: str | None = None,
    ) -> list[StructuredRisk]:
        """Detect potential breaking changes for a blueprint update.

        ``local_content`` supplies the exact local revision to diff against
        (e.g. a ``read_revision_snapshot`` capture); without it the file is
        re-read by path.
        """
        risks = []
        relative_path_obj = info.get("relative_path")
        if not isinstance(relative_path_obj, str) or not relative_path_obj:
            _LOGGER.warning(
                "Missing relative path for blueprint at %s, skipping risk detection", path
            )
            return [
                {
                    "type": BlueprintRiskType.SYSTEM_ERROR,
                    "args": {"error": "missing_path", "path": os.path.basename(path)},
                }
            ]
        relative_path = relative_path_obj

        # A missing live row must not skip risk detection when the caller
        # supplied the reviewed snapshot content (the withdrawn-blueprint
        # repair review): otherwise the review presents as risk-free
        # without any breaking-change or consumer validation.
        if (self.data and path in self.data) or local_content is not None:
            local_file = self.hass.config.path(BLUEPRINTS_DATA_DIR, relative_path)
            try:
                entity_ids = self._get_blueprint_consumers(relative_path)
                if entity_ids is None:
                    raise HomeAssistantError("Could not determine blueprint consumers")
                full_configs = self._get_entities_configs(entity_ids)
                configs: dict[str, dict[str, object]] = {}
                for eid, cfg in full_configs.items():
                    use_blueprint = cfg.get("use_blueprint") if isinstance(cfg, dict) else None
                    inp = use_blueprint.get("input") if isinstance(use_blueprint, dict) else None
                    configs[eid] = (
                        {str(k): v for k, v in inp.items()} if isinstance(inp, dict) else {}
                    )

                old_content = local_content
                if old_content is None:
                    old_content = await self.hass.async_add_executor_job(
                        read_local_file, local_file
                    )
                if old_content:
                    risks = self._detect_breaking_changes(old_content, remote_content, configs)

                compatibility_risks = await self._async_validate_blueprint_consumers(
                    relative_path, remote_content, full_configs
                )
                risks.extend(compatibility_risks)

            except (OSError, HomeAssistantError) as err:
                safe_error = sanitize_error_detail(str(err))
                _LOGGER.warning(
                    "Failed to check breaking changes for %s (%s): %s",
                    path,
                    relative_path,
                    safe_error,
                )
                risks.append(
                    {
                        "type": BlueprintRiskType.SYSTEM_ERROR,
                        "args": {
                            "error": safe_error,
                            "path": relative_path,
                        },
                    }
                )
            except Exception as err:
                safe_error = sanitize_error_detail(str(err))
                _LOGGER.exception(
                    "Unexpected error checking breaking changes for %s (%s)", path, relative_path
                )
                risks.append(
                    {
                        "type": BlueprintRiskType.SYSTEM_ERROR,
                        "args": {
                            "error": safe_error,
                            "path": relative_path,
                        },
                    }
                )
        return dedupe_risks(risks)

    async def _handle_auto_update_step(
        self,
        path: str,
        info: Mapping[str, object],
        remote_content: str,
        risks: list[StructuredRisk],
        results_to_notify: list[str],
        updated_domains: set[str],
        remote_hash: str | None = None,
        new_etag: str | None = None,
        new_last_modified: str | None = None,
        source_url: str | None = None,
        refresh_work: RefreshWorkItem | None = None,
    ) -> bool:
        """Execute auto-update flow if safe."""
        if remote_hash is None:
            _LOGGER.error(
                "Internal error: Attempted auto-update with None remote_hash for %s", path
            )
            return False
        if not self._is_current_refresh_item(refresh_work):
            return True

        relative_path_obj = info.get("relative_path")
        relative_path = relative_path_obj if isinstance(relative_path_obj, str) else None
        in_use_entities = self._get_blueprint_consumers(relative_path) if relative_path else []
        has_compatibility_risk = any(
            risk.get("type") == BlueprintRiskType.COMPATIBILITY for risk in risks
        )
        guard_failed = in_use_entities is None or any(
            risk.get("type") == BlueprintRiskType.SYSTEM_ERROR for risk in risks
        )
        is_breaking = bool(risks) and (
            guard_failed or bool(in_use_entities) or has_compatibility_risk
        )

        if is_breaking:
            await self._async_handle_auto_update_blocked(
                path,
                info,
                remote_hash,
                remote_content,
                risks,
                guard_failed,
                new_etag=new_etag,
                new_last_modified=new_last_modified,
            )
            return True

        if relative_path and await self._async_is_blueprint_pinned(relative_path):
            persisted_pin = self._persisted_metadata.get(relative_path, {})
            runtime_pin = self.data.get(path, {}) if self.data else {}
            if (
                persisted_pin.get("pinned_reason") == PinReason.MANUAL.value
                or runtime_pin.get("pinned_reason") == PinReason.MANUAL.value
            ):
                _LOGGER.debug("Blueprint %s became manually pinned; suppressing auto-update", path)
                if self.data and path in self.data:
                    self.data[path]["updatable"] = False
                return True

        local_file_hash = info.get("local_file_hash")
        if not isinstance(local_file_hash, str):
            _LOGGER.error("Cannot auto-update %s without a scanned local file hash", path)
            return False

        install_progress = BlueprintInstallProgress()

        def _attempt_still_owns_row() -> bool:
            """Return whether no newer commit superseded this attempt's row."""
            if install_progress.revision is None:
                return True
            if self._file_revisions.get(os.path.realpath(path)) != install_progress.revision:
                return False
            row = self.data.get(path) if self.data else None
            row_hash = row.get("local_file_hash") if isinstance(row, dict) else None
            committed_hash = (
                install_progress.file_result.content_hash
                if install_progress.file_result is not None
                else None
            )
            owned_hashes = {value for value in (committed_hash, local_file_hash) if value}
            return not (isinstance(row_hash, str) and owned_hashes and row_hash not in owned_hashes)

        try:
            await self.async_install_blueprint(
                path,
                remote_content,
                reload_services=False,
                backup=True,
                remote_hash=remote_hash,
                etag=new_etag,
                last_modified=new_last_modified,
                is_auto_update=True,
                source_url=source_url,
                file_precondition=FileRevisionPrecondition.existing(local_file_hash),
                refresh_work=refresh_work,
                install_progress=install_progress,
            )
            name_val = info.get("name")
            if isinstance(name_val, str):
                results_to_notify.append(name_val)
            domain_val = info.get("domain")
            updated_domains.add(str(domain_val) if domain_val else FunctionalDomain.AUTOMATION)
            return True
        except BlueprintRefreshObsoleteError:
            _LOGGER.debug("Skipping obsolete auto-update for %s", path)
            return True
        except Exception as err:
            _LOGGER.exception("Auto-update failed for %s", path)
            if install_progress.committed and install_progress.file_result is None:
                # Unverified commit: reconcile reload, stamp nothing.
                domain_val = info.get("domain")
                domain_str = str(domain_val) if domain_val else FunctionalDomain.AUTOMATION
                try:
                    await _await_owned_task(
                        asyncio.ensure_future(self.async_reconcile_reload_services([domain_str]))
                    )
                except Exception:
                    _LOGGER.exception(
                        "Committed-unverified auto-update reload reconcile failed for %s", path
                    )
                if self.data and path in self.data and _attempt_still_owns_row():
                    self.data[path].update(
                        {
                            "updatable": False,
                            "update_blocking_reason": BlueprintBlockingReason.SYSTEM_ERROR,
                            "auto_update_last_error": sanitize_error_detail(str(err)),
                        }
                    )
                return True
            if install_progress.committed:
                # Committed: retry owned finalization, report installed only if it lands.
                retry_succeeded = False
                try:
                    prepared = install_progress.prepared
                    file_result = install_progress.file_result
                    if (
                        prepared is not None
                        and file_result is not None
                        and _attempt_still_owns_row()
                    ):
                        # A surviving staged marker means the first finalize
                        # failed before retiring it and firing the event.
                        # Finalize only this attempt's marker: reacquire the path
                        # lock and re-verify revision, marker hash, and active file.
                        real_path = os.path.realpath(path)
                        async with (
                            self._hold_scan_publication(real_path),
                            self._file_store.transaction(real_path),
                        ):
                            marker = self._staged_sources.get(prepared.relative_path)
                            committed_hash = file_result.content_hash
                            active_hash = await self.hass.async_add_executor_job(
                                self._file_store.hash_file_if_regular,
                                os.path.realpath(path),
                            )
                            if (
                                marker is not None
                                and marker.get("local_file_hash") == committed_hash
                                and active_hash == committed_hash
                                and _attempt_still_owns_row()
                            ):
                                await _await_owned_task(
                                    asyncio.ensure_future(
                                        self._async_finalize_blueprint_install(
                                            path,
                                            prepared,
                                            file_result,
                                            etag=new_etag,
                                            last_modified=new_last_modified,
                                            is_auto_update=True,
                                        )
                                    )
                                )
                                retry_succeeded = True
                except Exception:
                    _LOGGER.exception("Committed auto-update metadata retry failed for %s", path)
                committed_hash = (
                    install_progress.file_result.content_hash
                    if install_progress.file_result is not None
                    else None
                )
                if not retry_succeeded:
                    # Keep the last published identity: the worker's digest
                    # alone does not confirm the active file at finalization.
                    if self.data and path in self.data and _attempt_still_owns_row():
                        self.data[path].update(
                            {
                                "update_blocking_reason": BlueprintBlockingReason.SYSTEM_ERROR,
                                "auto_update_last_error": sanitize_error_detail(str(err)),
                            }
                        )
                    return True
                if not _attempt_still_owns_row():
                    return True
                if self.data and path in self.data:
                    self.data[path].update(
                        {
                            "updatable": False,
                            "remote_hash": remote_hash,
                            "remote_content": None,
                            "invalid_remote_hash": None,
                            "update_blocking_reason": None,
                            "etag": new_etag,
                            "last_modified": new_last_modified,
                            "auto_update_last_error": None,
                            **(
                                {"local_file_hash": committed_hash}
                                if committed_hash is not None
                                else {}
                            ),
                        }
                    )
                name_val = info.get("name")
                if isinstance(name_val, str):
                    results_to_notify.append(name_val)
                domain_val = info.get("domain")
                updated_domains.add(str(domain_val) if domain_val else FunctionalDomain.AUTOMATION)
                return True
            if not self._is_current_refresh_item(refresh_work):
                # Superseded while installing: never stamp the newer row.
                return True
            if self.data and path in self.data:
                self.data[path].update(
                    {
                        "updatable": True,
                        "remote_hash": remote_hash,
                        "remote_content": remote_content,
                        "invalid_remote_hash": None,
                        "update_blocking_reason": BlueprintBlockingReason.SYSTEM_ERROR,
                        "etag": new_etag,
                        "last_modified": new_last_modified,
                        "auto_update_last_error": sanitize_error_detail(str(err)),
                    }
                )
            return False

    async def _async_handle_auto_update_blocked(
        self,
        path: str,
        info: Mapping[str, object],
        remote_hash: str,
        remote_content: str,
        risks: list[StructuredRisk],
        guard_failed: bool,
        new_etag: str | None = None,
        new_last_modified: str | None = None,
    ) -> None:
        """Handle notification and state when auto-update is blocked."""
        bp_name = str(info.get("name", "Unknown"))
        _LOGGER.warning(
            "Auto-update blocked for '%s' due to %d detected breaking changes.",
            bp_name,
            len(risks),
        )
        title_key = (
            "auto_update_blocked_by_system_error"
            if guard_failed
            else "auto_update_blocked_by_breaking_change"
        )
        title = await self.async_translate(title_key, name=bp_name)
        risk_summary = await self.async_summarize_risks(risks)
        message = await self.async_translate(
            "breaking_risks_report", name=bp_name, risks=risk_summary
        )
        relative_path_obj = info.get("relative_path")
        relative_path = relative_path_obj if isinstance(relative_path_obj, str) else None
        await self._async_send_auto_update_notification(
            title,
            message,
            source_unique_id=slugify(relative_path) if relative_path else None,
        )
        if self.data and path in self.data:
            blocking_reason = (
                BlueprintBlockingReason.SYSTEM_ERROR
                if guard_failed
                else BlueprintBlockingReason.BREAKING_CHANGE
            )
            self.data[path].update(
                {
                    "updatable": True,
                    "remote_hash": remote_hash,
                    "remote_content": remote_content,
                    "last_error": None,
                    "invalid_remote_hash": None,
                    "update_blocking_reason": blocking_reason,
                    "etag": new_etag,
                    "last_modified": new_last_modified,
                }
            )

    def _update_coordinator_status_data(
        self,
        path: str,
        updatable: bool,
        remote_content: str,
        risks: list[StructuredRisk] | None = None,
        last_error: str | None = None,
        remote_hash: str | None = None,
        new_etag: str | None = None,
        new_last_modified: str | None = None,
    ) -> None:
        """Update internal data state for a blueprint."""
        if not (self.data and path in self.data):
            return

        if last_error:
            update_data: dict[str, object] = {
                "last_error": last_error,
                "etag": new_etag,
                "last_modified": new_last_modified,
                "invalid_remote_hash": remote_hash,
                "remote_hash": None,
                "remote_content": None,
                "updatable": False,
                "update_blocking_reason": None,
            }
        else:
            if updatable and remote_hash is None:
                _LOGGER.error(
                    "Internal error: Blueprint %s marked as updatable "
                    "but received None remote_hash",
                    path,
                )
            update_data: dict[str, object] = {
                "last_error": last_error,
                "etag": new_etag,
                "last_modified": new_last_modified,
                "invalid_remote_hash": None,
                "remote_hash": remote_hash,
                "remote_content": remote_content if updatable else None,
                "updatable": updatable,
                "update_blocking_reason": None,
                "auto_update_last_error": None,
            }

        if risks is None:
            existing_risks = self.data[path].get("breaking_risks")
            final_risks: list[Mapping[str, object]] = (
                [{str(k): v for k, v in r.items()} for r in existing_risks if isinstance(r, dict)]
                if isinstance(existing_risks, list)
                else []
            )
        else:
            final_risks = list(risks)
        update_data["breaking_risks"] = final_risks

        self.data[path].update(update_data)

    async def _async_send_auto_update_notification(
        self,
        title: str,
        message: str,
        source_unique_id: str | None = None,
    ) -> None:
        """Send a persistent notification to the Home Assistant UI.

        Args:
            title: Title of the notification.
            message: Content of the notification.
            source_unique_id: Stable, unique identifier for the blueprint source.

        """
        base_id = f"{DOMAIN}_auto_update_block"
        if source_unique_id:
            base_id = f"{base_id}_{source_unique_id}"
        try:
            await self.hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": title,
                    "message": message,
                    "notification_id": base_id,
                },
            )
        except Exception:
            _LOGGER.exception("Failed to send auto-update notification")

    @retry_async(
        max_retries=MAX_RETRIES,
        exceptions=(httpx.HTTPError, socket.gaierror, TimeoutError),
        base_delay=RETRY_BACKOFF,
    )
    async def _async_fetch_content(
        self,
        session: httpx.AsyncClient,
        url: str,
        etag: str | None = None,
        last_modified: str | None = None,
        force: bool = False,
    ) -> tuple[str | None, str | None, str | None]:
        """Fetch content from a URL.

        Returns (content, etag, last_modified). Content is None on 304 Not Modified.

        Args:
            session: Async HTTP client.
            url: URL to fetch.
            etag: Optional ETag for conditional GET.
            last_modified: Optional Last-Modified for conditional GET.
            force: If True, bypass headers (even if provided) and force download.

        """
        headers: dict[str, str] = {}
        if not force:
            if etag:
                headers["If-None-Match"] = etag
            if last_modified:
                headers["If-Modified-Since"] = last_modified

        await self._apply_request_pacing(url)

        _LOGGER.debug("[Pacing] Dispatching request for %s", redact_url(url))

        response = await self._execute_with_redirect_guard(session, url, headers)
        new_etag = response.headers.get("ETag") or etag
        new_last_modified = response.headers.get("Last-Modified") or last_modified
        content = await self._parse_provider_response(response, url)
        return content, new_etag, new_last_modified

    @property
    def check_compatibility(self) -> bool:
        """Return whether to check blueprint compatibility."""
        if not self.config_entry:
            return DEFAULT_CHECK_COMPATIBILITY
        return bool(
            self.config_entry.options.get(
                CONF_CHECK_COMPATIBILITY,
                self.config_entry.data.get(
                    CONF_CHECK_COMPATIBILITY,
                    DEFAULT_CHECK_COMPATIBILITY,
                ),
            )
        )

    def _has_inactive_incompatibility_issue(self) -> bool:
        """Return whether an inactive incompatibility issue still needs checking.

        Non-persistent issues reload as inactive entries with cleared data
        after restart; their deterministic ID still identifies the affected
        blueprint, so the guard must recheck them.
        """
        issue_registry = ir.async_get(self.hass)
        for (iss_domain, iss_id), issue_entry in issue_registry.issues.items():
            if iss_domain != DOMAIN:
                continue
            if issue_entry.active is not False:
                continue
            if issue_entry.dismissed_version is not None:
                continue
            if self._is_incompatible_blueprint_issue(iss_domain, iss_id, issue_entry):
                return True
        return False

    async def async_check_ha_version_update(self, force: bool = False) -> bool:
        """Check if Home Assistant or integration version has changed since last recorded version.

        Args:
            force: If True, bypass version check and return True.

        Returns:
            True if Home Assistant or integration was updated or force is True, False otherwise.

        """
        current_version = get_ha_version(self.hass)
        current_integ_version = await get_integration_version(self.hass)
        if force or self._guard_pass_incomplete:
            return True
        if self._has_inactive_incompatibility_issue():
            return True
        if self._last_ha_version is None:
            return True
        if current_integ_version == UNKNOWN_VERSION:
            return self._last_ha_version != current_version
        if (
            self._last_integration_version is None
            or self._last_integration_version == UNKNOWN_VERSION
        ):
            return True
        return (
            self._last_ha_version != current_version
            or self._last_integration_version != current_integ_version
        )

    async def _async_matches_compatibility_evidence(self, expected: dict[str, str]) -> bool:
        """Check that the eligible files still match a compatibility pass."""

        def _matches() -> bool:
            """Read file-set and revision evidence in the executor."""
            eligible = set(self._eligible_blueprint_paths(self.hass, True))
            if {relative for _, relative, _ in eligible} != expected.keys():
                return False
            signatures = {
                path: self._file_store._file_identity(os.lstat(path)) for path, _, _ in eligible
            }
            if not all(
                self._file_store.hash_file_if_regular(path) == expected[relative]
                for path, relative, _ in eligible
            ):
                return False
            if set(self._eligible_blueprint_paths(self.hass, True)) != eligible:
                return False
            return all(
                self._file_store._file_identity(os.lstat(path)) == signature
                for path, signature in signatures.items()
            )

        try:
            return await self.hass.async_add_executor_job(_matches)
        except (OSError, FileRevisionMismatchError):
            return False

    async def async_save_ha_version(
        self,
        version: str,
        expected_generation: int | None = None,
        *,
        expected_cancel_generation: int | None = None,
        validated_files: dict[str, str] | None = None,
    ) -> bool:
        """Confirm a compatibility stamp for the file set the guard validated."""

        def _owns_pass() -> bool:
            """Check refresh and cancellation ownership."""
            return (
                expected_generation is None or self._refresh_generation == expected_generation
            ) and (
                expected_cancel_generation is None
                or self._guard_cancel_generation == expected_cancel_generation
            )

        integ_version = await get_integration_version(self.hass)
        async with self._save_lock:
            if not self.setup_complete or not _owns_pass():
                return False
            previous = (self._last_ha_version, self._last_integration_version)
            previous_evidence = self._version_evidence
            attempted_integration = (
                integ_version if integ_version != UNKNOWN_VERSION else previous[1]
            )
            attempt = (
                version,
                None if attempted_integration == UNKNOWN_VERSION else attempted_integration,
            )

            async def _check_pass() -> bool:
                """Recheck the reviewed bytes and ownership after a write."""
                if (
                    not _owns_pass()
                    or (self._last_ha_version, self._last_integration_version) != previous
                ):
                    return False
                if (
                    validated_files is not None
                    and not await self._async_matches_compatibility_evidence(validated_files)
                ):
                    return False
                return (
                    _owns_pass()
                    and (self._last_ha_version, self._last_integration_version) == previous
                )

            async def _restore_stamp() -> None:
                """Keep a rejected stamp retryable even if compensation fails."""
                self._guard_pass_incomplete = True
                try:
                    await self._async_save_metadata_locked(
                        force=True,
                        raise_errors=True,
                        version_overrides=(self._last_ha_version, self._last_integration_version),
                        version_evidence=previous_evidence,
                    )
                except HomeAssistantError:
                    _LOGGER.warning("Rejected compatibility stamp rollback was not confirmed")

            async def _write_stamp(
                evidence: dict[str, str] | bool | None, phase: Literal["provisional", "publishing"]
            ) -> None:
                """Settle each write before releasing ownership of the store."""
                await _await_owned_task(
                    asyncio.ensure_future(
                        self._async_save_metadata_locked(
                            force=True,
                            raise_errors=True,
                            version_overrides=attempt,
                            version_evidence=evidence,
                            stamp_phase=phase,
                        )
                    )
                )

            staged = False
            try:
                await _write_stamp(True, "provisional")
                staged = True
                accepted = await _check_pass()
                if accepted and validated_files is not None:
                    # Matching hashes alone cannot prove that the guard still
                    # owns the pass after the evidence write.
                    await _write_stamp(validated_files, "provisional")
                    accepted = await _check_pass()
                if accepted:
                    # The final write also yields to file edits and refreshes.
                    # Publish in memory only after checking the settled write.
                    await _write_stamp(validated_files, "publishing")
                    if await _check_pass():
                        self._last_ha_version, self._last_integration_version = attempt
                        self._version_evidence = validated_files
                        return True
            except HomeAssistantError:
                if not staged:
                    return False
            except asyncio.CancelledError:
                await _await_owned_shielded(asyncio.ensure_future(_restore_stamp()))
                raise
            await _await_owned_task(asyncio.ensure_future(_restore_stamp()))
            return False

    async def _apply_request_pacing(self, url: str) -> None:
        """Enforce a random pacing delay between outbound HTTP requests per domain.

        Acquires the pacing lock to calculate a safe send time based on the
        last request timestamp for the target host, then releases the lock
        before sleeping. This keeps concurrent coroutines from sleeping inside
        the lock.

        """
        parsed = urlparse(url)
        domain = parsed.netloc.lower() if parsed.netloc else "unknown"
        async with self._pacing_lock:
            now = time.monotonic()
            if len(self._last_request_times) > 100:
                self._last_request_times = {
                    k: v
                    for k, v in self._last_request_times.items()
                    if k == "_default_" or now - v < 3600
                }
            interval = random.uniform(MIN_SEND_INTERVAL, MAX_SEND_INTERVAL)
            last_time = self._last_request_times.get(
                domain, self._last_request_times.get("_default_", 0.0)
            )
            start_time = max(now, last_time + interval)
            delay = start_time - now
            self._last_request_times[domain] = start_time

        if delay > 0:
            await asyncio.sleep(delay)

    async def _execute_with_redirect_guard(
        self,
        session: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
    ) -> httpx.Response:
        """Perform the HTTP GET with manual redirect following and safety checks.

        Follows up to 20 redirects, validating each new location against the
        safe-hostname allowlist. Deterministic policy violations raise
        BlueprintFetchPolicyError and are not retried.

        Note on 304 responses:
        HTTP 304 Not Modified is technically in the 3xx Redirection class but
        represents a terminal state (conditional success) rather than a resource
        to be followed. This method treats 304 as a final response to ensure it
        is subjected to HTTPS enforcement and to avoid HTTPStatusErrors that
        some client versions raise for unhandled 3xx codes when
        follow_redirects=False.

        Args:
            session: Async HTTP client.
            url: Original request URL.
            headers: Request headers (e.g. If-None-Match).

        Returns:
            The final httpx.Response.

        """
        current_url = url
        current_headers = headers.copy()

        max_redirects = 20
        for _redirect_attempt in range(max_redirects):
            if urlparse(current_url).scheme.lower() != "https" or not await self._is_safe_url(
                current_url
            ):
                _LOGGER.warning("Blocking unsafe URL before request: %s", redact_url(current_url))
                raise BlueprintFetchPolicyError(
                    f"Security violation: Unsafe URL {redact_url(current_url)}"
                )

            response = await self._async_get_bounded_response(
                session,
                current_url,
                current_headers,
            )
            if response.status_code == HTTPStatus.NOT_MODIFIED:
                verify_https_enforcement(response, url)
                return response

            if not response.is_redirect:
                verify_https_enforcement(response, url)
                response.raise_for_status()
                return response

            next_url = response.headers.get("Location")
            if not next_url:
                response.raise_for_status()
                return response

            try:
                next_url = str(response.url.join(next_url))
            except httpx.InvalidURL as err:
                raise BlueprintFetchPolicyError(
                    f"Security violation: Invalid redirect location for {redact_url(url)}"
                ) from err
            if not await self._is_safe_url(next_url):
                _LOGGER.warning("Blocking redirect to unsafe URL: %s", redact_url(next_url))
                raise BlueprintFetchPolicyError(
                    f"Security violation: Redirected to unsafe URL {redact_url(next_url)}"
                )

            current_url = next_url
            current_headers = {
                k: v
                for k, v in current_headers.items()
                if k.lower() in ("if-none-match", "if-modified-since")
            }

        _LOGGER.error("Too many redirects (%d) fetching %s", max_redirects, redact_url(url))
        raise BlueprintFetchPolicyError("Too many redirects")

    @staticmethod
    async def _async_get_bounded_response(
        session: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
    ) -> httpx.Response:
        """Stream one identity-encoded response and enforce the decoded byte ceiling.

        Blueprint downloads intentionally disable content coding. Caller headers are copied,
        but any ``Accept-Encoding`` value is overridden to keep that policy centralized.
        """
        request_headers = httpx.Headers(headers)
        request_headers["Accept-Encoding"] = "identity"
        request = session.build_request(
            "GET",
            url,
            headers=request_headers,
            timeout=REQUEST_TIMEOUT,
        )
        response = await session.send(request, stream=True, follow_redirects=False)
        try:
            declared_length = response.headers.get("Content-Length")
            if declared_length is not None:
                try:
                    parsed_length = int(declared_length)
                except ValueError:
                    parsed_length = -1
                if parsed_length > MAX_RESPONSE_BYTES:
                    raise BlueprintFetchPolicyError(
                        f"Blueprint response exceeds {MAX_RESPONSE_BYTES} byte limit"
                    )

            body = bytearray()
            body_iterator = response.aiter_bytes()
            try:
                async for chunk in body_iterator:
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise BlueprintFetchPolicyError(
                            f"Blueprint response exceeds {MAX_RESPONSE_BYTES} byte limit"
                        )
            finally:
                if close_iterator := getattr(body_iterator, "aclose", None):
                    await close_iterator()

            return httpx.Response(
                status_code=response.status_code,
                headers=response.headers,
                content=bytes(body),
                request=response.request,
                extensions=response.extensions,
            )
        finally:
            await response.aclose()

    @staticmethod
    def _decode_response_text(response: httpx.Response, url: str) -> str:
        """Decode one response as strict UTF-8, accepting an optional BOM."""
        content = response.content
        if not isinstance(content, bytes):
            text = response.text
            if isinstance(text, str):
                return text.removeprefix("\ufeff")
            raise BlueprintFetchPolicyError(
                f"Blueprint response from {redact_url(url)} did not contain bytes"
            )
        try:
            return content.decode("utf-8-sig")
        except UnicodeDecodeError as err:
            raise BlueprintFetchPolicyError(
                f"Blueprint response from {redact_url(url)} is not valid UTF-8"
            ) from err

    @staticmethod
    async def _parse_provider_response(
        response: httpx.Response,
        url: str,
    ) -> str | None:
        """Extract blueprint content from the HTTP response using the matching provider.

        If a provider is registered for the URL, parses its content (handling
        JSON decoding for API endpoints). Falls back to raw response text for
        plain-text sources. Returns None for 304 Not Modified responses.

        Args:
            response: The httpx.Response from the server.
            url: The original URL used to locate the correct provider.

        Returns:
            Blueprint content string, or None for a 304 Not Modified response.

        """
        if response.status_code == HTTPStatus.NOT_MODIFIED:
            return None

        content_type = response.headers.get("Content-Type", "")
        normalized_ct = content_type.split(";", 1)[0].strip().lower()
        decoded_text = BlueprintUpdateCoordinator._decode_response_text(response, url)
        provider = registry.get_provider(str(response.url))
        if provider is None:
            if normalized_ct in (
                "application/yaml",
                "application/x-yaml",
                "text/yaml",
                "text/x-yaml",
                "text/plain",
            ):
                return decoded_text

            raise HomeAssistantError(
                f"Unsupported content type '{content_type}' for YAML blueprint "
                f"at URL '{redact_url(str(response.url))}'. No provider was found for this URL."
            )
        is_json = normalized_ct in ("application/json", "text/json")
        json_data = None
        if is_json:
            try:
                json_data = orjson.loads(decoded_text)
            except orjson.JSONDecodeError as err:
                raise HomeAssistantError(
                    f"Invalid JSON response from provider at {redact_url(url)} "
                    f"(Content-Type: {content_type}): {err}"
                ) from err

        content = provider.parse_content(decoded_text, json_data)
        if content is None:
            if is_json:
                raise HomeAssistantError(
                    f"Failed to extract blueprint content from JSON response at {redact_url(url)}"
                )
            raise HomeAssistantError(
                f"Failed to extract blueprint content from response at {redact_url(url)}"
            )
        return content

    @staticmethod
    def _scan_source_url(path: str, source_url: object) -> str | None:
        """Return the normalized source eligible for tracking by a local scan."""
        if not isinstance(source_url, str) or not source_url.strip():
            _LOGGER.debug(
                "Skipping blueprint at %s: missing or empty 'source_url' in blueprint metadata",
                path,
            )
            return None

        clean_source_url = source_url.strip()
        try:
            parsed_url = urlparse(clean_source_url)
            _ = parsed_url.port
            hostname = parsed_url.hostname
            scheme = parsed_url.scheme.lower()
            if scheme not in ("http", "https") or not hostname:
                _LOGGER.warning(
                    "Skipping blueprint at %s: unsupported or invalid 'source_url' scheme or host "
                    "in blueprint metadata: %s",
                    path,
                    redact_url(clean_source_url),
                )
                return None
        except ValueError as err:
            _LOGGER.warning(
                "Skipping blueprint at %s: malformed 'source_url' in blueprint metadata: %s",
                path,
                err,
            )
            return None

        return clean_source_url

    @staticmethod
    def _parse_blueprint_data(
        path: str,
        content: str,
        relative_path: str | None = None,
        file_hash: str | None = None,
        scan: BlueprintScanContext | None = None,
    ) -> ParsedBlueprintData | None:
        """Parse raw YAML content and extract blueprint metadata if valid.

        If a relative_path is provided, the physical directory structure
        (automation, script, or template) always takes precedence over the
        domain declared in metadata. This ensures 100% parity with Home
        Assistant Core's loading behavior and the integration's background
        refresh logic.

        """
        if scan is not None and relative_path and file_hash:
            cached = scan.previous_cache.get(relative_path)
            if cached is not None and cached["domain"] == relative_path.partition("/")[0]:
                restored: ParsedBlueprintData = {
                    "name": cached["name"],
                    "domain": cached["domain"],
                    "source_url": cached["source_url"],
                    "local_hash": cached["local_hash"],
                    "local_file_hash": file_hash,
                }
                if (
                    _scan_checksum(relative_path, restored) == cached["checksum"]
                    and BlueprintUpdateCoordinator._scan_source_url(path, cached["source_url"])
                    == cached["source_url"]
                ):
                    scan.scan_cache[relative_path] = cached
                    return restored

        bp_info = get_blueprint_block(path, content)
        if bp_info is None:
            return None
        clean_source_url = BlueprintUpdateCoordinator._scan_source_url(
            path, bp_info.get("source_url")
        )
        if clean_source_url is None:
            return None

        raw_name = bp_info.get("name")
        name = (
            raw_name.strip()
            if isinstance(raw_name, str) and raw_name.strip()
            else os.path.basename(path)
        )
        domain = normalize_domain(bp_info.get("domain"))

        if relative_path:
            parts = relative_path.split("/")
            if len(parts) >= 2 and parts[0] in ALLOWED_RELOAD_DOMAINS:
                domain = parts[0]

        parsed: ParsedBlueprintData = {
            "name": name,
            "domain": domain,
            "source_url": clean_source_url,
            "local_hash": hash_content(content, clean_source_url, expected_domain=domain),
            "local_file_hash": (
                file_hash
                if file_hash is not None
                else hashlib.sha256(content.encode("utf-8")).hexdigest()
            ),
        }
        # External inputs can change without changing the file digest. Only
        # cache self-contained revisions, so hits need no further YAML scan.
        if (
            scan is not None
            and relative_path
            and file_hash
            and not _EXTERNAL_YAML_INPUT.search(content)
        ):
            scan.scan_cache[relative_path] = {
                "name": name,
                "domain": domain,
                "source_url": clean_source_url,
                "local_hash": parsed["local_hash"],
                "checksum": _scan_checksum(relative_path, parsed),
            }
        return parsed

    @staticmethod
    def _read_blueprint_file(full_path: str) -> tuple[str, str]:
        """Read and hash one verified regular-file revision without blocking on pipes."""
        content, revision = BlueprintFileStore.read_revision_snapshot(full_path)
        file_hash = revision.content_hash
        if file_hash is None:
            raise FileRevisionMismatchError("Missing hash for scanned blueprint")
        return content, file_hash

    @staticmethod
    def _scan_single_blueprint_file(
        full_path: str,
        context: BlueprintScanContext,
    ) -> BlueprintMetadata | None:
        """Scan and process a single blueprint file."""
        try:
            mode = os.lstat(full_path).st_mode
            if stat.S_ISLNK(mode):
                _LOGGER.debug("Skipping blueprint symlink: %s", full_path)
                return None
            if not stat.S_ISREG(mode):
                return None
        except OSError:
            if not BlueprintFileStore.path_is_absent(full_path):
                context.conflicts.add(full_path)
            return None
        real_full_path = os.path.realpath(full_path)
        try:
            if (
                os.path.commonpath([real_full_path, context.real_blueprint_path])
                != context.real_blueprint_path
            ):
                _LOGGER.warning(
                    "Security alert: Ignoring blueprint symlink outside root: %s",
                    full_path,
                )
                return None
        except (ValueError, OSError):
            _LOGGER.warning("Skipping blueprint with invalid path: %s", full_path)
            return None

        relative_path = get_blueprint_relative_path(context.hass, full_path)
        if not relative_path or not should_include_blueprint(
            relative_path, context.filter_mode, context.selected_set
        ):
            return None

        try:
            content, file_hash = BlueprintUpdateCoordinator._read_blueprint_file(full_path)

            parsed_data = BlueprintUpdateCoordinator._parse_blueprint_data(
                full_path, content, relative_path, file_hash=file_hash, scan=context
            )
            if not parsed_data:
                return None

            backups_count = BlueprintFileStore.count_backups(real_full_path, context.max_backups)
            return {
                **parsed_data,
                "relative_path": relative_path,
                "backups_count": backups_count,
            }
        except UnicodeDecodeError as err:
            _LOGGER.warning("Skipping non-UTF-8 blueprint at %s: %s", full_path, err)
            return None
        except ValueError as err:
            _LOGGER.warning("Skipping invalid blueprint at %s: %s", full_path, err)
            return None
        except FileRevisionMismatchError:
            if not BlueprintFileStore.path_is_absent(full_path):
                context.conflicts.add(full_path)
            _LOGGER.debug("Blueprint revision unavailable during scan: %s", full_path)
            return None
        except OSError:
            _LOGGER.exception("Error reading blueprint at %s", full_path)
            return None

    @staticmethod
    def scan_blueprints(
        hass: HomeAssistant,
        filter_mode: FilterMode,
        selected_blueprints: list[str],
        max_backups: int = DEFAULT_MAX_BACKUPS,
        previous_cache: Mapping[str, _CachedBlueprint] | None = None,
    ) -> dict[str, BlueprintMetadata]:
        """Scan the blueprints directory for YAML files with source_url."""
        started = time.monotonic()
        blueprint_path: str = hass.config.path(BLUEPRINTS_DATA_DIR)
        found_blueprints = _ScannedBlueprints()

        if not BlueprintUpdateCoordinator._scan_directory_exists(blueprint_path):
            _LOGGER.debug("Blueprints directory not found: %s", blueprint_path)
            return found_blueprints

        _LOGGER.debug("Scanning blueprints in: %s", blueprint_path)
        real_blueprint_path = os.path.realpath(blueprint_path)
        selected_set = set(selected_blueprints)

        context = BlueprintScanContext(
            hass=hass,
            real_blueprint_path=real_blueprint_path,
            filter_mode=filter_mode,
            selected_set=selected_set,
            max_backups=max_backups,
            conflicts=found_blueprints.conflicts,
            previous_cache=previous_cache or {},
            scan_cache=found_blueprints.scan_cache,
        )

        for domain in ALLOWED_RELOAD_DOMAINS:
            domain_path = os.path.join(blueprint_path, domain)
            if not BlueprintUpdateCoordinator._scan_directory_exists(domain_path):
                continue

            for root, _, files in os.walk(domain_path):
                for file in files:
                    if not file.lower().endswith(YAML_EXTENSIONS):
                        continue

                    full_path = os.path.join(root, file)
                    if metadata := BlueprintUpdateCoordinator._scan_single_blueprint_file(
                        full_path,
                        context,
                    ):
                        found_blueprints[full_path] = metadata

        if _LOGGER.isEnabledFor(logging.DEBUG):
            hits = sum(
                row is context.previous_cache.get(rel) for rel, row in context.scan_cache.items()
            )
            _LOGGER.debug(
                "Local scan worker: %.1f ms, %d tracked, cache hits=%d, misses=%d, bypassed=%d",
                (time.monotonic() - started) * 1000,
                len(found_blueprints),
                hits,
                len(context.scan_cache) - hits,
                len(found_blueprints) - len(context.scan_cache),
            )
        return found_blueprints

    @staticmethod
    def _execute_restore_file(
        real_path: str,
        version: int,
        max_backups: int,
        validated_content: str | None = None,
        precondition: FileRevisionPrecondition | None = None,
    ) -> tuple[bool, str, int]:
        """Atomic filesystem operation for restoration (runs in executor)."""
        try:
            content = validated_content
            if content is None:
                content = BlueprintFileStore.read_backup(real_path, version)
            result = BlueprintFileStore.install(
                real_path,
                content,
                max_backups,
                create_backup=True,
                precondition=precondition,
                restoring=True,
            )
            return True, "success", result.backups_count
        except FileNotFoundError:
            return False, "missing_backup", 0
        except FileReplacementVerificationError as err:
            _LOGGER.error("Blueprint restore committed but unverified at %s: %s", real_path, err)
            return False, _RESTORE_COMMITTED_UNVERIFIED, 0
        except FileRevisionMismatchError as err:
            _LOGGER.warning("Rejected stale blueprint restore at %s: %s", real_path, err)
            return False, _RESTORE_REVISION_MISMATCH, 0
        except FileClaimRollbackIncompleteError as err:
            _LOGGER.warning("Blueprint restore rollback incomplete at %s: %s", real_path, err)
            return False, _RESTORE_ROLLBACK_INCOMPLETE, 0
        except (OSError, ValueError) as err:
            _LOGGER.exception("Filesystem error during blueprint restoration: %s", err)
            return False, "system_error", 0

    @staticmethod
    def _scan_directory_exists(path: str) -> bool:
        """Treat missing scan directories as absent without hiding I/O failures."""
        try:
            return stat.S_ISDIR(os.stat(path).st_mode)
        except FileNotFoundError:
            return False

    @staticmethod
    def _eligible_blueprint_paths(
        hass: HomeAssistant, include_claim_targets: bool = False
    ) -> list[tuple[str, str, str]]:
        """List eligible blueprint files as (full_path, relative_path, domain)."""
        blueprint_path = hass.config.path(BLUEPRINTS_DATA_DIR)
        if not BlueprintUpdateCoordinator._scan_directory_exists(blueprint_path):
            return []
        real_blueprint_path = os.path.realpath(blueprint_path)
        eligible: list[tuple[str, str, str]] = []
        walk_errors: list[OSError] = []
        for domain in ALLOWED_RELOAD_DOMAINS:
            domain_path = os.path.join(blueprint_path, domain)
            if not BlueprintUpdateCoordinator._scan_directory_exists(domain_path):
                continue
            for root, _, files in os.walk(domain_path, onerror=walk_errors.append):
                for file in files:
                    claim_target = (
                        BlueprintFileStore._parse_claim_target_name(file)
                        if include_claim_targets
                        else None
                    )
                    file = claim_target or file
                    if not file.lower().endswith(YAML_EXTENSIONS):
                        continue
                    full_path = os.path.join(root, file)
                    if claim_target is not None:
                        # A claim protects its original name even if a symlink
                        # now occupies it. Resolve only the containing directory.
                        parent = get_blueprint_relative_path(hass, root)
                        if parent:
                            eligible.append((full_path, f"{parent}/{file}", domain))
                        continue
                    if os.path.islink(full_path):
                        continue
                    real_full_path = os.path.realpath(full_path)
                    try:
                        if (
                            os.path.commonpath([real_full_path, real_blueprint_path])
                            != real_blueprint_path
                        ):
                            continue
                    except (ValueError, OSError):
                        continue
                    try:
                        if not stat.S_ISREG(os.lstat(full_path).st_mode):
                            continue
                    except FileNotFoundError:
                        continue
                    except OSError:
                        # Let the per-file reader report the error.
                        pass
                    relative_path = get_blueprint_relative_path(hass, full_path)
                    if not relative_path:
                        continue
                    eligible.append((full_path, relative_path, domain))
        if walk_errors:
            raise OSError(f"Could not scan blueprint directory: {walk_errors[0]}") from walk_errors[
                0
            ]
        return eligible

    @staticmethod
    def _scan_all_local_blueprint_files_sync(
        hass: HomeAssistant,
    ) -> dict[str, dict[str, object]]:
        """Scan all blueprint files on disk including those without source_url.

        Runs in executor thread pool to avoid blocking the event loop.

        Args:
            hass: HomeAssistant instance.

        Returns:
            Dictionary of blueprint metadata indexed by full file path.

        """
        found: dict[str, dict[str, object]] = {}

        eligible = BlueprintUpdateCoordinator._eligible_blueprint_paths(hass)
        for full_path, relative_path, domain in eligible:
            try:
                content, file_hash = BlueprintUpdateCoordinator._read_blueprint_file(full_path)
                bp_dict: dict[str, object] = {}
                with contextlib.suppress(HomeAssistantError):
                    parsed = yaml_util.parse_yaml(content)
                    if isinstance(parsed, dict):
                        bp_dict = parsed
                bp_info = bp_dict.get("blueprint")
                if not isinstance(bp_info, dict):
                    bp_info = {}

                raw_name = bp_info.get("name")
                name = (
                    raw_name.strip()
                    if isinstance(raw_name, str) and raw_name.strip()
                    else os.path.basename(full_path)
                )
                source_url = bp_info.get("source_url")
                clean_url = (
                    source_url.strip() if isinstance(source_url, str) and source_url.strip() else ""
                )
                func_domain = normalize_domain(bp_info.get("domain") or domain)

                found[full_path] = {
                    "name": name,
                    "domain": func_domain,
                    "source_url": clean_url,
                    "relative_path": relative_path,
                    "path": full_path,
                    "content": content,
                    "local_file_hash": file_hash,
                    "local_hash": (
                        hash_content(content, clean_url, expected_domain=func_domain)
                        if clean_url
                        else file_hash
                    ),
                }
            except (HomeAssistantError, ValueError, OSError) as err:
                _LOGGER.warning(
                    "Failed to read local blueprint file %s during scan: %s",
                    full_path,
                    err,
                )
                found[full_path] = {
                    "name": os.path.basename(full_path),
                    "domain": domain,
                    "relative_path": relative_path,
                    "path": full_path,
                    "scan_error": str(err),
                }

        return found

    async def async_scan_all_local_blueprint_files(self) -> dict[str, dict[str, object]]:
        """Discover all installed local blueprints without event-loop blocking.

        Returns:
            Dictionary mapping full paths to blueprint metadata dictionaries.

        """
        return await self.hass.async_add_executor_job(
            self._scan_all_local_blueprint_files_sync, self.hass
        )

    async def _async_run_baseline_validation(
        self,
        blueprint_dict: dict[str, object],
        blueprint_obj: Blueprint,
        relative_path: str,
        domain: FunctionalDomain,
        diagnostics: ValidationDiagnostics,
    ) -> None:
        """Run baseline validation with dummy inputs, diffing configs to capture migrations.

        Args:
            blueprint_dict: Parsed blueprint dictionary.
            blueprint_obj: Blueprint instance.
            relative_path: Relative blueprint path.
            domain: Blueprint functional domain.
            diagnostics: Validation diagnostics collector.

        """
        substituted_baseline = self._derive_substituted_baseline_config(
            blueprint_dict, blueprint_obj, relative_path, domain, derive_for_empty_defaults=True
        )
        if substituted_baseline is None:
            return
        input_cfg = copy.deepcopy(substituted_baseline)
        synthetic_values = extract_synthetic_dummy_values(
            blueprint_dict, include_empty_defaults=True
        )
        try:
            validated_cfg = await self._async_run_domain_validator(
                domain, relative_path, substituted_baseline
            )
            if validated_cfg:
                diff_structural_configs(input_cfg, validated_cfg, diagnostics)
        except (vol.Invalid, HomeAssistantError) as err:
            if is_dummy_validation_error(err, synthetic_values, substituted_baseline):
                _LOGGER.debug(
                    "Baseline validation skipped domain checks for %s due to dummy input: %s",
                    relative_path,
                    err,
                )
                return
            raise

    @staticmethod
    def _derive_substituted_baseline_config(
        blueprint_dict: dict[str, object],
        blueprint_obj: Blueprint,
        relative_path: str,
        domain: FunctionalDomain,
        derive_for_empty_defaults: bool = False,
    ) -> dict[str, object] | None:
        """Construct dummy inputs and generate substituted baseline configuration.

        Args:
            blueprint_dict: Parsed blueprint dictionary.
            blueprint_obj: Instantiated Blueprint object.
            relative_path: Relative blueprint path.
            domain: Functional domain of the blueprint.
            derive_for_empty_defaults: Whether to derive dummy values for inputs
                having empty or invalid default values.

        Returns:
            Substituted baseline configuration dictionary, or None if the blueprint
            lacks an executable structure or dummy inputs could not be derived.
            Empty action/service defaults use dummy values to preserve warning-only handling.

        """
        has_executable_structure = (
            (
                domain == FunctionalDomain.AUTOMATION
                and (
                    ("trigger" in blueprint_dict or "triggers" in blueprint_dict)
                    and (
                        "action" in blueprint_dict
                        or "actions" in blueprint_dict
                        or "sequence" in blueprint_dict
                    )
                )
            )
            or (domain == FunctionalDomain.SCRIPT and CONF_SEQUENCE in blueprint_dict)
            or (
                domain == FunctionalDomain.TEMPLATE
                and any(k in blueprint_dict for k in ("sensor", "binary_sensor", "template"))
            )
        )
        if not has_executable_structure:
            return None

        bp_meta = blueprint_dict.get("blueprint")
        input_meta = bp_meta.get(CONF_INPUT) if isinstance(bp_meta, Mapping) else None
        input_configs = extract_input_configs(input_meta)
        service_inputs = {
            entry.input_name
            for entry in extract_synthetic_dummy_values(
                blueprint_dict, include_empty_defaults=True
            ).entries
            if any(path and path[-1] in (CONF_ACTION, CONF_SERVICE) for path in entry.paths)
        }
        dummy_inputs: dict[str, object] = {}
        for input_name, input_cfg in input_configs.items():
            if CONF_DEFAULT in input_cfg:
                if not derive_for_empty_defaults and input_name not in service_inputs:
                    continue
                if input_cfg[CONF_DEFAULT] is None or not is_invalid_for_input_default(
                    input_cfg[CONF_DEFAULT], input_cfg
                ):
                    continue
            dummy_val = derive_dummy_input_value(input_name, input_cfg, blueprint_dict)
            if dummy_val is None:
                if CONF_DEFAULT in input_cfg:
                    continue
                return None
            dummy_inputs[input_name] = dummy_val
        baseline_config: dict[str, object] = {
            "use_blueprint": {
                "path": relative_path,
                "input": dummy_inputs,
            }
        }
        baseline_inputs = BlueprintInputs(blueprint_obj, baseline_config)
        baseline_inputs.validate()
        substituted_baseline: dict[str, object] = baseline_inputs.async_substitute()
        return substituted_baseline

    @staticmethod
    def _resolve_learn_more_url(
        source_url: str,
        report: CompatibilityReport,
        ha_version: str,
    ) -> tuple[str | None, str | None, str | None]:
        """Resolve primary learn more URL, upstream bug report URL, and official HA docs URL.

        Args:
            source_url: Blueprint source URL.
            report: Discovered compatibility report.
            ha_version: Current Home Assistant version string.

        Returns:
            Tuple of (primary_learn_more_url, author_report_url, ha_docs_url).

        """
        ha_docs_url: str | None = None

        author_report_url = registry.get_report_url(source_url) if source_url else None
        all_text = " ".join(
            report.errors
            + report.warnings
            + list(report.renamed_keys.keys())
            + list(report.renamed_keys.values())
        ).lower()
        if "service" in all_text and "action" in all_text:
            ha_docs_url = URL_HA_DOCS_ACTIONS
        elif "math." in all_text or "math" in all_text:
            ha_docs_url = URL_HA_DOCS_TEMPLATING_MATH
        elif "float" in all_text or "int" in all_text:
            ha_docs_url = URL_HA_DOCS_TEMPLATING_NUMERIC
        elif "target" in all_text:
            ha_docs_url = URL_HA_DOCS_TARGETING
        else:
            ha_docs_url = URL_HA_DOCS_BLUEPRINT_DEFAULT

        primary_url = ha_docs_url or author_report_url
        return primary_url, author_report_url, ha_docs_url

    @staticmethod
    def get_incompatible_issue_id(
        relative_path: str, domain: str | FunctionalDomain | None = None
    ) -> str:
        """Return the deterministic repair issue ID for an incompatible blueprint.

        Args:
            relative_path: Relative path of the blueprint.
            domain: Domain of the blueprint.

        Returns:
            Deterministic repair issue ID string.

        """
        normalized_rel = relative_path.replace("\\", "/").strip("/")
        norm_domain: str | None = None
        if isinstance(domain, FunctionalDomain):
            norm_domain = domain.value
        elif isinstance(domain, str) and domain.strip():
            norm_domain = domain.strip().lower()

        if norm_domain and not normalized_rel.startswith(f"{norm_domain}/"):
            normalized_rel = f"{norm_domain}/{normalized_rel}"
        path_hash = hashlib.sha256(normalized_rel.encode("utf-8")).hexdigest()[:16]
        return f"{RepairIssueType.INCOMPATIBLE_BLUEPRINT}_{path_hash}"

    @staticmethod
    def _is_incompatible_blueprint_issue(iss_domain: str, iss_id: str, issue_entry: object) -> bool:
        """Determine if an issue matches an incompatible blueprint issue.

        Args:
            iss_domain: Issue domain string.
            iss_id: Issue ID string.
            issue_entry: Issue registry entry object.

        Returns:
            True if the issue is a verified incompatible blueprint issue.

        """
        if iss_domain != DOMAIN:
            return False

        prefix = f"{RepairIssueType.INCOMPATIBLE_BLUEPRINT.value}_"
        if not iss_id.startswith(prefix):
            return False

        suffix = iss_id[len(prefix) :]
        if len(suffix) != 16 or any(c not in "0123456789abcdef" for c in suffix):
            return False

        if issue_entry is not None:
            trans_key = getattr(issue_entry, "translation_key", None)
            if (
                isinstance(trans_key, str)
                and trans_key != RepairIssueType.INCOMPATIBLE_BLUEPRINT.value
            ):
                return False

            data = getattr(issue_entry, "data", None)
            if isinstance(data, dict):
                if data.get("issue_type") != RepairIssueType.INCOMPATIBLE_BLUEPRINT.value:
                    return False
                if rel_path := data.get("relative_path"):
                    expected_id = BlueprintUpdateCoordinator.get_incompatible_issue_id(
                        str(rel_path), normalize_domain(data.get("domain"))
                    )
                    if iss_id != expected_id:
                        return False

        return True

    def _async_create_incompatibility_issue(
        self,
        path: str,
        report: CompatibilityReport,
        info: Mapping[str, object] | None = None,
        candidate: tuple[str, str] | None = None,
    ) -> None:
        """Raise a Home Assistant repair issue for an incompatible or deprecated blueprint.

        Args:
            path: Full path to blueprint file.
            report: Compatibility report.
            info: Optional scanned blueprint info.
            candidate: Optional tuple of (modernized_content, diff_text).

        """
        if not report.severity:
            return

        info_dict = dict(info) if info else (self.data.get(path) or {})
        relative_path_obj = info_dict.get("relative_path")
        relative_path = (
            str(relative_path_obj)
            if relative_path_obj
            else get_blueprint_relative_path(self.hass, path)
        )
        if not relative_path:
            return

        name = str(info_dict.get("name") or relative_path)
        source_url = str(info_dict.get("source_url") or "")
        domain_obj = info_dict.get("domain")
        domain = normalize_domain(domain_obj) if domain_obj else None
        domain_str = domain.value if domain else ""

        issue_id = self.get_incompatible_issue_id(relative_path, domain)
        ha_version = get_ha_version(self.hass)

        error_summary = "\n".join(f"- {e}" for e in (report.errors or report.warnings))
        affected_entities_str = (
            ", ".join(report.affected_entities)
            if report.affected_entities
            else "None (standalone blueprint)"
        )
        links: list[str] = []
        if report.author_report_url:
            links.append(f"[Report to Blueprint Author]({report.author_report_url})")
        if report.ha_docs_url:
            links.append(f"[Official Documentation]({report.ha_docs_url})")
        resource_links = "\n".join(f"- {link}" for link in links) if links else "None"

        diag_snippet = (
            f"Blueprint: {name} ({relative_path})\n"
            f"HA Version: {ha_version}\n"
            f"Severity: {report.severity.value}\n"
            f"Issues:\n{error_summary}"
        )

        local_hash = str(info_dict.get("local_hash") or info_dict.get("local_file_hash") or "")
        candidate_source_file_hash = (
            str(info_dict.get("local_file_hash") or info_dict.get("local_hash") or "")
            if candidate
            else None
        )

        ir.async_create_issue(
            hass=self.hass,
            domain=DOMAIN,
            issue_id=issue_id,
            is_fixable=True,
            is_persistent=False,
            learn_more_url=report.learn_more_url,
            severity=(
                ir.IssueSeverity.ERROR
                if report.severity == IncompatibilitySeverity.BREAKING
                else ir.IssueSeverity.WARNING
            ),
            translation_key=RepairIssueType.INCOMPATIBLE_BLUEPRINT,
            translation_placeholders={
                "name": name,
                "path": relative_path,
                "ha_version": ha_version,
                "error_summary": error_summary,
                "affected_entities": affected_entities_str,
                "resource_links": resource_links,
                "diagnostic_snippet": diag_snippet,
                "breaks_in_ha_version": report.breaks_in_ha_version or "a future release",
            },
            data={
                "config_entry_id": self.config_entry.entry_id if self.config_entry else None,
                "issue_type": RepairIssueType.INCOMPATIBLE_BLUEPRINT.value,
                "path": path,
                "relative_path": relative_path,
                "domain": domain_str,
                "name": name,
                "source_url": source_url,
                "local_hash": local_hash,
                "severity": report.severity.value,
                "errors": "\n".join(report.errors) if report.errors else None,
                "warnings": "\n".join(report.warnings) if report.warnings else None,
                "affected_entities": (
                    ",".join(report.affected_entities) if report.affected_entities else None
                ),
                "breaks_in_ha_version": report.breaks_in_ha_version,
                "renamed_keys": (
                    orjson.dumps(stringify_keys(report.renamed_keys)).decode("utf-8")
                    if report.renamed_keys
                    else None
                ),
                "learn_more_url": report.learn_more_url,
                "author_report_url": report.author_report_url,
                "ha_docs_url": report.ha_docs_url,
                "has_auto_fix": "true" if candidate else "false",
                "candidate_content": candidate[0] if candidate else None,
                "diff_text": candidate[1] if candidate else None,
                "candidate_source_file_hash": candidate_source_file_hash,
            },
        )

    def _async_delete_incompatibility_issue(self, path: str) -> None:
        """Delete any incompatibility repair issue for the given blueprint path.

        Args:
            path: Full path to blueprint file.

        """
        info = self.data.get(path, {})
        relative_path_obj = info.get("relative_path")
        domain_obj = info.get("domain")
        domain = normalize_domain(domain_obj) if domain_obj else None
        relative_path = (
            str(relative_path_obj)
            if relative_path_obj
            else get_blueprint_relative_path(self.hass, path)
        )
        if relative_path:
            issue_id = self.get_incompatible_issue_id(relative_path, domain)
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    @callback
    def _async_migrate_persistent_incompatibility_issues(self) -> int:
        """Remove previously persisted incompatibility issues so they are rechecked fresh.

        Returns:
            The number of persistent incompatibility issues removed.

        """
        issue_registry = ir.async_get(self.hass)
        removed_count = 0
        for (iss_domain, iss_id), issue_entry in list(issue_registry.issues.items()):
            if (
                iss_domain == DOMAIN
                and self._is_incompatible_blueprint_issue(iss_domain, iss_id, issue_entry)
                and getattr(issue_entry, "is_persistent", False) is True
            ):
                ir.async_delete_issue(self.hass, DOMAIN, iss_id)
                removed_count += 1

        return removed_count

    @callback
    def async_clear_incompatibility_issues(self) -> None:
        """Purge all blueprint incompatibility repair issues from the issue registry."""
        issue_registry = ir.async_get(self.hass)
        for (iss_domain, iss_id), issue_entry in list(issue_registry.issues.items()):
            if iss_domain == DOMAIN and self._is_incompatible_blueprint_issue(
                iss_domain, iss_id, issue_entry
            ):
                ir.async_delete_issue(self.hass, DOMAIN, iss_id)

    async def async_validate_local_blueprint_compatibility(
        self,
        rel_path: str,
        full_path: str,
        content: str,
    ) -> CompatibilityReport:
        """Inspect blueprint for compatibility with the running Home Assistant Core version.

        Args:
            rel_path: Relative blueprint path.
            full_path: Full filesystem path.
            content: Raw blueprint YAML content.

        Returns:
            CompatibilityReport describing severity, errors, warnings, and links.

        """
        report = CompatibilityReport()
        parts = rel_path.split("/", 1)
        domain = normalize_domain(parts[0]) if len(parts) > 1 else FunctionalDomain.AUTOMATION

        # Step A & B: Parse YAML & schema validation
        try:
            blueprint_dict = yaml_util.parse_yaml(content)
        except Exception as err:
            report.errors.append(f"Invalid YAML syntax: {err}")
            report.severity = IncompatibilitySeverity.BREAKING
            return report

        if not isinstance(blueprint_dict, dict):
            report.errors.append("Invalid blueprint structure: root must be a mapping")
            report.severity = IncompatibilitySeverity.BREAKING
            return report

        # Template AST & Jinja2 sandbox check
        tmpl_err = await self._async_validate_templates_with_fresh_fallback(blueprint_dict)

        if tmpl_err:
            report.errors.append(f"Template compatibility error at {tmpl_err[0]}: {tmpl_err[1]}")

        # Blueprint construction applies Core's domain schema. Its validate()
        # method checks the running Core version against the blueprint metadata.
        schema = get_blueprint_schema(domain)
        try:
            blueprint_obj = Blueprint(blueprint_dict, expected_domain=domain, schema=schema)
        except Exception as err:
            report.errors.append(f"Failed to instantiate Blueprint: {err}")
            report.severity = IncompatibilitySeverity.BREAKING
            return report

        if bp_errors := blueprint_obj.validate():
            for bp_err in bp_errors:
                if bp_err not in report.errors:
                    report.errors.append(bp_err)

        # Step C & D: Consumer validation & Structural diagnostics
        consumers = self._get_blueprint_consumers(rel_path) or []
        report.affected_entities = consumers
        full_configs = self._get_entities_configs(consumers) if consumers else {}

        try:
            async with capture_structural_validation_diagnostics(self.hass) as diagnostics:
                if full_configs:
                    for eid, cfg in full_configs.items():
                        input_cfg: dict[str, object] | None = None
                        try:
                            inputs = BlueprintInputs(blueprint_obj, cfg)
                            inputs.validate()
                            raw_sub = inputs.async_substitute()
                            input_cfg = copy.deepcopy(raw_sub)
                            validated_cfg = await self._async_run_domain_validator(
                                domain, eid, raw_sub
                            )
                            if validated_cfg:
                                diff_structural_configs(input_cfg, validated_cfg, diagnostics)
                        except (vol.Invalid, HomeAssistantError) as err:
                            report.errors.append(
                                f"{eid}: {format_validation_error(err, config=input_cfg)}"
                            )
                        except Exception as err:
                            report.errors.append(f"{eid}: Validation error: {err}")
                else:
                    try:
                        await self._async_run_baseline_validation(
                            blueprint_dict, blueprint_obj, rel_path, domain, diagnostics
                        )
                    except (vol.Invalid, HomeAssistantError) as err:
                        synthetic_values = extract_synthetic_dummy_values(
                            blueprint_dict, include_empty_defaults=True
                        )
                        substituted_baseline = self._derive_substituted_baseline_config(
                            blueprint_dict,
                            blueprint_obj,
                            rel_path,
                            domain,
                            derive_for_empty_defaults=True,
                        )
                        if is_dummy_validation_error(err, synthetic_values, substituted_baseline):
                            _LOGGER.debug(
                                "Ignoring baseline validation failure for %s "
                                "due to dummy input: %s",
                                rel_path,
                                err,
                            )
                        else:
                            report.errors.append(
                                "Baseline validation failed: "
                                f"{format_validation_error(err, config=substituted_baseline)}"
                            )
                    except Exception as err:
                        report.errors.append(f"Baseline validation error: {err}")

            # Collect diagnostics
            report.renamed_keys.update(diagnostics.renamed_keys)
            for item in diagnostics.reports:
                kwargs = item[1]
                what = kwargs.get("what")
                if breaks_in := kwargs.get("breaks_in_ha_version"):
                    report.breaks_in_ha_version = str(breaks_in)
                if what:
                    report.warnings.append(str(what))

            for issue in diagnostics.new_issues:
                if issue.breaks_in_ha_version:
                    report.breaks_in_ha_version = str(issue.breaks_in_ha_version)
                if issue.issue_id:
                    report.warnings.append(f"Home Assistant issue: {issue.issue_id}")

            for dep_k in diagnostics.deprecated_keys:
                report.warnings.append(f"Deprecated key used: '{dep_k}'")

        except Exception as err:
            _LOGGER.exception("Unexpected error during structural validation: %s", err)
            report.errors.append(f"Diagnostics error: {err}")

        # Step E: Severity classification
        if report.errors:
            report.severity = IncompatibilitySeverity.BREAKING
        elif report.warnings or report.breaks_in_ha_version:
            report.severity = IncompatibilitySeverity.DEPRECATION
        else:
            report.severity = None

        # Resolve URLs
        source_url = ""
        bp_meta = blueprint_dict.get("blueprint")
        if isinstance(bp_meta, dict):
            s_url = bp_meta.get("source_url")
            if isinstance(s_url, str):
                source_url = s_url

        primary_url, author_url, docs_url = self._resolve_learn_more_url(
            source_url, report, get_ha_version(self.hass)
        )
        report.learn_more_url = primary_url
        report.author_report_url = author_url
        report.ha_docs_url = docs_url

        return report

    def _validate_modernization_roundtrip(
        self,
        orig_parsed: object,
        mod_parsed: object,
        dynamic_replacements: Mapping[str, str] | None = None,
    ) -> bool:
        """Validate structural AST round-trip preservation after modernization.

        Ensures that non-modernized metadata, inputs, and configurations remain
        intact and that transformations only affect intended schema elements.

        Args:
            orig_parsed: Parsed YAML dictionary before modernization.
            mod_parsed: Parsed YAML dictionary after modernization.
            dynamic_replacements: Optional map of old key names to new replacement keys.

        Returns:
            True if candidate passes structural round-trip validation, False otherwise.

        """
        if not isinstance(orig_parsed, dict) or not isinstance(mod_parsed, dict):
            return False

        if orig_parsed.get(CONF_BLUEPRINT) != mod_parsed.get(CONF_BLUEPRINT):
            return False

        if any(
            key in orig_parsed and orig_parsed[key] != mod_parsed.get(key)
            for key in BLUEPRINT_ROUNDTRIP_INVARIANT_KEYS
        ):
            return False

        dynamic_keys = set(dynamic_replacements.keys()) if dynamic_replacements else set()
        return not any(
            (
                key not in ACTION_PATH_SEGMENTS
                and key not in TRIGGER_PATH_SEGMENTS
                and key not in dynamic_keys
                and (key not in mod_parsed or mod_parsed[key] != val)
            )
            for key, val in orig_parsed.items()
        )

    async def async_generate_modernized_candidate(
        self,
        rel_path: str,
        full_path: str,
        content: str,
        domain: FunctionalDomain,
        dynamic_replacements: dict[str, str] | None = None,
    ) -> tuple[str, str] | None:
        """Generate in-memory modernized blueprint candidate and unified diff.

        Candidate is validated against Home Assistant Core. If breaking errors
        remain, candidate is rejected and None is returned. Disk files are
        never modified.

        Args:
            rel_path: Relative blueprint path.
            full_path: Full file path.
            content: Current blueprint file content.
            domain: Blueprint functional domain.
            dynamic_replacements: Optional key migrations discovered during validation.

        Returns:
            Tuple of (candidate_content, diff_text) if successful, None otherwise.

        """
        try:
            orig_parsed = yaml_util.parse_yaml(content)
        except Exception as err:
            _LOGGER.debug("Original blueprint %s cannot be parsed: %s", rel_path, err)
            return None

        if unsupported_reason := detect_unsupported_yaml_constructs(content):
            _LOGGER.debug(
                "Blueprint %s rejected for auto-fix candidate: %s",
                rel_path,
                unsupported_reason,
            )
            return None

        # Modernization is CPU-bound (repeated whole-document YAML composes);
        # keep it off the event loop so a large blueprint cannot stall HA.
        modernized: str = await self.hass.async_add_executor_job(
            modernize_legacy_blueprint_yaml,
            content,
            domain,
            dynamic_replacements,
            self._template_environment(Template("{{ none }}", self.hass)),
        )
        if modernized == content:
            return None

        try:
            mod_parsed = yaml_util.parse_yaml(modernized)
        except Exception as err:
            _LOGGER.debug(
                "Modernized blueprint candidate %s failed YAML parsing: %s", rel_path, err
            )
            return None

        if not self._validate_modernization_roundtrip(
            orig_parsed, mod_parsed, dynamic_replacements=dynamic_replacements
        ):
            _LOGGER.debug(
                "Modernized blueprint candidate %s failed round-trip structural validation",
                rel_path,
            )
            return None

        # Validate candidate
        report = await self.async_validate_local_blueprint_compatibility(
            rel_path, full_path, modernized
        )
        if report.severity == IncompatibilitySeverity.BREAKING:
            _LOGGER.debug(
                "Rejected auto-fix candidate for %s: still has breaking errors: %s",
                rel_path,
                report.errors,
            )
            return None

        diff_lines = list(
            unified_diff(
                content.splitlines(keepends=True),
                modernized.splitlines(keepends=True),
                fromfile=f"a/{rel_path}",
                tofile=f"b/{rel_path}",
            )
        )
        diff_text = "".join(diff_lines)
        return modernized, diff_text

    @callback
    def async_schedule_post_update_compatibility_guard(
        self, force: bool = False
    ) -> asyncio.Task | None:
        """Schedule post-HA-update compatibility check as a background task.

        Args:
            force: If True, cancel any running pass and run a fresh one.

        Returns:
            Created or currently running asyncio.Task, or None if disabled.
        """
        if getattr(self, "_shutdown_requested", False):
            # A shutting-down coordinator must not resurrect background work
            # (e.g. an options listener racing unload): the cancel generation
            # was already bumped by shutdown, so a new pass would not abort.
            _LOGGER.debug("Post-HA-update compatibility guard not scheduled: shutting down")
            return None
        if not self.check_compatibility and not force:
            _LOGGER.debug("Post-HA-update compatibility guard is disabled")
            return None

        previous_task = self._post_ha_update_task
        if previous_task and not previous_task.done() and not force:
            _LOGGER.debug("Post-HA-update compatibility guard task is already running")
            return previous_task
        if previous_task and not previous_task.done():
            # A successor can be cancelled before it even starts its shielded wait.
            self._guard_predecessors.add(previous_task)
            previous_task.add_done_callback(self._guard_predecessors.discard)

        async def _run_guard() -> None:
            """Cancel the predecessor if forced, then run the guard pass."""
            try:
                if force and previous_task is not None and not previous_task.done():
                    previous_task.cancel()
                    # Shielded wait: the predecessor's own cancellation is
                    # absorbed so this forced successor can run, while our
                    # own cancellation propagates (distinguished via
                    # ``cancelling()``: predecessor-finished cancellation
                    # leaves it at zero, ours leaves it positive). The
                    # wait lives inside the cleanup scope below so a
                    # propagated cancellation still clears the task ref.
                    while not previous_task.done():
                        try:
                            await asyncio.shield(previous_task)
                        except asyncio.CancelledError:
                            current_task = asyncio.current_task()
                            if current_task is not None and current_task.cancelling():
                                raise
                            if previous_task.done():
                                break
                            raise
                        except Exception:
                            break
                    current_task = asyncio.current_task()
                    if current_task is not None and current_task.cancelling():
                        raise asyncio.CancelledError
                await self.async_run_post_update_compatibility_guard(force=force)
            except asyncio.CancelledError:
                _LOGGER.debug("Post-HA-update compatibility guard task was cancelled")
                raise
            except Exception as err:
                _LOGGER.exception(
                    "Unexpected error in post-HA-update blueprint compatibility check: %s",
                    err,
                )
            finally:
                if asyncio.current_task() is self._post_ha_update_task:
                    self._post_ha_update_task = None

        guard_task = self.hass.async_create_background_task(
            _run_guard(),
            name=f"{DOMAIN}_post_ha_update_check",
        )
        self._post_ha_update_task = guard_task
        # An eagerly completed task already ran its cleanup before the
        # assignment above; clear the stale slot so it cannot linger.
        if guard_task.done() and self._post_ha_update_task is guard_task:
            self._post_ha_update_task = None
        return guard_task

    async def async_cancel_post_update_compatibility_guard(self) -> None:
        """Cancel and await the running guard pass, preserving any replacement."""
        # Invalidate even untracked manual runs before touching the task.
        self._guard_cancel_generation = getattr(self, "_guard_cancel_generation", 0) + 1
        task = self._post_ha_update_task
        draining = {prior for prior in self._guard_predecessors if not prior.done()}
        if task is not None and not task.done():
            draining.add(task)
        if not draining:
            return
        for guard in draining:
            if not guard.cancelling():
                guard.cancel()
        # Wait for guard cleanup without forwarding or swallowing caller cancellation.
        await asyncio.wait(draining)
        if self._post_ha_update_task is task:
            self._post_ha_update_task = None
        if task is not None and task in draining and not task.cancelled():
            task.result()

    async def async_run_post_update_compatibility_guard(self, force: bool = False) -> None:
        """Run compatibility guard check across all installed local blueprints.

        The whole pass reruns when a refresh lands during it, so findings
        and the HA version are never persisted from a stale scan.

        Args:
            force: If True, execute check even if version hasn't changed.
        """
        if not self.check_compatibility and not force:
            _LOGGER.debug("Post-HA-update compatibility guard is disabled")
            return

        # Capture the generation before waiting for the lock: a disable
        # (or unload/shutdown) landing while this request queues must
        # invalidate it instead of being adopted as its starting point.
        # A request started after that transition captures the new
        # generation and may still run with ``force=True``.
        cancel_generation = self._guard_cancel_generation
        async with self._post_ha_update_lock:
            if cancel_generation != self._guard_cancel_generation:
                self._guard_pass_incomplete = True
                _LOGGER.debug("Compatibility guard request superseded while waiting for lock")
                return
            should_run = await self.async_check_ha_version_update(force=force)
            if not should_run:
                _LOGGER.debug(
                    "Skipping post-HA-update compatibility guard; no version change detected"
                )
                return

            _LOGGER.info(
                "Running post-HA-update blueprint compatibility guard for version %s",
                get_ha_version(self.hass),
            )

            async def _matches_scanned_revision(
                full_path: str, scanned_info: Mapping[str, object]
            ) -> bool:
                """Return whether the file still has the hash and revision scanned."""
                real_path = os.path.realpath(full_path)
                if real_path in self._inflight_counts:
                    return False
                expected_hash = scanned_info.get("local_file_hash")
                if not isinstance(expected_hash, str):
                    return True
                revision = self._file_revisions.get(real_path, 0)
                try:
                    current_hash = await self.hass.async_add_executor_job(
                        self._file_store.hash_file_if_regular,
                        full_path,
                    )
                except (OSError, FileRevisionMismatchError):
                    return False
                if (
                    real_path in self._inflight_counts
                    or self._file_revisions.get(real_path, 0) != revision
                ):
                    return False
                return current_hash == expected_hash

            completed_cleanly = False
            pass_generation: int | None = None
            validated_files: dict[str, str] = {}
            try:
                while True:
                    if cancel_generation != self._guard_cancel_generation:
                        self._guard_pass_incomplete = True
                        _LOGGER.debug("Compatibility guard cancelled by disable; aborting pass")
                        break
                    pass_generation = self._refresh_generation
                    mutation_epochs = dict(self._scan_mutation_epochs)
                    inflight_paths = set(self._inflight_counts)
                    has_failures = False
                    # Issue changes are collected, not applied, until the
                    # generation recheck passes: a refresh landing mid-pass
                    # discards the whole stale changeset and reruns.
                    pending_creates: list[
                        tuple[
                            str,
                            CompatibilityReport,
                            Mapping[str, object],
                            tuple[str, str] | None,
                            dict[str, object],
                        ]
                    ] = []
                    pending_deletes: list[tuple[str, Mapping[str, object]]] = []
                    try:
                        all_blueprints = await self.async_scan_all_local_blueprint_files()
                    except OSError as err:
                        self._guard_pass_incomplete = True
                        _LOGGER.warning(
                            "Compatibility guard scan incomplete; withholding clean completion: %s",
                            err,
                        )
                        break

                    for full_path, bp_info in all_blueprints.items():
                        await asyncio.sleep(0)  # Yield to event loop
                        if cancel_generation != self._guard_cancel_generation:
                            break
                        if not isinstance(bp_info, dict) or bp_info.get("scan_error"):
                            has_failures = True
                            continue
                        rel_path_obj = bp_info.get("relative_path")
                        rel_path = (
                            str(rel_path_obj)
                            if rel_path_obj
                            else get_blueprint_relative_path(self.hass, full_path)
                        )
                        if not rel_path:
                            _LOGGER.debug(
                                "Ignoring invalid or unsafe blueprint path during "
                                "post-update compatibility check: %s",
                                full_path,
                            )
                            continue
                        content = str(bp_info.get("content") or "")
                        domain = normalize_domain(bp_info.get("domain"))
                        local_hash = str(
                            bp_info.get("local_hash") or bp_info.get("local_file_hash") or ""
                        )
                        if not await _matches_scanned_revision(full_path, bp_info):
                            has_failures = True
                            _LOGGER.debug(
                                "Skipping stale compatibility scan revision for %s", full_path
                            )
                            continue

                        try:
                            async with asyncio.timeout(_POST_UPDATE_GUARD_TIMEOUT):
                                persisted_meta = self._persisted_metadata.get(rel_path) or {}
                                dismissed_data = persisted_meta.get("dismissed_warning")
                                current_ha_version = get_ha_version(self.hass)
                                if isinstance(dismissed_data, dict) and (
                                    local_hash != dismissed_data.get("dismissed_at_hash")
                                    or current_ha_version
                                    != dismissed_data.get("dismissed_at_ha_version")
                                ):
                                    raw_hash = bp_info.get("local_file_hash")
                                    await self.async_set_dismissed_warning(
                                        rel_path,
                                        full_path,
                                        expected_dismissal=dict(dismissed_data),
                                        expected_cancel_generation=cancel_generation,
                                        expected_file_hash=raw_hash
                                        if isinstance(raw_hash, str)
                                        else None,
                                    )
                                if cancel_generation != self._guard_cancel_generation:
                                    break
                                report = await self.async_validate_local_blueprint_compatibility(
                                    rel_path, full_path, content
                                )
                                if cancel_generation != self._guard_cancel_generation:
                                    break
                                if not await _matches_scanned_revision(full_path, bp_info):
                                    has_failures = True
                                    _LOGGER.debug(
                                        "Skipping stale compatibility findings for %s",
                                        full_path,
                                    )
                                    continue
                                if not report.severity:
                                    pending_deletes.append((full_path, bp_info))
                                    continue

                                persisted_meta = self._persisted_metadata.get(rel_path) or {}
                                dismissed_now = persisted_meta.get("dismissed_warning")
                                if (
                                    report.severity == IncompatibilitySeverity.DEPRECATION
                                    and isinstance(dismissed_now, dict)
                                    and dismissed_now.get("dismissed_at_hash") == local_hash
                                    and dismissed_now.get("dismissed_at_ha_version")
                                    == current_ha_version
                                ):
                                    continue
                                candidate = await self.async_generate_modernized_candidate(
                                    rel_path,
                                    full_path,
                                    content,
                                    domain,
                                    dynamic_replacements=report.renamed_keys,
                                )
                                if not await _matches_scanned_revision(full_path, bp_info):
                                    has_failures = True
                                    _LOGGER.debug(
                                        "Skipping stale compatibility candidate for %s",
                                        full_path,
                                    )
                                    continue
                                pending_creates.append(
                                    (
                                        full_path,
                                        report,
                                        bp_info,
                                        candidate,
                                        self._current_pin_snapshot(rel_path),
                                    )
                                )
                        except TimeoutError:
                            has_failures = True
                            _LOGGER.warning(
                                "Post-HA-update compatibility check timed out for %s after %ss",
                                rel_path,
                                _POST_UPDATE_GUARD_TIMEOUT,
                            )
                        except Exception as err:
                            has_failures = True
                            _LOGGER.exception(
                                "Error inspecting compatibility for %s: %s", rel_path, err
                            )

                    if self._refresh_generation != pass_generation:
                        _LOGGER.debug("Refresh landed during compatibility guard; rerunning pass")
                        continue
                    if cancel_generation != self._guard_cancel_generation:
                        self._guard_pass_incomplete = True
                        _LOGGER.debug("Compatibility guard disabled mid-pass; discarding results")
                        break

                    # Revalidate each queued result against the file's current
                    # revision immediately before applying it: a file edited
                    # after its validation must not publish stale findings,
                    # and the pass must not record clean while it does.
                    # Recheck the generation after each awaited final
                    # verification, before applying: a refresh landing
                    # during verification discards the remaining stale
                    # applies and reruns the pass instead of pruning or
                    # saving the version from stale findings.
                    stale_generation = False
                    for delete_path, delete_info in pending_deletes:
                        matched = await _matches_scanned_revision(delete_path, delete_info)
                        if cancel_generation != self._guard_cancel_generation:
                            break
                        if self._refresh_generation != pass_generation:
                            stale_generation = True
                            break
                        if not matched:
                            has_failures = True
                            _LOGGER.debug(
                                "Skipping stale compatibility deletion for %s", delete_path
                            )
                            continue
                        self._async_delete_incompatibility_issue(delete_path)
                    if not stale_generation and cancel_generation == self._guard_cancel_generation:
                        for (
                            create_path,
                            create_report,
                            create_info,
                            create_candidate,
                            create_pin_snapshot,
                        ) in pending_creates:
                            matched = await _matches_scanned_revision(create_path, create_info)
                            if cancel_generation != self._guard_cancel_generation:
                                break
                            if self._refresh_generation != pass_generation:
                                stale_generation = True
                                break
                            if not matched:
                                has_failures = True
                                _LOGGER.debug(
                                    "Skipping stale compatibility findings for %s", create_path
                                )
                                continue
                            rel_obj = create_info.get("relative_path")
                            create_rel = (
                                str(rel_obj)
                                if rel_obj
                                else get_blueprint_relative_path(self.hass, create_path)
                            )
                            if (
                                create_rel
                                and self._current_pin_snapshot(create_rel) != create_pin_snapshot
                            ):
                                has_failures = True
                                _LOGGER.debug(
                                    "Skipping compatibility findings for %s; pin changed",
                                    create_path,
                                )
                                continue
                            # Apply-time dismissal recheck: skip deprecation only.
                            if create_report.severity == IncompatibilitySeverity.DEPRECATION:
                                dismissed_now = (
                                    (self._persisted_metadata.get(create_rel) or {}).get(
                                        "dismissed_warning"
                                    )
                                    if create_rel
                                    else None
                                )
                                scanned_hash = str(
                                    create_info.get("local_hash")
                                    or create_info.get("local_file_hash")
                                    or ""
                                )
                                if (
                                    isinstance(dismissed_now, dict)
                                    and dismissed_now.get("dismissed_at_hash") == scanned_hash
                                    and dismissed_now.get("dismissed_at_ha_version")
                                    == get_ha_version(self.hass)
                                ):
                                    continue
                            if cancel_generation != self._guard_cancel_generation:
                                break
                            self._async_create_incompatibility_issue(
                                create_path,
                                create_report,
                                info=create_info,
                                candidate=create_candidate,
                            )
                    if cancel_generation != self._guard_cancel_generation:
                        self._guard_pass_incomplete = True
                        break
                    if not stale_generation:
                        # Stability sweep: stat changes force another pass.
                        # All per-file stats run in one executor job.
                        def _collect_file_signatures(
                            paths: tuple[str, ...],
                        ) -> dict[str, tuple[int, int, int] | None]:
                            """Return (inode, mtime_ns, size) per file, in executor."""
                            signatures: dict[str, tuple[int, int, int] | None] = {}
                            for file_path in paths:
                                try:
                                    stat_result = os.stat(file_path)
                                except OSError:
                                    signatures[file_path] = None
                                    continue
                                signatures[file_path] = (
                                    stat_result.st_ino,
                                    stat_result.st_mtime_ns,
                                    stat_result.st_size,
                                )
                            return signatures

                        stable = False
                        for _attempt in range(3):
                            if self._refresh_generation != pass_generation:
                                stale_generation = True
                                break
                            signatures_before = await self.hass.async_add_executor_job(
                                _collect_file_signatures, tuple(all_blueprints)
                            )
                            if self._refresh_generation != pass_generation:
                                stale_generation = True
                                break
                            for scanned_path, scanned_info in all_blueprints.items():
                                if not isinstance(scanned_info, dict):
                                    continue
                                matched = await _matches_scanned_revision(
                                    scanned_path, scanned_info
                                )
                                if self._refresh_generation != pass_generation:
                                    stale_generation = True
                                    break
                                if not matched:
                                    has_failures = True
                                    _LOGGER.debug(
                                        "Compatibility revision changed for %s",
                                        scanned_path,
                                    )
                            if stale_generation or has_failures:
                                break
                            signatures_after = await self.hass.async_add_executor_job(
                                _collect_file_signatures, tuple(all_blueprints)
                            )
                            if self._refresh_generation != pass_generation:
                                stale_generation = True
                                break
                            try:
                                eligible = await self.hass.async_add_executor_job(
                                    self._eligible_blueprint_paths, self.hass, True
                                )
                            except OSError as err:
                                has_failures = True
                                _LOGGER.debug(
                                    "Compatibility eligibility walk failed; "
                                    "withholding clean completion: %s",
                                    err,
                                )
                                break
                            if {path for path, _rel, _dom in eligible} - set(all_blueprints):
                                # Added after scanning: withhold clean completion.
                                has_failures = True
                                _LOGGER.debug(
                                    "Blueprint set grew during compatibility guard; "
                                    "withholding clean completion"
                                )
                                break
                            # Edits landing during discovery must also be
                            # seen: sweep once more after it and compare.
                            signatures_final = await self.hass.async_add_executor_job(
                                _collect_file_signatures, tuple(all_blueprints)
                            )
                            if self._refresh_generation != pass_generation:
                                stale_generation = True
                                break
                            # One final observation: paths added after the
                            # eligibility walk must also match the scan set.
                            try:
                                eligible_final = await self.hass.async_add_executor_job(
                                    self._eligible_blueprint_paths, self.hass, True
                                )
                            except OSError as err:
                                has_failures = True
                                _LOGGER.debug(
                                    "Final compatibility eligibility walk failed; "
                                    "withholding clean completion: %s",
                                    err,
                                )
                                break
                            if {path for path, _rel, _dom in eligible_final} - set(all_blueprints):
                                has_failures = True
                                _LOGGER.debug(
                                    "Blueprint set changed during final guard check; "
                                    "withholding clean completion"
                                )
                                break
                            if self._refresh_generation != pass_generation:
                                stale_generation = True
                                break
                            # Post-discovery signatures: edits during
                            # the final walk must not pass pre-walk facts.
                            signatures_post = await self.hass.async_add_executor_job(
                                _collect_file_signatures, tuple(all_blueprints)
                            )
                            if self._refresh_generation != pass_generation:
                                stale_generation = True
                                break
                            if (
                                signatures_before
                                == signatures_after
                                == signatures_final
                                == signatures_post
                            ):
                                stable = True
                                break
                        if not stale_generation and not has_failures and not stable:
                            has_failures = True
                            _LOGGER.debug(
                                "Compatibility scan kept changing; withholding clean completion"
                            )
                    if cancel_generation != self._guard_cancel_generation:
                        self._guard_pass_incomplete = True
                        break
                    if stale_generation:
                        _LOGGER.debug(
                            "Refresh landed during compatibility guard apply; rerunning pass"
                        )
                        continue

                    if not has_failures:
                        valid_issue_ids: set[str] = set()
                        for full_path, info in all_blueprints.items():
                            if not isinstance(info, dict):
                                continue
                            rel_path_obj = info.get("relative_path")
                            rel_path = (
                                str(rel_path_obj)
                                if rel_path_obj
                                else get_blueprint_relative_path(self.hass, full_path)
                            )
                            if rel_path:
                                valid_issue_ids.add(
                                    self.get_incompatible_issue_id(
                                        rel_path, normalize_domain(info.get("domain"))
                                    )
                                )
                        issue_registry = ir.async_get(self.hass)
                        pathless_issue_ids: list[str] = []

                        for (iss_domain, iss_id), issue_entry in list(
                            issue_registry.issues.items()
                        ):
                            if (
                                iss_domain == DOMAIN
                                and self._is_incompatible_blueprint_issue(
                                    iss_domain, iss_id, issue_entry
                                )
                                and iss_id not in valid_issue_ids
                            ):
                                file_path: str | None = None
                                if issue_entry is not None:
                                    data = getattr(issue_entry, "data", None)
                                    if isinstance(data, dict):
                                        raw_path = data.get("path")
                                        rel = data.get("relative_path")
                                        if isinstance(raw_path, str) and raw_path:
                                            file_path = raw_path
                                        elif isinstance(rel, str) and rel:
                                            file_path = self.hass.config.path(
                                                BLUEPRINTS_DATA_DIR, rel
                                            )
                                if not file_path:
                                    pathless_issue_ids.append(iss_id)
                                    continue
                                if not await self.hass.async_add_executor_job(
                                    self._path_absent_without_unresolved_claim, file_path
                                ):
                                    has_failures = True
                                    _LOGGER.warning(
                                        "Could not confirm blueprint %s is absent; "
                                        "retaining issue %s and marking scan incomplete",
                                        file_path,
                                        iss_id,
                                    )
                                    continue
                                real_path = os.path.realpath(file_path)
                                if (
                                    real_path in inflight_paths
                                    or real_path in self._inflight_counts
                                    or self._scan_mutation_epochs.get(real_path)
                                    != mutation_epochs.get(real_path)
                                ):
                                    has_failures = True
                                    _LOGGER.debug(
                                        "Blueprint file %s is mid-transaction; retaining issue %s",
                                        file_path,
                                        iss_id,
                                    )
                                    continue
                                if (
                                    cancel_generation != self._guard_cancel_generation
                                    or self._refresh_generation != pass_generation
                                ):
                                    break
                                ir.async_delete_issue(self.hass, DOMAIN, iss_id)

                        # Inactive issues reload without paths. Use one fresh
                        # eligibility check immediately before pruning that batch.
                        if (
                            pathless_issue_ids
                            and cancel_generation == self._guard_cancel_generation
                            and self._refresh_generation == pass_generation
                        ):
                            try:
                                eligible_now = await self.hass.async_add_executor_job(
                                    self._eligible_blueprint_paths, self.hass, True
                                )
                            except OSError:
                                has_failures = True
                                _LOGGER.debug(
                                    "Eligibility rewalk failed while pruning", exc_info=True
                                )
                            else:
                                eligible_ids = {
                                    self.get_incompatible_issue_id(rel_path, domain)
                                    for _, rel_path, domain in eligible_now
                                    if rel_path
                                }
                                protected_paths = (
                                    inflight_paths
                                    | self._inflight_counts.keys()
                                    | {
                                        path
                                        for path, epoch in self._scan_mutation_epochs.items()
                                        if epoch != mutation_epochs.get(path)
                                    }
                                )
                                for path in protected_paths:
                                    relative_path = get_blueprint_relative_path(self.hass, path)
                                    if relative_path:
                                        eligible_ids.add(
                                            self.get_incompatible_issue_id(
                                                relative_path, relative_path.split("/", 1)[0]
                                            )
                                        )
                                if (
                                    cancel_generation == self._guard_cancel_generation
                                    and self._refresh_generation == pass_generation
                                ):
                                    for iss_id in pathless_issue_ids:
                                        if iss_id in eligible_ids:
                                            has_failures = True
                                            _LOGGER.warning(
                                                "Retaining path-less issue %s for a live mutation "
                                                "or present blueprint",
                                                iss_id,
                                            )
                                        else:
                                            ir.async_delete_issue(self.hass, DOMAIN, iss_id)

                    if cancel_generation != self._guard_cancel_generation:
                        self._guard_pass_incomplete = True
                        break
                    if self._refresh_generation != pass_generation:
                        _LOGGER.debug(
                            "Refresh landed during compatibility guard prune; rerunning pass"
                        )
                        continue
                    completed_cleanly = not has_failures
                    self._guard_pass_incomplete = has_failures
                    validated_files = {
                        relative: digest
                        for info in all_blueprints.values()
                        if isinstance(info, dict)
                        and isinstance(relative := info.get("relative_path"), str)
                        and isinstance(digest := info.get("local_file_hash"), str)
                    }
                    break
            except asyncio.CancelledError:
                _LOGGER.info("Post-HA-update compatibility check was cancelled before completion")
                raise
            except Exception as err:
                _LOGGER.exception(
                    "Failed to scan or complete post-HA-update compatibility guard: %s", err
                )
                raise
            finally:
                if (
                    completed_cleanly
                    and cancel_generation == self._guard_cancel_generation
                    and (current_version := get_ha_version(self.hass))
                ):
                    saved_version = await self.async_save_ha_version(
                        current_version,
                        expected_generation=pass_generation,
                        expected_cancel_generation=cancel_generation,
                        validated_files=validated_files,
                    )
                    if saved_version is False:
                        self._guard_pass_incomplete = True
