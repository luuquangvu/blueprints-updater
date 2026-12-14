"""Repairs flows for Blueprints Updater."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import secrets
from collections.abc import Mapping
from functools import partial
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
else:
    from homeassistant.components.repairs import RepairsFlow

    try:
        from homeassistant.components.repairs import RepairsFlowResult
    except ImportError:
        from homeassistant.data_entry_flow import FlowResult as RepairsFlowResult

from difflib import unified_diff

from homeassistant import data_entry_flow
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.selector import (
    SelectOptionDict,
    Selector,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .blueprint_validation import (
    diff_blueprint_texts,
    hash_content,
)
from .const import (
    CONF_FILTER_MODE,
    CONF_SELECTED_BLUEPRINTS,
    DOMAIN,
    FilterMode,
    FunctionalDomain,
    IncompatibilitySeverity,
    RepairAction,
    RepairError,
    RepairForkAction,
    RepairIncompatibleAction,
    RepairIssueType,
    RepairRiskAction,
)
from .coordinator import (
    BlueprintInstallProgress,
    BlueprintUpdateCoordinator,
    CompatibilityReport,
    StructuredRisk,
    _await_owned_task,
)
from .exceptions import (
    FileDeletionSyncError,
    FileReplacementVerificationError,
    FileRevisionMismatchError,
)
from .file_store import BlueprintFileStore, FileRevisionPrecondition
from .ha_compat import httpx, vol
from .utils import (
    get_blueprint_usage_entities,
    get_ha_version,
    get_validated_filter_mode,
    normalize_domain,
    redact_url,
)

_LOGGER = logging.getLogger(__name__)


_FORK_AUTO_FIX_LABEL = "Switch to this fork and apply Auto Fix"


class _ReviewSnapshotError(Exception):
    """The installed blueprint could not be read for a repair review."""


def _set_flow_issue_id(flow: RepairsFlow, issue_id: str) -> None:
    """Store a repair flow's issue ID without using the deprecated direct setter.

    Home Assistant 2026.12 deprecated assigning ``RepairsFlow.issue_id`` directly
    and expects the value to live in the flow context. Older Home Assistant
    releases expose ``issue_id`` as a plain attribute instead, so both forms
    must be supported.
    """
    if isinstance(getattr(type(flow), "issue_id", None), property):
        flow.context = {**flow.context, "issue_id": issue_id}
        return
    flow.issue_id = issue_id


class _ReviewSelectSelector(Selector[SelectSelectorConfig]):
    """Display current choices and let the flow handle expired submissions."""

    CONFIG_SCHEMA = SelectSelector.CONFIG_SCHEMA
    selector_type = "select"

    def __call__(self, data: object) -> str:
        """Validate the type; the flow checks the choice against its current token."""
        return vol.Schema(str)(data)


class WithdrawnBlueprintRepairFlow(RepairsFlow):
    """Handler for withdrawn blueprint repair flow."""

    def __init__(
        self,
        coordinator: BlueprintUpdateCoordinator,
        issue_id: str,
        data: Mapping[str, object] | None,
    ) -> None:
        """Initialize the repair flow."""
        self.coordinator = coordinator
        _set_flow_issue_id(self, issue_id)
        self.issue_data: dict[str, object] = dict(data) if isinstance(data, (dict, Mapping)) else {}
        self.relative_path: str = str(self.issue_data.get("relative_path") or "").strip()
        self.path: str = str(self.issue_data.get("path") or "").strip()
        self.domain: FunctionalDomain = normalize_domain(self.issue_data.get("domain"))
        self.blueprint_name: str = str(
            self.issue_data.get("name") or self.relative_path or "Unknown"
        )
        self.source_url: str = str(self.issue_data.get("source_url") or "")

        self._pending_url: str | None = None
        self._pending_content: str | None = None
        self._pending_canonical_url: str | None = None
        self._pending_diff: str | None = None
        self._is_semantic_sync: bool = False
        self._detected_risks: list[StructuredRisk] = []
        self._pending_precondition: FileRevisionPrecondition | None = None
        self._risk_review_token: str | None = None
        self._apply_in_progress = False
        self._review_in_progress = False
        self._delete_precondition: FileRevisionPrecondition | None = None
        self._delete_precondition_failed = False
        self._file_changed_pending = False
        self._delete_in_progress = False
        self._delete_reviewed_consumers: frozenset[str] | None = None
        self._delete_review_token: str | None = None
        self._delete_reviewed_bytes: bytes | None = None
        self._delete_recapture_pending = False
        self._delete_backup_recovery = False

    async def async_step_init(
        self, user_input: dict[str, object] | None = None
    ) -> RepairsFlowResult:
        """Handle the initial menu step."""
        if not self.relative_path or not self.path:
            return self.async_abort(reason="missing_issue_data")

        return self.async_show_menu(
            step_id="init",
            menu_options=[
                RepairAction.CHANGE_URL,
                RepairAction.STOP_TRACKING,
                RepairAction.DELETE_BLUEPRINT,
            ],
            description_placeholders={
                "name": self.blueprint_name,
                "path": self.relative_path,
                "source_url": redact_url(self.source_url),
            },
        )

    async def async_step_stop_tracking(
        self, user_input: dict[str, object] | None = None
    ) -> RepairsFlowResult:
        """Stop tracking the blueprint by updating config entry filter options."""
        if self._apply_in_progress:
            return await self.async_step_confirm_risks()
        if self._review_in_progress or self._delete_in_progress:
            # A review or deletion owns the shared pending slots; redisplay
            # the menu instead of dispatching underneath it.
            return await self.async_step_init()
        return await self._async_execute_stop_tracking()

    async def _async_execute_stop_tracking(self) -> RepairsFlowResult:
        """Update filter mode options to exclude this blueprint."""
        if config_entry := self.coordinator.config_entry:
            filter_mode = get_validated_filter_mode(
                config_entry.options.get(CONF_FILTER_MODE, FilterMode.ALL)
            )
            selected = list(config_entry.options.get(CONF_SELECTED_BLUEPRINTS, []))

            if filter_mode == FilterMode.WHITELIST:
                new_selected = [p for p in selected if p != self.relative_path]
                new_options = {**config_entry.options, CONF_SELECTED_BLUEPRINTS: new_selected}
            elif filter_mode == FilterMode.BLACKLIST:
                new_selected = list(dict.fromkeys([*selected, self.relative_path]))
                new_options = {**config_entry.options, CONF_SELECTED_BLUEPRINTS: new_selected}
            else:  # FilterMode.ALL
                new_options = {
                    **config_entry.options,
                    CONF_FILTER_MODE: FilterMode.BLACKLIST.value,
                    CONF_SELECTED_BLUEPRINTS: [self.relative_path],
                }

            self.hass.config_entries.async_update_entry(config_entry, options=new_options)

        ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
        return self.async_create_entry(title="", data={})

    async def async_step_change_url(
        self,
        user_input: dict[str, object] | None = None,
        errors: dict[str, str] | None = None,
    ) -> RepairsFlowResult:
        """Handle URL input and validation step, serialized per flow.

        HA does not serialize concurrent submissions to one flow: two
        overlapping change_url runs would rewrite the shared pending
        slots across await epochs and could pair one run's diff with
        the other's candidate. A second submission while a review is
        running redisplays the form instead of touching pending state.
        """
        if user_input is not None:
            if self._review_in_progress or self._apply_in_progress or self._delete_in_progress:
                return self.async_show_form(
                    step_id="change_url",
                    data_schema=vol.Schema(
                        {
                            vol.Required("url", default=self._pending_url or ""): TextSelector(
                                TextSelectorConfig(type=TextSelectorType.URL)
                            )
                        }
                    ),
                    errors=dict(errors) if errors else {},
                    description_placeholders={
                        "name": self.blueprint_name,
                        "path": self.relative_path,
                    },
                )
            self._review_in_progress = True
            try:
                return await self._async_change_url_review(user_input, errors)
            finally:
                self._review_in_progress = False
        return await self._async_change_url_review(user_input, errors)

    async def _async_change_url_review(
        self,
        user_input: dict[str, object] | None = None,
        errors: dict[str, str] | None = None,
    ) -> RepairsFlowResult:
        """Run one URL review against the snapshot-bound pending slots."""
        flow_errors: dict[str, str] = dict(errors) if errors else {}
        if user_input is not None:
            self._risk_review_token = None
            self._pending_url = None
            self._pending_content = None
            self._pending_canonical_url = None
            self._pending_diff = None
            self._is_semantic_sync = False
            self._detected_risks = []
            self._pending_precondition = None

            if new_url := str(user_input.get("url", "")).strip():
                try:
                    (
                        content,
                        _fetch_url,
                        _author,
                        _name,
                        _resp,
                    ) = await self.coordinator._async_fetch_import_data(new_url)
                    self._pending_url = new_url
                    self._pending_content = content
                    self._pending_canonical_url = new_url

                    # Read the file once: the reviewed diff and the install
                    # precondition are bound to the exact same bytes, so an
                    # ABA change-restore cannot smuggle a foreign diff past
                    # a precondition comparison.
                    try:
                        (
                            local_text,
                            self._pending_precondition,
                        ) = await self.hass.async_add_executor_job(
                            BlueprintFileStore.read_revision_snapshot,
                            self.path,
                            True,
                        )
                    except FileRevisionMismatchError:
                        # A subclass of OSError: let it reach the outer
                        # file-changed classification instead of being
                        # reported as an unreadable snapshot.
                        raise
                    except (OSError, UnicodeDecodeError) as err:
                        raise _ReviewSnapshotError(str(err)) from err

                    # Generate git diff between existing local blueprint and new remote content
                    try:
                        self._pending_diff = await self.hass.async_add_executor_job(
                            diff_blueprint_texts,
                            local_text if self._pending_precondition.must_exist else None,
                            self.path,
                            content,
                            new_url,
                        )
                    except (OSError, ValueError, HomeAssistantError) as err:
                        _LOGGER.warning(
                            "Failed to generate diff for blueprint %s during URL change: %s",
                            self.path,
                            err,
                        )
                        self._pending_diff = None

                    # Classify against the reviewed snapshot itself, not
                    # the cached scan-time hash: a file edited after the
                    # last scan must not be mislabeled a semantic sync
                    # when the remote matches the stale scan.
                    snapshot_hash = ""
                    if self._pending_precondition.must_exist:
                        try:
                            snapshot_hash = hash_content(
                                local_text, new_url, expected_domain=self.domain
                            )
                        except (ValueError, TypeError, HomeAssistantError) as err:
                            _LOGGER.warning(
                                "Failed to hash reviewed blueprint snapshot for %s: %s",
                                self.path,
                                err,
                            )
                    self._is_semantic_sync = (
                        self.coordinator._is_semantically_equal(
                            content,
                            snapshot_hash,
                            new_url,
                            expected_domain=self.domain,
                        )
                        if snapshot_hash
                        else False
                    )

                    # Detect breaking risks against the same snapshot
                    # revision used for the diff above, never a re-read.
                    risks = await self.coordinator._detect_risks_for_update(
                        self.path,
                        {
                            "relative_path": self.relative_path,
                            "domain": self.domain,
                            "name": self.blueprint_name,
                        },
                        content,
                        local_content=local_text,
                    )
                    self._detected_risks = list(risks) if risks else []
                    self._risk_review_token = secrets.token_urlsafe()
                    return await self.async_step_confirm_risks()
                except FileRevisionMismatchError as err:
                    _LOGGER.warning(
                        "Blueprint %s changed while being reviewed for URL change: %s",
                        self.path,
                        err,
                    )
                    flow_errors["url"] = RepairError.FILE_CHANGED
                except _ReviewSnapshotError as err:
                    _LOGGER.warning(
                        "Blueprint %s could not be read for URL-change review: %s",
                        self.path,
                        err,
                    )
                    flow_errors["url"] = RepairError.REVISION_CAPTURE_FAILED
                except (
                    httpx.HTTPError,
                    httpx.InvalidURL,
                    HomeAssistantError,
                    ValueError,
                    OSError,
                ) as err:
                    _LOGGER.warning(
                        "Failed to validate new blueprint URL %s: %s",
                        redact_url(new_url),
                        err,
                    )
                    flow_errors["url"] = RepairError.INVALID_URL

            else:
                flow_errors["url"] = RepairError.MISSING_URL
        return self.async_show_form(
            step_id="change_url",
            data_schema=vol.Schema(
                {
                    vol.Required("url", default=self._pending_url or ""): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.URL)
                    )
                }
            ),
            errors=flow_errors,
            description_placeholders={
                "name": self.blueprint_name,
                "path": self.relative_path,
            },
        )

    async def async_step_confirm_risks(
        self, user_input: dict[str, object] | None = None
    ) -> RepairsFlowResult:
        """Handle compatibility risk confirmation step."""
        if user_input is not None:
            if self._apply_in_progress or self._review_in_progress or self._delete_in_progress:
                # HA does not serialize same-flow submissions; no action
                # may dispatch while another operation owns the flow.
                return await self.async_step_confirm_risks()
            action = user_input.get("risk_action")
            if self._risk_review_token is not None and action == self._risk_review_token:
                self._risk_review_token = None
                if (
                    self._pending_content
                    and self._pending_canonical_url
                    and self._pending_precondition is not None
                ):
                    # Capture the reviewed candidate synchronously and
                    # clear the pending slot before awaiting, so the
                    # install is bound to this submission's snapshot.
                    pending_content = self._pending_content
                    pending_url = self._pending_canonical_url
                    pending_precondition = self._pending_precondition
                    self._pending_precondition = None
                    self._apply_in_progress = True
                    try:
                        return await self._async_apply_new_url(
                            pending_content, pending_url, precondition=pending_precondition
                        )
                    finally:
                        self._apply_in_progress = False
                return await self.async_step_change_url(errors={"url": RepairError.INVALID_URL})
            if action == RepairRiskAction.DIFFERENT_URL:
                return await self.async_step_change_url()
            if action == RepairRiskAction.STOP_TRACKING:
                return await self._async_execute_stop_tracking()

        if self._risk_review_token is None:
            self._risk_review_token = secrets.token_urlsafe()
        review_token = self._risk_review_token
        preview_report = await self.coordinator.async_format_blueprint_notes(
            path=self.path,
            domain=self.domain,
            source_url=self._pending_canonical_url or self._pending_url or self.source_url,
            relative_path=self.relative_path,
            breaking_risks=self._detected_risks,
            diff_text=self._pending_diff,
            is_semantic_sync=self._is_semantic_sync,
            include_header=False,
            include_safety_message=False,
        )
        options = []
        for action, label in (
            (RepairRiskAction.PROCEED, "Proceed with update (create backup)"),
            (RepairRiskAction.DIFFERENT_URL, "Enter a different URL"),
            (RepairRiskAction.STOP_TRACKING, "Cancel and stop tracking"),
        ):
            key = f"repair_risk_action.options.{action.value}"
            translated = await self.coordinator.async_translate(key, category="selector")
            options.append(
                SelectOptionDict(
                    value=review_token if action == RepairRiskAction.PROCEED else action.value,
                    label=label if translated == key else translated,
                )
            )

        return self.async_show_form(
            step_id="confirm_risks",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "risk_action", default=RepairRiskAction.DIFFERENT_URL
                    ): _ReviewSelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
            description_placeholders={
                "name": self.blueprint_name,
                "risk_report": preview_report,
            },
        )

    async def _async_apply_new_url(
        self,
        content: str,
        canonical_url: str,
        precondition: FileRevisionPrecondition | None = None,
    ) -> RepairsFlowResult:
        """Install, verify, and publish the new source as one owned operation."""
        captured_precondition = (
            precondition if precondition is not None else self._pending_precondition
        )
        if captured_precondition is None:
            return await self.async_step_change_url(errors={"url": RepairError.INVALID_URL})
        progress = BlueprintInstallProgress()

        async def _install_and_publish() -> str:
            """Install deferred, then verify and publish under one window."""
            async with (
                self.coordinator.async_repair_reload_window(self.domain),
                self.coordinator.defer_blueprint_scan_publication(self.path),
            ):
                await self.coordinator.async_install_blueprint(
                    self.path,
                    content,
                    reload_services=False,
                    backup=True,
                    source_url=canonical_url,
                    file_precondition=captured_precondition,
                    defer_finalization=True,
                    prefer_source_url=True,
                    install_progress=progress,
                )
                if progress.prepared is None:
                    raise HomeAssistantError("Install did not prepare blueprint content")
                expected_hash = hashlib.sha256(
                    progress.prepared.content.encode("utf-8")
                ).hexdigest()
                try:
                    return await self.coordinator.async_publish_verified_blueprint_install(
                        self.path,
                        self.relative_path,
                        canonical_url,
                        expected_hash,
                        prepared=progress.prepared,
                    )
                except FileRevisionMismatchError:
                    await self.coordinator.async_discard_rejected_staged_source(
                        self.path,
                        self.relative_path,
                        canonical_url,
                        progress.revision,
                    )
                    raise

        async def _install_publish_and_finalize() -> str:
            """Publish, then finish repair bookkeeping in the owned operation.

            Cancellation of the submitter settles this whole operation
            first: when publication succeeded, reload reconciliation,
            refresh, and issue removal still run before cancellation
            propagates. When publication fails, the exception skips the
            bookkeeping and the issue is kept.
            """
            published_domain = await _install_and_publish()
            try:
                await self.coordinator.async_reconcile_reload_services({published_domain})
            except Exception:
                # The file and source are already durably published; a
                # reconciliation failure must not strand the flow without
                # a result (pending reload recovery retries on the next
                # scan).
                _LOGGER.exception("URL change committed, but reload reconciliation failed")
            try:
                await self.coordinator.async_request_refresh()
            except Exception:
                _LOGGER.exception("URL change committed, but the immediate refresh failed")
            ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
            return published_domain

        task = asyncio.ensure_future(_install_publish_and_finalize())
        try:
            await _await_owned_task(task)
        except FileRevisionMismatchError as err:
            return self.async_abort(
                reason="file_changed",
                description_placeholders={"error": str(err) or self.path},
            )
        except HomeAssistantError as err:
            if isinstance(err.__cause__, FileReplacementVerificationError):
                return self.async_abort(
                    reason="replacement_unverified",
                    description_placeholders={"error": str(err) or self.path},
                )
            if isinstance(err.__cause__, FileRevisionMismatchError):
                return self.async_abort(
                    reason="file_changed",
                    description_placeholders={"error": str(err) or self.path},
                )
            if progress.committed:
                return self.async_abort(
                    reason="finalize_failed",
                    description_placeholders={"error": str(err) or self.path},
                )
            _LOGGER.warning("Failed to apply new URL for %s: %s", self.path, err)
            return self.async_abort(
                reason="patch_failed",
                description_placeholders={"error": str(err) or self.path},
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:
            # Generic failures after the file commit must abort as
            # finalize_failed (never crash the flow): the durable staged
            # intent and pending reload saved before commit remain the
            # restart recovery record, re-asserted here best-effort.
            if progress.committed:
                _LOGGER.exception("URL change committed but publication failed for %s", self.path)
                with contextlib.suppress(Exception):
                    await self.coordinator.async_record_pending_reload(
                        str(self.domain), self.relative_path, raise_errors=True
                    )
                return self.async_abort(
                    reason="finalize_failed",
                    description_placeholders={"error": str(err) or self.path},
                )
            _LOGGER.exception("Failed to apply new URL for %s", self.path)
            return self.async_abort(
                reason="patch_failed",
                description_placeholders={"error": str(err) or self.path},
            )

        return self.async_create_entry(title="", data={})

    def _delete_blueprint_id(self) -> str:
        """Return the blueprint ID segment used for usage lookups."""
        return (
            self.relative_path.split("/", 1)[-1]
            if "/" in self.relative_path
            else self.relative_path
        )

    async def _async_capture_delete_precondition(self) -> None:
        """Capture the reviewed revision for deletion, recording failure."""
        try:
            content, precondition = await self.hass.async_add_executor_job(
                BlueprintFileStore.read_revision_bytes,
                self.path,
                True,
            )
        except OSError as err:
            _LOGGER.warning("Failed to capture deletion precondition for %s: %s", self.path, err)
            self._delete_precondition = None
            self._delete_reviewed_bytes = None
            self._delete_precondition_failed = True
        else:
            # A concurrent capture may have published a choice while this read ran.
            self._delete_review_token = None
            self._delete_precondition = precondition
            self._delete_reviewed_bytes = content if precondition.must_exist else None
            self._delete_precondition_failed = False

    async def async_step_delete_blueprint(
        self, user_input: dict[str, object] | None = None
    ) -> RepairsFlowResult:
        """Handle blueprint deletion step."""
        recapture = False
        recaptured = False
        if user_input is None:
            recapture = (
                self._delete_review_token is None
                or self._delete_recapture_pending
                or self._file_changed_pending
            )
            self._delete_recapture_pending = False
            if recapture:
                self._delete_review_token = None
                await self._async_capture_delete_precondition()
            if not self._delete_in_progress and self.path:
                try:
                    self._delete_backup_recovery = bool(
                        await self.hass.async_add_executor_job(
                            BlueprintFileStore.find_backup_claims, self.path
                        )
                    )
                except OSError:
                    self._delete_backup_recovery = True
        usage_entities = get_blueprint_usage_entities(
            self.hass, self.domain, self._delete_blueprint_id()
        )
        if usage_entities is None:
            return self.async_show_form(
                step_id="delete_blueprint",
                data_schema=vol.Schema({}),
                errors={"base": RepairError.USAGE_DISCOVERY_FAILED},
                description_placeholders={
                    "name": self.blueprint_name,
                    "path": self.relative_path,
                    "usage_count": "?",
                    "entities": "?",
                    "take_control_tip": "",
                },
            )
        usage_count = len(usage_entities)

        errors: dict[str, str] = {}
        if user_input is not None:
            capture_missing = self._delete_precondition_failed or self._delete_precondition is None
            if capture_missing:
                # Retry capture on resubmission so a transient read failure
                # does not dead-end the flow; a first healthy capture only
                # redisplays the form below, and deletion proceeds solely
                # on a later confirmed submission.
                await self._async_capture_delete_precondition()
                recaptured = (
                    not self._delete_precondition_failed and self._delete_precondition is not None
                )
            if self._delete_precondition_failed or self._delete_precondition is None:
                errors["base"] = RepairError.REVISION_CAPTURE_FAILED
            elif recaptured:
                errors["base"] = RepairError.FILE_CHANGED
            elif (
                self._delete_review_token is None
                or user_input.get("confirm_delete_in_use") != self._delete_review_token
                or self._delete_reviewed_consumers is None
                or set(usage_entities) - self._delete_reviewed_consumers
            ):
                errors["confirm_delete_in_use"] = RepairError.CONFIRMATION_REQUIRED
            else:
                # Consent covers the consumers displayed on the form. Usage
                # appearing only at the locked recheck (after the user
                # confirmed) returns the form naming the new consumer
                # instead of deleting under stale consent.
                return await self._async_execute_delete(
                    confirmed_in_use=bool(usage_entities),
                    reviewed_consumers=(
                        self._delete_reviewed_consumers
                        if self._delete_reviewed_consumers is not None
                        else frozenset()
                    ),
                )

        if self._delete_precondition_failed:
            errors["base"] = RepairError.REVISION_CAPTURE_FAILED
        elif self._delete_backup_recovery:
            errors["base"] = "backup_recovery_failed"
        elif self._file_changed_pending:
            errors["base"] = RepairError.FILE_CHANGED
            self._file_changed_pending = False

        if self._delete_precondition_failed or self._delete_precondition is None:
            self._delete_review_token = None
        elif (
            self._delete_review_token is None
            or recapture
            or self._delete_reviewed_consumers != frozenset(usage_entities)
            or recaptured
        ):
            self._delete_reviewed_consumers = frozenset(usage_entities)
            self._delete_review_token = secrets.token_urlsafe()
        review_token = self._delete_review_token

        take_control_tip = ""
        if usage_count > 0:
            tip_msg = await self.coordinator.async_translate("take_control_tip")
            take_control_tip = f"\n\n{tip_msg}"

        confirmation_fields = {}
        if review_token is not None:
            confirmation_fields[vol.Required("confirm_delete_in_use")] = _ReviewSelectSelector(
                SelectSelectorConfig(
                    options=[SelectOptionDict(value=review_token, label="✓")],
                    mode=SelectSelectorMode.LIST,
                )
            )
        return self.async_show_form(
            step_id="delete_blueprint",
            data_schema=vol.Schema(confirmation_fields),
            errors=errors,
            description_placeholders={
                "name": self.blueprint_name,
                "path": self.relative_path,
                "usage_count": str(usage_count),
                "entities": ", ".join(usage_entities) if usage_entities else "None",
                "take_control_tip": take_control_tip,
            },
        )

    async def _async_execute_delete(
        self,
        confirmed_in_use: bool = False,
        reviewed_consumers: frozenset[str] | None = None,
    ) -> RepairsFlowResult:
        """Delete under lock with a final usage recheck, as one owned operation."""
        if self._review_in_progress or self._apply_in_progress:
            return await self.async_step_init()
        if self._delete_in_progress:
            return await self.async_step_delete_blueprint()
        precondition = self._delete_precondition
        reviewed_bytes = self._delete_reviewed_bytes
        retained_active_claim: dict[str, str] = {}
        retained_backup_claims: dict[str, str] = {}
        backup_hashes: dict[str, str] = {}
        initial_generation: int | None = None

        def _usage_status(usage: list[str] | None) -> str | None:
            """Reject unknown usage or consumers not covered by the confirmation."""
            if usage is None:
                return "usage_unknown"
            if usage and (
                (reviewed_consumers is not None and set(usage) - reviewed_consumers)
                or (reviewed_consumers is None and not confirmed_in_use)
            ):
                return "usage_changed"
            return None

        async def _record_recovery(
            *, before_removal: bool = False, rolled_back: bool = False
        ) -> Literal["recovery_failed", "recovery_unknown", "recovery_failed_preserved"] | None:
            """Record reload intent, distinguishing unknown presence from preservation."""
            nonlocal initial_generation
            try:
                generation = await self.coordinator.async_record_pending_reload(
                    str(self.domain),
                    self.relative_path,
                    raise_errors=True,
                    deleting=False if rolled_back else None,
                    provisional=before_removal,
                )
                if before_removal:
                    initial_generation = generation
            except Exception:
                _LOGGER.exception("Could not save reload recovery for %s", self.path)
                if before_removal and not (precondition and precondition.must_exist):
                    return "recovery_failed_preserved"
                presence = await self.hass.async_add_executor_job(
                    BlueprintFileStore._path_presence, self.path
                )
                if before_removal and presence != "present":
                    # The failed provisional write withdrew its own request.
                    await _record_recovery()
                if presence == "unknown":
                    return "recovery_unknown"
                if presence == "absent":
                    return "recovery_failed"
                return "recovery_failed_preserved"
            return None

        async def _record_revision_mismatch() -> str:
            """Distinguish external deletion from a failed claim rollback."""
            if failure := await _record_recovery():
                return failure
            presence = await self.hass.async_add_executor_job(
                BlueprintFileStore._path_presence, self.path
            )
            if presence == "present":
                return "file_changed"
            if presence == "unknown":
                return "recovery_unknown"
            try:
                claims = await self.hass.async_add_executor_job(
                    BlueprintFileStore._find_orphaned_claims, self.path
                )
            except OSError:
                return "recovery_unknown"
            return "recovery_failed" if claims else "file_changed"

        async def _restore_reviewed_bytes() -> str | None:
            """Restore reviewed bytes; return a terminal status or None to redisplay."""
            if reviewed_bytes is None:
                return None
            try:
                if retained_active_claim and await self.hass.async_add_executor_job(
                    BlueprintFileStore.recover_deletion_rollback, self.path
                ):
                    return None
                await self.hass.async_add_executor_job(
                    BlueprintFileStore.install,
                    self.path,
                    reviewed_bytes,
                    0,
                    False,
                    FileRevisionPrecondition.missing(),
                )
            except FileRevisionMismatchError:
                presence = await self.hass.async_add_executor_job(
                    BlueprintFileStore._path_presence, self.path
                )
                if presence == "present":
                    return None
                return "recovery_failed" if presence == "absent" else "recovery_unknown"
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception(
                    "Failed to restore blueprint %s after late consumer appeared", self.path
                )
                if failure := await _record_recovery():
                    return failure
                absent_now = await self.hass.async_add_executor_job(
                    BlueprintFileStore.path_is_absent, self.path
                )
                return "recovery_failed" if absent_now else "recovery_unknown"
            return None

        async def _restore_backups() -> bool:
            """Restore durable backup claims, leaving failed claims retryable."""
            self._delete_backup_recovery = True
            try:
                self._delete_backup_recovery = not await self.hass.async_add_executor_job(
                    BlueprintFileStore.recover_backup_claims, self.path
                )
            except OSError:
                _LOGGER.warning("Failed to recover backups for %s", self.path, exc_info=True)
            return not self._delete_backup_recovery

        async def _delete_locked() -> str:
            """Run the deletion state machine inside both repair windows."""
            async with (
                self.coordinator.async_repair_reload_window(self.domain),
                self.coordinator.defer_blueprint_scan_publication(self.path),
                BlueprintFileStore.transaction(self.path),
            ):
                try:
                    claims_pending = await self.hass.async_add_executor_job(
                        BlueprintFileStore.find_backup_claims, self.path
                    )
                except OSError:
                    self._delete_backup_recovery = True
                    return "backup_recovery_failed"
                if self._delete_backup_recovery or claims_pending:
                    return (
                        "backups_recovered"
                        if await _restore_backups()
                        else "backup_recovery_failed"
                    )
                usage = get_blueprint_usage_entities(
                    self.hass, self.domain, self._delete_blueprint_id()
                )
                if status := _usage_status(usage):
                    return status
                # Durable intent precedes mutation, but another writer may
                # remove the reviewed file while the save is pending.
                if failure := await _record_recovery(before_removal=True):
                    return failure
                if status := _usage_status(
                    get_blueprint_usage_entities(
                        self.hass, self.domain, self._delete_blueprint_id()
                    )
                ):
                    if initial_generation is not None:
                        try:
                            await self.coordinator.async_discard_reload_attempt(
                                str(self.domain),
                                self.relative_path,
                                initial_generation,
                                require_present=self.path,
                            )
                        except HomeAssistantError:
                            _LOGGER.exception("Could not withdraw reload for %s", self.path)
                            return "recovery_failed_preserved"
                    return status
                try:
                    removed = await self.hass.async_add_executor_job(
                        partial(
                            BlueprintFileStore.remove_blueprint_and_backups,
                            self.path,
                            precondition,
                            False,
                            retained_active_claim=retained_active_claim,
                        )
                    )
                except FileRevisionMismatchError:
                    # The helper may have moved the live path before
                    # rejecting (claim taken, restore failed): record
                    # reload recovery before reporting the change, since
                    # services may still hold the stale blueprint.
                    return await _record_revision_mismatch()
                except OSError:
                    # Partial failure (e.g. claim verification I/O): the
                    # helper reports False for its known vectors, so treat
                    # an escaping OSError the same and let the absent-path
                    # handling below record recovery.
                    _LOGGER.warning(
                        "Partial blueprint deletion failure for %s", self.path, exc_info=True
                    )
                    removed = False
                path_absent = await self.hass.async_add_executor_job(
                    BlueprintFileStore.path_is_absent, self.path
                )
                if not removed and path_absent:
                    try:
                        removed = await self.hass.async_add_executor_job(
                            partial(
                                BlueprintFileStore.remove_blueprint_and_backups,
                                self.path,
                                FileRevisionPrecondition.missing(),
                                False,
                                retained_active_claim=retained_active_claim,
                            )
                        )
                    except FileRevisionMismatchError:
                        # The blueprint was recreated after the absence
                        # check: the missing() safeguard preserved it.
                        # Record reload recovery, then redisplay as changed.
                        return await _record_revision_mismatch()
                    except OSError:
                        _LOGGER.warning(
                            "Partial blueprint cleanup failure for %s",
                            self.path,
                            exc_info=True,
                        )
                        removed = False
                if (
                    (removed or path_absent)
                    and precondition is not None
                    and precondition.must_exist
                    and self.path not in retained_active_claim
                ):
                    # An absence retry cannot prove ownership of the deletion.
                    return await _record_revision_mismatch()
                if not removed:
                    # A failed attempt may still have changed the live
                    # path (partial delete, then a replacement lands).
                    # Recording pending reload is harmless when a
                    # replacement is present (the reload picks it up),
                    # so never gate recovery on the absence snapshot.
                    # But an absent path after failure means the reviewed
                    # bytes were lost: restore them before any reload so
                    # a consumer attaching now still finds the blueprint.
                    if retained_active_claim and await self.hass.async_add_executor_job(
                        BlueprintFileStore.path_is_absent, self.path
                    ):
                        restore_status = await _restore_reviewed_bytes()
                        if restore_status is not None:
                            return restore_status
                    return await _record_recovery() or "delete_failed"
                usage_after = get_blueprint_usage_entities(
                    self.hass, self.domain, self._delete_blueprint_id()
                )
                if status := _usage_status(usage_after):
                    # Unknown or late usage: restore reviewed bytes, redisplay.
                    restore_status = await _restore_reviewed_bytes()
                    if restore_status is not None:
                        return restore_status
                    return await _record_recovery() or status

                def _snapshot_backups() -> dict[str, str]:
                    """Hash readable backups; only those revisions can be claimed."""
                    snapshot: dict[str, str] = {}
                    for _ in range(2):
                        try:
                            found = BlueprintFileStore._find_backup_files(
                                self.path, min_version=0, strict=True
                            )
                        except OSError:
                            _LOGGER.warning(
                                "Failed to scan backups of %s before cleanup",
                                self.path,
                                exc_info=True,
                            )
                        else:
                            break
                    else:
                        return snapshot
                    for _version, backup_path in found:
                        try:
                            if digest := BlueprintFileStore.backup_revision(backup_path):
                                snapshot[backup_path] = digest
                        except OSError:
                            _LOGGER.warning(
                                "Failed to snapshot backup %s before cleanup",
                                backup_path,
                                exc_info=True,
                            )
                    return snapshot

                backup_hashes.update(await self.hass.async_add_executor_job(_snapshot_backups))

                def _confirm_delete_ready() -> str | None:
                    """Verify the retained backups and the active path before acceptance."""
                    for claim in retained_active_claim.values():
                        try:
                            digest = BlueprintFileStore.hash_file_if_regular(claim)
                        except OSError:
                            _LOGGER.warning(
                                "Could not verify active claim for %s", self.path, exc_info=True
                            )
                            return "delete_failed"
                        if precondition is None or digest != precondition.content_hash:
                            raise FileRevisionMismatchError(
                                f"Blueprint changed before deletion: {self.path}"
                            )
                    for backup, claim in retained_backup_claims.items():
                        if BlueprintFileStore.backup_revision(claim) != backup_hashes[backup]:
                            raise OSError(f"Backup changed before deletion: {backup}")
                    owned_claims = set(retained_backup_claims.values())
                    if any(
                        claim not in owned_claims
                        for claims in BlueprintFileStore.find_backup_claims(self.path).values()
                        for claim in claims
                    ) or BlueprintFileStore._backup_namespace_remaining(self.path, strict=True):
                        return "file_changed"
                    presence = BlueprintFileStore._path_presence(self.path)
                    if presence == "unknown":
                        raise OSError(f"Cannot verify absence of {self.path}")
                    return "file_changed" if presence == "present" else None

                deletion_recorded = False

                async def _restore_deletion(status: str) -> str:
                    """Reject deletion and restore its retained recovery files."""
                    restore_status = await _restore_reviewed_bytes()
                    backups_restored = await _restore_backups()
                    if restore_status is not None:
                        return restore_status
                    if failure := await _record_recovery(
                        rolled_back=deletion_recorded or bool(retained_active_claim)
                    ):
                        return failure
                    return status if backups_restored else "backup_recovery_failed"

                backups_removed = False
                for _attempt in range(2):
                    try:
                        backups_removed = await self.hass.async_add_executor_job(
                            partial(
                                BlueprintFileStore.remove_blueprint_and_backups,
                                self.path,
                                FileRevisionPrecondition.missing(),
                                True,
                                backup_hashes=backup_hashes,
                                retained_active_claim=retained_active_claim,
                                retained_backup_claims=retained_backup_claims,
                            )
                        )
                    except FileRevisionMismatchError:
                        return await _restore_deletion("file_changed")
                    except OSError:
                        _LOGGER.warning(
                            "Partial blueprint backup cleanup failure for %s",
                            self.path,
                            exc_info=True,
                        )
                        backups_removed = False
                    if backups_removed or not await self.hass.async_add_executor_job(
                        BlueprintFileStore.path_is_absent, self.path
                    ):
                        break
                # A consumer may attach during backup cleanup; recheck
                # before recording reload/clearing the issue.
                usage_late = get_blueprint_usage_entities(
                    self.hass, self.domain, self._delete_blueprint_id()
                )
                if status := _usage_status(usage_late):
                    return await _restore_deletion(status)
                save_failed = False
                deletion_recorded = True
                try:
                    await self.coordinator.async_record_pending_reload(
                        str(self.domain), self.relative_path, raise_errors=True, deleting=True
                    )
                except Exception:
                    save_failed = True
                # The save can yield to a new consumer even if it fails.
                usage_final = get_blueprint_usage_entities(
                    self.hass, self.domain, self._delete_blueprint_id()
                )
                if status := _usage_status(usage_final):
                    return await _restore_deletion(status)
                if save_failed:
                    return await _restore_deletion("delete_failed")
                no_claims = not retained_active_claim and not retained_backup_claims
                if not backups_removed and not no_claims:
                    return await _restore_deletion("delete_failed")
                try:
                    failure = await self.hass.async_add_executor_job(_confirm_delete_ready)
                except FileRevisionMismatchError:
                    return await _restore_deletion("file_changed")
                except OSError:
                    _LOGGER.warning(
                        "Could not verify backup claims for %s", self.path, exc_info=True
                    )
                    if no_claims:
                        return "deletion_unconfirmed"
                    return await _restore_deletion("backup_verification_failed")
                if failure:
                    return await _restore_deletion(failure)
                if not backups_removed:
                    return "deletion_unconfirmed"
                if no_claims:
                    confirmed = await self.hass.async_add_executor_job(
                        BlueprintFileStore.confirm_deletion, self.path
                    )
                    # A replacement can land during the barrier's executor handoff.
                    try:
                        changed = await self.hass.async_add_executor_job(_confirm_delete_ready)
                    except OSError:
                        return "deletion_unconfirmed"
                    if changed == "file_changed":
                        return await _restore_deletion(changed)
                    if not confirmed:
                        return "deletion_unconfirmed"
                    presence = await self.hass.async_add_executor_job(
                        BlueprintFileStore._deletion_namespace_state, self.path
                    )
                    if presence == "present":
                        return await _restore_deletion("file_changed")
                    if presence == "unknown":
                        return "deletion_unconfirmed"
                if status := _usage_status(
                    get_blueprint_usage_entities(
                        self.hass, self.domain, self._delete_blueprint_id()
                    )
                ):
                    return await _restore_deletion(status)

                # Keep a durable link through the active unlink's executor handoff.
                if retained_active_claim:

                    async def _retire_active(claim: str, *, rollback_sync_pending: bool) -> bool:
                        """Verify and retire one link while preserving the backup claims."""
                        try:
                            await self.hass.async_add_executor_job(
                                partial(
                                    BlueprintFileStore.retire_deletion_claims,
                                    self.path,
                                    {self.path: claim},
                                    precondition,
                                    retained_backups=tuple(retained_backup_claims.values()),
                                    rollback_sync_pending=rollback_sync_pending,
                                )
                            )
                        except FileDeletionSyncError:
                            _LOGGER.warning(
                                "Could not confirm deletion of %s", self.path, exc_info=True
                            )
                            return False
                        return True

                    active_claim = retained_active_claim[self.path]
                    try:
                        rollback_claim = await self.hass.async_add_executor_job(
                            BlueprintFileStore.retain_deletion_rollback, self.path, active_claim
                        )
                        confirmed = await _retire_active(active_claim, rollback_sync_pending=True)
                        usage = get_blueprint_usage_entities(
                            self.hass, self.domain, self._delete_blueprint_id()
                        )
                        if status := _usage_status(usage):
                            return await _restore_deletion(status)
                        rollback_confirmed = await _retire_active(
                            rollback_claim, rollback_sync_pending=False
                        )
                        confirmed = confirmed and rollback_confirmed
                    except FileRevisionMismatchError:
                        return await _restore_deletion("file_changed")
                    except OSError:
                        _LOGGER.warning(
                            "Could not retire active claim for %s", self.path, exc_info=True
                        )
                        return await _restore_deletion("delete_failed")
                    if not confirmed:
                        if (
                            await self.hass.async_add_executor_job(
                                BlueprintFileStore._path_presence, self.path
                            )
                            == "present"
                        ):
                            return await _restore_deletion("file_changed")
                        return "deletion_unconfirmed"
                if retained_backup_claims:
                    # The last usage check above is the acceptance point on the
                    # HA event loop. A later registration cannot veto deletion
                    # once irreversible backup cleanup has started.
                    cleanup_failed = False
                    try:
                        await self.hass.async_add_executor_job(
                            partial(
                                BlueprintFileStore.retire_deletion_claims,
                                self.path,
                                retained_backup_claims,
                                backup_hashes=backup_hashes,
                            )
                        )
                    except FileRevisionMismatchError:
                        # After the first unlink, retirement reports partial cleanup as OSError.
                        return await _restore_deletion("file_changed")
                    except OSError:
                        _LOGGER.warning(
                            "Could not retire backup claims for %s", self.path, exc_info=True
                        )
                        cleanup_failed = True
                    if cleanup_failed:
                        if not retained_active_claim or not await self.hass.async_add_executor_job(
                            BlueprintFileStore.path_is_absent, self.path
                        ):
                            return "backup_cleanup_failed"
                        return "removed_cleanup_failed"
                return "removed"

        async def _delete_and_finalize() -> str:
            """Finish reload and issue handling even if the submitter cancels."""
            withdrawn_issue_id = self.coordinator.get_withdrawn_issue_id(
                self.relative_path, self.domain
            )

            def _registered_withdrawn_issue():
                """Return the registered withdrawn issue entry, if readable."""
                try:
                    return ir.async_get(self.coordinator.hass).async_get_issue(
                        DOMAIN, withdrawn_issue_id
                    )
                except Exception:
                    _LOGGER.debug(
                        "Could not read withdrawn repair issue %s",
                        withdrawn_issue_id,
                        exc_info=True,
                    )
                    return None

            # Snapshot before deletion/refresh: a refresh may replace this
            # issue with newer blueprint details under the same
            # deterministic ID while this flow still holds its initial
            # data, and the prune may delete it during the refresh below.
            snapshot_entry = _registered_withdrawn_issue()
            snapshot_data = (
                dict(snapshot_entry.data)
                if snapshot_entry is not None and isinstance(snapshot_entry.data, dict)
                else None
            )
            snapshot_status_code: int | None = None
            if snapshot_entry is not None and isinstance(
                snapshot_entry.translation_placeholders, dict
            ):
                try:
                    snapshot_status_code = int(
                        snapshot_entry.translation_placeholders.get("status_code") or ""
                    )
                except (TypeError, ValueError):
                    snapshot_status_code = None
            status = await _delete_locked()
            if status in ("removed", "removed_cleanup_failed"):
                try:
                    await self.coordinator.async_reconcile_reload_services({self.domain})
                except Exception:
                    _LOGGER.exception("Blueprint deleted, but reload reconciliation failed")
                try:
                    await self.coordinator.async_request_refresh()
                except Exception:
                    _LOGGER.exception("Blueprint deleted, but the immediate refresh failed")
                if status == "removed":
                    # Recheck unconditionally: both the active and any
                    # backup claims are unlinked (and directory-synced)
                    # before "removed" is returned, so the retained maps
                    # only record owned claims, never entries still on
                    # disk. Refresh may have discovered a newly created
                    # blueprint or a new backup in the namespace.
                    presence = await self.hass.async_add_executor_job(
                        BlueprintFileStore._deletion_namespace_state, self.path
                    )
                    if presence in ("present", "unknown"):
                        # The refresh's prune may already have deleted this
                        # issue (the new entry can land after the prune
                        # recheck). Keep the repair registered while it
                        # waits for fresh consent or a retry. Leave a
                        # surviving issue untouched: creating it again
                        # would replace newer registered details with this
                        # flow's initial snapshot. Recreate only a missing
                        # issue, from the pre-deletion snapshot when
                        # available, through the coordinator's helper.
                        if _registered_withdrawn_issue() is None:
                            info: Mapping[str, object] = snapshot_data or {
                                "relative_path": self.relative_path,
                                "name": self.blueprint_name,
                                "source_url": self.source_url,
                                "domain": self.domain,
                            }
                            try:
                                if snapshot_status_code is not None:
                                    self.coordinator._async_create_withdrawn_issue(
                                        self.path, info, status_code=snapshot_status_code
                                    )
                                else:
                                    self.coordinator._async_create_withdrawn_issue(self.path, info)
                            except Exception:
                                _LOGGER.exception(
                                    "Could not restore withdrawn repair issue for %s", self.path
                                )
                        return "file_changed" if presence == "present" else "deletion_unconfirmed"
                    ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
            return status

        self._delete_in_progress = True
        try:
            task = asyncio.ensure_future(_delete_and_finalize())
            status = await _await_owned_task(task)
            # Hold the guard until the replacement form is ready.
            if status in (
                "usage_unknown",
                "usage_changed",
                "backup_recovery_failed",
                "backups_recovered",
            ):
                self._delete_recapture_pending = True
                return await self.async_step_delete_blueprint()
            if status == "file_changed":
                self._file_changed_pending = True
                return await self.async_step_delete_blueprint()
            if status == "recovery_unknown":
                return self.async_abort(
                    reason="delete_recovery_unknown",
                    description_placeholders={"path": self.path},
                )
            if status == "recovery_failed":
                return self.async_abort(
                    reason="delete_recovery_failed",
                    description_placeholders={"path": self.path},
                )
            if status == "recovery_failed_preserved":
                return self.async_abort(
                    reason="delete_recovery_failed_preserved",
                    description_placeholders={"path": self.path},
                )
            if status in (
                "backup_cleanup_failed",
                "backup_verification_failed",
                "deletion_unconfirmed",
            ):
                return self.async_abort(reason=status, description_placeholders={"path": self.path})
            if status == "removed_cleanup_failed":
                return self.async_abort(
                    reason="delete_cleanup_failed", description_placeholders={"path": self.path}
                )
            if status != "removed":
                return self.async_abort(
                    reason="delete_failed", description_placeholders={"path": self.path}
                )
            return self.async_create_entry(title="", data={})
        finally:
            self._delete_in_progress = False


class IncompatibleBlueprintRepairFlow(RepairsFlow):
    """Handler for incompatible blueprint repair flow."""

    def __init__(
        self,
        coordinator: BlueprintUpdateCoordinator,
        issue_id: str,
        data: Mapping[str, object] | None,
    ) -> None:
        """Initialize the repair flow.

        Args:
            coordinator: Coordinator instance.
            issue_id: Repair issue identifier.
            data: Issue payload data.

        """
        self.coordinator = coordinator
        self.hass = coordinator.hass
        _set_flow_issue_id(self, issue_id)
        self.issue_data: dict[str, object] = dict(data) if isinstance(data, (dict, Mapping)) else {}
        self.relative_path: str = str(self.issue_data.get("relative_path") or "").strip()
        self.path: str = str(self.issue_data.get("path") or "").strip()
        self.domain: FunctionalDomain = normalize_domain(self.issue_data.get("domain"))
        self.blueprint_name: str = str(
            self.issue_data.get("name") or self.relative_path or "Unknown"
        )
        self.source_url: str = str(self.issue_data.get("source_url") or "")
        self.has_auto_fix: bool = str(self.issue_data.get("has_auto_fix")).lower() in {
            "true",
            "1",
        } or bool(self.issue_data.get("candidate_content"))
        self.candidate_content: str = str(self.issue_data.get("candidate_content") or "")
        self.diff_text: str = str(self.issue_data.get("diff_text") or "")
        self.breaks_in_ha_version: str = str(self.issue_data.get("breaks_in_ha_version") or "")
        self.learn_more_url: str = str(self.issue_data.get("learn_more_url") or "")
        self.author_report_url: str = str(self.issue_data.get("author_report_url") or "")
        self.ha_docs_url: str = str(self.issue_data.get("ha_docs_url") or "")
        self.severity: str = str(self.issue_data.get("severity") or "")

        self.candidate_source_file_hash: str | None = (
            str(self.issue_data["candidate_source_file_hash"])
            if self.issue_data.get("candidate_source_file_hash")
            else None
        )

        self._pending_url: str | None = None
        self._pending_content: str | None = None
        self._pending_diff: str | None = None
        self._pending_precondition: FileRevisionPrecondition | None = None
        self._pending_reviewed_text: str | None = None
        self._review_in_progress = False
        self._apply_in_progress = False
        self._parity_deprecation_summary: str | None = None
        self._fork_breaking_error: str | None = None
        self._fork_candidate: tuple[str, str] | None = None
        self._fork_review_token: str | None = None
        self._fork_action_labels: dict[RepairForkAction, str] = {}
        self._auto_fix_fork_url: str | None = None
        self._auto_fix_fork_hash: str | None = None
        self._auto_fix_precondition: FileRevisionPrecondition | None = None
        self._auto_fix_review_token: str | None = None
        self._pending_pin: tuple[BlueprintInstallProgress, str | None] | None = None
        self._removed = False

    def _release_pending_pin(self) -> None:
        """Return only this installation's outstanding intent to refresh recovery."""
        if self._pending_pin is not None:
            self.coordinator.release_auto_fix_pin(self.relative_path, self._pending_pin[0])
            self._pending_pin = None

    @callback
    def async_remove(self) -> None:
        """Release an abandoned retry once any owned write has settled."""
        self._removed = True
        if not self._apply_in_progress:
            self._release_pending_pin()
        super().async_remove()

    def _can_retry_pin(self) -> bool:
        """Bind the retry to the coordinator that installed the reviewed file."""
        entry = self.coordinator.config_entry
        return (
            not self._removed
            and entry is not None
            and BlueprintUpdateCoordinator.get_coordinator_for_flow(self.hass, entry.entry_id)
            is self.coordinator
        )

    async def _async_capture_precondition(self) -> None:
        """Capture the fallback for the local auto-fix without touching fork review."""
        if not self.path:
            return
        try:
            precondition = await self.hass.async_add_executor_job(
                BlueprintFileStore.capture_precondition,
                self.path,
            )
            if (
                self._auto_fix_precondition is None
                and precondition is not None
                and precondition.must_exist
                and precondition.content_hash
            ):
                self._auto_fix_precondition = precondition
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.debug("Could not capture local auto-fix revision", exc_info=True)

    async def async_step_init(
        self, user_input: dict[str, object] | None = None
    ) -> RepairsFlowResult:
        """Handle the initial menu step.

        Args:
            user_input: Optional user input dictionary.

        Returns:
            FlowResult displaying options or menu.

        """
        if not self.relative_path or not self.path:
            ir.async_delete_issue(self.coordinator.hass, DOMAIN, self.issue_id)
            return self.async_abort(reason="missing_issue_data")

        menu_options: list[str] = []
        if self.has_auto_fix and self.candidate_content:
            menu_options.append(RepairIncompatibleAction.AUTO_FIX.value)
        if self.severity == IncompatibilitySeverity.DEPRECATION.value:
            menu_options.append(RepairIncompatibleAction.ACKNOWLEDGE.value)
        menu_options.append(RepairIncompatibleAction.CHANGE_URL.value)
        persisted = self.coordinator._persisted_metadata.get(self.relative_path, {})
        if persisted.get("pinned"):
            menu_options.append(RepairIncompatibleAction.UNPIN.value)

        links: list[str] = []
        if self.author_report_url:
            links.append(f"[Report to Blueprint Author]({self.author_report_url})")
        if self.ha_docs_url:
            links.append(f"[Official Documentation]({self.ha_docs_url})")
        resource_links = "\n".join(f"- {link}" for link in links) if links else "None"

        return self.async_show_menu(
            step_id="init",
            menu_options=menu_options,
            description_placeholders={
                "name": self.blueprint_name,
                "path": self.relative_path,
                "ha_version": get_ha_version(self.coordinator.hass),
                "error_summary": str(
                    self.issue_data.get("errors")
                    or self.issue_data.get("warnings")
                    or "Unknown issue"
                ),
                "affected_entities": str(self.issue_data.get("affected_entities") or "None"),
                "resource_links": resource_links,
                "diagnostic_snippet": (
                    f"Blueprint: {self.blueprint_name} ({self.relative_path})\n"
                    f"Severity: {self.severity}\n"
                    f"Details:\n{self.issue_data.get('errors') or self.issue_data.get('warnings')}"
                ),
            },
        )

    async def async_step_auto_fix(
        self, user_input: dict[str, object] | None = None
    ) -> RepairsFlowResult:
        """Handle the auto-fix review and apply step.

        Args:
            user_input: Optional user input dictionary.

        Returns:
            FlowResult displaying diff form or applying changes.

        """
        if (
            not self._apply_in_progress
            and not self._review_in_progress
            and self.candidate_source_file_hash is None
            and self._auto_fix_precondition is None
        ):
            await self._async_capture_precondition()

        if user_input is not None:
            if self._apply_in_progress or self._review_in_progress:
                return self._show_auto_fix()
            if (
                self._auto_fix_review_token is None
                or user_input.get("confirm_apply") != self._auto_fix_review_token
            ):
                return self._show_auto_fix(errors={"base": "confirmation_required"})
            self._apply_in_progress = True
            try:
                return await _await_owned_task(
                    asyncio.ensure_future(self._async_execute_auto_fix())
                )
            except asyncio.CancelledError:
                # The owned operation has settled, but its retry form cannot
                # reach the submitter. Transfer only its still-owned intent.
                self._release_pending_pin()
                raise
            finally:
                self._apply_in_progress = False
                # HA may remove the flow between task completion and resumption.
                if self._removed:
                    self._release_pending_pin()

        return self._show_auto_fix()

    def _show_auto_fix(self, errors: dict[str, str] | None = None) -> RepairsFlowResult:
        """Render a confirmation bound to the current modernization candidate."""
        if self._auto_fix_review_token is None:
            self._auto_fix_review_token = secrets.token_urlsafe()
        fork_label = self._fork_action_labels.get(RepairForkAction.AUTO_FIX, _FORK_AUTO_FIX_LABEL)
        return self.async_show_form(
            step_id="auto_fix",
            data_schema=vol.Schema(
                {
                    vol.Required("confirm_apply"): _ReviewSelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=self._auto_fix_review_token, label="✓")
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
            errors=errors,
            description_placeholders={
                "name": self.blueprint_name,
                "path": self.relative_path,
                "patch_notice": (
                    f"{fork_label}: `{redact_url(self._auto_fix_fork_url)}`"
                    if self._auto_fix_fork_url
                    else "Proposed modernization patch:"
                ),
                "diff_text": self.diff_text or "No diff available",
            },
        )

    async def _async_execute_auto_fix(self) -> RepairsFlowResult:
        """Apply candidate patch, create backup, and pin blueprint.

        Returns:
            FlowResult completing the flow or aborting on failure.

        """
        info = self.coordinator.data.get(self.path, {})
        remote_h = (
            self._auto_fix_fork_hash
            if self._auto_fix_fork_url is not None
            else info.get("remote_hash")
            or self.coordinator._persisted_metadata.get(self.relative_path, {}).get("remote_hash")
        )
        if self.candidate_source_file_hash:
            precondition = FileRevisionPrecondition.existing(self.candidate_source_file_hash)
        else:
            precondition = self._auto_fix_precondition

        upstream_hash = str(remote_h) if remote_h is not None else None
        progress = BlueprintInstallProgress()
        try:
            await self.coordinator.async_install_blueprint(
                self.path,
                self.candidate_content,
                auto_fix_upstream=upstream_hash,
                reload_services=True,
                backup=True,
                source_url=self._auto_fix_fork_url,
                prefer_source_url=self._auto_fix_fork_url is not None,
                file_precondition=precondition,
                install_progress=progress,
            )
        except asyncio.CancelledError:
            self.coordinator.release_auto_fix_pin(self.relative_path, progress)
            raise
        except Exception as err:
            self.coordinator.release_auto_fix_pin(self.relative_path, progress)
            if isinstance(err, FileRevisionMismatchError) or isinstance(
                getattr(err, "__cause__", None), FileRevisionMismatchError
            ):
                return self.async_abort(
                    reason="file_changed",
                    description_placeholders={"error": str(err)},
                )
            if isinstance(err.__cause__, FileReplacementVerificationError):
                return self.async_abort(
                    reason="replacement_unverified",
                    description_placeholders={"error": str(err)},
                )
            if progress.committed:
                return self.async_abort(
                    reason="finalize_failed",
                    description_placeholders={"error": str(err)},
                )
            return self.async_abort(
                reason="patch_failed",
                description_placeholders={"error": str(err)},
            )
        self._auto_fix_review_token = None
        self._pending_pin = (progress, upstream_hash)
        return await self._async_finish_auto_fix()

    async def _async_finalize_pin_and_issue(
        self,
        progress: BlueprintInstallProgress,
        *,
        pin: bool,
        upstream_hash: str | None = None,
        retry: bool = False,
    ) -> None:
        """Complete issue bookkeeping inside the owned pin operation."""
        if retry and not self._can_retry_pin():
            raise HomeAssistantError("Repair retry expired")
        await self.coordinator.async_finalize_repair_pin(
            self.relative_path, self.path, progress, pin=pin, upstream_hash=upstream_hash
        )
        if retry and not self._can_retry_pin():
            raise HomeAssistantError("Repair retry expired")
        if bool(self.coordinator._current_pin_snapshot(self.relative_path).get("pinned")) != pin:
            raise HomeAssistantError("Pin decision was not applied")
        self._pending_pin = None
        ir.async_delete_issue(self.coordinator.hass, DOMAIN, self.issue_id)

    async def async_step_retry_pin(
        self, user_input: dict[str, object] | None = None
    ) -> RepairsFlowResult:
        """Retry only the metadata write for the previously reviewed installation."""
        if not self._can_retry_pin():
            self._release_pending_pin()
            return self.async_abort(
                reason="finalize_failed", description_placeholders={"error": "Repair retry expired"}
            )
        if user_input is None or self._apply_in_progress:
            return self.async_show_form(step_id="retry_pin", data_schema=vol.Schema({}))
        self._apply_in_progress = True
        try:
            return await self._async_finish_auto_fix(retry=True)
        finally:
            self._apply_in_progress = False
            if self._removed:
                self._release_pending_pin()

    async def _async_finish_auto_fix(self, *, retry: bool = False) -> RepairsFlowResult:
        """Pin the installed revision, retaining its ownership proof on save failure."""
        if self._pending_pin is None:
            return self.async_abort(reason="missing_issue_data")
        progress, upstream_hash = self._pending_pin
        try:
            await _await_owned_task(
                asyncio.ensure_future(
                    self._async_finalize_pin_and_issue(
                        progress, pin=True, upstream_hash=upstream_hash, retry=retry
                    )
                )
            )
        except asyncio.CancelledError:
            self._release_pending_pin()
            raise
        except FileRevisionMismatchError as err:
            self._release_pending_pin()
            return self.async_abort(
                reason="file_changed", description_placeholders={"error": str(err)}
            )
        except Exception as err:
            current_pin = self.coordinator._current_pin_snapshot(self.relative_path)
            if progress.pin_snapshot == current_pin:
                _LOGGER.warning("Could not pin installed blueprint %s: %s", self.path, err)
                return await self.async_step_retry_pin()
            self._release_pending_pin()
            return self.async_abort(
                reason="finalize_failed", description_placeholders={"error": str(err)}
            )
        return self.async_create_entry(title="", data={})

    async def async_step_acknowledge(
        self, user_input: dict[str, object] | None = None
    ) -> RepairsFlowResult:
        """Handle acknowledging and dismissing a deprecation warning.

        Args:
            user_input: Optional user input dictionary.

        Returns:
            FlowResult showing form or completing dismissal.

        """
        if user_input is None:
            return self.async_show_form(
                step_id="acknowledge",
                data_schema=vol.Schema({vol.Required("confirm_acknowledge", default=False): bool}),
                description_placeholders={
                    "name": self.blueprint_name,
                    "path": self.relative_path,
                    "breaks_in_ha_version": self.breaks_in_ha_version or "a future release",
                },
            )
        if not user_input.get("confirm_acknowledge"):
            return self.async_show_form(
                step_id="acknowledge",
                data_schema=vol.Schema({vol.Required("confirm_acknowledge", default=False): bool}),
                errors={"base": "confirmation_required"},
                description_placeholders={
                    "name": self.blueprint_name,
                    "path": self.relative_path,
                    "breaks_in_ha_version": self.breaks_in_ha_version or "a future release",
                },
            )
        if self._review_in_progress or self._apply_in_progress:
            # HA does not serialize same-flow submissions; never dismiss
            # from the stale issue-time hash while another step owns the flow.
            return await self.async_step_acknowledge()
        local_h = (
            self.issue_data.get("local_hash")
            or self.coordinator.data.get(self.path, {}).get("local_hash")
            or self.coordinator._persisted_metadata.get(self.relative_path, {}).get("local_hash")
        )
        dismissed_data: dict[str, object] = {
            "dismissed_at_hash": str(local_h) if local_h else "",
            "dismissed_at_ha_version": get_ha_version(self.coordinator.hass),
            "issue_id": self.issue_id,
        }
        await self.coordinator.async_set_dismissed_warning(
            self.relative_path, self.path, dismissed_data
        )
        ir.async_delete_issue(self.coordinator.hass, DOMAIN, self.issue_id)
        return self.async_create_entry(title="", data={})

    async def async_step_change_url(
        self,
        user_input: dict[str, object] | None = None,
        errors: dict[str, str] | None = None,
    ) -> RepairsFlowResult:
        """Handle switching tracking to a community fork, serialized per flow.

        HA does not serialize concurrent same-flow submissions; a
        second submission while a fork review is running redisplays
        the form instead of rewriting the shared pending slots.
        """
        if user_input is not None:
            if self._review_in_progress or self._apply_in_progress:
                return self.async_show_form(
                    step_id="change_url",
                    data_schema=vol.Schema(
                        {
                            vol.Required("url"): TextSelector(
                                TextSelectorConfig(type=TextSelectorType.URL)
                            )
                        }
                    ),
                    errors=dict(errors) if errors else {},
                    description_placeholders={
                        "name": self.blueprint_name,
                        "path": self.relative_path,
                        "relative_path": self.relative_path,
                        "ha_version": get_ha_version(self.coordinator.hass),
                        "error": self._fork_breaking_error or "",
                    },
                )
            self._review_in_progress = True
            try:
                return await self._async_fork_review(user_input, errors)
            finally:
                self._review_in_progress = False
        return await self._async_fork_review(user_input, errors)

    async def _async_fork_review(
        self,
        user_input: dict[str, object] | None = None,
        errors: dict[str, str] | None = None,
    ) -> RepairsFlowResult:
        """Run one fork review against snapshot-bound pending state.

        Args:
            user_input: Optional user input dictionary.
            errors: Optional errors dictionary to pre-populate form.

        Returns:
            FlowResult displaying fork URL input form or confirm step.

        """
        errors = dict(errors) if errors else {}
        if user_input is not None:
            self._fork_review_token = None
            self._fork_breaking_error = None
            if url := str(user_input.get("url") or "").strip():
                fork_content = ""
                try:
                    (
                        fork_content,
                        _url,
                        _author,
                        _name,
                        _resp,
                    ) = await self.coordinator._async_fetch_import_data(url)
                except (
                    httpx.HTTPError,
                    httpx.InvalidURL,
                    HomeAssistantError,
                    ValueError,
                    OSError,
                ) as err:
                    _LOGGER.warning("Failed to fetch fork from %s: %s", redact_url(url), err)
                    errors["url"] = "invalid_url"

                if not errors and fork_content:
                    report = await self.coordinator.async_validate_local_blueprint_compatibility(
                        self.relative_path, self.path, fork_content
                    )
                    if report.severity == IncompatibilitySeverity.BREAKING:
                        errors["base"] = "fork_breaking_error"
                        self._fork_breaking_error = "; ".join(report.errors[:2])
                    else:
                        error = await self._async_prepare_fork_review(url, fork_content, report)
                        if error is None:
                            return self._show_fork_confirmation()
                        errors["url"] = error.value

            else:
                errors["url"] = "missing_url"
        return self.async_show_form(
            step_id="change_url",
            data_schema=vol.Schema(
                {vol.Required("url"): TextSelector(TextSelectorConfig(type=TextSelectorType.URL))}
            ),
            errors=errors,
            description_placeholders={
                "name": self.blueprint_name,
                "path": self.relative_path,
                "relative_path": self.relative_path,
                "ha_version": get_ha_version(self.coordinator.hass),
                "error": self._fork_breaking_error or "",
            },
        )

    async def _async_prepare_fork_review(
        self, url: str, content: str, report: CompatibilityReport
    ) -> RepairError | None:
        """Publish the review only after all work on the same snapshot succeeds."""
        try:
            current, revision = await self.coordinator.hass.async_add_executor_job(
                BlueprintFileStore.read_revision_snapshot, self.path
            )
        except FileRevisionMismatchError:
            return RepairError.FILE_CHANGED
        except Exception:
            return RepairError.REVISION_CAPTURE_FAILED
        if not revision.must_exist or not revision.content_hash:
            return RepairError.INVALID_URL

        diff = "".join(
            unified_diff(
                current.splitlines(keepends=True),
                content.splitlines(keepends=True),
                fromfile=f"a/{self.relative_path}",
                tofile=f"b/{self.relative_path}",
            )
        )
        local_warnings = set(str(self.issue_data.get("warnings") or "").splitlines())
        shared = sorted(w for w in local_warnings.intersection(report.warnings) if w.strip())
        candidate = await self.coordinator.async_generate_modernized_candidate(
            self.relative_path,
            self.path,
            content,
            normalize_domain(self.issue_data.get("domain")) or FunctionalDomain.AUTOMATION,
            dynamic_replacements=report.renamed_keys,
        )
        labels: dict[RepairForkAction, str] = {}
        for action, fallback in (
            (RepairForkAction.PROCEED, "Proceed with update from fork"),
            (RepairForkAction.AUTO_FIX, _FORK_AUTO_FIX_LABEL),
            (RepairForkAction.DIFFERENT_URL, "Enter a different URL"),
        ):
            key = f"repair_fork_action.options.{action.value}"
            label = await self.coordinator.async_translate(key, category="selector")
            labels[action] = fallback if label == key else label

        self._pending_url = url
        self._pending_content = content
        self._pending_diff = diff
        self._pending_reviewed_text = current
        self._pending_precondition = revision
        self._parity_deprecation_summary = "; ".join(shared) or None
        self._fork_candidate = candidate
        self._fork_action_labels = labels
        self._fork_review_token = secrets.token_urlsafe()
        return None

    async def async_step_confirm_fork(
        self, user_input: dict[str, object] | None = None
    ) -> RepairsFlowResult:
        """Apply only the completed review, holding ownership across awaits."""
        if user_input is None or self._apply_in_progress or self._review_in_progress:
            return self._show_fork_confirmation()
        action = user_input.get("fork_action")
        if action == RepairForkAction.DIFFERENT_URL.value:
            self._fork_review_token = None
            return await self.async_step_change_url()
        token = self._fork_review_token
        if token is None:
            return await self.async_step_change_url()
        proceed = action == f"{token}:{RepairForkAction.PROCEED.value}"
        candidate = self._fork_candidate
        if not proceed and (
            action != f"{token}:{RepairForkAction.AUTO_FIX.value}" or candidate is None
        ):
            return self._show_fork_confirmation()
        self._apply_in_progress = True
        try:
            if proceed:
                return await self._async_execute_fork_switch()
            if candidate is None:
                return self._show_fork_confirmation()
            self._fork_review_token = None
            reviewed_text = self._pending_reviewed_text
            reviewed_revision = self._pending_precondition
            if (
                reviewed_text is None
                or reviewed_revision is None
                or not reviewed_revision.must_exist
            ):
                return await self.async_step_change_url(
                    errors={"url": RepairError.REVISION_CAPTURE_FAILED.value}
                )
            try:
                _, current_revision = await self.coordinator.hass.async_add_executor_job(
                    BlueprintFileStore.read_revision_snapshot, self.path
                )
            except FileRevisionMismatchError:
                return await self.async_step_change_url(
                    errors={"url": RepairError.FILE_CHANGED.value}
                )
            except Exception:
                return await self.async_step_change_url(
                    errors={"url": RepairError.REVISION_CAPTURE_FAILED.value}
                )
            if current_revision != reviewed_revision:
                return await self.async_step_change_url(
                    errors={"url": RepairError.FILE_CHANGED.value}
                )
            self.candidate_content = candidate[0]
            self._auto_fix_review_token = None
            self.diff_text = "".join(
                unified_diff(
                    reviewed_text.splitlines(keepends=True),
                    self.candidate_content.splitlines(keepends=True),
                    fromfile=f"a/{self.relative_path}",
                    tofile=f"b/{self.relative_path}",
                )
            )
            self.candidate_source_file_hash = reviewed_revision.content_hash
            self._auto_fix_fork_url = self._pending_url
            self._auto_fix_fork_hash = hash_content(
                self._pending_content or "",
                self._pending_url,
                expected_domain=normalize_domain(self.issue_data.get("domain")),
            )
            return await self.async_step_auto_fix()
        finally:
            self._apply_in_progress = False

    def _show_fork_confirmation(self, errors: dict[str, str] | None = None) -> RepairsFlowResult:
        """Render the current fork review without changing its state."""
        if self._parity_deprecation_summary:
            rem_ver = self.breaks_in_ha_version or "a future release"
            fork_notice = (
                f"**Notice: Fork Contains the Same Deprecation Warning**\n"
                f"This fork also uses deprecated syntax ({self._parity_deprecation_summary}) "
                f"scheduled for removal in Home Assistant {rem_ver}. "
                f"Switching will update tracking, but will not resolve upcoming deprecations."
            )
        else:
            fork_notice = "This fork passes Home Assistant validation with zero breaking errors."

        options: list[SelectOptionDict] = []
        if self._fork_review_token is not None:
            actions = [RepairForkAction.PROCEED]
            if self._fork_candidate is not None:
                actions.append(RepairForkAction.AUTO_FIX)
            options.extend(
                SelectOptionDict(
                    value=f"{self._fork_review_token}:{action.value}",
                    label=self._fork_action_labels.get(action, action.value),
                )
                for action in actions
            )
        options.append(
            SelectOptionDict(
                value=RepairForkAction.DIFFERENT_URL.value,
                label=self._fork_action_labels.get(
                    RepairForkAction.DIFFERENT_URL, "Enter a different URL"
                ),
            )
        )
        return self.async_show_form(
            step_id="confirm_fork",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required("fork_action"): _ReviewSelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
            description_placeholders={
                "name": self.blueprint_name,
                "fork_notice": fork_notice,
                "diff_text": self._pending_diff or "No changes",
            },
        )

    async def _async_execute_fork_switch(self) -> RepairsFlowResult:
        """Execute fork update in-place preserving filesystem path.

        Returns:
            FlowResult completing flow or displaying error.

        """
        if (
            self._pending_precondition is None
            or not self._pending_precondition.must_exist
            or not self._pending_precondition.content_hash
        ):
            return await self.async_step_change_url(errors={"url": RepairError.INVALID_URL.value})

        result = await _await_owned_task(asyncio.ensure_future(self._async_commit_fork_switch()))
        if isinstance(result, asyncio.Task):
            try:
                await asyncio.shield(result)
            except Exception:
                _LOGGER.exception("Fork switch committed, but reload reconciliation failed")
        elif result is not None:
            return result
        try:
            await self.coordinator.async_request_refresh()
        except Exception:
            _LOGGER.exception("Fork switch committed, but the immediate refresh failed")
        return self.async_create_entry(title="", data={})

    async def _async_commit_fork_switch(self) -> RepairsFlowResult | asyncio.Task[set[str]] | None:
        """Own installation, unpinning and reload dispatch, but not the Core reload."""
        url = self._pending_url or ""
        raw_content = self._pending_content or ""
        progress = BlueprintInstallProgress()
        try:
            domain = await self.coordinator.async_install_blueprint(
                self.path,
                raw_content,
                reload_services=False,
                backup=True,
                source_url=url,
                prefer_source_url=True,
                file_precondition=self._pending_precondition,
                install_progress=progress,
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:
            if isinstance(err, FileRevisionMismatchError) or isinstance(
                err.__cause__, FileRevisionMismatchError
            ):
                self._fork_review_token = None
                return await self.async_step_change_url(errors={"url": RepairError.FILE_CHANGED})
            unverified = isinstance(err.__cause__, FileReplacementVerificationError)
            if progress.committed or unverified:
                # Fork content landed but is unverified: never offer a
                # same-token retry against the stale precondition.
                self._fork_review_token = None
                return self.async_abort(
                    reason="replacement_unverified" if unverified else "finalize_failed",
                    description_placeholders={"error": str(err)},
                )
            return self._show_fork_confirmation(errors={"base": str(err)})

        try:
            await self._async_finalize_pin_and_issue(progress, pin=False)
        except FileRevisionMismatchError as err:
            self._fork_review_token = None
            return self.async_abort(
                reason="file_changed", description_placeholders={"error": str(err)}
            )
        except Exception as err:
            self._fork_review_token = None
            return self.async_abort(
                reason="finalize_failed", description_placeholders={"error": str(err)}
            )
        finally:
            # The installed file needs a reload even if unpinning failed or
            # the submitter cancelled while waiting for the owned operation.
            reload_task = None
            if domain:
                reload_coro = self.coordinator.async_reconcile_reload_services(
                    [domain], pending_only=True
                )
                try:
                    reload_task = self.coordinator.hass.async_create_background_task(
                        reload_coro, name=f"{DOMAIN}_fork_reload"
                    )
                except Exception:
                    reload_coro.close()
                    _LOGGER.exception("Fork switch committed, but reload scheduling failed")
        return reload_task

    async def async_step_unpin(
        self, user_input: dict[str, object] | None = None
    ) -> RepairsFlowResult:
        """Handle unpinning a blueprint.

        Args:
            user_input: Optional user input dictionary.

        Returns:
            FlowResult confirming unpin or executing unpin.

        """
        if user_input is None:
            return self.async_show_form(
                step_id="unpin",
                data_schema=vol.Schema({vol.Required("confirm_unpin", default=False): bool}),
                description_placeholders={
                    "name": self.blueprint_name,
                    "path": self.relative_path,
                    "source_url": self.source_url or "upstream author",
                },
            )
        if not user_input.get("confirm_unpin"):
            return self.async_show_form(
                step_id="unpin",
                data_schema=vol.Schema({vol.Required("confirm_unpin", default=False): bool}),
                errors={"base": "confirmation_required"},
                description_placeholders={
                    "name": self.blueprint_name,
                    "path": self.relative_path,
                    "source_url": self.source_url or "upstream author",
                },
            )
        if self._review_in_progress or self._apply_in_progress:
            return await self.async_step_unpin()
        try:
            await self.coordinator.async_unpin_blueprint(
                self.relative_path, self.path, raise_errors=True
            )
        except HomeAssistantError as err:
            return self.async_abort(
                reason="unpin_failed", description_placeholders={"error": str(err)}
            )
        ir.async_delete_issue(self.coordinator.hass, DOMAIN, self.issue_id)
        await self.coordinator.async_request_refresh()
        return self.async_create_entry(title="", data={})


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: Mapping[str, object] | None,
) -> RepairsFlow:
    """Create a repair fix flow.

    Args:
        hass: HomeAssistant instance.
        issue_id: Identifier of the repair issue.
        data: Issue data dictionary.

    Returns:
        RepairsFlow instance for the issue.

    Raises:
        UnknownFlow: If issue data is missing or coordinator cannot be found.

    """
    if not data:
        raise data_entry_flow.UnknownFlow("Missing required issue data")

    config_entry_id_raw = data.get("config_entry_id")
    config_entry_id: str | None = (
        str(config_entry_id_raw) if isinstance(config_entry_id_raw, str) else None
    )
    coordinator = BlueprintUpdateCoordinator.get_coordinator_for_flow(hass, config_entry_id)

    if coordinator is None:
        if config_entry_id:
            raise data_entry_flow.UnknownFlow(
                f"No active coordinator found for config entry {config_entry_id}"
            )
        raise data_entry_flow.UnknownFlow(
            "No active coordinator found; either provide config_entry_id in issue data "
            "or ensure only a single coordinator exists"
        )

    if issue_id.startswith(RepairIssueType.INCOMPATIBLE_BLUEPRINT.value) or (
        data and data.get("issue_type") == RepairIssueType.INCOMPATIBLE_BLUEPRINT.value
    ):
        return IncompatibleBlueprintRepairFlow(coordinator, issue_id, data)

    return WithdrawnBlueprintRepairFlow(coordinator, issue_id, data)
