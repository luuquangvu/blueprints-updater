"""Shared helpers for Home Assistant integration tests."""

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from custom_components.blueprints_updater.coordinator import BlueprintUpdateCoordinator


async def wait_coordinator_done(coordinator: "BlueprintUpdateCoordinator") -> None:
    """Wait for any pending background refresh tasks to complete."""
    observed = set()
    while tasks := {
        task
        for task in (coordinator._background_task, coordinator._post_ha_update_task)
        if task is not None and task not in observed
    }:
        await asyncio.wait(tasks)
        for task in tasks:
            if not task.cancelled():
                task.result()
        observed.update(tasks)
