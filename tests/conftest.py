"""Fixtures for Blueprints Updater tests."""

import asyncio
import contextlib
import hashlib
import ipaddress
import os
import socket
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import CoreState, HomeAssistant

from custom_components.blueprints_updater.const import SPECIAL_USE_TLDS
from custom_components.blueprints_updater.file_store import (
    BlueprintFileStore,
    FileTransactionResult,
)
from custom_components.blueprints_updater.utils import is_ip_safe

from .compat import patch_service_call_compat

# Capture the real getaddrinfo before the test harness patches it.
_real_getaddrinfo = socket.getaddrinfo
_real_asyncio_sleep = asyncio.sleep

patch_service_call_compat()


@pytest.fixture
def respx_mock():
    """Provide a respx router for the HTTP client Home Assistant is using.

    Home Assistant aliases ``httpx`` to ``httpx2`` (and ``httpcore`` to
    ``httpcore2``) before test dependencies import respx. Patching the client
    transport therefore intercepts the active HTTP/2-capable client and accepts
    the response type imported by the import-service tests.
    """
    import respx

    with respx.mock(using="httpx") as mock_router:
        yield mock_router


@pytest.fixture(autouse=True)
def mock_asyncio_sleep():
    """Mock asyncio.sleep for all tests to run instantly.

    Positive delays return immediately, but ``sleep(0)`` keeps its real
    yield-to-the-loop semantics so cancellation/settle tests that await
    ``asyncio.sleep(0)`` actually let other tasks run.
    """

    async def _fake_sleep(delay=0, result=None):
        """Skip positive delays; delegate zero-delay yields to the real sleep."""
        if not delay:
            await _real_asyncio_sleep(0)
        return result

    with patch("asyncio.sleep", _fake_sleep):
        yield


@pytest.fixture(autouse=True)
def mock_coordinator_store():
    """Mock Home Assistant storage for unit tests."""
    with patch("custom_components.blueprints_updater.coordinator.Store") as mock_store:
        mock_store.return_value.async_load = AsyncMock(return_value={})
        # Success-path doubles explicitly confirm the write, mirroring the
        # production Store shim contract (only True adopts the payload).
        mock_store.return_value.last_write_succeeded = True
        mock_store.return_value.async_save = AsyncMock(return_value=None)
        yield mock_store


@pytest.fixture
def mock_makedirs():
    """Mock legacy file writes for tests that use synthetic /config paths."""

    def _mock_install(
        file_path,
        content,
        max_backups,
        create_backup,
        precondition=None,
    ):
        """Simulate a completed file-store install through existing patched I/O."""
        del create_backup, precondition
        temp_path = f"{file_path}.tmp"
        try:
            with open(temp_path, "w", encoding="utf-8") as file:
                file.write(content)
            os.replace(temp_path, file_path)
        finally:
            with contextlib.suppress(OSError):
                os.remove(temp_path)
        return FileTransactionResult(
            content_hash=hashlib.sha256(content.encode()).hexdigest(),
            backups_count=BlueprintFileStore.count_backups(file_path, max_backups),
        )

    with (
        patch("custom_components.blueprints_updater.coordinator.os.makedirs") as mock,
        patch.object(BlueprintFileStore, "install", side_effect=_mock_install),
    ):
        yield mock


@pytest.fixture
def _mock_hass():
    """Mock HomeAssistant fixture for unit tests."""
    hass_mock = MagicMock(spec=HomeAssistant)
    hass_mock.config = MagicMock()
    hass_mock.config.path.return_value = "/config/blueprints"
    hass_mock.services = MagicMock()
    hass_mock.services.async_call = AsyncMock(return_value=None)

    hass_mock.bus = MagicMock()
    hass_mock.bus.async_listen = MagicMock(return_value=lambda: None)

    async def async_add_executor_job(target, *args, **kwargs):
        """Mock running sync jobs in an executor."""
        return target(*args, **kwargs)

    hass_mock.async_add_executor_job = AsyncMock(side_effect=async_add_executor_job)

    def async_create_background_task(coro, name=None):
        """Mock creating a background task."""
        return asyncio.create_task(coro, name=name)

    hass_mock.async_create_background_task = MagicMock(side_effect=async_create_background_task)

    hass_mock.state = CoreState.running
    hass_mock.is_running = True

    def async_run_hass_job(job, *args):
        """Mock running a HassJob."""
        return job.target(*args)

    hass_mock.async_run_hass_job = MagicMock(side_effect=async_run_hass_job)

    hass_mock.data = {}
    return hass_mock


@pytest.fixture(autouse=True)
def mock_getaddrinfo(request, monkeypatch):
    """Mock getaddrinfo to block external network access.

    Delegates localhost, 127.0.0.1, and ::1 to the real resolver.
    For other special-use domains (e.g., .local, .home.arpa), returns
    127.0.0.2 to avoid HA's network security filters without triggering
    actual DNS resolution. All other hosts resolve to 1.1.1.1 (a dummy
    external IP) to prevent tests from touching the real network.

    Can be bypassed using @pytest.mark.real_network.
    """
    if "real_network" in request.keywords:
        import pytest_socket

        monkeypatch.setattr(socket, "getaddrinfo", _real_getaddrinfo)
        monkeypatch.setattr(pytest_socket._true_socket, "connect", pytest_socket._true_connect)
        monkeypatch.setattr(socket, "socket", pytest_socket._true_socket)
        yield
        return

    real_getaddrinfo = socket.getaddrinfo

    def _fake_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if host is None:
            return real_getaddrinfo(host, port, family, type, proto, flags)

        if isinstance(host, bytes):
            host = host.decode("utf-8")
        hostname = host.rstrip(".").lower()
        is_local = False
        try:
            ip = ipaddress.ip_address(hostname)
            is_local = not is_ip_safe(ip)
        except ValueError:
            for tld in SPECIAL_USE_TLDS:
                if hostname == tld or hostname.endswith(f".{tld}"):
                    is_local = True
                    break

        if is_local and hostname in ("localhost", "127.0.0.1", "::1"):
            return real_getaddrinfo(host, port, family, type, proto, flags)

        results = []
        families = [socket.AF_INET, socket.AF_INET6] if family == socket.AF_UNSPEC else [family]

        for f in families:
            if f == socket.AF_INET:
                dummy_ip = "127.0.0.2" if is_local else "1.1.1.1"
                addr_tuple = (dummy_ip, port)
            elif f == socket.AF_INET6:
                dummy_ip = "::2" if is_local else "2606:4700:4700::1111"
                addr_tuple = (dummy_ip, port, 0, 0)
            else:
                msg = f"Address family {f} not supported in tests"
                raise socket.gaierror(socket.EAI_FAMILY, msg)

            results.append(
                (
                    f,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                    "",
                    addr_tuple,
                )
            )

        return results

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    yield
