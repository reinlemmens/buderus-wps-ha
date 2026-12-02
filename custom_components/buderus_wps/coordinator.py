"""DataUpdateCoordinator for Buderus WPS Heat Pump."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .alarm_tracker import AlarmTracker
from .buderus_wps.alarm_status import SYSTEM_STATUS_PARAM, parse_system_status
from .const import (
    ALARM_STORAGE_KEY_PREFIX,
    ALARM_STORAGE_VERSION,
    BACKOFF_INITIAL,
    BACKOFF_MAX,
    DOMAIN,
    EVENT_ALARM,
    MIXED_CIRCUIT_CONTEXT,
    SENSOR_BRINE_IN,
    SENSOR_BRINE_OUT,
    SENSOR_DHW,
    SENSOR_OUTDOOR,
    SENSOR_RETURN,
    SENSOR_ROOM_C1,
    SENSOR_ROOM_C2,
    SENSOR_ROOM_C3,
    SENSOR_ROOM_C4,
    SENSOR_SUPPLY,
)

# Timeout for acquiring the coordinator lock
LOCK_ACQUIRE_TIMEOUT = 5.0
# Timeout for sync executor jobs (prevent indefinite hangs)
EXECUTOR_JOB_TIMEOUT = 10.0
# Hard timeout for one full update cycle (lock wait + broadcast collect + RTR
# reads). A cycle that exceeds this is treated as wedged, not slow: without it
# a hung serial read blocks _async_update_data forever and the coordinator
# never recovers (issue #10).
UPDATE_CYCLE_TIMEOUT = 60.0
# Consecutive update-cycle timeouts before the connection (and the lock, whose
# holder may be a hung executor thread) is forcibly torn down and rebuilt.
UPDATE_TIMEOUTS_BEFORE_RESET = 2
# Watchdog: force a teardown/rebuild when no update has succeeded for this
# many scan intervals, whatever the cause.
WATCHDOG_STALL_MULTIPLIER = 5
# Pause between writing MV_T5_ACKNOWLEDGED_BITMASK and reading it back.
ROOM_SENSOR_ACK_VERIFY_DELAY = 1.0
# Consecutive failed reads of the alarm status before one warning is logged.
# A failed read keeps the previous value, so without the warning a read that
# stopped working would look like "no alarm" forever.
SYSTEM_STATUS_FAILURES_BEFORE_WARNING = 10

_LOGGER = logging.getLogger(__name__)


@dataclass
class BuderusData:
    """Data class for heat pump readings."""

    temperatures: dict[str, float | None]
    compressor_running: bool
    compressor_blocked: bool | None
    energy_blocked: bool
    dhw_active: bool
    g1_active: bool
    dhw_extra_duration: int  # Hours remaining (0-48), 0 = not active
    heating_season_mode: int | None  # 0=Winter, 1=Auto, 2=Off
    dhw_program_mode: int | None  # 0=Auto, 1=On, 2=Off
    heating_curve_offset: float | None  # Parallel offset in °C (-10.0 to +10.0)
    dhw_stop_temp: float | None  # DHW stop charging temperature (50.0-65.0°C)
    dhw_setpoint: float | None  # DHW setpoint temperature (40.0-70.0°C)
    compressor_state: int | None = None  # Raw compressor state (debug)
    compressor_frequency: int | None = None  # Hz (debug)
    dhw_timeprogram: int | None = (
        None  # 0=Always_On (Comfort), 1=Program_1, 2=Program_2
    )
    dhw_start_temp_comfort: float | None = (
        None  # GT3 start temp, Comfort mode (20.0-56.0°C)
    )
    dhw_start_temp_economy: float | None = (
        None  # GT3 start temp, Economy mode (20.0-56.0°C)
    )
    dhw_stop_temp_comfort: float | None = (
        None  # GT8 stop temp, Comfort mode (21.0-64.0°C)
    )
    dhw_stop_temp_economy: float | None = (
        None  # GT8 stop temp, Economy mode (21.0-64.0°C)
    )
    dhw_gt8_stop_temp: float | None = (
        None  # Active GT8 stop temp, idx 444 (read-only: no write bounds in FHEM)
    )
    dhw_gt8_stop_max_temp: float | None = (
        None  # GT8 stop ceiling, idx 440 (20.0-64.0°C), writable
    )
    dhw_user_start_temp: float | None = (
        None  # Active user start temp, idx 498 (20.0-79.0°C)
    )
    # Room setpoint each circuit runs on (set by its room thermostat or by HA),
    # keyed by circuit number. Only circuits in ROOM_SETPOINT_CIRCUITS.
    room_setpoint_active: dict[int, float | None] = field(default_factory=dict)
    # Mixed circuits (C2-C4): "Acknowledge room sensor" installer setting from
    # MV_T5_ACKNOWLEDGED_BITMASK, and diagnostic values keyed by circuit and
    # mixed_circuit.VALUE_* (only those an enabled entity asks for) (#22).
    room_sensor_acknowledged: dict[int, bool | None] = field(default_factory=dict)
    mixed_circuit_values: dict[int, dict[str, float | None]] = field(
        default_factory=dict
    )
    # Raw RTU800B_SYSTEM_STATUS: 4 = unconfirmed alarm pending, 1 = none
    # (3 and 0 are short steps while alarms are confirmed). See alarm_status.py.
    system_status: int | None = None
    parameter_results: dict[str, dict[str, Any]] = field(default_factory=dict)


class BuderusCoordinator(DataUpdateCoordinator[BuderusData]):
    """Coordinator for fetching data from Buderus WPS heat pump."""

    def __init__(
        self,
        hass: HomeAssistant,
        port: str,
        scan_interval: int,
        parameter_allowlist: list[str] | None = None,
        entry_id: str | None = None,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )
        self.port = port
        # Config entry this coordinator belongs to; None for legacy YAML setup.
        self.entry_id = entry_id
        self._adapter: Any = None
        self._client: Any = None
        self._registry: Any = None
        self._monitor: Any = None
        self._api: Any = None
        self.energy_blocking: Any = None
        self._lock = asyncio.Lock()
        self._connected = False
        self._parameter_allowlist = [
            item for item in (parameter_allowlist or []) if str(item).strip()
        ]
        # Exponential backoff for reconnection
        self._backoff_delay = BACKOFF_INITIAL
        self._reconnect_task: asyncio.Task[None] | None = None
        # Stall watchdog (issue #10)
        self._watchdog_task: asyncio.Task[None] | None = None
        self._consecutive_update_timeouts: int = 0
        self._watchdog_reference_time: float = time.time()
        # Last-known-good data caching for graceful degradation
        # Cache is retained indefinitely - stale data preferred over "Unknown"
        self._last_known_good_data: BuderusData | None = None
        self._last_successful_update: float | None = None  # Timestamp
        self._consecutive_failures: int = 0
        # Removed _stale_data_threshold - cache never expires per FR-011
        self._manually_disconnected: bool = (
            False  # Track intentional disconnect for CLI access
        )
        # Set by async_refresh_element_list: next connect re-downloads the list.
        self._force_element_refresh: bool = False
        # DHW boost fallback: used when XDHW_TIME writes don't take on the device.
        self._dhw_boost_end_time: float | None = None
        self._dhw_boost_original_program_mode: int | None = None
        self._dhw_boost_task: asyncio.Task[None] | None = None
        # Room setpoint writes impersonate the room thermostat; cap how often.
        from .buderus_wps.room_thermostat import WriteRateLimiter

        self._room_setpoint_limiter = WriteRateLimiter()
        self._room_sensor_ack_limiter = WriteRateLimiter()
        # (circuit, value key) pairs an enabled entity wants read (#22).
        self._wanted_mixed_values: set[tuple[int, str]] = set()
        # New-alarm detection (issue #25). Lives here, not in an entity, so it
        # keeps working when the user disables the alarm entities. The state
        # is persisted so an alarm raised during a restart is still reported.
        self._alarm_tracker = AlarmTracker()
        self._system_status_read_failures = 0
        self._alarm_store: Store[dict[str, Any]] = Store(
            hass,
            ALARM_STORAGE_VERSION,
            f"{ALARM_STORAGE_KEY_PREFIX}.{entry_id or 'yaml'}",
        )

    @property
    def parameter_allowlist(self) -> list[str]:
        """Return configured parameter allowlist entries."""
        return list(self._parameter_allowlist)

    @property
    def last_alarm(self) -> datetime | None:
        """When the last new alarm was detected (survives restarts)."""
        return self._alarm_tracker.last_alarm

    async def _async_load_alarm_state(self) -> None:
        """Restore the alarm state remembered from before a restart.

        Never raises: without usable stored state the integration behaves as
        on a fresh install (an alarm that is already pending is not reported).
        """
        try:
            stored = await self._alarm_store.async_load()
        except Exception as err:
            _LOGGER.warning(
                "Could not load stored alarm state, starting without it: %s", err
            )
            stored = None
        self._alarm_tracker = AlarmTracker.from_dict(stored)

    def _handle_system_status(self, status: int | None) -> None:
        """Detect a new alarm from a fresh status reading (event loop only).

        Fires EVENT_ALARM on the step from "not pending" to "pending" and
        schedules a save when the remembered state changed. Never raises: a
        problem here must not cost the update cycle.

        Nothing is processed until Home Assistant is running. The first
        reading after a restart is taken during startup, before automations
        have attached their triggers; an event fired then would reach nobody
        and the alarm would count as reported. The reading is picked up by the
        first cycle after startup instead. The same holds while HA is
        stopping: the alarm is then reported after the next start.
        """
        if self.hass.state is not CoreState.running:
            return
        try:
            before = self._alarm_tracker.as_dict()
            new_alarm = self._alarm_tracker.update(status, datetime.now(timezone.utc))
            if new_alarm is not None:
                _LOGGER.warning(
                    "Heat pump reports a new unconfirmed alarm "
                    "(system status %s, previous %s%s)",
                    new_alarm.status,
                    new_alarm.previous_status,
                    ", detected after restart" if new_alarm.after_restart else "",
                )
                self.hass.bus.async_fire(
                    EVENT_ALARM,
                    {
                        "entry_id": self.entry_id,
                        "status": new_alarm.status,
                        "previous_status": new_alarm.previous_status,
                        "after_restart": new_alarm.after_restart,
                    },
                )
            if self._alarm_tracker.as_dict() != before:
                self._alarm_store.async_delay_save(self._alarm_tracker.as_dict, 1.0)
        except Exception as err:
            _LOGGER.warning("Alarm state handling failed: %s", err)

    async def async_setup(self) -> bool:
        """Set up the connection to the heat pump."""
        await self._async_load_alarm_state()
        try:
            await self.hass.async_add_executor_job(self._sync_connect)
            self._connected = True
            self._start_watchdog()
            return True
        except Exception as err:
            _LOGGER.error("Failed to connect to heat pump: %s", err)
            return False

    async def async_shutdown(self) -> None:
        """Shut down the connection."""
        # Cancel any pending reconnection
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
            self._reconnect_task = None
        if self._watchdog_task is not None:
            self._watchdog_task.cancel()
            self._watchdog_task = None
        if self._dhw_boost_task is not None:
            self._dhw_boost_task.cancel()
            self._dhw_boost_task = None
        if self._connected:
            await self.hass.async_add_executor_job(self._sync_disconnect)
            self._connected = False

    async def async_manual_disconnect(self) -> None:
        """Manually disconnect USB for CLI tool usage.

        Sets manual disconnect flag to prevent automatic reconnection.
        This allows the CLI tool to access the USB port.
        """
        self._manually_disconnected = True

        # Cancel any pending auto-reconnection
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
            self._reconnect_task = None

        # Disconnect if currently connected
        if self._connected:
            await self.hass.async_add_executor_job(self._sync_disconnect)
            self._connected = False

        _LOGGER.info("Manual disconnect: USB port released for CLI access")

    async def async_manual_connect(self) -> None:
        """Manually reconnect USB after CLI tool usage.

        Clears manual disconnect flag and initiates connection.

        Raises:
            DeviceNotFoundError: If USB device not available (port in use by CLI)
            DevicePermissionError: If user lacks USB device permissions
            DeviceInitializationError: If device fails to initialize
        """
        self._manually_disconnected = False
        self._backoff_delay = BACKOFF_INITIAL  # Reset backoff on manual connect

        # Attempt immediate connection (bypass backoff)
        await self.hass.async_add_executor_job(self._sync_connect)
        self._connected = True
        self._start_watchdog()

        _LOGGER.info("Manual connect: USB port reconnected")

        # Trigger data refresh to update entities immediately
        await self.async_request_refresh()

    async def async_refresh_element_list(self) -> None:
        """Reconnect with a full element-list download.

        Normally the cached list is kept while the pump reports the same size.
        Use this after a pump firmware update. The download can trip the
        underfloor temperature limiter alarm on the mixing modules (issue #24).
        """
        self._force_element_refresh = True
        await self.async_manual_disconnect()
        await self.async_manual_connect()

    async def _handle_connection_failure(self) -> None:
        """Schedule reconnection with exponential backoff."""
        if self._reconnect_task is not None:
            return  # Already reconnecting

        self._reconnect_task = self.hass.async_create_background_task(
            self._reconnect_with_backoff(),
            "buderus_wps_reconnect",
        )

    def _classify_error(self, error: Exception) -> str:
        """Classify error as persistent, transient, or partial.

        Args:
            error: Exception that occurred during data fetch

        Returns:
            "persistent": Requires reconnection (device lost, multiple failures)
            "transient": Temporary issue, can use stale data
            "partial": Some data available, some failed (unused currently)
        """
        # Import exception types from buderus_wps to avoid module-level conflicts
        # with Python's built-in ConnectionError and TimeoutError
        try:
            from .buderus_wps.exceptions import (
                DeviceCommunicationError,
                DeviceDisconnectedError,
                DeviceNotFoundError,
                DevicePermissionError,
                ReadTimeoutError,
            )
            from .buderus_wps.exceptions import (
                TimeoutError as BuderusTimeoutError,
            )
        except ImportError:
            # If exceptions module not available, use conservative classification
            _LOGGER.debug(
                "Could not import buderus_wps.exceptions, using conservative error classification"
            )
            # Check consecutive failures - trigger reconnection after 3 failures
            if self._consecutive_failures >= 3:
                return "persistent"
            return "transient"

        # Persistent connection errors - device is gone or inaccessible
        if isinstance(
            error, (DeviceNotFoundError, DeviceDisconnectedError, DevicePermissionError)
        ):
            return "persistent"

        # Check if we've had multiple consecutive failures - likely persistent issue
        # Trigger reconnection after 3 failures (stale data still returned)
        if self._consecutive_failures >= 3:
            return "persistent"

        # Timeout errors are usually transient (CAN bus congestion, temporary USB glitch)
        if isinstance(error, (BuderusTimeoutError, ReadTimeoutError)):
            return "transient"

        # Communication errors might be transient (USB glitch) or persistent (disconnected)
        # Use consecutive failure count to decide
        if isinstance(error, DeviceCommunicationError):
            if self._consecutive_failures >= 2:
                return "persistent"
            return "transient"

        # OSError/IOError often indicate hardware issues
        if isinstance(error, (OSError, IOError)):
            # Serial port errors might be transient (USB glitch) or persistent
            # Use consecutive failure count to decide
            if self._consecutive_failures >= 2:
                return "persistent"
            return "transient"

        # Default: treat as transient on first occurrence, persistent after 3 failures
        # (triggers reconnection while still returning stale data)
        if self._consecutive_failures < 3:
            return "transient"
        return "persistent"

    async def _reconnect_with_backoff(self) -> None:
        """Attempt reconnection with exponential backoff."""
        while not self._connected:
            # CRITICAL: Don't auto-reconnect if manually disconnected
            if self._manually_disconnected:
                _LOGGER.debug("Skipping auto-reconnect - manual disconnect active")
                self._reconnect_task = None
                return  # Exit loop immediately

            _LOGGER.info(
                "Attempting reconnection to heat pump in %d seconds",
                self._backoff_delay,
            )
            await asyncio.sleep(self._backoff_delay)

            try:
                await self.hass.async_add_executor_job(self._sync_connect)
                self._connected = True
                self._backoff_delay = BACKOFF_INITIAL  # Reset on success
                _LOGGER.info("Successfully reconnected to heat pump")
                # Trigger a data refresh
                await self.async_request_refresh()
            except Exception as err:
                _LOGGER.warning("Reconnection failed: %s", err)
                # Double the delay, but cap at max
                self._backoff_delay = min(self._backoff_delay * 2, BACKOFF_MAX)

        self._reconnect_task = None

    def _start_watchdog(self) -> None:
        """Start the stall watchdog if it is not already running."""
        # Cold-start reference: lets the stall check fire even when the very
        # first poll wedges and _last_successful_update never gets set.
        self._watchdog_reference_time = time.time()
        if self._watchdog_task is None:
            self._watchdog_task = self.hass.async_create_background_task(
                self._watchdog_loop(),
                "buderus_wps_watchdog",
            )

    async def _watchdog_loop(self) -> None:
        """Force a connection rebuild when updates stall for too long.

        Safety net for hangs the per-cycle timeout cannot classify on its
        own: if no update has succeeded for WATCHDOG_STALL_MULTIPLIER scan
        intervals while we still believe we are connected, the serial layer
        is assumed wedged and the connection is torn down and rebuilt.
        The loop must outlive its own failures: an exception escaping the
        body would silently end the stall protection for good.
        """
        while True:
            update_interval = getattr(self, "update_interval", None)
            interval = update_interval.total_seconds() if update_interval else 60.0
            await asyncio.sleep(interval)

            try:
                if self._manually_disconnected or not self._connected:
                    continue

                last_alive = (
                    self._last_successful_update or self._watchdog_reference_time
                )
                age = time.time() - last_alive
                if age > WATCHDOG_STALL_MULTIPLIER * interval:
                    _LOGGER.warning(
                        "Watchdog: no successful update for %.0fs "
                        "(threshold %.0fs) - forcing connection rebuild",
                        age,
                        WATCHDOG_STALL_MULTIPLIER * interval,
                    )
                    await self._async_force_reconnect()
            except Exception:
                _LOGGER.exception("Watchdog check failed; will retry next interval")

    async def _async_force_reconnect(self) -> None:
        """Tear down a possibly-wedged connection and rebuild it.

        Replaces the coordinator lock outright so a stuck holder (a hung
        executor thread) cannot leak into the new session, force-closes the
        serial port (which makes blocked pyserial I/O in that thread error
        out), and schedules the normal reconnect-with-backoff loop.
        """
        self._connected = False
        self._consecutive_update_timeouts = 0
        # Fresh stall budget for the rebuilt session so the watchdog does not
        # re-trigger every interval while reconnection is still in progress.
        self._watchdog_reference_time = time.time()
        self._lock = asyncio.Lock()
        try:
            await asyncio.wait_for(
                self.hass.async_add_executor_job(self._sync_disconnect),
                timeout=EXECUTOR_JOB_TIMEOUT,
            )
        except Exception as err:
            _LOGGER.warning(
                "Forced disconnect failed (continuing with reconnect): %s", err
            )
        await self._handle_connection_failure()

    def _sync_connect(self) -> None:
        """Synchronous connection setup (runs in executor)."""
        # Import bundled library using relative imports
        from .buderus_wps import (
            BroadcastMonitor,
            EnergyBlockingControl,
            HeatPump,
            HeatPumpClient,
            USBtinAdapter,
        )
        from .buderus_wps.element_discovery import ElementDiscovery
        from .buderus_wps.menu_api import MenuAPI

        _LOGGER.debug("Connecting to heat pump at %s", self.port)

        self._adapter = USBtinAdapter(self.port)
        self._adapter.connect()

        # Create registry with static defaults first
        self._registry = HeatPump()

        # Run element discovery to get actual device indices
        # This is critical because firmware versions may have different idx values
        # for the same parameter names (e.g., XDHW_TIME is idx=2475 in the FHEM
        # table but idx=2480 on the device and in parameter_data.py)
        #
        # IMPORTANT: Cache is stored in /config/ which persists across HA restarts.
        # On fresh install, discovery MUST succeed - we fail-fast rather than
        # silently use static defaults which produce wrong readings.
        from .buderus_wps.exceptions import DiscoveryRequiredError

        cache_path = "/config/buderus_wps_elements.json"
        _LOGGER.info("Element discovery cache path: %s", cache_path)

        try:
            discovery = ElementDiscovery(self._adapter)
            # Use the cache for as long as the pump reports the same element-list
            # size (one RTR frame). A full download disturbs the mixing modules
            # ("Tripped underfloor temperature limiter", issue #24), so it only
            # runs on a size change, an incomplete or missing cache, or an
            # explicit refresh (refresh_element_list service).
            # On discovery failure:
            #   - With valid cache: falls back to cached data
            #   - Without cache (fresh install): raises DiscoveryRequiredError
            force_refresh = self._force_element_refresh
            discovered = discovery.discover_with_cache(
                cache_path=cache_path,
                refresh=force_refresh,
                max_cache_age=None,  # No age limit: the size check decides
                verify_size=True,
                timeout=30.0,
                max_retries=3,  # Retry incomplete discovery up to 3 times
                min_completion_ratio=0.95,  # Require 95% of reported elements
            )
            self._force_element_refresh = False
            if discovered:
                updated = self._registry.update_from_discovery(discovered)
                _LOGGER.info(
                    "Element discovery: %d elements, %d indices updated",
                    len(discovered),
                    updated,
                )
                # Log key parameters for debugging
                for name in [
                    "XDHW_STOP_TEMP",
                    "XDHW_TIME",
                    "GT3_TEMP",
                    "GT8_TEMP",
                    "GT9_TEMP",
                    "GT10_TEMP",
                    "GT11_TEMP",
                ]:
                    param = self._registry.get_parameter(name)
                    if param:
                        _LOGGER.info(
                            "%s: idx=%d, CAN ID=0x%08X",
                            name,
                            param.idx,
                            0x04003FE0 | (param.idx << 14),
                        )
        except DiscoveryRequiredError as err:
            # Fail-fast on fresh install - cannot proceed without discovery
            _LOGGER.error(
                "Discovery required but failed: %s. "
                "Ensure CAN adapter is connected and heat pump is powered on.",
                err.reason,
            )
            raise
        except Exception as err:
            _LOGGER.warning(
                "Element discovery error (non-fatal if cache exists): %s",
                err,
            )

        self._client = HeatPumpClient(self._adapter, self._registry)
        self._monitor = BroadcastMonitor(self._adapter)
        self._api = MenuAPI(self._client)
        self.energy_blocking = EnergyBlockingControl(self._client)

        _LOGGER.info("Successfully connected to heat pump at %s", self.port)

    def _sync_disconnect(self) -> None:
        """Synchronous disconnect (runs in executor)."""
        if self._adapter:
            try:
                self._adapter.disconnect()
            except Exception as err:
                _LOGGER.warning("Error disconnecting from heat pump: %s", err)
            self._adapter = None
            self._client = None
            self._monitor = None
            self._api = None
            self.energy_blocking = None

    def _coerce_parameter_key(self, key: str | int) -> str | int:
        if isinstance(key, int):
            return key
        value = str(key).strip()
        if value.isdigit():
            return int(value)
        return value

    def _normalize_parameter_result(self, result: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(result)
        raw = normalized.get("raw")
        if isinstance(raw, (bytes, bytearray)):
            normalized["raw"] = raw.hex()
        return normalized

    async def async_read_parameter(
        self,
        name_or_idx: str | int,
        *,
        expected_dlc: int | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Read any parameter via RTR using the active client."""
        async with self._lock:
            if not self._connected or self._client is None:
                raise HomeAssistantError("Not connected to heat pump")
            return await self.hass.async_add_executor_job(
                self._sync_read_parameter, name_or_idx, expected_dlc, timeout
            )

    def _sync_read_parameter(
        self,
        name_or_idx: str | int,
        expected_dlc: int | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Synchronous parameter read helper."""
        if self._client is None:
            raise HomeAssistantError("Heat pump client not available")
        coerced = self._coerce_parameter_key(name_or_idx)
        if expected_dlc is not None:
            result = self._client.read_parameter_with_validation(
                coerced, expected_dlc=expected_dlc, timeout=timeout
            )
        else:
            result = self._client.read_parameter(coerced, timeout=timeout)
        return self._normalize_parameter_result(result)

    async def async_list_parameters(
        self,
        *,
        name_contains: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return registry parameters for discovery and allowlist usage."""
        return await self.hass.async_add_executor_job(
            self._sync_list_parameters, name_contains, limit
        )

    def _sync_list_parameters(
        self, name_contains: str | None, limit: int | None
    ) -> list[dict[str, Any]]:
        if self._registry is None:
            raise HomeAssistantError("Parameter registry not available")

        needle = name_contains.upper() if name_contains else None
        results: list[dict[str, Any]] = []
        for param in self._registry.parameters:
            if needle and needle not in param.text.upper():
                continue
            results.append(
                {
                    "name": param.text,
                    "idx": param.idx,
                    "extid": param.extid,
                    "format": param.format,
                    "min": param.min,
                    "max": param.max,
                    "read": param.read,
                }
            )
            if limit is not None and len(results) >= limit:
                break
        return results

    async def _async_update_data(self) -> BuderusData:
        """Fetch data from the heat pump with a hard per-cycle timeout.

        A wedged cycle (hung serial I/O in the executor, or a stuck lock
        holder) surfaces as TimeoutError instead of blocking the update loop
        forever (issue #10). Repeated timeouts force a full connection
        teardown/rebuild, including a fresh lock object.
        """
        try:
            # asyncio.wait_for, not asyncio.timeout: the library supports
            # Python 3.9+ and asyncio.timeout only exists on 3.11+.
            data = await asyncio.wait_for(
                self._async_update_data_inner(), timeout=UPDATE_CYCLE_TIMEOUT
            )
            self._consecutive_update_timeouts = 0
            return data
        except asyncio.TimeoutError as err:
            self._consecutive_failures += 1
            self._consecutive_update_timeouts += 1
            _LOGGER.error(
                "Update cycle exceeded %.0fs (timeout %d/%d before forced reconnect)",
                UPDATE_CYCLE_TIMEOUT,
                self._consecutive_update_timeouts,
                UPDATE_TIMEOUTS_BEFORE_RESET,
            )
            if self._consecutive_update_timeouts >= UPDATE_TIMEOUTS_BEFORE_RESET:
                await self._async_force_reconnect()
            if self._last_known_good_data is not None:
                return self._last_known_good_data
            raise UpdateFailed(
                f"Update cycle timed out after {UPDATE_CYCLE_TIMEOUT:.0f}s"
            ) from err

    async def _async_update_data_inner(self) -> BuderusData:
        """Fetch data from the heat pump with graceful degradation.

        Per FR-011: Always return cached data when available (indefinite retention).
        Only raise UpdateFailed if no cache exists yet.
        """
        async with self._lock:
            if not self._connected:
                # Always return cached data if available (no threshold check)
                if self._last_known_good_data is not None:
                    _LOGGER.warning(
                        "Not connected, returning stale data (age: %.1fs, failures: %d)",
                        (
                            time.time() - self._last_successful_update
                            if self._last_successful_update
                            else 0
                        ),
                        self._consecutive_failures,
                    )
                    return self._last_known_good_data

                # No cache exists yet, trigger reconnection and fail
                await self._handle_connection_failure()
                raise UpdateFailed("Not connected to heat pump (no cached data)")

            try:
                # Attempt to fetch fresh data
                self._wanted_mixed_values = self._collect_wanted_mixed_values()
                fresh_data: BuderusData = await self.hass.async_add_executor_job(
                    self._sync_fetch_data
                )

                # Success! Update cache and reset failure counter
                self._last_known_good_data = fresh_data
                self._handle_system_status(fresh_data.system_status)
                self._last_successful_update = time.time()
                self._consecutive_failures = 0

                return fresh_data

            except Exception as err:
                self._consecutive_failures += 1

                # Classify the error
                error_type = self._classify_error(err)

                if error_type == "persistent":
                    # Persistent connection loss - mark disconnected and reconnect
                    _LOGGER.error(
                        "Persistent connection error (failure %d): %s",
                        self._consecutive_failures,
                        err,
                    )
                    self._connected = False
                    await self._handle_connection_failure()

                    # Always return stale data if available (no threshold)
                    if self._last_known_good_data is not None:
                        _LOGGER.warning(
                            "Returning stale data during reconnection (age: %.1fs)",
                            (
                                time.time() - self._last_successful_update
                                if self._last_successful_update
                                else 0
                            ),
                        )
                        return self._last_known_good_data
                    raise UpdateFailed(f"Persistent error: {err}") from err

                elif error_type == "transient":
                    # Transient error - always return stale data if available
                    _LOGGER.warning(
                        "Transient error during update (failure %d): %s",
                        self._consecutive_failures,
                        err,
                    )

                    if self._last_known_good_data is not None:
                        _LOGGER.info(
                            "Returning stale data (age: %.1fs)",
                            (
                                time.time() - self._last_successful_update
                                if self._last_successful_update
                                else 0
                            ),
                        )
                        return self._last_known_good_data

                    # No stale data available - this is a genuine failure
                    raise UpdateFailed(
                        f"Transient error with no cached data: {err}"
                    ) from err

                else:  # "partial"
                    # Partial failure - already handled in _sync_fetch_data
                    # Always return cached data if available
                    _LOGGER.warning(
                        "Unexpected partial failure classification: %s", err
                    )
                    if self._last_known_good_data is not None:
                        return self._last_known_good_data
                    raise UpdateFailed(f"Error fetching data: {err}") from err

    def _sync_fetch_data(self) -> BuderusData:
        """Synchronous data fetch (runs in executor) with partial success handling."""
        from .buderus_wps.config import get_default_sensor_map

        # Start with empty/None data
        temperatures: dict[str, float | None] = {
            SENSOR_OUTDOOR: None,
            SENSOR_SUPPLY: None,
            SENSOR_RETURN: None,
            SENSOR_DHW: None,
            SENSOR_BRINE_IN: None,
            SENSOR_BRINE_OUT: None,
            SENSOR_ROOM_C1: None,
            SENSOR_ROOM_C2: None,
            SENSOR_ROOM_C3: None,
            SENSOR_ROOM_C4: None,
        }

        # Pre-fill with last known good data to prevent "Unknown" flapping
        # if a specific sensor broadcast is missed in this cycle
        if self._last_known_good_data is not None:
            for key, value in self._last_known_good_data.temperatures.items():
                if value is not None:
                    temperatures[key] = value

        # Try to collect broadcast data
        broadcast_success = False
        try:
            sensor_map = get_default_sensor_map()
            cache = self._monitor.collect(duration=5.0)

            # DEBUG: Log ALL temperature readings to help diagnose DHW temp issue
            _LOGGER.debug("=== ALL BROADCAST TEMPERATURES (20-70°C range) ===")
            for reading in cache.readings.values():
                if reading.is_temperature and 20.0 <= reading.temperature <= 70.0:
                    _LOGGER.debug(
                        f"  Base=0x{reading.base:04X}, Idx={reading.idx:3d}, "
                        f"Temp={reading.temperature:5.1f}°C"
                    )

            # Extract temperatures from cache
            for (base, idx), sensor_name in sensor_map.items():
                reading = cache.get_by_idx_and_base(idx, base)
                if reading is not None and not reading.is_temperature:
                    # Wrong length or out of range: not a temperature payload.
                    # Keep the previous value instead of publishing it (#17).
                    _LOGGER.debug(
                        "Ignoring non-temperature broadcast for '%s': "
                        "can_id=0x%08X dlc=%d raw=%s",
                        sensor_name,
                        reading.can_id,
                        reading.dlc,
                        reading.raw_data.hex(),
                    )
                    continue
                if reading is not None and sensor_name in temperatures:
                    temperatures[sensor_name] = reading.temperature
                    _LOGGER.debug(
                        f"Mapped sensor '{sensor_name}': {reading.temperature:.1f}°C "
                        f"from base=0x{base:04X}, idx={idx}"
                    )

            broadcast_success = True
        except Exception as err:
            _LOGGER.warning(
                "Broadcast collection failed, using stale temperature data: %s", err
            )
            # If we have stale data, use those temperatures
            if self._last_known_good_data is not None:
                temperatures = self._last_known_good_data.temperatures.copy()

        parameter_results: dict[str, dict[str, Any]] = {}
        if self._parameter_allowlist:
            for key in self._parameter_allowlist:
                name_or_idx = self._coerce_parameter_key(key)
                try:
                    result = self._sync_read_parameter(name_or_idx)
                    parameter_results[key] = result
                except Exception as err:
                    fallback = None
                    if self._last_known_good_data is not None:
                        fallback = self._last_known_good_data.parameter_results.get(key)
                    if fallback is not None:
                        parameter_results[key] = fallback
                    else:
                        parameter_results[key] = {
                            "name": str(key),
                            "decoded": None,
                            "error": str(err),
                        }

        def _read_rtr_temperature(
            name: str,
            sensor_key: str,
            label: str,
            *,
            error_level: int = logging.DEBUG,
            dead_level: int = logging.DEBUG,
            invalid_dlc_level: int = logging.DEBUG,
        ) -> None:
            try:
                result = self._client.read_parameter_with_validation(
                    name, expected_dlc=2
                )
                error = result.get("error")
                decoded = result.get("decoded")

                if error == "invalid_dlc":
                    _LOGGER.log(
                        invalid_dlc_level,
                        "%s not available on this heat pump model (wrong data length)",
                        name,
                    )
                    return

                if decoded is None:
                    _LOGGER.log(
                        dead_level,
                        "%s sensor is DEAD (disconnected or faulty)",
                        name,
                    )
                    return

                try:
                    temperature = float(decoded)
                except (TypeError, ValueError):
                    _LOGGER.log(
                        error_level,
                        "%s returned non-numeric value: %s",
                        name,
                        decoded,
                    )
                    return

                temperatures[sensor_key] = temperature
                _LOGGER.debug("%s (%s) via RTR: %.1f°C", name, label, temperature)
            except Exception as err:
                param = self._registry.get_parameter(name)
                idx = param.idx if param else "unknown"
                _LOGGER.log(
                    error_level,
                    "RTR FAILED for %s (idx=%s): %s",
                    name,
                    idx,
                    err,
                )
                # Keep any broadcast or stale value that may exist

        # Get GT3_TEMP (DHW temperature) via RTR (best-effort)
        # PROTOCOL: GT3_TEMP must be read via RTR, NOT broadcast.
        # The broadcast mapping in config.py is incorrect - broadcasts don't contain GT3.
        # Element discovery finds the correct idx (682 on tested heat pump, varies by model).
        # The raw sensor value is returned; display may show +4K adjustment (GT3_KORRIGERING).
        # Verified 2026-01-02: idx=682 returns correct DHW temperature via RTR.
        _read_rtr_temperature(
            "GT3_TEMP",
            SENSOR_DHW,
            "DHW",
            error_level=logging.WARNING,
            dead_level=logging.WARNING,
            invalid_dlc_level=logging.WARNING,
        )

        # Get GT8_TEMP (Heat transfer fluid OUT / supply) via RTR (best-effort)
        # Broadcast values can be offset on some models; RTR provides the menu value.
        _read_rtr_temperature("GT8_TEMP", SENSOR_SUPPLY, "Supply")

        # Get GT9_TEMP (Heat transfer fluid IN / return) via RTR (best-effort)
        # Broadcast values can be offset on some models; RTR provides the menu value.
        _read_rtr_temperature("GT9_TEMP", SENSOR_RETURN, "Return")

        # Get GT10_TEMP (Brine/collector inlet) via RTR (best-effort)
        # PROTOCOL: GT10_TEMP is the collector circuit inlet temperature (brine in)
        # Uses discovered idx (varies by firmware, ~638 in FHEM reference)
        # NOTE: Not all heat pump models have this sensor
        _read_rtr_temperature(
            "GT10_TEMP",
            SENSOR_BRINE_IN,
            "Brine In",
            invalid_dlc_level=logging.INFO,
        )

        # Get GT11_TEMP (Brine/collector outlet) via RTR (best-effort)
        # PROTOCOL: GT11_TEMP is the collector circuit outlet temperature (brine out)
        # Uses discovered idx (varies by firmware, ~652 in FHEM reference)
        # NOTE: Not all heat pump models have this sensor
        _read_rtr_temperature(
            "GT11_TEMP",
            SENSOR_BRINE_OUT,
            "Brine Out",
            invalid_dlc_level=logging.INFO,
        )

        # Get compressor status via RTR request (best-effort with retry)
        # PROTOCOL: COMPRESSOR_STATE > 0 indicates compressor running (primary)
        # COMPRESSOR_REAL_FREQUENCY is kept as a secondary debug signal.
        compressor_running = False
        compressor_state: int | None = None
        compressor_frequency: int | None = None
        state_read = False

        def _parse_int(value: Any) -> int:
            if isinstance(value, str) and ":" in value:
                value = value.split(":")[0]
            return int(value or 0)

        for attempt in range(3):
            try:
                state_result = self._client.read_parameter("COMPRESSOR_STATE")
                compressor_state = _parse_int(state_result.get("decoded", 0))
                compressor_running = compressor_state > 0
                state_read = True
                _LOGGER.debug(
                    "Compressor state: %d (running=%s)",
                    compressor_state,
                    compressor_running,
                )
                break  # Success - exit retry loop
            except Exception as err:
                if attempt < 2:
                    _LOGGER.debug(
                        "RTR attempt %d/3 for COMPRESSOR_STATE failed: %s",
                        attempt + 1,
                        err,
                    )
                    time.sleep(0.3)  # Brief delay before retry
                else:
                    _LOGGER.warning(
                        "RTR FAILED for COMPRESSOR_STATE after 3 attempts: %s", err
                    )
                    if self._last_known_good_data is not None:
                        compressor_running = (
                            self._last_known_good_data.compressor_running
                        )
                        compressor_state = self._last_known_good_data.compressor_state

        try:
            result = self._client.read_parameter("COMPRESSOR_REAL_FREQUENCY")
            compressor_frequency = _parse_int(result.get("decoded", 0))
            _LOGGER.debug(
                "Compressor frequency: %d Hz (state_running=%s)",
                compressor_frequency,
                compressor_running,
            )
            if not state_read and compressor_frequency > 0:
                compressor_running = True
        except Exception as err:
            _LOGGER.debug("RTR FAILED for COMPRESSOR_REAL_FREQUENCY: %s", err)
            if not state_read and self._last_known_good_data is not None:
                compressor_running = self._last_known_good_data.compressor_running
                compressor_frequency = self._last_known_good_data.compressor_frequency

        # Get energy blocking status (best-effort)
        energy_blocked = False
        try:
            result = self._client.read_parameter("ADDITIONAL_BLOCKED")
            energy_blocked = int(result.get("decoded", 0)) > 0
        except Exception as err:
            _LOGGER.warning("RTR FAILED for ADDITIONAL_BLOCKED: %s", err)
            if self._last_known_good_data is not None:
                energy_blocked = self._last_known_good_data.energy_blocked

        # Get DHW extra duration (best-effort)
        dhw_extra_duration = 0
        if self._dhw_boost_end_time is not None:
            remaining_seconds = self._dhw_boost_end_time - time.time()
            if remaining_seconds > 0:
                # Round up to whole hours for a stable UI value.
                dhw_extra_duration = int((remaining_seconds + 3599) // 3600)
        else:
            try:
                dhw_extra_duration = self._api.hot_water.extra_duration
            except Exception as err:
                _LOGGER.warning("RTR FAILED for DHW_EXTRA_DURATION: %s", err)
                if self._last_known_good_data is not None:
                    dhw_extra_duration = self._last_known_good_data.dhw_extra_duration

        # Get heating season mode (best-effort)
        # PROTOCOL: dp2 format returns strings like "1:Always_On" - parse int prefix
        heating_season_mode: int | None = None
        try:
            result = self._client.read_parameter_with_validation(
                "HEATING_SEASON_MODE", expected_dlc=1
            )
            decoded = result.get("decoded")

            if decoded is None:
                # Read failed or invalid DLC
                raise ValueError(f"Invalid read: {result.get('error')}")

            if isinstance(decoded, str) and ":" in decoded:
                heating_season_mode = int(decoded.split(":")[0])
            else:
                heating_season_mode = int(decoded)
        except Exception as err:
            _LOGGER.warning("RTR FAILED for HEATING_SEASON_MODE: %s", err)
            if self._last_known_good_data is not None:
                heating_season_mode = self._last_known_good_data.heating_season_mode

        # Get DHW program mode (best-effort)
        # PROTOCOL: dp2 format returns strings like "1:Always_On" - parse int prefix
        dhw_program_mode: int | None = None
        try:
            result = self._client.read_parameter_with_validation(
                "DHW_PROGRAM_MODE", expected_dlc=1
            )
            decoded = result.get("decoded")

            if decoded is None:
                # Read failed or invalid DLC
                raise ValueError(f"Invalid read: {result.get('error')}")

            if isinstance(decoded, str) and ":" in decoded:
                dhw_program_mode = int(decoded.split(":")[0])
            else:
                dhw_program_mode = int(decoded)
        except Exception as err:
            _LOGGER.warning("RTR FAILED for DHW_PROGRAM_MODE: %s", err)
            if self._last_known_good_data is not None:
                dhw_program_mode = self._last_known_good_data.dhw_program_mode

        # Get DHW time program (best-effort)
        # PROTOCOL: dp1 format returns strings like "0:Always_On" - parse int prefix
        # Values: 0=Always_On (Comfort temps always), 1=Program_1, 2=Program_2
        dhw_timeprogram: int | None = None
        try:
            result = self._client.read_parameter_with_validation(
                "DHW_TIMEPROGRAM", expected_dlc=1
            )
            decoded = result.get("decoded")

            if decoded is None:
                raise ValueError(f"Invalid read: {result.get('error')}")

            if isinstance(decoded, str) and ":" in decoded:
                dhw_timeprogram = int(decoded.split(":")[0])
            else:
                dhw_timeprogram = int(decoded)
        except Exception as err:
            _LOGGER.warning("RTR FAILED for DHW_TIMEPROGRAM: %s", err)
            if self._last_known_good_data is not None:
                dhw_timeprogram = self._last_known_good_data.dhw_timeprogram

        # Get DHW Comfort/Economy start & stop setpoints (best-effort)
        # PROTOCOL: 'tem' format -> decoded is a float in °C.
        # GT3 start temps (20.0-56.0°C), GT8 stop temps (21.0-64.0°C).
        def _read_tem(name: str, fallback_attr: str) -> float | None:
            try:
                res = self._client.read_parameter(name)
                decoded = res.get("decoded")
                if decoded is None:
                    raise ValueError(f"Invalid read: {res.get('error')}")
                return float(decoded)
            except Exception as err:
                _LOGGER.warning("RTR FAILED for %s: %s", name, err)
                if self._last_known_good_data is not None:
                    return getattr(self._last_known_good_data, fallback_attr, None)
                return None

        dhw_start_temp_comfort = _read_tem(
            "DHW_GT3_START_TEMP_COMFORT", "dhw_start_temp_comfort"
        )
        dhw_start_temp_economy = _read_tem(
            "DHW_GT3_START_TEMP_ECONOMY", "dhw_start_temp_economy"
        )
        dhw_stop_temp_comfort = _read_tem(
            "DHW_GT8_STOP_TEMP_COMFORT", "dhw_stop_temp_comfort"
        )
        dhw_stop_temp_economy = _read_tem(
            "DHW_GT8_STOP_TEMP_ECONOMY", "dhw_stop_temp_economy"
        )

        # Active (non-profile) DHW start/stop registers (issue #13).
        # PROTOCOL: in DHW_PROGRAM_MODE=1 ("Always On") the controller charges
        # against DHW_GT8_STOP_TEMP (idx 444) and ignores the Comfort/Economy
        # profile registers. Idx 444 carries no write bounds in the FHEM
        # reference and is read-only; DHW_GT8_STOP_MAX_TEMP (idx 440) is the
        # writable ceiling that constrains it.
        dhw_gt8_stop_temp = _read_tem("DHW_GT8_STOP_TEMP", "dhw_gt8_stop_temp")
        dhw_gt8_stop_max_temp = _read_tem(
            "DHW_GT8_STOP_MAX_TEMP", "dhw_gt8_stop_max_temp"
        )
        dhw_user_start_temp = _read_tem(
            "DHW_USER_SET_START_TEMP", "dhw_user_start_temp"
        )

        # Get heating curve parallel offset (best-effort)
        # PROTOCOL: Use GLOBAL parameter (idx=804) which is the user-adjustable setting
        # visible in the heat pump menu as "Parallel offset" / "Parallelle verschuiving"
        # The non-GLOBAL version (idx=802) is a different internal parameter
        heating_curve_offset: float | None = None
        try:
            result = self._client.read_parameter("HEATING_CURVE_PARALLEL_OFFSET_GLOBAL")
            decoded = result.get("decoded")
            if decoded is not None:
                heating_curve_offset = float(decoded)
        except Exception as err:
            _LOGGER.warning(
                "RTR FAILED for HEATING_CURVE_PARALLEL_OFFSET_GLOBAL: %s", err
            )
            if self._last_known_good_data is not None:
                heating_curve_offset = self._last_known_good_data.heating_curve_offset

        # Get DHW stop temperature (best-effort)
        # PROTOCOL: XDHW_STOP_TEMP controls when DHW charging stops (50-65°C)
        dhw_stop_temp: float | None = None
        try:
            if self._api is not None:
                dhw_stop_temp = self._api.hot_water.stop_temperature
        except Exception as err:
            _LOGGER.warning("RTR FAILED for XDHW_STOP_TEMP: %s", err)
            if self._last_known_good_data is not None:
                dhw_stop_temp = self._last_known_good_data.dhw_stop_temp

        # Get DHW setpoint temperature (best-effort)
        # PROTOCOL: DHW_CALCULATED_SETPOINT_TEMP is the normal DHW setpoint (40-70°C)
        # Looked up by name: device idx is 386 (FHEM table says 385, see #15)
        dhw_setpoint: float | None = None
        try:
            result = self._client.read_parameter("DHW_CALCULATED_SETPOINT_TEMP")
            raw = result.get("raw")
            decoded = result.get("decoded")
            _LOGGER.debug(
                "DHW_CALCULATED_SETPOINT_TEMP: raw=%s, decoded=%s", raw, decoded
            )
            if decoded is not None:
                dhw_setpoint = float(decoded)
        except Exception as err:
            _LOGGER.warning("RTR FAILED for DHW_CALCULATED_SETPOINT_TEMP: %s", err)
            if self._last_known_good_data is not None:
                dhw_setpoint = self._last_known_good_data.dhw_setpoint

        # Get compressor blocked status (best-effort)
        compressor_blocked: bool | None = None

        # Helper to read binary status safely
        def _get_binary(param_name_or_idx: Any) -> bool:
            try:
                res = self._client.read_parameter_with_validation(
                    param_name_or_idx, expected_dlc=1, timeout=0.5
                )
                return bool(res.get("decoded", 0))
            except Exception:
                return False

        # Get digital status flags
        # Default to False if reading fails (safe fallback)
        # compressor_running = _get_binary("COMPRESSOR_RUNNING") # REMOVED: Unreliable
        # energy_blocked is read by name from ADDITIONAL_BLOCKED above. It used to
        # be overwritten here by _get_binary(247): 247 is the FHEM index, which on
        # the device is COMPRESSOR_ALARM_2 (#15).
        dhw_active = _get_binary("PUMP_DHW_ACTIVE")  # idx 2016
        g1_active = _get_binary("PUMP_G1_CONTINUAL")  # idx 12796, Main/Heating pump

        # Get compressor status via RTR request (best-effort with retry)
        # PROTOCOL: COMPRESSOR_STATE > 0 indicates compressor running (primary)
        # COMPRESSOR_REAL_FREQUENCY is kept as a secondary debug signal.
        compressor_running = False
        compressor_state: int | None = None
        compressor_frequency: int | None = None
        state_read = False

        def _parse_int(value: Any) -> int:
            if isinstance(value, str) and ":" in value:
                value = value.split(":")[0]
            return int(value or 0)

        for attempt in range(3):
            try:
                state_result = self._client.read_parameter("COMPRESSOR_STATE")
                compressor_state = _parse_int(state_result.get("decoded", 0))
                compressor_running = compressor_state > 0
                state_read = True
                _LOGGER.debug(
                    "Compressor state: %d (running=%s)",
                    compressor_state,
                    compressor_running,
                )
                break  # Success - exit retry loop
            except Exception as err:
                if attempt < 2:
                    _LOGGER.debug(
                        "RTR attempt %d/3 for COMPRESSOR_STATE failed: %s",
                        attempt + 1,
                        err,
                    )
                    time.sleep(0.3)  # Brief delay before retry
                else:
                    _LOGGER.warning(
                        "RTR FAILED for COMPRESSOR_STATE after 3 attempts: %s", err
                    )
                    if self._last_known_good_data is not None:
                        compressor_running = (
                            self._last_known_good_data.compressor_running
                        )
                        compressor_state = self._last_known_good_data.compressor_state

        try:
            result = self._client.read_parameter("COMPRESSOR_REAL_FREQUENCY")
            # Handle potential None or string values safely
            val = result.get("decoded", 0)
            if val is None:
                val = 0
            compressor_frequency = _parse_int(val)
            _LOGGER.debug(
                "Compressor frequency: %d Hz (state_running=%s)",
                compressor_frequency,
                compressor_running,
            )
            # If state read failed but we have frequency > 0, assume running
            if not state_read and compressor_frequency > 0:
                compressor_running = True
            # If state read says OFF but frequency > 20Hz, trust frequency?
            # (Maybe not, let's stick to simple logic for now, but freq is a good backup)
        except Exception as err:
            _LOGGER.debug("RTR FAILED for COMPRESSOR_REAL_FREQUENCY: %s", err)
            if not state_read and self._last_known_good_data is not None:
                # distinct from the COMPRESSOR_STATE fallback above
                if compressor_frequency is None:
                    compressor_frequency = (
                        self._last_known_good_data.compressor_frequency
                    )

        # If we failed to read anything fresh related to compressor,
        # checking _last_known_good_data for final fallback is wise,
        # but the above blocks handle it partially.

        # Get compressor blocked status (best-effort)
        try:
            # Use the initialized energy_blocking helper to read status
            # This ensures we use the correct parameter (COMPRESSOR_BLOCKED, by name)
            compressor_blocked = self.energy_blocking._read_compressor_status(
                timeout=2.0
            )
        except Exception as err:
            _LOGGER.warning("Failed to read compressor block status: %s", err)
            if self._last_known_good_data is not None:
                compressor_blocked = self._last_known_good_data.compressor_blocked
            else:
                compressor_blocked = None

        room_setpoint_active = self._sync_read_room_setpoints()
        room_sensor_acknowledged, mixed_circuit_values = (
            self._sync_read_mixed_circuits()
        )
        system_status = self._sync_read_system_status()

        # Build result with mix of fresh and stale data
        result = BuderusData(
            temperatures=temperatures,
            compressor_running=compressor_running,
            compressor_blocked=compressor_blocked,
            energy_blocked=energy_blocked,
            dhw_active=dhw_active,
            g1_active=g1_active,
            dhw_extra_duration=dhw_extra_duration,
            heating_season_mode=heating_season_mode,
            dhw_program_mode=dhw_program_mode,
            heating_curve_offset=heating_curve_offset,
            dhw_stop_temp=dhw_stop_temp,
            dhw_setpoint=dhw_setpoint,
            compressor_state=compressor_state,
            compressor_frequency=compressor_frequency,
            dhw_timeprogram=dhw_timeprogram,
            dhw_start_temp_comfort=dhw_start_temp_comfort,
            dhw_start_temp_economy=dhw_start_temp_economy,
            dhw_stop_temp_comfort=dhw_stop_temp_comfort,
            dhw_stop_temp_economy=dhw_stop_temp_economy,
            dhw_gt8_stop_temp=dhw_gt8_stop_temp,
            dhw_gt8_stop_max_temp=dhw_gt8_stop_max_temp,
            dhw_user_start_temp=dhw_user_start_temp,
            room_setpoint_active=room_setpoint_active,
            room_sensor_acknowledged=room_sensor_acknowledged,
            mixed_circuit_values=mixed_circuit_values,
            system_status=system_status,
            parameter_results=parameter_results,
        )

        # Check if we got at least SOME fresh data
        # If broadcast failed and ALL parameters used stale data, this is a problem
        if not broadcast_success and self._last_known_good_data is not None:
            # Check if result is identical to stale data (nothing was fresh)
            if result == self._last_known_good_data:
                # Complete failure - raise exception to trigger error handling
                raise RuntimeError("All data reads failed, only stale data available")

        return result

    def _sync_read_room_setpoints(self) -> dict[int, float | None]:
        """Read the room setpoint each supported circuit runs on (best-effort).

        PROTOCOL: the pump mirrors the mixing module's active setpoint into
        MV_T5_SETPOINT_ACTUAL_n ('int' format, 0.1 °C). This follows both
        thermostat knob changes and HA writes.
        """
        from .buderus_wps.room_thermostat import (
            ROOM_SETPOINT_CIRCUITS,
            decode_active_setpoint,
        )

        previous = (
            self._last_known_good_data.room_setpoint_active
            if self._last_known_good_data is not None
            else {}
        )
        values: dict[int, float | None] = {}
        for circuit, rc in ROOM_SETPOINT_CIRCUITS.items():
            value: float | None = None
            try:
                res = self._client.read_parameter(rc.pump_active_param)
                value = decode_active_setpoint(res.get("decoded"))
                if value is None:
                    raise ValueError(f"implausible value {res.get('decoded')!r}")
            except Exception as err:
                _LOGGER.warning("RTR FAILED for %s: %s", rc.pump_active_param, err)
                value = previous.get(circuit)
            values[circuit] = value
        return values

    def _collect_wanted_mixed_values(self) -> set[tuple[int, str]]:
        """Return the mixed circuit values enabled entities listen for.

        Diagnostic entities register a ``("mixed_circuit", circuit, key)``
        listener context; disabled entities register none, so their
        parameters are not polled.
        """
        wanted: set[tuple[int, str]] = set()
        try:
            contexts = list(self.async_contexts())
        except Exception:  # noqa: BLE001 - older HA / test doubles
            return wanted
        for ctx in contexts:
            if (
                isinstance(ctx, tuple)
                and len(ctx) == 3
                and ctx[0] == MIXED_CIRCUIT_CONTEXT
            ):
                wanted.add((ctx[1], ctx[2]))
        return wanted

    def _sync_read_mixed_circuits(
        self,
    ) -> tuple[dict[int, bool | None], dict[int, dict[str, float | None]]]:
        """Read mixed circuit room sensor state (best-effort, #22).

        Always reads MV_T5_ACKNOWLEDGED_BITMASK (one RTR); per-circuit
        diagnostic values only when an enabled entity wants them. A failed
        read keeps the previous value; a successful read of 0xDEAD gives None.
        """
        from .buderus_wps.mixed_circuit import (
            MIXED_CIRCUITS,
            ROOM_SENSOR_ACK_PARAM,
            decode_bitmask,
            decode_temperature,
            is_acknowledged,
        )

        previous = self._last_known_good_data
        prev_ack = previous.room_sensor_acknowledged if previous else {}
        prev_values = previous.mixed_circuit_values if previous else {}

        acknowledged: dict[int, bool | None]
        try:
            res = self._client.read_parameter(ROOM_SENSOR_ACK_PARAM)
            mask = decode_bitmask(res.get("decoded"))
            if mask is None:
                raise ValueError(f"invalid bitmask {res.get('decoded')!r}")
            acknowledged = {c: is_acknowledged(mask, c) for c in MIXED_CIRCUITS}
        except Exception as err:
            _LOGGER.warning("RTR FAILED for %s: %s", ROOM_SENSOR_ACK_PARAM, err)
            acknowledged = {c: prev_ack.get(c) for c in MIXED_CIRCUITS}

        values: dict[int, dict[str, float | None]] = {}
        for circuit, key in sorted(self._wanted_mixed_values):
            mc = MIXED_CIRCUITS.get(circuit)
            if mc is None or key not in mc.params:
                continue
            param = mc.params[key]
            try:
                res = self._client.read_parameter(param)
                value = decode_temperature(res.get("decoded"))
            except Exception as err:
                _LOGGER.warning("RTR FAILED for %s: %s", param, err)
                value = prev_values.get(circuit, {}).get(key)
            values.setdefault(circuit, {})[key] = value
        return acknowledged, values

    def _sync_read_system_status(self) -> int | None:
        """Read the raw alarm-pending status (best-effort).

        PROTOCOL: RTU800B_SYSTEM_STATUS, looked up by name because its index
        differs per firmware. Plain read on purpose: the element table lists
        the range as 0..0, so the range-validating read rejects real values.
        A failed read keeps the previous value, so it cannot look like an
        alarm starting or ending.

        Only read when this pump reported the parameter in its element list.
        A name the pump does not know still resolves, to the index from the
        built-in table, and whatever lives at that index on this firmware
        would be taken for an alarm status. No reading is better than that.
        """
        registry = self._registry
        if registry is None or not registry.is_discovered(SYSTEM_STATUS_PARAM):
            return None
        try:
            res = self._client.read_parameter(SYSTEM_STATUS_PARAM, timeout=0.5)
            status = parse_system_status(res.get("decoded"))
            if status is None:
                raise ValueError(f"not a status value: {res.get('decoded')!r}")
            self._system_status_read_failures = 0
            return status
        except Exception as err:
            _LOGGER.debug("RTR FAILED for %s: %s", SYSTEM_STATUS_PARAM, err)
            self._system_status_read_failures += 1
            if (
                self._system_status_read_failures
                == SYSTEM_STATUS_FAILURES_BEFORE_WARNING
            ):
                _LOGGER.warning(
                    "%s could not be read %d times in a row (last error: %s); "
                    "the alarm state shown is the last value that was read",
                    SYSTEM_STATUS_PARAM,
                    self._system_status_read_failures,
                    err,
                )
        if self._last_known_good_data is not None:
            return self._last_known_good_data.system_status
        return None

    def get_data_age_seconds(self) -> int | None:
        """Get age of current data in seconds.

        Returns:
            Age in seconds since last successful update, or None if no data yet.
        """
        if self._last_successful_update is None:
            return None
        return int(time.time() - self._last_successful_update)

    def is_data_stale(self) -> bool:
        """Check if current data is stale (connection issues).

        Returns:
            True if there have been any consecutive failures, False otherwise.
        """
        return self._consecutive_failures > 0

    async def async_set_energy_blocking(self, blocked: bool) -> None:
        """Set energy blocking state."""
        try:
            async with asyncio.timeout(LOCK_ACQUIRE_TIMEOUT):
                async with self._lock:
                    await asyncio.wait_for(
                        self.hass.async_add_executor_job(
                            self._sync_set_energy_blocking, blocked
                        ),
                        timeout=EXECUTOR_JOB_TIMEOUT,
                    )
        except TimeoutError:
            _LOGGER.error("Timeout setting energy blocking")
            raise HomeAssistantError("Timeout communicating with heat pump") from None

    def _sync_set_energy_blocking(self, blocked: bool) -> None:
        """Synchronous energy blocking set (runs in executor)."""
        value = 1 if blocked else 0
        self._client.write_value("ADDITIONAL_BLOCKED", value)
        _LOGGER.info("Set energy blocking to %s", blocked)

    async def async_set_dhw_extra_duration(self, hours: int) -> None:
        """Set DHW extra production duration.

        Args:
            hours: Duration in hours (0-48). 0 stops extra production.
        """
        if hours < 0:
            raise ValueError(f"DHW extra duration must be >= 0, got {hours}")

        try:
            async with asyncio.timeout(LOCK_ACQUIRE_TIMEOUT):
                async with self._lock:
                    if hours == 0:
                        await self._async_stop_dhw_boost_locked()
                        return

                    result: dict[str, Any] = await asyncio.wait_for(
                        self.hass.async_add_executor_job(
                            self._sync_start_dhw_extra_duration, hours
                        ),
                        timeout=EXECUTOR_JOB_TIMEOUT,
                    )
        except TimeoutError:
            _LOGGER.error("Timeout setting DHW extra duration")
            raise HomeAssistantError("Timeout communicating with heat pump") from None

            if result.get("strategy") == "program_mode_override":
                end_time = time.time() + hours * 3600
                self._dhw_boost_end_time = end_time
                self._dhw_boost_original_program_mode = result.get(
                    "original_program_mode"
                )

                if self._dhw_boost_task is not None:
                    self._dhw_boost_task.cancel()
                self._dhw_boost_task = self.hass.async_create_task(
                    self._async_dhw_boost_timer(end_time),
                    name="buderus_wps_dhw_boost_timer",
                )
            else:
                # XDHW_TIME accepted (or we at least attempted it) -> no HA-side timer needed.
                self._dhw_boost_end_time = None
                self._dhw_boost_original_program_mode = None
                if self._dhw_boost_task is not None:
                    self._dhw_boost_task.cancel()
                    self._dhw_boost_task = None

    async def _async_stop_dhw_boost_locked(self) -> None:
        """Stop any active DHW boost and restore program mode when applicable.

        Must be called with ``self._lock`` held.
        """
        if self._dhw_boost_task is not None:
            self._dhw_boost_task.cancel()
            self._dhw_boost_task = None

        # Always attempt to stop XDHW_TIME-based boost if the device supports it.
        try:
            await asyncio.wait_for(
                self.hass.async_add_executor_job(self._sync_write_xdhw_time, 0),
                timeout=EXECUTOR_JOB_TIMEOUT,
            )
        except TimeoutError:
            _LOGGER.warning("Timeout stopping DHW boost (XDHW_TIME write)")

        original_mode = self._dhw_boost_original_program_mode
        self._dhw_boost_end_time = None
        self._dhw_boost_original_program_mode = None

        # If we used program-mode override, restore previous mode.
        if original_mode is not None and self._client is not None:
            try:
                await asyncio.wait_for(
                    self.hass.async_add_executor_job(
                        self._sync_set_dhw_program_mode, original_mode
                    ),
                    timeout=EXECUTOR_JOB_TIMEOUT,
                )
            except TimeoutError:
                _LOGGER.warning("Timeout restoring DHW program mode")
        _LOGGER.info("Stopped DHW extra production")

    async def _async_dhw_boost_timer(self, end_time: float) -> None:
        """Timer task to automatically stop DHW boost after the requested duration."""
        try:
            delay = max(end_time - time.time(), 0)
            await asyncio.sleep(delay)
            # Use timeout for lock acquisition in background task
            try:
                async with asyncio.timeout(LOCK_ACQUIRE_TIMEOUT):
                    async with self._lock:
                        # If the timer was extended/replaced, ignore this run.
                        if self._dhw_boost_end_time != end_time:
                            return
                        await self._async_stop_dhw_boost_locked()
            except TimeoutError:
                _LOGGER.error("Timeout acquiring lock for DHW boost timer completion")
            await self.async_request_refresh()
        except asyncio.CancelledError:
            return
        except Exception as err:
            _LOGGER.error("DHW boost timer failed: %s", err)

    def _sync_write_xdhw_time(self, hours: int) -> None:
        """Try to write XDHW_TIME via MenuAPI (best-effort)."""
        try:
            if self._api is None:
                return
            self._api.hot_water.extra_duration = hours
        except Exception as err:
            _LOGGER.debug("XDHW_TIME write ignored/failed: %s", err)

    def _sync_start_dhw_extra_duration(self, hours: int) -> dict[str, Any]:
        """Start DHW extra production for a duration.

        Strategy:
        1) Try the device-native XDHW_TIME write.
           With element discovery, this should use the correct CAN ID for the device.
        2) Only fall back to program mode override if XDHW_TIME write fails.

        Note: We don't verify the write via readback because:
        - Element discovery ensures we're using the correct parameter index
        - FHEM also trusts the write without verification
        - Readback adds latency and can fail due to CAN bus traffic
        """
        # 1) Try native extra duration with discovered parameter index
        try:
            if self._api is not None:
                self._api.hot_water.extra_duration = hours
                _LOGGER.info(
                    "Started DHW extra production for %d hours (XDHW_TIME)", hours
                )
                return {"strategy": "xdhw_time"}
        except Exception as err:
            _LOGGER.warning(
                "XDHW_TIME write failed, falling back to program mode: %s", err
            )

        # 2) Fallback: program mode override
        original_program_mode: int | None = None
        try:
            if self._client is not None:
                result = self._client.read_parameter("DHW_PROGRAM_MODE")
                decoded = result.get("decoded", 0)
                if isinstance(decoded, str) and ":" in decoded:
                    original_program_mode = int(decoded.split(":")[0])
                else:
                    original_program_mode = int(decoded)
        except Exception as err:
            _LOGGER.debug("Failed to read current DHW_PROGRAM_MODE: %s", err)

        if self._client is not None:
            self._client.write_value("DHW_PROGRAM_MODE", 1)  # Always On

        _LOGGER.info(
            "Started DHW extra production for %d hours (fallback: DHW program mode override)",
            hours,
        )
        return {
            "strategy": "program_mode_override",
            "original_program_mode": original_program_mode,
        }

    async def async_set_heating_season_mode(self, mode: int) -> None:
        """Set heating season mode for peak hour blocking.

        Args:
            mode: 0=Winter (forced), 1=Auto, 2=Off (summer/blocked)
        """

        try:
            async with asyncio.timeout(LOCK_ACQUIRE_TIMEOUT):
                async with self._lock:
                    await asyncio.wait_for(
                        self.hass.async_add_executor_job(
                            self._sync_set_heating_season_mode, mode
                        ),
                        timeout=EXECUTOR_JOB_TIMEOUT,
                    )
        except TimeoutError:
            _LOGGER.error("Timeout setting heating season mode")
            raise HomeAssistantError("Timeout communicating with heat pump") from None

    def _sync_set_heating_season_mode(self, mode: int) -> None:
        """Synchronous heating season mode set (runs in executor)."""
        self._client.write_value("HEATING_SEASON_MODE", mode)
        mode_names = {0: "Winter (forced)", 1: "Automatic", 2: "Off (summer)"}
        _LOGGER.info(
            "Set heating season mode to %s (%d)", mode_names.get(mode, "Unknown"), mode
        )

    async def async_set_dhw_program_mode(self, mode: int) -> None:
        """Set DHW program mode for peak hour blocking.

        Args:
            mode: 0=Auto, 1=Always On, 2=Always Off (blocked)
        """

        try:
            async with asyncio.timeout(LOCK_ACQUIRE_TIMEOUT):
                async with self._lock:
                    await asyncio.wait_for(
                        self.hass.async_add_executor_job(
                            self._sync_set_dhw_program_mode, mode
                        ),
                        timeout=EXECUTOR_JOB_TIMEOUT,
                    )
        except TimeoutError:
            _LOGGER.error("Timeout setting DHW program mode")
            raise HomeAssistantError("Timeout communicating with heat pump") from None

    def _sync_set_dhw_program_mode(self, mode: int) -> None:
        """Synchronous DHW program mode set (runs in executor)."""
        self._client.write_value("DHW_PROGRAM_MODE", mode)
        mode_names = {0: "Automatic", 1: "Always On", 2: "Always Off"}
        _LOGGER.info(
            "Set DHW program mode to %s (%d)", mode_names.get(mode, "Unknown"), mode
        )

    async def async_set_dhw_timeprogram(self, mode: int) -> None:
        """Set DHW time program (Comfort / Program 1 / Program 2).

        Args:
            mode: 0=Always_On (Comfort), 1=Program_1, 2=Program_2
        """
        if mode not in (0, 1, 2):
            raise ValueError(f"DHW time program must be 0, 1, or 2, got {mode}")

        try:
            async with asyncio.timeout(LOCK_ACQUIRE_TIMEOUT):
                async with self._lock:
                    await asyncio.wait_for(
                        self.hass.async_add_executor_job(
                            self._sync_set_dhw_timeprogram, mode
                        ),
                        timeout=EXECUTOR_JOB_TIMEOUT,
                    )
        except TimeoutError:
            _LOGGER.error("Timeout setting DHW time program")
            raise HomeAssistantError("Timeout communicating with heat pump") from None

    def _sync_set_dhw_timeprogram(self, mode: int) -> None:
        """Synchronous DHW time program set (runs in executor)."""
        self._client.write_value("DHW_TIMEPROGRAM", mode)
        mode_names = {0: "Always On (Comfort)", 1: "Program 1", 2: "Program 2"}
        _LOGGER.info(
            "Set DHW time program to %s (%d)", mode_names.get(mode, "Unknown"), mode
        )

    async def async_set_heating_curve_offset(self, offset: float) -> None:
        """Set heating curve parallel offset.

        Args:
            offset: Parallel offset in °C (-10.0 to +10.0)

        Raises:
            ValueError: If offset outside allowed range
        """
        if not -10.0 <= offset <= 10.0:
            raise ValueError(
                f"Heating curve offset must be between -10.0 and +10.0°C, got {offset}"
            )
        _LOGGER.debug("async_set_heating_curve_offset called with offset=%.1f", offset)
        _LOGGER.debug("async_set_heating_curve_offset called with offset=%.1f", offset)
        try:
            async with asyncio.timeout(LOCK_ACQUIRE_TIMEOUT):
                async with self._lock:
                    await asyncio.wait_for(
                        self.hass.async_add_executor_job(
                            self._sync_set_heating_curve_offset, offset
                        ),
                        timeout=EXECUTOR_JOB_TIMEOUT,
                    )
            _LOGGER.debug("async_set_heating_curve_offset completed successfully")
        except TimeoutError:
            _LOGGER.error("Timeout setting heating curve offset")
            raise HomeAssistantError("Timeout communicating with heat pump") from None
        except Exception as err:
            _LOGGER.error("async_set_heating_curve_offset FAILED: %s", err)
            raise

    def _sync_set_heating_curve_offset(self, offset: float) -> None:
        """Synchronous heating curve offset set (runs in executor)."""
        _LOGGER.debug("_sync_set_heating_curve_offset called with offset=%.1f", offset)
        try:
            # Write to GLOBAL parameter (idx=804) which is the user-adjustable setting
            self._client.write_value("HEATING_CURVE_PARALLEL_OFFSET_GLOBAL", offset)
            _LOGGER.info("Set heating curve parallel offset to %.1f°C", offset)
        except Exception as err:
            _LOGGER.error("_sync_set_heating_curve_offset FAILED: %s", err)
            raise

    async def async_set_dhw_stop_temp(self, temp: float) -> None:
        """Set DHW stop charging temperature.

        Args:
            temp: Temperature in °C (50.0 to 65.0)

        Raises:
            ValueError: If temperature outside allowed range
        """
        if not 50.0 <= temp <= 65.0:
            raise ValueError(
                f"DHW stop temperature must be between 50.0 and 65.0°C, got {temp}"
            )
        _LOGGER.debug("async_set_dhw_stop_temp called with temp=%.1f", temp)
        _LOGGER.debug("async_set_dhw_stop_temp called with temp=%.1f", temp)
        try:
            async with asyncio.timeout(LOCK_ACQUIRE_TIMEOUT):
                async with self._lock:
                    await asyncio.wait_for(
                        self.hass.async_add_executor_job(
                            self._sync_set_dhw_stop_temp, temp
                        ),
                        timeout=EXECUTOR_JOB_TIMEOUT,
                    )
            _LOGGER.debug("async_set_dhw_stop_temp completed successfully")
        except TimeoutError:
            _LOGGER.error("Timeout setting DHW stop temperature")
            raise HomeAssistantError("Timeout communicating with heat pump") from None
        except Exception as err:
            _LOGGER.error("async_set_dhw_stop_temp FAILED: %s", err)
            raise

    def _sync_set_dhw_stop_temp(self, temp: float) -> None:
        """Synchronous DHW stop temp set (runs in executor)."""
        _LOGGER.debug("_sync_set_dhw_stop_temp called with temp=%.1f", temp)
        try:
            if self._api is not None:
                self._api.hot_water.stop_temperature = temp
            _LOGGER.info("Set DHW stop temperature to %.1f°C", temp)
        except Exception as err:
            _LOGGER.error("_sync_set_dhw_stop_temp FAILED: %s", err)
            raise

    async def async_set_dhw_setpoint(self, temp: float) -> None:
        """Set DHW setpoint temperature.

        Args:
            temp: Temperature in °C (40.0 to 70.0)

        Raises:
            ValueError: If temperature outside allowed range
        """
        if not 40.0 <= temp <= 70.0:
            raise ValueError(
                f"DHW setpoint must be between 40.0 and 70.0°C, got {temp}"
            )
        _LOGGER.debug("async_set_dhw_setpoint called with temp=%.1f", temp)
        _LOGGER.debug("async_set_dhw_setpoint called with temp=%.1f", temp)
        try:
            async with asyncio.timeout(LOCK_ACQUIRE_TIMEOUT):
                async with self._lock:
                    await asyncio.wait_for(
                        self.hass.async_add_executor_job(
                            self._sync_set_dhw_setpoint, temp
                        ),
                        timeout=EXECUTOR_JOB_TIMEOUT,
                    )
            _LOGGER.debug("async_set_dhw_setpoint completed successfully")
        except TimeoutError:
            _LOGGER.error("Timeout setting DHW setpoint")
            raise HomeAssistantError("Timeout communicating with heat pump") from None
        except Exception as err:
            _LOGGER.error("async_set_dhw_setpoint FAILED: %s", err)
            raise

    def _sync_set_dhw_setpoint(self, temp: float) -> None:
        """Synchronous DHW setpoint set (runs in executor)."""
        _LOGGER.debug("_sync_set_dhw_setpoint called with temp=%.1f", temp)
        try:
            # Looked up by name: device idx is 386 (FHEM table says 385, see #15)
            self._client.write_value("DHW_CALCULATED_SETPOINT_TEMP", temp)
            _LOGGER.info("Set DHW setpoint to %.1f°C", temp)
        except Exception as err:
            _LOGGER.error("_sync_set_dhw_setpoint FAILED: %s", err)
            raise

    async def _async_set_dhw_mode_temp(
        self, param_name: str, temp: float, lo: float, hi: float, label: str
    ) -> None:
        """Generic writer for DHW Comfort/Economy start/stop setpoints."""
        if not lo <= temp <= hi:
            raise ValueError(
                f"{label} must be between {lo:.1f} and {hi:.1f}°C, got {temp}"
            )
        try:
            async with asyncio.timeout(LOCK_ACQUIRE_TIMEOUT):
                async with self._lock:
                    await asyncio.wait_for(
                        self.hass.async_add_executor_job(
                            self._sync_write_param_value, param_name, temp, label
                        ),
                        timeout=EXECUTOR_JOB_TIMEOUT,
                    )
        except TimeoutError:
            _LOGGER.error("Timeout setting %s", label)
            raise HomeAssistantError("Timeout communicating with heat pump") from None

    def _sync_write_param_value(
        self, param_name: str, value: float, label: str
    ) -> None:
        """Synchronous parameter write helper for DHW Comfort/Economy setpoints."""
        self._client.write_value(param_name, value)
        _LOGGER.info("Set %s to %.1f°C", label, value)

    async def async_set_dhw_start_temp_comfort(self, temp: float) -> None:
        """Set DHW start temperature (GT3) in Comfort mode (20.0-56.0°C)."""
        await self._async_set_dhw_mode_temp(
            "DHW_GT3_START_TEMP_COMFORT", temp, 20.0, 56.0, "DHW start temp (Comfort)"
        )

    async def async_set_dhw_start_temp_economy(self, temp: float) -> None:
        """Set DHW start temperature (GT3) in Economy mode (20.0-56.0°C)."""
        await self._async_set_dhw_mode_temp(
            "DHW_GT3_START_TEMP_ECONOMY", temp, 20.0, 56.0, "DHW start temp (Economy)"
        )

    async def async_set_dhw_stop_temp_comfort(self, temp: float) -> None:
        """Set DHW stop temperature (GT8) in Comfort mode (21.0-64.0°C)."""
        await self._async_set_dhw_mode_temp(
            "DHW_GT8_STOP_TEMP_COMFORT", temp, 21.0, 64.0, "DHW stop temp (Comfort)"
        )

    async def async_set_dhw_stop_temp_economy(self, temp: float) -> None:
        """Set DHW stop temperature (GT8) in Economy mode (21.0-64.0°C)."""
        await self._async_set_dhw_mode_temp(
            "DHW_GT8_STOP_TEMP_ECONOMY", temp, 21.0, 64.0, "DHW stop temp (Economy)"
        )

    async def async_set_dhw_gt8_stop_max_temp(self, temp: float) -> None:
        """Set the DHW stop temperature ceiling (GT8, idx 440) (20.0-64.0°C).

        The active stop register DHW_GT8_STOP_TEMP (idx 444) governs the
        charge in DHW_PROGRAM_MODE=1 ("Always On") but carries no write
        bounds in the FHEM reference and is read-only. Idx 440 is the
        writable ceiling that constrains it (issue #13).
        """
        await self._async_set_dhw_mode_temp(
            "DHW_GT8_STOP_MAX_TEMP", temp, 20.0, 64.0, "DHW stop temp ceiling"
        )

    async def async_set_dhw_user_start_temp(self, temp: float) -> None:
        """Set the active DHW start temperature (idx 498) (20.0-79.0°C)."""
        await self._async_set_dhw_mode_temp(
            "DHW_USER_SET_START_TEMP", temp, 20.0, 79.0, "DHW start temp (active)"
        )

    async def async_set_room_setpoint(self, circuit: int, temp: float) -> None:
        """Set a circuit's room setpoint by sending its room thermostat's frame.

        The mixing module adopts the value within a second and the thermostat
        display follows (hardware-verified for C3/C4). Writes are limited per
        circuit by ``_room_setpoint_limiter``.

        Raises:
            ValueError: unsupported circuit or invalid temperature
            HomeAssistantError: rate limit hit, not connected, or timeout
        """
        from .buderus_wps.room_thermostat import validate_room_setpoint

        validate_room_setpoint(circuit, temp)
        if not self._room_setpoint_limiter.allowed(circuit):
            wait_min = self._room_setpoint_limiter.retry_after(circuit) / 60
            raise HomeAssistantError(
                f"Room setpoint C{circuit} changed too often; "
                f"try again in {wait_min:.0f} min"
            )
        # asyncio.wait_for (not asyncio.timeout, 3.11+) keeps Python 3.9 support;
        # asyncio.TimeoutError is the builtin TimeoutError only from 3.11.
        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=LOCK_ACQUIRE_TIMEOUT)
            try:
                await asyncio.wait_for(
                    self.hass.async_add_executor_job(
                        self._sync_set_room_setpoint, circuit, temp
                    ),
                    timeout=EXECUTOR_JOB_TIMEOUT,
                )
            finally:
                self._lock.release()
        except asyncio.TimeoutError:
            _LOGGER.error("Timeout setting room setpoint C%d", circuit)
            raise HomeAssistantError("Timeout communicating with heat pump") from None
        self._room_setpoint_limiter.record(circuit)

    def _sync_set_room_setpoint(self, circuit: int, temp: float) -> None:
        """Send the thermostat setpoint frame (runs in executor)."""
        from .buderus_wps.room_thermostat import build_room_setpoint_frame

        if self._adapter is None or not self._connected:
            raise HomeAssistantError("Not connected to heat pump")
        frame = build_room_setpoint_frame(circuit, temp)
        self._adapter.send_frame_nowait(frame)
        _LOGGER.info(
            "Set room setpoint C%d to %.1f°C (thermostat frame 0x%08X)",
            circuit,
            temp,
            frame.arbitration_id,
        )

    async def async_set_room_sensor_acknowledged(
        self, circuit: int, acknowledged: bool
    ) -> None:
        """Set a mixed circuit's "Acknowledge room sensor" installer setting.

        Read-modify-writes the circuit's bit in MV_T5_ACKNOWLEDGED_BITMASK and
        reads it back to confirm the pump took it (#22). Writes are limited per
        circuit by ``_room_sensor_ack_limiter``.

        Raises:
            ValueError: not a mixed circuit
            HomeAssistantError: rate limit hit, not connected, timeout, or the
                pump did not apply the change
        """
        from .buderus_wps.mixed_circuit import MIXED_CIRCUITS

        if circuit not in MIXED_CIRCUITS:
            raise ValueError(
                f"Room sensor acknowledgement not supported for circuit {circuit}; "
                f"supported: {sorted(MIXED_CIRCUITS)}"
            )
        if not self._room_sensor_ack_limiter.allowed(circuit):
            wait_min = self._room_sensor_ack_limiter.retry_after(circuit) / 60
            raise HomeAssistantError(
                f"Room sensor acknowledgement C{circuit} changed too often; "
                f"try again in {wait_min:.0f} min"
            )
        # asyncio.wait_for keeps Python 3.9 support (see async_set_room_setpoint).
        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=LOCK_ACQUIRE_TIMEOUT)
            try:
                await asyncio.wait_for(
                    self.hass.async_add_executor_job(
                        self._sync_set_room_sensor_acknowledged, circuit, acknowledged
                    ),
                    timeout=EXECUTOR_JOB_TIMEOUT,
                )
            finally:
                self._lock.release()
        except asyncio.TimeoutError:
            _LOGGER.error("Timeout setting room sensor acknowledgement C%d", circuit)
            raise HomeAssistantError("Timeout communicating with heat pump") from None
        self._room_sensor_ack_limiter.record(circuit)

        if self.data is not None:
            self.data.room_sensor_acknowledged[circuit] = acknowledged
            self.async_set_updated_data(self.data)

    def _sync_set_room_sensor_acknowledged(
        self, circuit: int, acknowledged: bool
    ) -> None:
        """Read-modify-write-verify the acknowledgement bit (runs in executor)."""
        from .buderus_wps.mixed_circuit import (
            ROOM_SENSOR_ACK_PARAM,
            decode_bitmask,
            is_acknowledged,
            with_acknowledged,
        )

        if self._client is None or not self._connected:
            raise HomeAssistantError("Not connected to heat pump")

        def _read_mask() -> int:
            res = self._client.read_parameter(ROOM_SENSOR_ACK_PARAM)
            mask = decode_bitmask(res.get("decoded"))
            if mask is None:
                raise HomeAssistantError(
                    f"Invalid {ROOM_SENSOR_ACK_PARAM} value {res.get('decoded')!r}"
                )
            return mask

        current = _read_mask()
        target = with_acknowledged(current, circuit, acknowledged)
        if target == current:
            _LOGGER.info(
                "Room sensor C%d already %s (mask 0x%04X)",
                circuit,
                "acknowledged" if acknowledged else "not acknowledged",
                current,
            )
            return

        self._client.write_raw_value(ROOM_SENSOR_ACK_PARAM, target)
        time.sleep(ROOM_SENSOR_ACK_VERIFY_DELAY)
        readback = _read_mask()
        if is_acknowledged(readback, circuit) != acknowledged:
            raise HomeAssistantError(
                f"Heat pump did not apply room sensor acknowledgement C{circuit}: "
                f"wrote 0x{target:04X}, read back 0x{readback:04X}"
            )
        _LOGGER.info(
            "Set room sensor C%d %s (mask 0x%04X -> 0x%04X)",
            circuit,
            "acknowledged" if acknowledged else "not acknowledged",
            current,
            readback,
        )
