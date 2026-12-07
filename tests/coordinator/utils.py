"""Shared helpers for coordinator tests."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING

from custom_components.blueprints_updater.const import REQUEST_TIMEOUT
from custom_components.blueprints_updater.ha_compat import httpx

if TYPE_CHECKING:
    from custom_components.blueprints_updater.coordinator import BlueprintUpdateCoordinator


def make_real_executor(loop: asyncio.AbstractEventLoop) -> Callable[..., Awaitable[object]]:
    """Return an ``async_add_executor_job`` replacement backed by a real pool."""

    async def _real_executor(target, *args, **kwargs):
        """Run executor jobs on a real thread pool."""
        return await loop.run_in_executor(None, lambda: target(*args, **kwargs))

    return _real_executor


def merge_previous_rows(
    coordinator: "BlueprintUpdateCoordinator",
    results: Mapping[str, dict[str, object]],
) -> None:
    """Run the per-row previous-data merge for each scan row in ``results``."""
    for path, info in results.items():
        coordinator._merge_previous_row(path, info)


async def mock_bounded_response(
    session: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
) -> httpx.Response:
    """Delegate legacy HTTP mocks through the bounded-fetch boundary."""
    return await session.get(
        url,
        headers=headers,
        timeout=REQUEST_TIMEOUT,
        follow_redirects=False,
    )
