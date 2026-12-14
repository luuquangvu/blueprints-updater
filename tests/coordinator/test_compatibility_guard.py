"""Tests for Blueprints Updater Advanced Compatibility Guard logic."""

import asyncio
import contextlib
import threading
from datetime import timedelta
from types import MappingProxyType, SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.helpers.storage import Store as HAStore
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util.async_ import create_eager_task
from homeassistant.util.file import WriteError

from custom_components.blueprints_updater import _async_register_services, async_update_options
from custom_components.blueprints_updater.const import (
    CONF_CHECK_COMPATIBILITY,
    DOMAIN,
    IncompatibilitySeverity,
    IntegrationService,
)
from custom_components.blueprints_updater.coordinator import (
    BlueprintBlockingReason,
    BlueprintRiskType,
    BlueprintUpdateCoordinator,
    CompatibilityReport,
    PinReason,
    Store,
    StructuredRisk,
)
from custom_components.blueprints_updater.file_store import BlueprintFileStore

from .utils import make_real_executor


@pytest.fixture
def coordinator(hass):
    """Create a real BlueprintUpdateCoordinator instance for tests."""
    entry = MagicMock()
    entry.domain = DOMAIN
    entry.entry_id = "test_entry"
    entry.options = {}
    entry.data = {}
    with patch.object(DataUpdateCoordinator, "__init__", return_value=None):
        instance = BlueprintUpdateCoordinator(hass, entry, timedelta(hours=24))

    instance.hass = hass
    instance.config_entry = entry
    instance.setup_complete = True
    instance.data = {}

    instance.async_translate = cast(
        Any, AsyncMock(side_effect=lambda key, **kwargs: f"translated:{key}")
    )

    return instance


@pytest.fixture
def automation_dir(coordinator, tmp_path):
    """Root the real eligibility walk in the mocked scan's blueprint tree."""
    coordinator.hass.config.path = lambda *parts: str(tmp_path.joinpath(*parts))
    directory = tmp_path / "blueprints" / "automation"
    directory.mkdir(parents=True)
    return directory


def _prepare_blueprint_entry(coordinator: BlueprintUpdateCoordinator, blueprint_path: str):
    """Helper to pre-populate coordinator state for a blueprint."""
    coordinator.data[blueprint_path] = {
        "updatable": True,
        "breaking_risks": [],
        "update_blocking_reason": None,
        "name": "Test Blueprint",
        "relative_path": blueprint_path,
        "local_file_hash": "local-file-hash",
    }


@pytest.mark.asyncio
async def test_auto_update_guard_blocks_when_risks_present(coordinator: BlueprintUpdateCoordinator):
    """Auto-update is blocked when compatibility risk is present and entities are in use."""
    blueprint_path = "automation/test_blueprint.yaml"
    _prepare_blueprint_entry(coordinator, blueprint_path)

    with (
        patch.object(coordinator, "_get_blueprint_consumers", return_value=["automation.test"]),
        patch.object(coordinator, "_async_send_auto_update_notification", return_value=None),
    ):
        new_content = "blueprint: name: New"
        risks: list[StructuredRisk] = [
            {
                "type": BlueprintRiskType.COMPATIBILITY,
                "args": {"entity": "automation.test", "error": "Incompatible change"},
            }
        ]

        result = await coordinator._handle_auto_update_step(
            blueprint_path,
            coordinator.data[blueprint_path],
            new_content,
            risks,
            [],
            set(),
            remote_hash="new_hash",
            new_etag="new_etag",
        )

    assert result is True
    entry = coordinator.data[blueprint_path]
    assert entry["updatable"] is True
    assert entry["update_blocking_reason"] == BlueprintBlockingReason.BREAKING_CHANGE


@pytest.mark.asyncio
async def test_auto_update_proceeds_when_risks_and_no_consumers(
    coordinator: BlueprintUpdateCoordinator,
):
    """Auto-update proceeds when risks exist but no entities use the blueprint."""
    blueprint_path = "automation/test_no_consumers.yaml"
    _prepare_blueprint_entry(coordinator, blueprint_path)

    async def mock_install(path, *args, **kwargs):
        """Mock installation helper."""
        if coordinator.data and path in coordinator.data:
            coordinator.data[path].update(
                {
                    "updatable": False,
                    "local_hash": "new_hash",
                    "remote_hash": "new_hash",
                    "last_error": None,
                    "auto_update_last_error": None,
                    "remote_content": None,
                    "invalid_remote_hash": None,
                    "breaking_risks": [],
                    "update_blocking_reason": None,
                }
            )

    with (
        patch.object(coordinator, "_get_blueprint_consumers", return_value=[]),
        patch.object(coordinator, "async_install_blueprint", side_effect=mock_install),
    ):
        new_content = "blueprint: name: New"
        risks: list[StructuredRisk] = [
            {"type": BlueprintRiskType.NEW_MANDATORY, "args": {"input": "test"}}
        ]

        result = await coordinator._handle_auto_update_step(
            blueprint_path,
            coordinator.data[blueprint_path],
            new_content,
            risks,
            [],
            set(),
            remote_hash="new_hash",
            new_etag="new_etag",
        )

    assert result is True
    entry = coordinator.data[blueprint_path]
    assert entry["updatable"] is False
    assert entry["update_blocking_reason"] is None
    assert entry["breaking_risks"] == []


@pytest.mark.asyncio
async def test_async_summarize_risks_formatting_and_translation_fallback(coordinator, monkeypatch):
    """Ensure async_summarize_risks formats bullets and falls back to risk_unknown."""
    translated_keys = []

    async def fake_async_translate(key, **kwargs):
        """Fake async translation helper."""
        translated_keys.append(key)
        return f"translated:{key}"

    monkeypatch.setattr(coordinator, "async_translate", fake_async_translate)

    risks: list[StructuredRisk] = cast(
        list[StructuredRisk],
        [
            {"type": BlueprintRiskType.NEW_MANDATORY, "args": {"input": "input1"}},
            {
                "type": BlueprintRiskType.MISSING_INPUT,
                "args": {"input": "input2", "entity": "sensor.test"},
            },
            {"type": "completely_unknown", "args": {"input": "input3"}},
        ],
    )

    summary = await coordinator.async_summarize_risks(risks)

    lines = summary.splitlines()
    assert len(lines) == 3
    assert all(line.startswith("- ") for line in lines)

    assert any("risk_new_mandatory" in key for key in translated_keys)
    assert any("risk_missing_input" in key for key in translated_keys)
    assert any("risk_unknown" in key for key in translated_keys)


@pytest.mark.asyncio
async def test_auto_update_guard_blocks_on_system_error(coordinator: BlueprintUpdateCoordinator):
    """Auto-update is blocked when a system error risk is present, even without consumers."""
    blueprint_path = "automation/system_error.yaml"
    _prepare_blueprint_entry(coordinator, blueprint_path)

    with (
        patch.object(coordinator, "_get_blueprint_consumers", return_value=[]),
        patch.object(coordinator, "_async_send_auto_update_notification", return_value=None),
        patch.object(coordinator, "async_translate", side_effect=lambda key, **kwargs: key),
    ):
        risks: list[StructuredRisk] = [
            {"type": BlueprintRiskType.SYSTEM_ERROR, "args": {"error": "Critical fail"}}
        ]

        result = await coordinator._handle_auto_update_step(
            blueprint_path,
            coordinator.data[blueprint_path],
            "blueprint: name: New",
            risks,
            [],
            set(),
            remote_hash="new_hash",
            new_etag="new_etag",
        )

    assert result is True
    entry = coordinator.data[blueprint_path]
    assert entry["updatable"] is True
    assert entry["update_blocking_reason"] == BlueprintBlockingReason.SYSTEM_ERROR


@pytest.mark.asyncio
async def test_auto_update_guard_blocks_on_usage_lookup_failure(
    coordinator: BlueprintUpdateCoordinator,
):
    """Auto-update is blocked when consumer discovery fails."""
    blueprint_path = "automation/usage_lookup_failure.yaml"
    _prepare_blueprint_entry(coordinator, blueprint_path)

    with (
        patch.object(coordinator, "_get_blueprint_consumers", return_value=None),
        patch.object(coordinator, "_async_send_auto_update_notification", return_value=None),
    ):
        result = await coordinator._handle_auto_update_step(
            blueprint_path,
            coordinator.data[blueprint_path],
            "blueprint: name: New",
            [{"type": BlueprintRiskType.COMPATIBILITY, "args": {}}],
            [],
            set(),
            remote_hash="new_hash",
            new_etag="new_etag",
        )

    assert result is True
    assert coordinator.data[blueprint_path]["update_blocking_reason"] == (
        BlueprintBlockingReason.SYSTEM_ERROR
    )


@pytest.mark.asyncio
async def test_auto_update_guard_blocks_when_compatibility_risk_present_even_without_consumers(
    coordinator: BlueprintUpdateCoordinator,
):
    """Auto-update is blocked when compatibility risk is present.

    Applies even if no entities currently use the blueprint.
    """
    blueprint_path = "automation/test_compat_no_consumers.yaml"
    _prepare_blueprint_entry(coordinator, blueprint_path)

    with (
        patch.object(coordinator, "_get_blueprint_consumers", return_value=[]),
        patch.object(coordinator, "_async_send_auto_update_notification", return_value=None),
        patch.object(coordinator, "async_translate", side_effect=lambda key, **kwargs: key),
    ):
        risks: list[StructuredRisk] = [
            {
                "type": BlueprintRiskType.COMPATIBILITY,
                "args": {
                    "entity": blueprint_path,
                    "error": "Entity ID  is an invalid entity ID",
                },
            }
        ]

        result = await coordinator._handle_auto_update_step(
            blueprint_path,
            coordinator.data[blueprint_path],
            "blueprint: name: New",
            risks,
            [],
            set(),
            remote_hash="new_hash",
            new_etag="new_etag",
        )

    assert result is True
    entry = coordinator.data[blueprint_path]
    assert entry["updatable"] is True
    assert entry["update_blocking_reason"] == BlueprintBlockingReason.BREAKING_CHANGE


@pytest.mark.asyncio
async def test_inactive_incompatibility_issue_detected(coordinator: BlueprintUpdateCoordinator):
    """A pathless issue after restart can require rechecking unchanged versions."""
    coordinator._last_ha_version = "2026.10.0"
    coordinator._last_integration_version = "3.0.0"
    issue_id = coordinator.get_incompatible_issue_id("automation/test.yaml", "automation")
    entry = SimpleNamespace(active=False, dismissed_version=None, data=None)
    registry = SimpleNamespace(issues={(DOMAIN, issue_id): entry})
    with (
        patch(
            "custom_components.blueprints_updater.coordinator.ir.async_get",
            return_value=registry,
        ),
        patch(
            "custom_components.blueprints_updater.coordinator.get_ha_version",
            return_value="2026.10.0",
        ),
        patch(
            "custom_components.blueprints_updater.coordinator.get_integration_version",
            return_value="3.0.0",
        ),
    ):
        assert await coordinator.async_check_ha_version_update() is True
        entry.active = True
        assert await coordinator.async_check_ha_version_update() is False
        entry.active = False
        entry.dismissed_version = "2026.10.0"
        assert await coordinator.async_check_ha_version_update() is False
        entry.dismissed_version = None
        registry.issues = {(DOMAIN, "unrelated"): entry}
        assert await coordinator.async_check_ha_version_update() is False


@pytest.mark.asyncio
async def test_cancel_guard_preserves_replacement_task(coordinator: BlueprintUpdateCoordinator):
    """Cancelling the guard clears only the task that was cancelled."""
    started = asyncio.Event()

    async def _wait_forever() -> None:
        """Block until cancelled."""
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(_wait_forever())
    coordinator._post_ha_update_task = task
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        await asyncio.wait_for(
            coordinator.async_cancel_post_update_compatibility_guard(), timeout=10
        )
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=10)
    assert task.done()
    assert coordinator._post_ha_update_task is None


@pytest.mark.asyncio
async def test_cancel_guard_propagates_caller_cancellation(coordinator: BlueprintUpdateCoordinator):
    """Cancelling the options listener must not interrupt guard cleanup or resume the listener."""
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()

    async def guard() -> None:
        """Pause in cleanup after the first cancellation."""
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    task = asyncio.create_task(guard())
    coordinator._post_ha_update_task = task
    await started.wait()
    caller = asyncio.create_task(coordinator.async_cancel_post_update_compatibility_guard())
    try:
        await asyncio.wait_for(cleaning.wait(), timeout=10)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, timeout=10)
        assert not task.done()
    finally:
        release.set()
        if not cleaning.is_set():
            task.cancel()
        await asyncio.gather(task, caller, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancel_guard_keeps_replacement_installed_during_cancel(
    coordinator: BlueprintUpdateCoordinator,
):
    """A replacement scheduled during cancellation cleanup survives in the slot."""
    release = asyncio.Event()
    started = asyncio.Event()

    absorbed = asyncio.Event()

    async def _stubborn() -> None:
        """Absorb cancellation until released, like a guard pass in cleanup."""
        started.set()
        wait_task = asyncio.ensure_future(release.wait())
        while not wait_task.done():
            try:
                await asyncio.shield(wait_task)
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None:
                    current.uncancel()
                absorbed.set()
                continue

    old_task = asyncio.create_task(_stubborn())
    await started.wait()
    coordinator._post_ha_update_task = old_task
    cancel_task = asyncio.create_task(coordinator.async_cancel_post_update_compatibility_guard())
    replacement: asyncio.Task[bool] | None = None
    try:
        await asyncio.wait_for(absorbed.wait(), timeout=10)
        assert not old_task.done()
        replacement = asyncio.create_task(asyncio.Event().wait())
        coordinator._post_ha_update_task = replacement
        release.set()
        done, _pending = await asyncio.wait({cancel_task}, timeout=10)
        assert cancel_task in done
        await cancel_task
        assert old_task.done()
        assert coordinator._post_ha_update_task is replacement
        assert replacement is not None
        assert not replacement.done()
        assert replacement.cancelling() == 0
    finally:
        release.set()
        if not cancel_task.done():
            cancel_task.cancel()
        await asyncio.gather(cancel_task, old_task, return_exceptions=True)
        if replacement is not None:
            replacement.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await replacement
            assert replacement.cancelled()


@pytest.mark.asyncio
async def test_schedule_force_cancels_previous_guard(
    coordinator: BlueprintUpdateCoordinator, monkeypatch: pytest.MonkeyPatch
):
    """A forced schedule cancels and awaits the previous guard pass."""

    async def _wait_forever() -> None:
        """Block until cancelled."""
        await asyncio.Event().wait()

    previous = asyncio.create_task(_wait_forever())
    coordinator._post_ha_update_task = previous
    coordinator.async_run_post_update_compatibility_guard = AsyncMock()
    monkeypatch.setattr(
        coordinator.hass,
        "async_create_background_task",
        lambda coro, name=None, eager_start=True: asyncio.create_task(coro),
    )

    tasks = [previous]
    try:
        new_task = coordinator.async_schedule_post_update_compatibility_guard(force=True)
        assert new_task is not None
        tasks.append(new_task)
        await asyncio.wait_for(new_task, timeout=10)
        assert previous.done()
        assert previous.cancelled()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10)


@pytest.mark.asyncio
async def test_guard_forced_abc_sequence_drains_without_stale_apply(
    coordinator: BlueprintUpdateCoordinator, automation_dir
):
    """Forced B/C schedules drain blocked A; only the final pass applies."""
    files = {}
    scanned = {}
    for name in ("a", "b", "c"):
        bp_file = automation_dir / f"{name}.yaml"
        bp_file.write_text(
            f"blueprint:\n  name: {name.upper()}\n  domain: automation\n", encoding="utf-8"
        )
        files[name] = bp_file
        scanned[str(bp_file)] = {
            "relative_path": f"automation/{name}.yaml",
            "domain": "automation",
            "content": bp_file.read_text(encoding="utf-8"),
            "local_hash": f"h{name}",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_file)),
        }
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value=scanned)
    coordinator.async_save_ha_version = AsyncMock()
    coordinator._async_delete_incompatibility_issue = MagicMock()
    coordinator._async_create_incompatibility_issue = MagicMock()
    started_a = asyncio.Event()
    release_a = asyncio.Event()
    cancelled_a = asyncio.Event()
    cleanup_a = asyncio.Event()
    validate_calls = 0

    async def gated_validate(*_args, **_kwargs):
        """Block A's first validation; on cancellation linger in cleanup."""
        nonlocal validate_calls
        validate_calls += 1
        if validate_calls == 1:
            started_a.set()
            try:
                await release_a.wait()
            except asyncio.CancelledError:
                cancelled_a.set()
                await cleanup_a.wait()
                raise
        return CompatibilityReport(severity=None)

    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(side_effect=gated_validate)

    task_a = coordinator.async_schedule_post_update_compatibility_guard(force=True)
    task_b: asyncio.Task[None] | None = None
    task_c: asyncio.Task[None] | None = None
    assert task_a is not None
    try:
        await asyncio.wait_for(started_a.wait(), timeout=10)
        task_b = coordinator.async_schedule_post_update_compatibility_guard(force=True)
        assert task_b is not None
        # B cancels A; A lingers in cleanup, so B cannot finish yet.
        await asyncio.wait_for(cancelled_a.wait(), timeout=10)
        assert not task_b.done()
        task_c = coordinator.async_schedule_post_update_compatibility_guard(force=True)
        assert task_c is not None
        cleanup_a.set()
        release_a.set()
        await asyncio.wait_for(task_c, timeout=10)
        assert task_a.cancelled()
        assert task_b.cancelled()
        # Only the surviving C pass applied findings and saved the version.
        applied = [
            call.args[0] for call in coordinator._async_delete_incompatibility_issue.call_args_list
        ]
        assert applied == [str(files["a"]), str(files["b"]), str(files["c"])]
        coordinator._async_create_incompatibility_issue.assert_not_called()
        coordinator.async_save_ha_version.assert_awaited_once()
        assert coordinator._post_ha_update_task is None
    finally:
        cleanup_a.set()
        release_a.set()
        for task in (task_a, task_b, task_c):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


@pytest.mark.asyncio
async def test_guard_successor_cancellation_propagates(
    coordinator: BlueprintUpdateCoordinator, monkeypatch: pytest.MonkeyPatch
):
    """Cancelling the forced successor propagates instead of running its pass."""
    release = asyncio.Event()
    started = asyncio.Event()
    cancellation_seen = asyncio.Event()

    async def _stubborn() -> None:
        """Absorb cancellation like a guard pass in cleanup would."""
        started.set()
        wait_task = asyncio.ensure_future(release.wait())
        while not wait_task.done():
            try:
                await asyncio.shield(wait_task)
            except asyncio.CancelledError:
                cancellation_seen.set()
                current = asyncio.current_task()
                if current is not None:
                    current.uncancel()
                continue

    previous = asyncio.create_task(_stubborn())
    # Ensure the predecessor actually started before scheduling the forced
    # successor: production background creation is eager by default, so
    # without this the cancel could land before _stubborn ever runs.
    await started.wait()
    coordinator._post_ha_update_task = previous
    coordinator.async_run_post_update_compatibility_guard = AsyncMock()
    monkeypatch.setattr(
        coordinator.hass,
        "async_create_background_task",
        lambda coro, name=None, eager_start=True: asyncio.create_task(coro),
    )

    successor = None
    try:
        successor = coordinator.async_schedule_post_update_compatibility_guard(force=True)
        assert successor is not None
        await asyncio.wait_for(cancellation_seen.wait(), timeout=10)
        successor.cancel()
        done, _pending = await asyncio.wait({successor}, timeout=10)
        assert successor in done
        assert successor.cancelled()
        assert not previous.done()
        coordinator.async_run_post_update_compatibility_guard.assert_not_awaited()
    finally:
        release.set()
        if successor is not None and not successor.done():
            successor.cancel()
        await asyncio.wait_for(
            asyncio.gather(
                *(task for task in (previous, successor) if task is not None),
                return_exceptions=True,
            ),
            timeout=10,
        )


@pytest.mark.asyncio
async def test_guard_public_cancel_drains_successor_without_applying(
    coordinator: BlueprintUpdateCoordinator, tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """Public disable cancellation stops the successor; no pass applies."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: T\n  domain: automation\n", encoding="utf-8")
    scanned = {
        str(bp_file): {
            "relative_path": "automation/bp.yaml",
            "domain": "automation",
            "content": bp_file.read_text(encoding="utf-8"),
            "local_hash": "h",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_file)),
        }
    }
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value=scanned)
    coordinator.async_save_ha_version = AsyncMock()
    coordinator._async_delete_incompatibility_issue = MagicMock()
    coordinator._async_create_incompatibility_issue = MagicMock()
    started1, release1 = asyncio.Event(), asyncio.Event()
    started2, release2 = asyncio.Event(), asyncio.Event()
    validate_calls = 0

    async def gated_validate(*_args, **_kwargs):
        """Gate the first pass in validation; gate the successor's too."""
        nonlocal validate_calls
        validate_calls += 1
        if validate_calls == 1:
            started1.set()
            await release1.wait()
        else:
            started2.set()
            await release2.wait()
        return CompatibilityReport(severity=None)

    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(side_effect=gated_validate)
    monkeypatch.setattr(
        coordinator.hass,
        "async_create_background_task",
        lambda coro, name=None, eager_start=True: asyncio.create_task(coro),
    )

    predecessor = asyncio.create_task(
        coordinator.async_run_post_update_compatibility_guard(force=True)
    )
    coordinator._post_ha_update_task = predecessor
    successor: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(started1.wait(), timeout=10)
        successor = coordinator.async_schedule_post_update_compatibility_guard(force=True)
        assert successor is not None
        done, _pending = await asyncio.wait({predecessor}, timeout=10)
        assert predecessor in done
        assert predecessor.cancelled()
        await asyncio.wait_for(started2.wait(), timeout=10)
        await asyncio.wait_for(
            coordinator.async_cancel_post_update_compatibility_guard(), timeout=10
        )
        assert successor.done()
        assert successor.cancelled()
        assert coordinator._post_ha_update_task is None
        coordinator._async_delete_incompatibility_issue.assert_not_called()
        coordinator._async_create_incompatibility_issue.assert_not_called()
        coordinator.async_save_ha_version.assert_not_awaited()
    finally:
        release1.set()
        release2.set()
        for task in (predecessor, successor):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


@pytest.mark.asyncio
async def test_manual_guard_run_cancelled_by_disable_cannot_apply(
    coordinator: BlueprintUpdateCoordinator, tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """Disabling during an untracked manual run rejects its whole result."""
    coordinator.hass.config.path = lambda *parts: str(tmp_path.joinpath(*parts))
    bp_file = tmp_path / "blueprints" / "automation" / "a.yaml"
    bp_file.parent.mkdir(parents=True)
    bp_file.write_text("blueprint:\n  name: A\n  domain: automation\n", encoding="utf-8")
    scanned = {
        str(bp_file): {
            "relative_path": "automation/a.yaml",
            "domain": "automation",
            "content": bp_file.read_text(encoding="utf-8"),
            "local_hash": "ha",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_file)),
        }
    }
    second = bp_file.with_name("b.yaml")
    second.write_bytes(bp_file.read_bytes())
    scanned[str(second)] = {**scanned[str(bp_file)], "relative_path": "automation/b.yaml"}
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value=scanned)
    coordinator.async_save_ha_version = AsyncMock(return_value=True)
    coordinator._async_delete_incompatibility_issue = MagicMock()
    coordinator._async_create_incompatibility_issue = MagicMock()
    started, release = asyncio.Event(), asyncio.Event()
    validate_calls = 0

    async def gated_validate(*_args, **_kwargs):
        """Gate only the manual run's validation."""
        nonlocal validate_calls
        validate_calls += 1
        if validate_calls == 1:
            started.set()
            await release.wait()
        return CompatibilityReport(severity=None)

    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(side_effect=gated_validate)
    monkeypatch.setattr(
        coordinator.hass,
        "async_create_background_task",
        lambda coro, name=None, eager_start=True: asyncio.create_task(coro),
    )

    task = asyncio.create_task(coordinator.async_run_post_update_compatibility_guard(force=True))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        assert coordinator._post_ha_update_task is None
        await coordinator.async_cancel_post_update_compatibility_guard()
        assert not task.done()
    except BaseException:
        # Settle the gated task before leaving: releasing the gate alone
        # would let it apply findings during teardown after a failure.
        release.set()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        raise
    finally:
        release.set()
    await asyncio.wait_for(task, timeout=10)

    coordinator._async_delete_incompatibility_issue.assert_not_called()
    coordinator._async_create_incompatibility_issue.assert_not_called()
    coordinator.async_save_ha_version.assert_not_awaited()
    assert coordinator._guard_pass_incomplete is True

    # A fresh pass after re-enabling completes and saves normally.
    assert validate_calls == 1
    await coordinator.async_run_post_update_compatibility_guard(force=True)
    assert coordinator._async_delete_incompatibility_issue.call_count == 2
    coordinator.async_save_ha_version.assert_awaited_once()


@pytest.mark.asyncio
async def test_queued_manual_guard_rejected_when_disabled_while_waiting(
    coordinator: BlueprintUpdateCoordinator, automation_dir, monkeypatch: pytest.MonkeyPatch
):
    """A manual run queued behind the lock misses a disable while waiting.

    The second forced request captures the cancel generation before it
    waits; disabling compatibility advances that generation, so the
    queued request is obsolete once it acquires the lock and must not
    recreate issues the disable cleared. A fresh explicit request
    started afterwards still runs with ``force=True``.
    """
    bp_file = automation_dir / "a.yaml"
    bp_file.write_text("blueprint:\n  name: A\n  domain: automation\n", encoding="utf-8")
    scanned = {
        str(bp_file): {
            "relative_path": "automation/a.yaml",
            "domain": "automation",
            "content": bp_file.read_text(encoding="utf-8"),
            "local_hash": "ha",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_file)),
        }
    }
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value=scanned)
    coordinator.async_save_ha_version = AsyncMock(return_value=True)
    coordinator._async_delete_incompatibility_issue = MagicMock()
    coordinator._async_create_incompatibility_issue = MagicMock()
    started, release = asyncio.Event(), asyncio.Event()
    validate_calls = 0

    async def gated_validate(*_args, **_kwargs):
        """Gate only the first run's validation."""
        nonlocal validate_calls
        validate_calls += 1
        if validate_calls == 1:
            started.set()
            await release.wait()
        return CompatibilityReport(severity=None)

    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(side_effect=gated_validate)
    first = second = None
    try:
        first = asyncio.create_task(
            coordinator.async_run_post_update_compatibility_guard(force=True)
        )
        await asyncio.wait_for(started.wait(), timeout=10)
        acquiring = asyncio.Event()
        lock = coordinator._post_ha_update_lock
        acquire = lock.acquire

        async def observe_acquire():
            """Signal when the queued request reaches the held guard lock."""
            acquiring.set()
            return await acquire()

        monkeypatch.setattr(lock, "acquire", observe_acquire)
        second = asyncio.create_task(
            coordinator.async_run_post_update_compatibility_guard(force=True)
        )
        await asyncio.wait_for(acquiring.wait(), timeout=10)
        await coordinator.async_cancel_post_update_compatibility_guard()
        release.set()
        await asyncio.wait_for(first, timeout=10)
        await asyncio.wait_for(second, timeout=10)
    finally:
        release.set()
        for queued in (first, second):
            if queued is not None and not queued.done():
                queued.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await queued

    assert validate_calls == 1
    coordinator._async_delete_incompatibility_issue.assert_not_called()
    coordinator._async_create_incompatibility_issue.assert_not_called()
    coordinator.async_save_ha_version.assert_not_awaited()

    # A fresh explicit request after the disable still runs.
    await coordinator.async_run_post_update_compatibility_guard(force=True)
    assert validate_calls == 2
    coordinator._async_delete_incompatibility_issue.assert_called_once()
    coordinator.async_save_ha_version.assert_awaited_once()


@pytest.mark.asyncio
async def test_eligible_paths_walk_error_raises_and_empty_tree_clean(
    coordinator: BlueprintUpdateCoordinator, tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """Unreadable directories raise; a genuinely empty tree stays clean."""
    import os

    root = tmp_path / "blueprints"
    (root / "automation").mkdir(parents=True)
    coordinator.hass.config.path = lambda *parts: str(tmp_path.joinpath(*parts))
    assert coordinator._eligible_blueprint_paths(coordinator.hass) == []

    def failing_walk(_top, onerror=None):
        """Report a scan error through the walk onerror hook."""
        if onerror is not None:
            onerror(OSError(13, "Permission denied"))
        return iter(())

    monkeypatch.setattr(os, "walk", failing_walk)
    with pytest.raises(OSError, match="Could not scan blueprint directory"):
        coordinator._eligible_blueprint_paths(coordinator.hass)


@pytest.mark.asyncio
async def test_guard_final_eligible_addition_withholds_version_save(
    coordinator: BlueprintUpdateCoordinator, monkeypatch: pytest.MonkeyPatch
):
    """A path added after the eligibility walk withholds clean completion."""
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value={})
    coordinator.async_save_ha_version = AsyncMock(return_value=True)
    coordinator._eligible_blueprint_paths = MagicMock(
        side_effect=[
            [],
            [("/config/blueprints/automation/new.yaml", "automation/new.yaml", "automation")],
        ]
    )

    await coordinator.async_run_post_update_compatibility_guard(force=True)

    coordinator.async_save_ha_version.assert_not_awaited()
    assert coordinator._guard_pass_incomplete is True


@pytest.mark.parametrize("dangling_link", [False, True])
async def test_guard_claim_only_blueprint_withholds_clean_stamp(
    coordinator: BlueprintUpdateCoordinator, tmp_path, dangling_link
):
    """A recoverable blueprint absent from the live tree still needs validation."""
    root = tmp_path / "blueprints" / "automation"
    root.mkdir(parents=True)
    coordinator.hass.config.path = lambda *parts: str(tmp_path.joinpath(*parts))
    bp_file = root / "bp.yaml"
    claim = root / ".bp.yaml.deadbeef.delete"
    claim.write_text("blueprint:\n  name: Test\n  domain: automation\n", encoding="utf-8")
    if dangling_link:
        bp_file.symlink_to(tmp_path / "outside.yaml")
    coordinator.async_save_ha_version = AsyncMock(return_value=True)
    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(
        return_value=CompatibilityReport(severity=None)
    )

    await coordinator.async_run_post_update_compatibility_guard(force=True)

    assert coordinator._guard_pass_incomplete is True
    coordinator.async_save_ha_version.assert_not_awaited()
    assert not await coordinator._async_matches_compatibility_evidence({})

    if dangling_link:
        bp_file.unlink()
    BlueprintFileStore.recover_orphaned_claims([str(bp_file)])
    await coordinator.async_run_post_update_compatibility_guard(force=True)

    coordinator.async_validate_local_blueprint_compatibility.assert_awaited_once()
    coordinator.async_save_ha_version.assert_awaited_once()
    assert coordinator._guard_pass_incomplete is False


@pytest.mark.asyncio
async def test_guard_cancelled_before_loop_aborts_at_top(
    coordinator: BlueprintUpdateCoordinator,
):
    """A disable landing during the version check aborts before scanning."""
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value={})
    coordinator.async_save_ha_version = AsyncMock(return_value=True)

    async def cancel_then_true(*_args, **_kwargs):
        """Disable compatibility, then report a version change."""
        await coordinator.async_cancel_post_update_compatibility_guard()
        return True

    coordinator.async_check_ha_version_update = AsyncMock(side_effect=cancel_then_true)

    await coordinator.async_run_post_update_compatibility_guard(force=True)

    coordinator.async_scan_all_local_blueprint_files.assert_not_awaited()
    coordinator.async_save_ha_version.assert_not_awaited()
    assert coordinator._guard_pass_incomplete is True


@pytest.mark.asyncio
async def test_guard_eligible_walk_error_withholds_version_save(
    coordinator: BlueprintUpdateCoordinator,
):
    """An eligibility walk failure in the sweep withholds clean completion."""
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value={})
    coordinator.async_save_ha_version = AsyncMock(return_value=True)
    coordinator._eligible_blueprint_paths = MagicMock(side_effect=OSError("denied"))

    await coordinator.async_run_post_update_compatibility_guard(force=True)

    coordinator.async_save_ha_version.assert_not_awaited()
    assert coordinator._guard_pass_incomplete is True


@pytest.mark.asyncio
async def test_guard_final_eligible_walk_error_withholds_version_save(
    coordinator: BlueprintUpdateCoordinator,
):
    """A failure of the final eligibility walk withholds clean completion."""
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value={})
    coordinator.async_save_ha_version = AsyncMock(return_value=True)
    coordinator._eligible_blueprint_paths = MagicMock(side_effect=[[], OSError("denied")])

    await coordinator.async_run_post_update_compatibility_guard(force=True)

    coordinator.async_save_ha_version.assert_not_awaited()
    assert coordinator._guard_pass_incomplete is True


@pytest.mark.asyncio
async def test_guard_edit_after_delete_apply_withholds_version_save(
    coordinator: BlueprintUpdateCoordinator, automation_dir, monkeypatch: pytest.MonkeyPatch
):
    """An edit after A's deletion applied withholds the HA version save."""
    bp_a = automation_dir / "a.yaml"
    bp_b = automation_dir / "b.yaml"
    bp_a.write_text("blueprint:\n  name: A\n  domain: automation\n", encoding="utf-8")
    bp_b.write_text("blueprint:\n  name: B\n  domain: automation\n", encoding="utf-8")
    scanned = {
        str(bp_a): {
            "relative_path": "automation/a.yaml",
            "domain": "automation",
            "content": bp_a.read_text(encoding="utf-8"),
            "local_hash": "ha",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_a)),
        },
        str(bp_b): {
            "relative_path": "automation/b.yaml",
            "domain": "automation",
            "content": bp_b.read_text(encoding="utf-8"),
            "local_hash": "hb",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_b)),
        },
    }
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value=scanned)
    coordinator.async_save_ha_version = AsyncMock()
    deleted: list[str] = []

    def delete_and_edit_a(deleted_path):
        """Record the deletion; editing A lands right after its apply."""
        deleted.append(deleted_path)
        if deleted_path == str(bp_a):
            bp_a.write_text("blueprint:\n  name: A Changed\n", encoding="utf-8")

    coordinator._async_delete_incompatibility_issue = MagicMock(side_effect=delete_and_edit_a)
    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(
        return_value=CompatibilityReport(severity=None)
    )
    real_hash = BlueprintFileStore.hash_file_if_regular
    gate_used = False
    gate_entered = threading.Event()
    gate_release = threading.Event()

    def gated_hash(file_path):
        """Pause at B's first hash after A's deletion applied."""
        nonlocal gate_used
        if not gate_used and str(file_path) == str(bp_b) and deleted == [str(bp_a)]:
            gate_used = True
            gate_entered.set()
            gate_release.wait(timeout=10)
        return real_hash(file_path)

    monkeypatch.setattr(BlueprintFileStore, "hash_file_if_regular", staticmethod(gated_hash))
    loop = asyncio.get_running_loop()

    _real_executor = make_real_executor(loop)

    monkeypatch.setattr(coordinator.hass, "async_add_executor_job", _real_executor)
    guard_task = asyncio.create_task(
        coordinator.async_run_post_update_compatibility_guard(force=True)
    )
    try:
        assert await asyncio.to_thread(gate_entered.wait, 10)
        # A's deletion already applied and A changed before B verifies.
        assert deleted == [str(bp_a)]
        assert "A Changed" in bp_a.read_text(encoding="utf-8")
    except BaseException:
        gate_release.set()
        guard_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(guard_task, timeout=10)
        raise
    gate_release.set()
    await asyncio.wait_for(guard_task, timeout=10)

    assert deleted == [str(bp_a), str(bp_b)]
    coordinator.async_save_ha_version.assert_not_awaited()
    # The pass ended incomplete, so the next ordinary refresh must revalidate
    # the edited A (here: restore its incompatibility warning).
    assert coordinator._guard_pass_incomplete is True
    coordinator.async_schedule_post_update_compatibility_guard = MagicMock()
    coordinator._async_create_incompatibility_issue = MagicMock()
    coordinator.async_generate_modernized_candidate = AsyncMock(return_value=None)

    async def validate_edited_a(_rel, _path, content):
        """Report A incompatible only in its edited revision."""
        if "A Changed" in content:
            return CompatibilityReport(
                severity=IncompatibilitySeverity.DEPRECATION, warnings=["deprecated"]
            )
        return CompatibilityReport(severity=None)

    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(
        side_effect=validate_edited_a
    )
    edited_scanned = {
        str(bp_a): {
            "relative_path": "automation/a.yaml",
            "domain": "automation",
            "content": bp_a.read_text(encoding="utf-8"),
            "local_hash": "ha2",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_a)),
        },
        str(bp_b): scanned[str(bp_b)],
    }
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value=edited_scanned)

    await coordinator._async_update_data()

    coordinator.async_schedule_post_update_compatibility_guard.assert_called_once_with(force=True)
    await coordinator.async_run_post_update_compatibility_guard(force=True)
    created_paths = [
        call.args[0] for call in coordinator._async_create_incompatibility_issue.call_args_list
    ]
    assert created_paths == [str(bp_a)]
    coordinator.async_save_ha_version.assert_awaited_once()
    assert coordinator._guard_pass_incomplete is False


@pytest.mark.asyncio
async def test_guard_edit_after_final_hash_withholds_version_save(
    coordinator: BlueprintUpdateCoordinator, tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """An edit after A's final hash check (during B's) withholds the version save."""
    coordinator.hass.config.path = lambda *parts: str(tmp_path.joinpath(*parts))
    bp_a = tmp_path / "blueprints" / "automation" / "a.yaml"
    bp_a.parent.mkdir(parents=True)
    bp_b = bp_a.with_name("b.yaml")
    bp_a.write_text("blueprint:\n  name: A\n  domain: automation\n", encoding="utf-8")
    bp_b.write_text("blueprint:\n  name: B\n  domain: automation\n", encoding="utf-8")
    scanned = {
        str(bp_a): {
            "relative_path": "automation/a.yaml",
            "domain": "automation",
            "content": bp_a.read_text(encoding="utf-8"),
            "local_hash": "ha",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_a)),
        },
        str(bp_b): {
            "relative_path": "automation/b.yaml",
            "domain": "automation",
            "content": bp_b.read_text(encoding="utf-8"),
            "local_hash": "hb",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_b)),
        },
    }
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value=scanned)
    coordinator.async_save_ha_version = AsyncMock()
    deleted: list[str] = []
    coordinator._async_delete_incompatibility_issue = MagicMock(side_effect=deleted.append)
    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(
        return_value=CompatibilityReport(severity=None)
    )
    real_hash = BlueprintFileStore.hash_file_if_regular
    gate_used = False
    gate_entered = threading.Event()
    gate_release = threading.Event()

    def gated_hash(file_path):
        """Pause at B's first sweep hash, after both deletions applied."""
        nonlocal gate_used
        if not gate_used and str(file_path) == str(bp_b) and deleted == [str(bp_a), str(bp_b)]:
            gate_used = True
            gate_entered.set()
            assert gate_release.wait(timeout=10)
        return real_hash(file_path)

    monkeypatch.setattr(BlueprintFileStore, "hash_file_if_regular", staticmethod(gated_hash))
    loop = asyncio.get_running_loop()

    _real_executor = make_real_executor(loop)

    monkeypatch.setattr(coordinator.hass, "async_add_executor_job", _real_executor)
    guard_task = asyncio.create_task(
        coordinator.async_run_post_update_compatibility_guard(force=True)
    )
    try:
        assert await asyncio.to_thread(gate_entered.wait, 10)
        # A matched its final-sweep hash moments ago; editing it now must
        # still be caught before the version save.
        bp_a.write_text("blueprint:\n  name: A Changed\n", encoding="utf-8")
    except BaseException:
        gate_release.set()
        guard_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(guard_task, timeout=10)
        raise
    gate_release.set()
    await asyncio.wait_for(guard_task, timeout=10)

    assert deleted == [str(bp_a), str(bp_b)]
    coordinator.async_save_ha_version.assert_not_awaited()
    # The pass stays incomplete so the next ordinary refresh revalidates A.
    assert coordinator._guard_pass_incomplete is True


@pytest.mark.asyncio
async def test_guard_pin_change_during_create_verification_rejects_create(
    coordinator: BlueprintUpdateCoordinator, tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """Pinning during create verification rejects the pre-pin create."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: T\n  domain: automation\n", encoding="utf-8")
    scanned = {
        str(bp_file): {
            "relative_path": "automation/bp.yaml",
            "domain": "automation",
            "content": bp_file.read_text(encoding="utf-8"),
            "local_hash": "h",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_file)),
        }
    }
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value=scanned)
    coordinator.async_save_ha_version = AsyncMock()
    coordinator._async_create_incompatibility_issue = MagicMock()

    async def _validate(*_args, **_kwargs):
        """Report deprecated for this file."""
        return CompatibilityReport(
            severity=IncompatibilitySeverity.DEPRECATION, warnings=["deprecated"]
        )

    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(side_effect=_validate)
    coordinator.async_generate_modernized_candidate = AsyncMock(return_value=None)
    real_hash = BlueprintFileStore.hash_file_if_regular
    gate_used = False
    gate_entered = threading.Event()
    gate_release = threading.Event()
    snapshot_taken = threading.Event()
    real_pin_snapshot = coordinator._current_pin_snapshot

    def pin_snapshot_spy(rel_path):
        """Mark the create pin-snapshot capture for this blueprint."""
        if rel_path == "automation/bp.yaml":
            snapshot_taken.set()
        return real_pin_snapshot(rel_path)

    monkeypatch.setattr(coordinator, "_current_pin_snapshot", pin_snapshot_spy)

    def gated_hash(file_path):
        """Pause at the first verification hash after the pin snapshot."""
        nonlocal gate_used
        if not gate_used and snapshot_taken.is_set() and str(file_path) == str(bp_file):
            gate_used = True
            gate_entered.set()
            gate_release.wait(timeout=10)
        return real_hash(file_path)

    monkeypatch.setattr(BlueprintFileStore, "hash_file_if_regular", staticmethod(gated_hash))
    loop = asyncio.get_running_loop()

    _real_executor = make_real_executor(loop)

    monkeypatch.setattr(coordinator.hass, "async_add_executor_job", _real_executor)
    guard_task = asyncio.create_task(
        coordinator.async_run_post_update_compatibility_guard(force=True)
    )
    try:
        assert await asyncio.to_thread(gate_entered.wait, 10)
        # Pin without touching the file bytes or the refresh generation.
        await coordinator.async_pin_blueprint(
            "automation/bp.yaml", str(bp_file), PinReason.MANUAL.value
        )
    except BaseException:
        gate_release.set()
        guard_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(guard_task, timeout=10)
        raise
    gate_release.set()
    await asyncio.wait_for(guard_task, timeout=10)

    coordinator._async_create_incompatibility_issue.assert_not_called()
    coordinator.async_save_ha_version.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", [False, True])
async def test_guard_public_cancel_successor_waiting_on_predecessor(
    coordinator: BlueprintUpdateCoordinator, tmp_path, monkeypatch: pytest.MonkeyPatch, shutdown
):
    """Cancelling a successor waiting on its predecessor stops both safely."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: T\n  domain: automation\n", encoding="utf-8")
    scanned = {
        str(bp_file): {
            "relative_path": "automation/bp.yaml",
            "domain": "automation",
            "content": bp_file.read_text(encoding="utf-8"),
            "local_hash": "h",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_file)),
        }
    }
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value=scanned)
    coordinator.async_save_ha_version = AsyncMock()
    coordinator._async_delete_incompatibility_issue = MagicMock()
    coordinator._async_create_incompatibility_issue = MagicMock()
    started1, absorbed, release1, release2 = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    validate_calls = 0

    async def gated_validate(*_args, **_kwargs):
        """Absorb the successor's cancellation, clean up, then propagate it."""
        nonlocal validate_calls
        validate_calls += 1
        if validate_calls == 1:
            started1.set()
            try:
                await release1.wait()
            except asyncio.CancelledError:
                absorbed.set()
                await release2.wait()
                raise
        return CompatibilityReport(severity=None)

    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(side_effect=gated_validate)
    monkeypatch.setattr(
        coordinator.hass,
        "async_create_background_task",
        lambda coro, name=None, eager_start=True: asyncio.create_task(coro),
    )

    predecessor = asyncio.create_task(
        coordinator.async_run_post_update_compatibility_guard(force=True)
    )
    coordinator._post_ha_update_task = predecessor
    successor: asyncio.Task[None] | None = None
    cancel: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(started1.wait(), timeout=10)
        successor = coordinator.async_schedule_post_update_compatibility_guard(force=True)
        assert successor is not None
        # The successor cancelled the predecessor and shield-waits on it
        # while the predecessor finishes its cancelled cleanup.
        await asyncio.wait_for(absorbed.wait(), timeout=10)
        assert not predecessor.done()
        assert not successor.done()
        # Re-enabling compatibility must not revive either task.
        coordinator.config_entry.options = MappingProxyType({CONF_CHECK_COMPATIBILITY: True})
        if shutdown:
            monkeypatch.setattr(DataUpdateCoordinator, "async_shutdown", AsyncMock())
        cancel = asyncio.create_task(
            coordinator.async_shutdown()
            if shutdown
            else coordinator.async_cancel_post_update_compatibility_guard()
        )
        await asyncio.wait({successor}, timeout=10)
        await asyncio.sleep(0)  # Let the public waiter observe successor completion.
        assert successor.cancelled()
        assert coordinator._post_ha_update_task is None
        assert not predecessor.done()
        assert not cancel.done()
        release2.set()
        await asyncio.wait_for(cancel, timeout=10)
        assert predecessor.cancelled()
        coordinator._async_delete_incompatibility_issue.assert_not_called()
        coordinator._async_create_incompatibility_issue.assert_not_called()
        coordinator.async_save_ha_version.assert_not_awaited()
    finally:
        release1.set()
        release2.set()
        tasks = [task for task in (predecessor, successor, cancel) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_guard_reruns_when_refresh_lands_during_pass(
    coordinator: BlueprintUpdateCoordinator, automation_dir
):
    """A generation change during the pass reruns it with the fresh scan."""
    bp_a = automation_dir / "a.yaml"
    bp_b = automation_dir / "b.yaml"
    bp_a.write_text("blueprint:\n  name: A\n  domain: automation\n", encoding="utf-8")
    bp_b.write_text("blueprint:\n  name: B\n  domain: automation\n", encoding="utf-8")
    scanned_a = {
        str(bp_a): {
            "relative_path": "automation/a.yaml",
            "domain": "automation",
            "content": bp_a.read_text(encoding="utf-8"),
            "local_hash": "ha",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_a)),
        }
    }
    scanned_b = {
        str(bp_b): {
            "relative_path": "automation/b.yaml",
            "domain": "automation",
            "content": bp_b.read_text(encoding="utf-8"),
            "local_hash": "hb",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_b)),
        }
    }
    bp_b.unlink()
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(side_effect=[scanned_a, scanned_b])
    coordinator.async_save_ha_version = AsyncMock()
    validate_calls = 0

    async def validate_then_bump(*_args, **_kwargs):
        """Bump the refresh generation on the first pass only."""
        nonlocal validate_calls
        validate_calls += 1
        if validate_calls == 1:
            bp_a.unlink()
            bp_b.write_text(scanned_b[str(bp_b)]["content"], encoding="utf-8")
            coordinator._refresh_generation += 1
        return CompatibilityReport(severity=None)

    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(
        side_effect=validate_then_bump
    )
    deleted: list[str] = []
    coordinator._async_delete_incompatibility_issue = MagicMock(side_effect=deleted.append)

    await coordinator.async_run_post_update_compatibility_guard(force=True)

    assert validate_calls == 2
    # Only the fresh scan's result is applied: B, never the stale A.
    assert deleted == [str(bp_b)]
    coordinator.async_save_ha_version.assert_awaited_once()


@pytest.mark.asyncio
async def test_guard_stale_file_prevents_version_save(
    coordinator: BlueprintUpdateCoordinator, tmp_path
):
    """A file changed after validation prevents persisting the HA version."""
    bp_file = tmp_path / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: T\n  domain: automation\n", encoding="utf-8")
    scanned = {
        str(bp_file): {
            "relative_path": "automation/bp.yaml",
            "domain": "automation",
            "content": bp_file.read_text(encoding="utf-8"),
            "local_hash": "h",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_file)),
        }
    }
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value=scanned)
    coordinator.async_save_ha_version = AsyncMock()

    async def validate_and_mutate(*_args, **_kwargs):
        """Mutate the file after validation to stale the findings."""
        bp_file.write_text("blueprint:\n  name: Changed\n", encoding="utf-8")
        return CompatibilityReport(severity=None)

    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(
        side_effect=validate_and_mutate
    )

    await coordinator.async_run_post_update_compatibility_guard(force=True)

    coordinator.async_save_ha_version.assert_not_awaited()


@pytest.mark.asyncio
async def test_guard_apply_loop_rechecks_revision_before_delete(
    coordinator: BlueprintUpdateCoordinator, tmp_path
):
    """A file edited after validation is not deleted from stale queued findings."""
    bp_a = tmp_path / "a.yaml"
    bp_b = tmp_path / "b.yaml"
    bp_a.write_text("blueprint:\n  name: A\n  domain: automation\n", encoding="utf-8")
    bp_b.write_text("blueprint:\n  name: B\n  domain: automation\n", encoding="utf-8")
    scanned = {
        str(bp_a): {
            "relative_path": "automation/a.yaml",
            "domain": "automation",
            "content": bp_a.read_text(encoding="utf-8"),
            "local_hash": "ha",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_a)),
        },
        str(bp_b): {
            "relative_path": "automation/b.yaml",
            "domain": "automation",
            "content": bp_b.read_text(encoding="utf-8"),
            "local_hash": "hb",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_b)),
        },
    }
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value=scanned)
    coordinator.async_save_ha_version = AsyncMock()
    coordinator._async_delete_incompatibility_issue = MagicMock()

    async def validate_and_mutate_a(*args, **_kwargs):
        """Validate clean; while validating B, edit A on disk."""
        if args and str(args[0]).endswith("b.yaml"):
            bp_a.write_text("blueprint:\n  name: A Changed\n", encoding="utf-8")
        return CompatibilityReport(severity=None)

    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(
        side_effect=validate_and_mutate_a
    )

    await coordinator.async_run_post_update_compatibility_guard(force=True)

    # Only B's queued deletion applies; A's stale result is rejected and the
    # pass does not record clean.
    coordinator._async_delete_incompatibility_issue.assert_called_once_with(str(bp_b))
    coordinator.async_save_ha_version.assert_not_awaited()


@pytest.mark.asyncio
async def test_guard_failed_version_write_retries_on_next_refresh(
    coordinator: BlueprintUpdateCoordinator, tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """A failed HA-version write stays unrecorded; the next refresh retries it."""
    bp_file = tmp_path / "blueprints" / "automation" / "bp.yaml"
    bp_file.parent.mkdir(parents=True)
    monkeypatch.setattr(
        coordinator.hass.config, "path", lambda *parts: str(tmp_path.joinpath(*parts))
    )
    bp_file.write_text("blueprint:\n  name: T\n  domain: automation\n", encoding="utf-8")
    scanned = {
        str(bp_file): {
            "relative_path": "automation/bp.yaml",
            "domain": "automation",
            "content": bp_file.read_text(encoding="utf-8"),
            "local_hash": "h",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_file)),
        }
    }
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value=scanned)
    coordinator._async_delete_incompatibility_issue = MagicMock()
    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(
        return_value=CompatibilityReport(severity=None)
    )
    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_integration_version",
        AsyncMock(return_value="3.0.0"),
    )
    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_ha_version",
        lambda _hass: "2026.10.0",
    )
    coordinator._last_ha_version = "2026.9.0"
    coordinator._last_integration_version = "2.9.0"
    coordinator.hass.loop = asyncio.get_running_loop()
    store = Store(coordinator.hass, 2, "guard_failed_version_write")
    coordinator._store = store
    await coordinator._async_save_metadata(force=True, raise_errors=True)
    original_payload = await store.async_load()
    save_calls = {"count": 0}
    real_write = HAStore._async_write_data

    async def flaky_store_write(self, *args):
        """Fail beneath the integration's shim; Core handles and logs WriteError."""
        save_calls["count"] += 1
        if save_calls["count"] == 1:
            raise WriteError("disk full")
        await real_write(self, *args)

    monkeypatch.setattr(HAStore, "_async_write_data", flaky_store_write)

    await coordinator.async_run_post_update_compatibility_guard()

    # The failed write leaves the version unrecorded and the pass
    # incomplete, so an ordinary check still reports a version change.
    assert coordinator._guard_pass_incomplete is True
    assert coordinator._last_ha_version == "2026.9.0"
    assert coordinator._last_integration_version == "2.9.0"
    # Restart would load no new stamp from the durable payload either.
    assert coordinator._durable_payload == original_payload
    assert await store.async_load() == original_payload
    assert await coordinator.async_check_ha_version_update() is True

    schedule = MagicMock(wraps=coordinator.async_schedule_post_update_compatibility_guard)
    coordinator.async_schedule_post_update_compatibility_guard = schedule
    await coordinator._async_update_data()
    schedule.assert_called_once_with(force=True)
    retry = coordinator._post_ha_update_task
    assert retry is not None
    await asyncio.wait_for(retry, timeout=10)

    assert coordinator._guard_pass_incomplete is False
    assert coordinator._last_ha_version == "2026.10.0"
    assert coordinator._last_integration_version == "3.0.0"
    durable_payload = coordinator._durable_payload
    assert isinstance(durable_payload, dict)
    assert durable_payload["last_ha_version"] == "2026.10.0"


@pytest.mark.asyncio
@pytest.mark.parametrize("create_issue", [False, True], ids=["delete", "create"])
async def test_guard_generation_change_during_apply_reruns_pass(
    coordinator: BlueprintUpdateCoordinator,
    automation_dir,
    monkeypatch: pytest.MonkeyPatch,
    create_issue,
):
    """A refresh landing during final verification reruns before applying."""
    bp_file = automation_dir / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: T\n  domain: automation\n", encoding="utf-8")
    scanned = {
        str(bp_file): {
            "relative_path": "automation/bp.yaml",
            "domain": "automation",
            "content": bp_file.read_text(encoding="utf-8"),
            "local_hash": "h",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_file)),
        }
    }
    trace: list[str] = []

    async def _scan(*_args, **_kwargs):
        """Record scan order."""
        trace.append("scan")
        return scanned

    async def _save_version(*_args, **_kwargs):
        """Record HA version save order and confirm the write."""
        trace.append("save")
        return True

    coordinator.async_scan_all_local_blueprint_files = AsyncMock(side_effect=_scan)
    coordinator.async_save_ha_version = AsyncMock(side_effect=_save_version)
    apply_issue = MagicMock(side_effect=lambda *_args, **_kwargs: trace.append("issue"))
    if create_issue:
        coordinator._async_create_incompatibility_issue = apply_issue
        coordinator.async_generate_modernized_candidate = AsyncMock(return_value=None)
    else:
        coordinator._async_delete_incompatibility_issue = apply_issue
    hashes_after_validation = 0
    validated = False

    async def _validate(*_args, **_kwargs):
        """Mark validation complete so earlier hash reads do not count."""
        nonlocal validated
        validated = True
        return CompatibilityReport(
            severity=IncompatibilitySeverity.DEPRECATION if create_issue else None
        )

    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(side_effect=_validate)
    real_hash = BlueprintFileStore.hash_file_if_regular
    gate_entered = threading.Event()
    gate_release = threading.Event()

    def gated_hash(file_path):
        """Pause in queued apply, after validation and any create candidate check."""
        nonlocal hashes_after_validation
        if validated and str(file_path) == str(bp_file):
            hashes_after_validation += 1
            if hashes_after_validation == (3 if create_issue else 2):
                gate_entered.set()
                gate_release.wait(timeout=10)
        return real_hash(file_path)

    monkeypatch.setattr(BlueprintFileStore, "hash_file_if_regular", staticmethod(gated_hash))
    loop = asyncio.get_running_loop()

    _real_executor = make_real_executor(loop)

    monkeypatch.setattr(coordinator.hass, "async_add_executor_job", _real_executor)
    guard_task = asyncio.create_task(
        coordinator.async_run_post_update_compatibility_guard(force=True)
    )
    try:
        assert await asyncio.to_thread(gate_entered.wait, 10)
        coordinator._refresh_generation += 1
    except BaseException:
        gate_release.set()
        guard_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(guard_task, timeout=10)
        raise
    gate_release.set()
    await asyncio.wait_for(guard_task, timeout=10)

    # First pass discards the stale apply; the rerun applies it exactly once
    # and only then records the HA version.
    assert coordinator.async_scan_all_local_blueprint_files.await_count == 2
    if create_issue:
        apply_issue.assert_called_once()
    else:
        apply_issue.assert_called_once_with(str(bp_file))
    coordinator.async_save_ha_version.assert_awaited_once()
    # The rerun's scan precedes the sole issue creation, and the version
    # save follows it.
    assert trace == ["scan", "scan", "issue", "save"]
    assert coordinator._guard_pass_incomplete is False


@pytest.mark.asyncio
async def test_guard_generation_change_during_prune_reruns_pass(
    coordinator: BlueprintUpdateCoordinator, automation_dir
):
    """A refresh landing after applies but before prune reruns the pass."""
    bp_file = automation_dir / "bp.yaml"
    bp_file.write_text("blueprint:\n  name: T\n  domain: automation\n", encoding="utf-8")
    scanned = {
        str(bp_file): {
            "relative_path": "automation/bp.yaml",
            "domain": "automation",
            "content": bp_file.read_text(encoding="utf-8"),
            "local_hash": "h",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_file)),
        }
    }
    trace: list[str] = []

    async def _scan_trace():
        """Record each pass scan in the trace."""
        trace.append("scan")
        return scanned

    coordinator.async_scan_all_local_blueprint_files = AsyncMock(side_effect=_scan_trace)

    async def _save_trace(*_args, **_kwargs):
        """Record the single version save in the trace."""
        trace.append("save")

    coordinator.async_save_ha_version = AsyncMock(side_effect=_save_trace)
    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(
        return_value=CompatibilityReport(severity=None)
    )
    bumped = {"done": False}

    def delete_and_bump(_path):
        """Apply the delete; bump the generation on the first pass only."""
        trace.append("delete")
        if not bumped["done"]:
            bumped["done"] = True
            coordinator._refresh_generation += 1

    coordinator._async_delete_incompatibility_issue = MagicMock(side_effect=delete_and_bump)
    orphan_id = coordinator.get_incompatible_issue_id("automation/gone.yaml", "automation")
    orphan_entry = SimpleNamespace(
        translation_key="incompatible_blueprint",
        data={
            "issue_type": "incompatible_blueprint",
            "relative_path": "automation/gone.yaml",
            "domain": "automation",
            "path": str(automation_dir / "gone.yaml"),
        },
    )
    registry = SimpleNamespace(issues={(DOMAIN, orphan_id): orphan_entry})

    def _prune_trace(*_args, **_kwargs):
        """Record the orphan prune in the trace."""
        trace.append("prune")

    with (
        patch(
            "custom_components.blueprints_updater.coordinator.ir.async_get",
            return_value=registry,
        ),
        patch(
            "custom_components.blueprints_updater.coordinator.ir.async_delete_issue",
            side_effect=_prune_trace,
        ),
    ):
        await coordinator.async_run_post_update_compatibility_guard(force=True)

    assert coordinator.async_scan_all_local_blueprint_files.await_count == 2
    assert coordinator._async_delete_incompatibility_issue.call_count == 2
    coordinator.async_save_ha_version.assert_awaited_once()
    # The stale first pass applied its delete but did not prune; the orphan
    # is pruned only in the rerun, before the version save.
    assert trace == ["scan", "delete", "scan", "delete", "prune", "save"]


@pytest.mark.asyncio
async def test_manual_guard_cancelled_during_dismissal_clear(coordinator, tmp_path):
    """Invalidation during the second hash read preserves both dismissal views."""
    path = str(tmp_path / "bp.yaml")
    relative = "automation/bp.yaml"
    dismissal = {"dismissed_at_hash": "older"}
    coordinator.data = {path: {"dismissed_warning": dismissal.copy()}}
    coordinator._persisted_metadata = {relative: {"dismissed_warning": dismissal.copy()}}
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(
        return_value={
            path: {"relative_path": relative, "domain": "automation", "local_file_hash": "new"}
        }
    )
    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(
        return_value=CompatibilityReport(severity=None)
    )
    executor = coordinator.hass.async_add_executor_job
    reads = 0

    async def invalidate_on_recheck(target, *args):
        """Invalidate the manual run while it holds the save lock."""
        nonlocal reads
        if target is BlueprintFileStore.hash_file_if_regular:
            reads += 1
            if reads == 2:
                await coordinator.async_cancel_post_update_compatibility_guard()
            return "new"
        return await executor(target, *args)

    with patch.object(coordinator.hass, "async_add_executor_job", invalidate_on_recheck):
        await coordinator.async_run_post_update_compatibility_guard(force=True)
    assert reads >= 2
    assert coordinator._persisted_metadata[relative]["dismissed_warning"] == dismissal
    assert coordinator.data[path]["dismissed_warning"] == dismissal
    coordinator._store.async_save.assert_not_awaited()


@pytest.mark.asyncio
async def test_guard_continues_after_dismissal_hash_io_error(coordinator, tmp_path, monkeypatch):
    """A failed dismissal recheck preserves it and does not skip the next file."""
    first = str(tmp_path / "first.yaml")
    second = str(tmp_path / "second.yaml")
    dismissal = {"dismissed_at_hash": "older"}
    coordinator._persisted_metadata = {"automation/first.yaml": {"dismissed_warning": dismissal}}
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(
        return_value={
            path: {
                "relative_path": f"automation/{name}.yaml",
                "domain": "automation",
                "local_file_hash": name,
            }
            for path, name in ((first, "first"), (second, "second"))
        }
    )
    coordinator.async_save_ha_version = AsyncMock()
    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(
        return_value=CompatibilityReport(severity=None)
    )
    first_hashes = iter(["first", PermissionError("cannot reread")])

    def read_hash(path):
        """Fail the first file's second read, after the scan revision check."""
        value = next(first_hashes, "first") if path == first else "second"
        if isinstance(value, PermissionError):
            raise value
        return value

    monkeypatch.setattr(BlueprintFileStore, "hash_file_if_regular", staticmethod(read_hash))
    await coordinator.async_run_post_update_compatibility_guard(force=True)

    coordinator.async_validate_local_blueprint_compatibility.assert_awaited_once_with(
        "automation/second.yaml", second, ""
    )
    assert coordinator._persisted_metadata["automation/first.yaml"]["dismissed_warning"] == {
        "dismissed_at_hash": "older"
    }
    assert coordinator._guard_pass_incomplete is True
    coordinator.async_save_ha_version.assert_not_awaited()


@pytest.mark.asyncio
async def test_guard_added_blueprint_after_scan_withholds_version_save(
    coordinator: BlueprintUpdateCoordinator, tmp_path
):
    """A blueprint added after scanning keeps the pass incomplete."""
    bp_a = tmp_path / "a.yaml"
    bp_a.write_text("blueprint:\n  name: A\n  domain: automation\n", encoding="utf-8")
    scanned = {
        str(bp_a): {
            "relative_path": "automation/a.yaml",
            "domain": "automation",
            "content": bp_a.read_text(encoding="utf-8"),
            "local_hash": "ha",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_a)),
        }
    }
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value=scanned)
    coordinator.async_save_ha_version = AsyncMock()
    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(
        return_value=CompatibilityReport(severity=None)
    )
    eligible = [
        (str(bp_a), "automation/a.yaml", "automation"),
        (str(tmp_path / "b.yaml"), "automation/b.yaml", "automation"),
    ]
    with patch.object(
        BlueprintUpdateCoordinator,
        "_eligible_blueprint_paths",
        staticmethod(lambda _hass, _include_claims: eligible),
    ):
        await coordinator.async_run_post_update_compatibility_guard(force=True)

    coordinator.async_save_ha_version.assert_not_awaited()
    assert coordinator._guard_pass_incomplete is True


@pytest.mark.asyncio
async def test_guard_edit_during_discovery_withholds_version_save(
    coordinator: BlueprintUpdateCoordinator, tmp_path
):
    """An existing file edited during discovery keeps the pass incomplete."""
    bp_a = tmp_path / "a.yaml"
    bp_a.write_text("blueprint:\n  name: A\n  domain: automation\n", encoding="utf-8")
    scanned = {
        str(bp_a): {
            "relative_path": "automation/a.yaml",
            "domain": "automation",
            "content": bp_a.read_text(encoding="utf-8"),
            "local_hash": "ha",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_a)),
        }
    }
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value=scanned)
    coordinator.async_save_ha_version = AsyncMock()
    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(
        return_value=CompatibilityReport(severity=None)
    )
    edited = {"done": False}

    def _eligible_edited(_hass, _include_claims):
        """Edit the scanned file during discovery, once."""
        if not edited["done"]:
            edited["done"] = True
            bp_a.write_text("blueprint:\n  name: A2\n  domain: automation\n", encoding="utf-8")
        return [(str(bp_a), "automation/a.yaml", "automation")]

    with patch.object(
        BlueprintUpdateCoordinator,
        "_eligible_blueprint_paths",
        staticmethod(_eligible_edited),
    ):
        await coordinator.async_run_post_update_compatibility_guard(force=True)

    assert edited["done"] is True
    coordinator.async_save_ha_version.assert_not_awaited()
    assert coordinator._guard_pass_incomplete is True


@pytest.mark.asyncio
async def test_guard_edit_during_final_eligible_walk_withholds_version_save(
    coordinator: BlueprintUpdateCoordinator, tmp_path
):
    """An edit during the final eligibility walk keeps the pass incomplete."""
    bp_a = tmp_path / "a.yaml"
    bp_a.write_text("blueprint:\n  name: A\n  domain: automation\n", encoding="utf-8")
    scanned = {
        str(bp_a): {
            "relative_path": "automation/a.yaml",
            "domain": "automation",
            "content": bp_a.read_text(encoding="utf-8"),
            "local_hash": "ha",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_a)),
        }
    }
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value=scanned)
    coordinator.async_save_ha_version = AsyncMock(return_value=True)
    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(
        return_value=CompatibilityReport(severity=None)
    )
    walk_calls = {"count": 0}

    def _eligible_final_edit(_hass, _include_claims):
        """Edit the scanned file during the second (final) walk only."""
        walk_calls["count"] += 1
        if walk_calls["count"] == 2:
            bp_a.write_text("blueprint:\n  name: A2\n  domain: automation\n", encoding="utf-8")
        return [(str(bp_a), "automation/a.yaml", "automation")]

    with patch.object(
        BlueprintUpdateCoordinator,
        "_eligible_blueprint_paths",
        staticmethod(_eligible_final_edit),
    ):
        await coordinator.async_run_post_update_compatibility_guard(force=True)

    assert walk_calls["count"] >= 2
    coordinator.async_save_ha_version.assert_not_awaited()
    assert coordinator._guard_pass_incomplete is True


@pytest.mark.asyncio
async def test_eagerly_completed_guard_leaves_no_stale_task(coordinator, hass):
    """An eager guard task is cleared so the next schedule is not blocked."""
    coordinator.async_run_post_update_compatibility_guard = AsyncMock()
    created: list[asyncio.Task] = []

    def _eager_factory(coro, name=None):
        """Create the guard task eagerly so it completes during creation."""
        task = create_eager_task(coro, name=name, loop=asyncio.get_running_loop())
        assert task.done()
        created.append(task)
        return task

    hass.async_create_background_task = MagicMock(side_effect=_eager_factory)
    first = coordinator.async_schedule_post_update_compatibility_guard(force=True)
    assert first is not None
    await asyncio.wait_for(first, timeout=10)
    assert coordinator._post_ha_update_task is None

    second = coordinator.async_schedule_post_update_compatibility_guard(force=True)
    assert second is not None
    assert second is not first
    assert len(created) == 2
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(second, timeout=10)


@pytest.mark.asyncio
async def test_schedule_guard_on_shutting_down_coordinator_is_noop(coordinator, hass):
    """Scheduling after shutdown requested must not resurrect a guard pass."""
    coordinator._shutdown_requested = True
    hass.async_create_background_task.reset_mock()
    try:
        assert coordinator.async_schedule_post_update_compatibility_guard(force=True) is None
        hass.async_create_background_task.assert_not_called()
    finally:
        coordinator._shutdown_requested = False


@pytest.mark.asyncio
async def test_guard_generation_bump_during_final_walk_reruns_pass(
    coordinator: BlueprintUpdateCoordinator, tmp_path
):
    """A generation landing in the final walk reruns instead of stamping stale."""
    bp_a = tmp_path / "a.yaml"
    bp_a.write_text("blueprint:\n  name: A\n  domain: automation\n", encoding="utf-8")
    scanned = {
        str(bp_a): {
            "relative_path": "automation/a.yaml",
            "domain": "automation",
            "content": bp_a.read_text(encoding="utf-8"),
            "local_hash": "ha",
            "local_file_hash": BlueprintFileStore._hash_file(str(bp_a)),
        }
    }
    coordinator.async_scan_all_local_blueprint_files = AsyncMock(return_value=scanned)
    coordinator.async_save_ha_version = AsyncMock(return_value=True)
    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(
        return_value=CompatibilityReport(severity=None)
    )
    walk_calls = {"count": 0}
    start_generation = coordinator._refresh_generation

    def _eligible_bump(_hass, _include_claims):
        """Bump the refresh generation during the second (final) walk only."""
        walk_calls["count"] += 1
        if walk_calls["count"] == 2:
            coordinator._refresh_generation += 1
        return [(str(bp_a), "automation/a.yaml", "automation")]

    with patch.object(
        BlueprintUpdateCoordinator,
        "_eligible_blueprint_paths",
        staticmethod(_eligible_bump),
    ):
        await coordinator.async_run_post_update_compatibility_guard(force=True)

    # The stale pass was discarded; the rerun saved with its own generation.
    assert coordinator.async_scan_all_local_blueprint_files.await_count == 2
    coordinator.async_save_ha_version.assert_awaited_once()
    await_args = coordinator.async_save_ha_version.await_args
    assert await_args is not None
    _args, kwargs = await_args
    assert kwargs.get("expected_generation") == start_generation + 1
    assert coordinator._guard_pass_incomplete is False


@pytest.mark.parametrize(
    ("change", "paused_write"),
    [
        ("none", 1),
        ("edit", 1),
        ("edit", 2),
        ("edit", 3),
        ("add", 1),
        ("disable", 2),
        ("disable", 3),
    ],
)
async def test_guard_rechecks_file_edited_during_version_write(
    coordinator, tmp_path, monkeypatch, change, paused_write
):
    """Check the durable stamp during and after external changes or a disable."""
    hass = coordinator.hass
    hass.loop = asyncio.get_running_loop()
    monkeypatch.setattr(hass.config, "path", lambda *parts: str(tmp_path.joinpath(*parts)))
    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_ha_version", lambda _hass: "2026.10.0"
    )
    monkeypatch.setattr(
        "custom_components.blueprints_updater.coordinator.get_integration_version",
        AsyncMock(return_value="3.0.0"),
    )
    bp = tmp_path / "blueprints" / "automation" / "bp.yaml"
    bp.parent.mkdir(parents=True)
    original = "blueprint:\n  name: Original\n  domain: automation\n"
    edited = original.replace("Original", "Edited")
    bp.write_text(original, encoding="utf-8")
    added = bp.with_name("added.yaml")
    added_content = original.replace("Original", "Added")
    coordinator._store = Store(hass, 2, "guard_version_race")
    coordinator._last_ha_version = "2026.9.0"
    coordinator._last_integration_version = "2.9.0"
    coordinator.async_validate_local_blueprint_compatibility = AsyncMock(
        return_value=CompatibilityReport(severity=None)
    )
    generation = coordinator._refresh_generation
    entered, release = asyncio.Event(), asyncio.Event()
    committed, resume = asyncio.Event(), asyncio.Event()
    real_write = HAStore._async_write_data
    writes = 0

    async def _paused_write(self, *args):
        """Gate the provisional marker, provisional evidence, or accepting write."""
        nonlocal writes
        writes += 1
        if writes != paused_write:
            await real_write(self, *args)
            return
        entered.set()
        await release.wait()
        await real_write(self, *args)
        committed.set()
        await resume.wait()

    async def _load_fresh():
        """Load the real backend payload with an independent coordinator."""
        with patch.object(DataUpdateCoordinator, "__init__", return_value=None):
            fresh = BlueprintUpdateCoordinator(hass, coordinator.config_entry, timedelta(hours=24))
        fresh.data = {}
        fresh._store = Store(hass, 2, "guard_version_race")
        await fresh.async_setup()
        return fresh

    hass.data[DOMAIN] = {"coordinators": {coordinator.config_entry.entry_id: coordinator}}
    coordinator.async_request_refresh = AsyncMock()
    with (
        patch.object(hass.services, "has_service", return_value=False),
        patch("custom_components.blueprints_updater.async_register_admin_service") as register,
    ):
        _async_register_services(hass)
    service = next(
        args[3]
        for args, _ in register.call_args_list
        if args[2] == IntegrationService.CHECK_COMPATIBILITY
    )

    with patch.object(HAStore, "_async_write_data", _paused_write):
        guard = asyncio.create_task(service(None))
        try:
            await asyncio.wait_for(entered.wait(), timeout=10)
            if change == "edit":
                bp.write_text(edited, encoding="utf-8")
            elif change == "add":
                added.write_text(added_content, encoding="utf-8")
            elif change == "disable":
                assert coordinator._post_ha_update_task is None
                coordinator.config_entry.options = {CONF_CHECK_COMPATIBILITY: False}
                await async_update_options(hass, coordinator.config_entry)
            release.set()
            await asyncio.wait_for(committed.wait(), timeout=10)
            if change != "disable":
                mid_write = await _load_fresh()
                if paused_write == 3:
                    assert isinstance(mid_write._version_evidence, dict)
                else:
                    assert mid_write._version_evidence is True
                assert await mid_write.async_check_ha_version_update() is True
        finally:
            release.set()
            resume.set()
            await asyncio.wait_for(guard, timeout=10)
    assert coordinator._refresh_generation == generation
    recheck = change != "none"
    assert coordinator._guard_pass_incomplete is recheck
    assert coordinator._last_ha_version == ("2026.9.0" if recheck else "2026.10.0")
    assert await coordinator.async_check_ha_version_update() is recheck
    fresh = await _load_fresh()
    assert await fresh.async_check_ha_version_update() is recheck
    if change == "none":
        assert fresh._last_ha_version == "2026.10.0"
        assert fresh._version_evidence == {
            "automation/bp.yaml": BlueprintFileStore._hash_file(str(bp))
        }
    if change in ("edit", "add"):
        fresh.setup_complete = True
        validate = AsyncMock(return_value=CompatibilityReport(severity=None))
        fresh.async_validate_local_blueprint_compatibility = validate
        await fresh.async_run_post_update_compatibility_guard()
        if change == "edit":
            validate.assert_awaited_once_with("automation/bp.yaml", str(bp), edited)
        else:
            validate.assert_any_await("automation/added.yaml", str(added), added_content)
        assert fresh._guard_pass_incomplete is False


@pytest.mark.asyncio
@pytest.mark.parametrize("file_status", ["absent", "rolled_back", "claimed", "late_claim"])
@pytest.mark.parametrize("pathless", [False, True])
async def test_guard_prunes_inactive_issue_only_for_confirmed_absence(
    coordinator: BlueprintUpdateCoordinator,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    file_status: str,
    pathless: bool,
):
    """A restarted path-less inactive issue for a deleted file prunes cleanly.

    Regression: non-persistent issues reload with cleared data, so the prune
    loop cannot recover a file path. It must still delete the issue when a
    fresh eligibility walk proves no such blueprint exists, instead of
    marking every subsequent pass incomplete forever.
    """
    blueprint = tmp_path / "blueprints/automation/gone.yaml"
    blueprint.parent.mkdir(parents=True)
    claim = blueprint.with_name(".gone.yaml.deadbeef.delete")
    if file_status == "claimed":
        claim.write_text("reviewed", encoding="utf-8")
    elif file_status == "late_claim":
        walk = coordinator._eligible_blueprint_paths
        sweeps = 0

        def claim_after_final_walk(*args):
            """Leave the two sweep results empty, then expose a claim to pruning."""
            nonlocal sweeps
            eligible = walk(*args)
            sweeps += 1
            if sweeps == 2:
                claim.write_text("reviewed", encoding="utf-8")
            return eligible

        monkeypatch.setattr(coordinator, "_eligible_blueprint_paths", claim_after_final_walk)
    gone_id = coordinator.get_incompatible_issue_id("automation/gone.yaml", "automation")
    issue = SimpleNamespace(
        active=False,
        data=(
            None if pathless else {"path": str(blueprint), "issue_type": "incompatible_blueprint"}
        ),
        translation_key="incompatible_blueprint",
        dismissed_version=None,
    )
    fake_registry = SimpleNamespace(issues={(DOMAIN, gone_id): issue})
    deleted: list[tuple[str, str]] = []

    def _delete_issue(_hass, domain, issue_id):
        """Remove the issue from the fake registry, recording the call."""
        deleted.append((domain, issue_id))
        fake_registry.issues.pop((domain, issue_id), None)

    import custom_components.blueprints_updater.coordinator as coordinator_module

    monkeypatch.setattr(coordinator_module.ir, "async_get", lambda _hass: fake_registry)
    monkeypatch.setattr(coordinator_module.ir, "async_delete_issue", _delete_issue)
    monkeypatch.setattr(
        coordinator.hass.config, "path", lambda *parts: str(tmp_path.joinpath(*parts))
    )

    async def scan_during_claim():
        """Model a scan that misses an active path while its bytes are claimed."""
        if file_status == "rolled_back":
            path = str(blueprint)
            async with coordinator._async_inflight_registration(path):
                coordinator._begin_scan_mutation(path)
        return {}

    coordinator.async_scan_all_local_blueprint_files = AsyncMock(side_effect=scan_during_claim)
    coordinator.async_save_ha_version = AsyncMock(return_value=True)

    await coordinator.async_run_post_update_compatibility_guard(force=True)

    if file_status == "late_claim":
        assert claim.exists()
    if file_status != "absent":
        assert not deleted
        assert (DOMAIN, gone_id) in fake_registry.issues
        assert coordinator._guard_pass_incomplete is True
        coordinator.async_save_ha_version.assert_not_awaited()
    else:
        assert deleted == [(DOMAIN, gone_id)]
        assert fake_registry.issues == {}
        assert coordinator._guard_pass_incomplete is False
        coordinator.async_save_ha_version.assert_awaited_once()


@pytest.mark.parametrize("recreated", [False, True])
async def test_guard_rechecks_absence_after_claim_walk(
    coordinator, automation_dir, monkeypatch, recreated
):
    """A recreated or inaccessible blueprint no longer qualifies for pruning."""
    blueprint = automation_dir / "gone.yaml"
    store = coordinator._file_store
    find_claims = store._find_orphaned_claims

    def walk(path):
        """Change the active path's state after collecting the claims."""
        claims = find_claims(path)
        if recreated:
            blueprint.write_text("restored", encoding="utf-8")
        else:
            monkeypatch.setattr(BlueprintFileStore, "_path_presence", lambda _path: "unknown")
        return claims

    monkeypatch.setattr(store, "_find_orphaned_claims", walk)
    assert not coordinator._path_absent_without_unresolved_claim(str(blueprint))
