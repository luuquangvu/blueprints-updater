"""Shared helpers for Home Assistant integration tests."""

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from custom_components.blueprints_updater.coordinator import BlueprintUpdateCoordinator


async def wait_coordinator_done(coordinator: "BlueprintUpdateCoordinator") -> None:
    """Wait for any pending background refresh tasks to complete."""
    captured = coordinator.hass.data.setdefault("test_blueprints_updater_tasks", set())
    while captured:
        tasks = captured.copy()
        captured.clear()
        await asyncio.wait(tasks)
        for task in tasks:
            if not task.cancelled():
                task.result()
