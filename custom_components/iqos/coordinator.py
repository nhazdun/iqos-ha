"""Coordinator for IQOS devices.

Push driven rather than poll driven. A background task holds one BLE connection
open, Bluetooth advertisements wake it the moment the stick comes back in range,
and unsolicited device notifications trigger an immediate telemetry re-read.
The `DataUpdateCoordinator` base is kept purely for entity plumbing — its timed
polling is disabled, so entity unique_ids and recorder history stay untouched.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, CONF_NAME
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from homeassistant.components import bluetooth

from .const import (
    CONF_DISCOVERY_NAME,
    CONF_MODEL,
    DOMAIN,
    EVENT_DEBOUNCE,
    MIN_REFRESH_INTERVAL,
    RECONNECT_BACKOFF_MAX,
    RECONNECT_BACKOFF_MIN,
    SETTINGS_INTERVAL,
    SNAPSHOT_SAVE_DELAY,
    STORAGE_KEY,
    STORAGE_VERSION,
    TELEMETRY_INTERVAL,
)
from .device import (
    IqosData,
    IqosDeviceClient,
    IqosError,
    IqosNotConnectedError,
    frame_suggests_state_change,
)
from .protocol import DeviceInfo, DeviceModel, model_from_local_name

_LOGGER = logging.getLogger(__name__)


def model_from_entry_data(entry_data: Mapping[str, Any]) -> DeviceModel:
    """Infer the device model from what the config entry recorded at setup."""
    model = model_from_local_name(
        entry_data.get(CONF_DISCOVERY_NAME) or entry_data.get(CONF_NAME)
    )
    if model is not DeviceModel.UNKNOWN:
        return model

    stored = entry_data.get(CONF_MODEL)
    if stored:
        try:
            return DeviceModel(stored)
        except ValueError:
            pass
    return DeviceModel.UNKNOWN


class IqosCoordinator(DataUpdateCoordinator[IqosData]):
    """Maintains a live IQOS connection and publishes state to entities."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        address = entry.data[CONF_ADDRESS]
        name = (
            entry.data.get(CONF_NAME)
            or entry.data.get(CONF_DISCOVERY_NAME)
            or f"IQOS {address}"
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}-{address}",
            # Push driven: nothing is gated on a timer.
            update_interval=None,
        )
        self.address = address
        self.client = IqosDeviceClient(
            hass,
            address,
            name,
            on_event=self._handle_event,
            on_disconnect=self._handle_disconnect,
            model_hint=model_from_entry_data(entry.data),
            model_hint_name=entry.data.get(CONF_DISCOVERY_NAME),
        )
        self.last_error: str | None = None
        self.last_seen: datetime | None = None
        # False until the device itself has answered at least once. A bootstrap
        # snapshot carries no readings, so publishing it as available would emit
        # `unknown` — which resets utility meters fed by these sensors.
        self._has_device_data = False

        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY}.{entry.entry_id}"
        )
        self._task: asyncio.Task[None] | None = None
        self._unsub_advert: CALLBACK_TYPE | None = None
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._resync = asyncio.Event()
        self._settings_due = 0.0

    @property
    def device_name(self) -> str:
        """Return current or configured device name."""
        if self.data:
            return self.data.name
        return self.client.name

    @property
    def connected(self) -> bool:
        """Return true while the BLE link is up."""
        return self.client.connected

    @property
    def has_device_data(self) -> bool:
        """Return true once real readings exist, restored or freshly read."""
        return self._has_device_data

    # ------------------------------------------------------------- lifecycle

    async def async_start(self) -> None:
        """Restore the last snapshot and start the connection task."""
        await self._async_restore()

        self._unsub_advert = bluetooth.async_register_callback(
            self.hass,
            self._on_advertisement,
            bluetooth.BluetoothCallbackMatcher(address=self.address),
            bluetooth.BluetoothScanningMode.PASSIVE,
        )
        self._task = self.config_entry.async_create_background_task(
            self.hass, self._run(), name=f"{DOMAIN}-{self.address}"
        )

    async def async_stop(self) -> None:
        """Stop the connection task and persist the last snapshot."""
        self._stop.set()
        # Unblock both wait points so shutdown does not sit out a full interval.
        self._wake.set()
        self._resync.set()
        if self._unsub_advert is not None:
            self._unsub_advert()
            self._unsub_advert = None
        if self._task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=10.0)
            except (TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None
        await self.client.async_disconnect()
        await self._async_persist()

    async def _async_restore(self) -> None:
        """Seed state so entities always exist, even with the device asleep.

        An IQOS is unreachable most of the time. Gating setup on a successful
        read would leave every entity unbuilt — and therefore every history
        graph and utility meter orphaned — until the stick happens to wake up.
        The stored snapshot is used when there is one; otherwise a bootstrap
        snapshot is built from the config entry so the right model-gated
        entities are still created.
        """
        restored: IqosData | None = None
        try:
            payload = await self._store.async_load()
        except Exception as err:  # noqa: BLE001 - a bad store must not block setup
            _LOGGER.debug("Could not restore IQOS snapshot for %s: %s", self.address, err)
            payload = None

        if payload:
            snapshot = payload.get("snapshot", payload)
            try:
                restored = IqosData.from_dict(snapshot)
            except Exception as err:  # noqa: BLE001 - ignore an unreadable snapshot
                _LOGGER.debug(
                    "Ignoring unreadable IQOS snapshot for %s: %s", self.address, err
                )
            else:
                # Restoring last_seen keeps entities available across a restart
                # instead of dropping to `unavailable` until the stick is next
                # heard from, which would punch a hole in recorder history.
                self.last_seen = dt_util.parse_datetime(payload.get("last_seen") or "")
                self._has_device_data = True

        if restored is None:
            restored = self._bootstrap_snapshot()
            _LOGGER.debug(
                "No stored IQOS snapshot for %s; bootstrapping as model=%s",
                self.address,
                restored.model,
            )
        else:
            _LOGGER.debug(
                "Restored IQOS snapshot for %s: battery=%s puffs=%s last_seen=%s",
                self.address,
                restored.battery_level,
                restored.total_smoking_count,
                self.last_seen,
            )

        restored.connected = False
        self.client.set_model_hint(restored.model)
        self.async_set_updated_data(restored)

    def _bootstrap_snapshot(self) -> IqosData:
        """Build an empty snapshot from what the config entry already knows."""
        return IqosData(
            address=self.address,
            name=self.client.name,
            model=model_from_entry_data(self.config_entry.data),
            rssi=None,
            device_info=DeviceInfo(),
        )

    @callback
    def _snapshot_payload(self) -> dict[str, Any]:
        """Return the payload written to the snapshot store."""
        return {
            "snapshot": self.data.to_dict() if self.data else None,
            "last_seen": self.last_seen.isoformat() if self.last_seen else None,
        }

    async def _async_persist(self) -> None:
        """Persist the current snapshot immediately."""
        if self.data is None or not self._has_device_data:
            return
        try:
            await self._store.async_save(self._snapshot_payload())
        except Exception as err:  # noqa: BLE001 - persistence is best effort
            _LOGGER.debug("Could not persist IQOS snapshot for %s: %s", self.address, err)

    # ------------------------------------------------------------- run loop

    async def _run(self) -> None:
        """Hold the connection open, reconnecting with exponential backoff."""
        backoff = RECONNECT_BACKOFF_MIN
        while not self._stop.is_set():
            if self.client.ble_device() is None:
                # Not advertising: nothing to connect to, and no proxy connection
                # slot is consumed while we wait.
                self._note_error("device not in range")
                await self._sleep_or_wake(backoff)
                backoff = min(backoff * 2, RECONNECT_BACKOFF_MAX)
                continue

            try:
                await self.client.async_connect()
            except IqosError as err:
                _LOGGER.debug("IQOS connect to %s failed: %s", self.address, err)
                self._note_error(str(err))
                await self._sleep_or_wake(backoff)
                backoff = min(backoff * 2, RECONNECT_BACKOFF_MAX)
                continue

            backoff = RECONNECT_BACKOFF_MIN
            self._settings_due = 0.0
            _LOGGER.info("Connected to IQOS %s", self.address)

            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - log and reconnect
                _LOGGER.debug("IQOS session for %s ended: %s", self.address, err)
                self._note_error(str(err))
            finally:
                await self.client.async_disconnect()
                self._publish_connection_state(False)
                await self._async_persist()

    async def _session(self) -> None:
        """Serve one connection: refresh on a timer and on device events."""
        last_refresh = 0.0
        while self.client.connected and not self._stop.is_set():
            self._resync.clear()
            await self._refresh()
            last_refresh = time.monotonic()
            if not self.client.connected:
                return
            await self._wait_for_work(TELEMETRY_INTERVAL)
            # A chatty device must not turn every pushed frame into a round trip.
            elapsed = time.monotonic() - last_refresh
            if elapsed < MIN_REFRESH_INTERVAL:
                await asyncio.sleep(MIN_REFRESH_INTERVAL - elapsed)

    async def _refresh(self) -> None:
        """Read telemetry, and settings when they are due."""
        data = await self.client.async_read_telemetry()
        if data.model is DeviceModel.UNKNOWN and self.data is not None:
            # Every settings read is gated on the model, and this read happens
            # before the merge that would restore it. Without this, a device
            # that does not advertise its model never gets its settings read.
            data.model = self.data.model
        now = time.monotonic()
        if now >= self._settings_due:
            await self.client.async_read_settings(data)
            self._settings_due = now + SETTINGS_INTERVAL
        self._publish(data)

    async def _wait_for_work(self, timeout: float) -> None:
        """Sleep until the telemetry interval elapses or an event arrives."""
        try:
            await asyncio.wait_for(self._resync.wait(), timeout=timeout)
        except TimeoutError:
            return
        # Coalesce a burst of notifications into a single re-read.
        await asyncio.sleep(EVENT_DEBOUNCE)

    async def _sleep_or_wake(self, seconds: float) -> None:
        """Sleep until the deadline, or until an advertisement wakes us."""
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=seconds)
        except TimeoutError:
            pass
        finally:
            self._wake.clear()

    # ------------------------------------------------------------- callbacks

    @callback
    def _on_advertisement(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        """Wake the run loop the moment the device is reachable again."""
        self.last_seen = dt_util.utcnow()
        if not self.client.connected:
            self._wake.set()

    @callback
    def _handle_event(self, frame: bytes) -> None:
        """Handle an unsolicited frame pushed by the device."""
        if frame_suggests_state_change(frame):
            _LOGGER.debug(
                "IQOS %s pushed telemetry directly: %s", self.address, frame.hex(" ")
            )
        else:
            _LOGGER.debug(
                "IQOS %s pushed an event frame: %s", self.address, frame.hex(" ")
            )
        # Either way the device state moved on: re-read over the open link.
        self._resync.set()

    @callback
    def _handle_disconnect(self) -> None:
        """Handle an unexpected disconnection."""
        self._resync.set()
        self._wake.set()
        self._publish_connection_state(False)

    # ------------------------------------------------------------- publishing

    @callback
    def _publish(self, data: IqosData) -> None:
        """Merge a fresh read into the last snapshot and push it to entities."""
        data.connected = self.client.connected
        merged = self.data.merged_with(data) if self.data else data
        self.last_error = None
        self.last_seen = dt_util.utcnow()
        self._has_device_data = True
        self.async_set_updated_data(merged)
        self._store.async_delay_save(self._snapshot_payload, SNAPSHOT_SAVE_DELAY)
        _LOGGER.debug(
            "IQOS %s updated: battery=%s puffs=%s rssi=%s",
            self.address,
            merged.battery_level,
            merged.total_smoking_count,
            merged.rssi,
        )

    @callback
    def _publish_connection_state(self, connected: bool) -> None:
        """Republish the current snapshot with a new connection flag."""
        if self.data is None or self.data.connected == connected:
            return
        self.data.connected = connected
        self.async_update_listeners()

    @callback
    def _note_error(self, message: str) -> None:
        """Record the latest connection problem without dropping entity state."""
        self.last_error = message

    # ------------------------------------------------------------- commands

    async def _async_command(self, action: str, coro: Any) -> None:
        """Run a device command, then refresh over the same connection."""
        if not self.client.connected:
            raise IqosNotConnectedError(
                f"IQOS {self.device_name} is not connected; cannot {action}"
            )
        await coro
        # Settings changed, so force a full re-read rather than telemetry only.
        self._settings_due = 0.0
        self._resync.set()

    async def async_set_brightness(self, level: str) -> None:
        """Set brightness then refresh state."""
        await self._async_command(
            "set brightness", self.client.async_set_brightness(level)
        )

    async def async_set_flexpuff(self, enabled: bool) -> None:
        """Set FlexPuff then refresh state."""
        await self._async_command(
            "set FlexPuff", self.client.async_set_flexpuff(enabled)
        )

    async def async_set_flexbattery_mode(self, mode: str) -> None:
        """Set FlexBattery mode then refresh state."""
        await self._async_command(
            "set FlexBattery mode", self.client.async_set_flexbattery_mode(mode)
        )

    async def async_set_pause_mode(self, enabled: bool) -> None:
        """Set Pause Mode then refresh state."""
        await self._async_command(
            "set Pause Mode", self.client.async_set_pause_mode(enabled)
        )

    async def async_set_autostart(self, enabled: bool) -> None:
        """Set Auto Start then refresh state."""
        await self._async_command(
            "set Auto Start", self.client.async_set_autostart(enabled)
        )

    async def async_set_smartgesture(self, enabled: bool) -> None:
        """Set Smart Gesture then refresh state."""
        await self._async_command(
            "set Smart Gesture", self.client.async_set_smartgesture(enabled)
        )

    async def async_set_vibration_setting(self, key: str, enabled: bool) -> None:
        """Set one vibration setting then refresh state."""
        if self.data is None:
            raise IqosError(
                "Cannot update IQOS vibration setting before data is loaded"
            )
        await self._async_command(
            "set vibration",
            self.client.async_set_vibration_setting(self.data, key, enabled),
        )

    async def async_find_my_iqos(self) -> None:
        """Run Find My IQOS."""
        await self._async_command("run Find My IQOS", self.client.async_find_my_iqos())

    async def async_lock(self) -> None:
        """Lock the device."""
        await self._async_command("lock", self.client.async_lock())

    async def async_unlock(self) -> None:
        """Unlock the device."""
        await self._async_command("unlock", self.client.async_unlock())
