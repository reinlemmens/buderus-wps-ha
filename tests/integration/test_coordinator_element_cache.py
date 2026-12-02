"""Coordinator use of the element-list cache (issue #24).

A full element-list download coincides with "Tripped underfloor temperature
limiter" alarms on the mixing modules, so connecting must not re-download the
list on a timer. It checks the list size instead, and a full download only
happens on a size change or when explicitly requested.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.buderus_wps.const import DEFAULT_SCAN_INTERVAL
from custom_components.buderus_wps.coordinator import BuderusCoordinator

LIB = "custom_components.buderus_wps.buderus_wps"


@contextmanager
def _patched_library():
    """Patch the hardware-facing classes used by _sync_connect."""
    discovery_cls = MagicMock()
    discovery_cls.return_value.discover_with_cache.return_value = []
    targets = [
        "USBtinAdapter",
        "HeatPump",
        "HeatPumpClient",
        "BroadcastMonitor",
        "EnergyBlockingControl",
        "menu_api.MenuAPI",
    ]
    with ExitStack() as stack:
        for target in targets:
            stack.enter_context(patch(f"{LIB}.{target}"))
        stack.enter_context(
            patch(f"{LIB}.element_discovery.ElementDiscovery", discovery_cls)
        )
        yield discovery_cls.return_value.discover_with_cache


def _coordinator(mock_hass: MagicMock) -> BuderusCoordinator:
    coordinator = BuderusCoordinator(mock_hass, "/dev/ttyACM0", DEFAULT_SCAN_INTERVAL)
    coordinator.hass = mock_hass
    coordinator.async_request_refresh = AsyncMock()
    coordinator._start_watchdog = MagicMock()
    return coordinator


def test_connect_checks_size_instead_of_cache_age(mock_hass: MagicMock) -> None:
    coordinator = _coordinator(mock_hass)

    with _patched_library() as discover_with_cache:
        coordinator._sync_connect()

    kwargs = discover_with_cache.call_args.kwargs
    assert kwargs["verify_size"] is True
    assert kwargs["max_cache_age"] is None
    assert kwargs["refresh"] is False


@pytest.mark.asyncio
async def test_refresh_element_list_forces_one_full_discovery(
    mock_hass: MagicMock,
) -> None:
    coordinator = _coordinator(mock_hass)
    coordinator._connected = True

    with _patched_library() as discover_with_cache:
        await coordinator.async_refresh_element_list()
        assert discover_with_cache.call_args.kwargs["refresh"] is True

        coordinator._sync_connect()
        assert discover_with_cache.call_args.kwargs["refresh"] is False

    assert coordinator._connected is True
    assert coordinator._manually_disconnected is False
