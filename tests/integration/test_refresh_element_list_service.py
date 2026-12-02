"""The refresh_element_list service forces one full element-list download."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.buderus_wps import _async_register_services
from custom_components.buderus_wps.const import (
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    SERVICE_REFRESH_ELEMENT_LIST,
)
from custom_components.buderus_wps.coordinator import BuderusCoordinator


@pytest.mark.asyncio
async def test_refresh_element_list_service_calls_coordinator(
    mock_hass: MagicMock,
) -> None:
    coordinator = BuderusCoordinator(mock_hass, "/dev/ttyACM0", DEFAULT_SCAN_INTERVAL)
    coordinator.async_refresh_element_list = AsyncMock()
    mock_hass.data = {DOMAIN: {"entry1": {"coordinator": coordinator}}}
    mock_hass.services = MagicMock()

    await _async_register_services(mock_hass)

    handlers = {
        c.args[1]: c.args[2] for c in mock_hass.services.async_register.call_args_list
    }
    call = MagicMock()
    call.data = {}
    await handlers[SERVICE_REFRESH_ELEMENT_LIST](call)

    coordinator.async_refresh_element_list.assert_awaited_once()
