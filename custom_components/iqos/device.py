"""BLE device access for IQOS devices.

The transport mirrors what the official Android SDK does
(`com.pmi.iqossdk.connection.ble.m` + `BLEService`): hold one long-lived GATT
connection, subscribe to both the SCP control characteristic and the device's
own system-status push channel, and let the stick report changes instead of
reconnecting for every read. Connection establishment is delegated to
bleak-retry-connector so the same path works for a local adapter and for an
ESPHome Bluetooth proxy.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
import logging
from typing import Any, TypeVar

from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant

from .const import (
    CONNECT_TIMEOUT,
    FIND_MY_IQOS_SECONDS,
    RESPONSE_TIMEOUT,
    STATUS_RESPONSE_TIMEOUT,
)
from .protocol import (
    AUTOSTART_STATUS_SUBTYPE,
    BATTERY_CHARACTERISTIC_UUID,
    BATTERY_VOLTAGE_RESPONSE_HEADER,
    DeviceInfo,
    DeviceModel,
    DiagnosticData,
    DIAGNOSIS_RESPONSE_HEADERS,
    FirmwareKind,
    LOAD_AUTOSTART_COMMAND,
    LOAD_BATTERY_VOLTAGE_COMMAND,
    LOAD_BRIGHTNESS_COMMAND,
    LOAD_FLEXBATTERY_COMMAND,
    LOAD_FLEXPUFF_COMMAND,
    LOAD_HOLDER_FIRMWARE_VERSION_COMMAND,
    LOAD_PAUSEMODE_COMMAND,
    LOAD_SMARTGESTURE_COMMAND,
    LOAD_STICK_FIRMWARE_VERSION_COMMAND,
    LOAD_TELEMETRY_COMMAND,
    LOAD_TIMESTAMP_COMMAND,
    LOAD_VIBRATE_CHARGE_START_COMMAND,
    LOAD_VIBRATION_SETTINGS_COMMAND,
    LOCK_COMMANDS,
    MANUFACTURER_NAME_CHARACTERISTIC_UUID,
    MODEL_NUMBER_CHARACTERISTIC_UUID,
    ProductNumberKind,
    SCP_CONTROL_CHARACTERISTIC_UUID,
    SERIAL_NUMBER_CHARACTERISTIC_UUID,
    SMARTGESTURE_STATUS_SUBTYPE,
    SOFTWARE_REVISION_CHARACTERISTIC_UUID,
    START_VIBRATE_COMMAND,
    STATUS_CHECKSUM_CANDIDATES,
    STOP_VIBRATE_COMMAND,
    SYSTEM_STATUS_CHARACTERISTIC_UUID,
    TELEMETRY_RESPONSE_HEADER,
    TIMESTAMP_RESPONSE_HEADERS,
    UNLOCK_COMMANDS,
    VibrationSettings,
    autostart_command,
    brightness_commands,
    diagnosis_response_header,
    flexbattery_mode_command,
    flexpuff_command,
    is_diagnosis_response,
    model_from_local_name,
    parse_autostart_response,
    parse_battery_level,
    parse_brightness_response,
    parse_charge_start_vibration_response,
    parse_diagnosis_response,
    parse_firmware_version,
    parse_flexbattery_mode_response,
    parse_flexpuff_response,
    parse_pausemode_response,
    parse_product_number,
    parse_smartgesture_response,
    parse_toggle_status_response,
    parse_vibration_settings_response,
    pausemode_command,
    product_number_command,
    smartgesture_command,
    toggle_status_command,
    vibration_commands,
)

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T")
WEAK_RSSI_THRESHOLD = -90

# Subtype byte of the Pause Mode register within the shared toggle response.
PAUSEMODE_STATUS_SUBTYPE = 0x02

FrameMatcher = Callable[[bytes], bool]


class IqosError(Exception):
    """Base IQOS integration error."""


class IqosConnectionError(IqosError):
    """Raised when a BLE connection cannot be established."""


class IqosNotConnectedError(IqosConnectionError):
    """Raised when an operation needs a connection that is not currently up."""


@dataclass(slots=True)
class IqosData:
    """A complete IQOS state snapshot."""

    address: str
    name: str
    model: DeviceModel
    rssi: int | None
    device_info: DeviceInfo
    battery_level: int | None = None
    battery_voltage: float | None = None
    total_smoking_count: int | None = None
    days_used: int | None = None
    brightness: str | None = None
    flexpuff: bool | None = None
    flexbattery_mode: str | None = None
    pause_mode: bool | None = None
    autostart: bool | None = None
    smartgesture: bool | None = None
    vibration_heating_start: bool | None = None
    vibration_starting_to_use: bool | None = None
    vibration_puff_end: bool | None = None
    vibration_manually_terminated: bool | None = None
    vibration_charging_start: bool | None = None
    product_number: str | None = None
    holder_product_number: str | None = None
    stick_firmware: str | None = None
    holder_firmware: str | None = None
    connected: bool = False

    def merged_with(self, other: IqosData) -> IqosData:
        """Return `other` with every unset field filled in from `self`.

        A read cycle can partially fail — the device drops the link mid-sequence,
        or a single register times out. Publishing the partial result as-is turns
        sensors into `unknown`, which corrupts long-term statistics and breaks
        utility meters fed from them. Carrying the previous value forward keeps
        the recorder history continuous.
        """
        merged = replace(other)
        for name in self.__slots__:
            if name in ("address", "name", "model", "connected"):
                continue
            if getattr(merged, name) is None:
                setattr(merged, name, getattr(self, name))

        if merged.model is DeviceModel.UNKNOWN and self.model is not DeviceModel.UNKNOWN:
            merged.model = self.model

        info = merged.device_info
        previous = self.device_info
        merged.device_info = DeviceInfo(
            model_number=info.model_number or previous.model_number,
            serial_number=info.serial_number or previous.serial_number,
            software_revision=info.software_revision or previous.software_revision,
            manufacturer_name=info.manufacturer_name or previous.manufacturer_name,
        )
        return merged

    def to_dict(self) -> dict[str, Any]:
        """Serialise the snapshot for the config-entry store."""
        payload = {name: getattr(self, name) for name in self.__slots__}
        payload["model"] = str(self.model)
        payload["device_info"] = {
            "model_number": self.device_info.model_number,
            "serial_number": self.device_info.serial_number,
            "software_revision": self.device_info.software_revision,
            "manufacturer_name": self.device_info.manufacturer_name,
        }
        # Connection state is never restored: it describes the live link.
        payload.pop("connected", None)
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> IqosData:
        """Restore a snapshot written by `to_dict`."""
        data = dict(payload)
        data.pop("connected", None)
        info = data.pop("device_info", None) or {}
        try:
            model = DeviceModel(data.pop("model", DeviceModel.UNKNOWN))
        except ValueError:
            model = DeviceModel.UNKNOWN

        known = set(cls.__slots__)
        return cls(
            model=model,
            device_info=DeviceInfo(
                model_number=info.get("model_number"),
                serial_number=info.get("serial_number"),
                software_revision=info.get("software_revision"),
                manufacturer_name=info.get("manufacturer_name"),
            ),
            **{key: value for key, value in data.items() if key in known},
        )


@dataclass(slots=True)
class _StaticInfo:
    """Immutable device facts, read once per connection instead of every cycle."""

    device_info: DeviceInfo = field(default_factory=DeviceInfo)
    model: DeviceModel = DeviceModel.UNKNOWN
    product_number: str | None = None
    holder_product_number: str | None = None
    stick_firmware: str | None = None
    holder_firmware: str | None = None


def header_matcher(
    headers: tuple[int, int] | tuple[tuple[int, int], ...],
) -> FrameMatcher:
    """Build a matcher for one or more diagnosis response headers."""
    return lambda frame: is_diagnosis_response(frame, headers)


def parser_matcher(parser: Callable[[bytes], Any]) -> FrameMatcher:
    """Build a matcher from a parser that rejects foreign frames by raising."""

    def matcher(frame: bytes) -> bool:
        try:
            parser(frame)
        except Exception:  # noqa: BLE001 - a raise means "not my frame"
            return False
        return True

    return matcher


class IqosConnection:
    """A long-lived Bleak connection to one IQOS device.

    Both notify characteristics feed a single frame router: a frame that matches
    the in-flight request is handed to its waiter, anything else is an
    unsolicited device event and is forwarded to `on_event`.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        name: str,
        on_event: Callable[[bytes], None],
        on_disconnect: Callable[[], None],
    ) -> None:
        """Initialize the connection."""
        self._hass = hass
        self._address = address
        self._name = name
        self._on_event = on_event
        self._on_disconnect = on_disconnect
        self._client: BleakClientWithServiceCache | None = None
        self._request_lock = asyncio.Lock()
        self._pending: tuple[FrameMatcher | None, asyncio.Future[bytes]] | None = None
        self._notify_chars: list[str] = []

    @property
    def connected(self) -> bool:
        """Return true while the GATT link is up."""
        client = self._client
        return client is not None and client.is_connected

    @property
    def client(self) -> BleakClientWithServiceCache:
        """Return the connected Bleak client."""
        if self._client is None:
            raise IqosNotConnectedError(f"{self._name} is not connected")
        return self._client

    def ble_device(self) -> Any | None:
        """Return the currently reachable connectable BLE device."""
        return bluetooth.async_ble_device_from_address(
            self._hass, self._address, connectable=True
        )

    async def connect(self) -> None:
        """Establish the link and subscribe to both notify channels."""
        ble_device = self.ble_device()
        if ble_device is None:
            raise IqosConnectionError(
                f"{self._name} is not reachable by a connectable adapter"
            )

        self._log_last_service_info("Connecting to")
        try:
            self._client = await establish_connection(
                BleakClientWithServiceCache,
                ble_device,
                self._name,
                self._disconnected,
                ble_device_callback=self.ble_device,
                use_services_cache=True,
                timeout=CONNECT_TIMEOUT,
            )
        except Exception as err:
            raise IqosConnectionError(
                f"failed to connect to {self._name}: {err}"
            ) from err

        _LOGGER.debug("Connected to IQOS %s (%s)", self._name, self._address)

        self._notify_chars = []
        try:
            await self._client.start_notify(
                SCP_CONTROL_CHARACTERISTIC_UUID, self._notification
            )
            self._notify_chars.append(SCP_CONTROL_CHARACTERISTIC_UUID)
        except Exception as err:
            await self.disconnect()
            raise IqosConnectionError(
                f"failed to subscribe to IQOS notifications for {self._name}: {err}"
            ) from err

        # The push channel the Android SDK listens on. Optional: not every
        # firmware exposes it, and losing it only costs push latency.
        try:
            await self._client.start_notify(
                SYSTEM_STATUS_CHARACTERISTIC_UUID, self._notification
            )
            self._notify_chars.append(SYSTEM_STATUS_CHARACTERISTIC_UUID)
        except Exception as err:  # noqa: BLE001 - optional channel
            _LOGGER.debug(
                "IQOS %s has no system-status notify channel: %s", self._name, err
            )

        _LOGGER.debug(
            "Subscribed to %s IQOS notify channel(s) for %s (%s)",
            len(self._notify_chars),
            self._name,
            self._address,
        )

    async def disconnect(self) -> None:
        """Unsubscribe and drop the link."""
        client = self._client
        self._client = None
        if client is None:
            return

        for characteristic in self._notify_chars:
            try:
                await client.stop_notify(characteristic)
            except Exception as err:  # noqa: BLE001 - teardown must not mask errors
                _LOGGER.debug(
                    "Failed to stop IQOS notifications for %s: %s", self._name, err
                )
        self._notify_chars = []

        try:
            await client.disconnect()
        except Exception as err:  # noqa: BLE001 - teardown must not mask errors
            _LOGGER.debug("Failed to disconnect IQOS %s: %s", self._name, err)
        _LOGGER.debug("Disconnected from IQOS %s (%s)", self._name, self._address)

    def _disconnected(self, _client: BleakClientWithServiceCache) -> None:
        """Handle an unexpected disconnection."""
        self._client = None
        pending = self._pending
        if pending is not None:
            _matcher, waiter = pending
            if not waiter.done():
                waiter.set_exception(
                    IqosNotConnectedError(f"{self._name} disconnected mid-request")
                )
        _LOGGER.debug("IQOS %s (%s) disconnected", self._name, self._address)
        self._on_disconnect()

    def _notification(self, _sender: Any, data: bytearray) -> None:
        """Route an incoming frame to its waiter, or treat it as an event."""
        payload = bytes(data)
        _LOGGER.debug(
            "IQOS %s (%s) notification: %s",
            self._name,
            self._address,
            payload.hex(" "),
        )

        pending = self._pending
        if pending is not None:
            matcher, waiter = pending
            if not waiter.done():
                if matcher is None or matcher(payload):
                    waiter.set_result(payload)
                    return
                # A frame arriving while a request is in flight is almost always
                # that request's reply in a shape we do not recognise. Feeding it
                # to the event handler would make it look like the device pushed
                # a state change, which schedules another read, which sends the
                # same command again — a self-sustaining loop. Drop it instead.
                _LOGGER.debug(
                    "IQOS %s (%s) unmatched frame while a request was in flight: %s",
                    self._name,
                    self._address,
                    payload.hex(" "),
                )
                return

        self._on_event(payload)

    async def send(self, command: bytes) -> None:
        """Send a command that does not require a response frame."""
        _LOGGER.debug(
            "IQOS %s (%s) write: %s",
            self._name,
            self._address,
            command.hex(" "),
        )
        await self.client.write_gatt_char(
            SCP_CONTROL_CHARACTERISTIC_UUID, command, response=True
        )

    async def request(
        self,
        command: bytes,
        matcher: FrameMatcher | None = None,
        timeout: float = RESPONSE_TIMEOUT,
    ) -> bytes:
        """Send a command and wait for its matching response frame."""
        async with self._request_lock:
            waiter: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
            self._pending = (matcher, waiter)
            try:
                await self.send(command)
                response = await asyncio.wait_for(waiter, timeout)
            except TimeoutError as err:
                _LOGGER.debug(
                    "No IQOS response for %s (%s) after %.1fs (command %s)",
                    self._name,
                    self._address,
                    timeout,
                    command.hex(" "),
                )
                raise IqosConnectionError(
                    f"no IQOS response notification received for {self._name}"
                ) from err
            finally:
                self._pending = None

            _LOGGER.debug(
                "IQOS %s (%s) response: %s",
                self._name,
                self._address,
                response.hex(" "),
            )
            return response

    async def read_battery_level(self) -> int:
        """Read battery level from the IQOS GATT characteristic."""
        return parse_battery_level(
            bytes(await self.client.read_gatt_char(BATTERY_CHARACTERISTIC_UUID))
        )

    async def read_device_info(self) -> DeviceInfo:
        """Read standard BLE Device Information characteristics."""
        return DeviceInfo(
            model_number=await self._read_text(MODEL_NUMBER_CHARACTERISTIC_UUID),
            serial_number=await self._read_text(SERIAL_NUMBER_CHARACTERISTIC_UUID),
            software_revision=await self._read_text(
                SOFTWARE_REVISION_CHARACTERISTIC_UUID
            ),
            manufacturer_name=await self._read_text(
                MANUFACTURER_NAME_CHARACTERISTIC_UUID
            ),
        )

    async def _read_text(self, characteristic_uuid: str) -> str | None:
        """Read and decode an optional GATT text characteristic."""
        try:
            value = await self.client.read_gatt_char(characteristic_uuid)
        except Exception as err:  # noqa: BLE001 - optional characteristic
            _LOGGER.debug(
                "Could not read IQOS characteristic %s from %s: %s",
                characteristic_uuid,
                self._name,
                err,
            )
            return None
        return bytes(value).decode(errors="replace").strip("\x00") or None

    def _log_last_service_info(self, action: str) -> None:
        """Log Home Assistant's last Bluetooth advertisement for the IQOS."""
        service_info = bluetooth.async_last_service_info(
            self._hass, self._address, connectable=True
        )
        if service_info is None:
            _LOGGER.debug(
                "%s IQOS %s (%s) without cached connectable service info",
                action,
                self._name,
                self._address,
            )
            return

        _LOGGER.debug(
            (
                "%s IQOS %s (%s): source=%s name=%s rssi=%s connectable=%s "
                "service_uuids=%s manufacturer_ids=%s"
            ),
            action,
            self._name,
            self._address,
            service_info.source,
            service_info.name,
            service_info.rssi,
            service_info.connectable,
            service_info.service_uuids,
            list(service_info.manufacturer_data),
        )


class IqosDeviceClient:
    """High-level IQOS operations over one persistent connection."""

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        name: str,
        on_event: Callable[[bytes], None],
        on_disconnect: Callable[[], None],
        status_commands: dict[int, bytes] | None = None,
        model_hint: DeviceModel | None = None,
        model_hint_name: str | None = None,
    ) -> None:
        """Initialize the client."""
        self._hass = hass
        self.address = address
        self.name = name
        # What the config entry already knows about this device, used when the
        # advertised name does not identify the model.
        self._model_hint = model_hint
        self._model_hint_name = model_hint_name
        self._connection = IqosConnection(
            hass, address, name, on_event, on_disconnect
        )
        # The discovered checksum is cached across connections: rediscovery costs
        # up to 16 round trips per toggle.
        self._status_commands = dict(
            status_commands
            or {
                AUTOSTART_STATUS_SUBTYPE: LOAD_AUTOSTART_COMMAND,
                SMARTGESTURE_STATUS_SUBTYPE: LOAD_SMARTGESTURE_COMMAND,
            }
        )
        self._static: _StaticInfo | None = None
        # Subtypes whose checksum discovery already failed on this connection.
        # Some firmwares answer none of the candidates; retrying all 16 on every
        # settings refresh would stall telemetry for seconds at a time.
        self._toggle_discovery_failed: set[int] = set()

    @property
    def connected(self) -> bool:
        """Return true while the GATT link is up."""
        return self._connection.connected

    @property
    def status_commands(self) -> dict[int, bytes]:
        """Return the currently known toggle-status commands."""
        return dict(self._status_commands)

    def set_model_hint(self, model: DeviceModel) -> None:
        """Record the best known model, e.g. from a restored snapshot.

        Not every IQOS advertises a name that identifies it — this one reports
        its MAC address and a model number of `M0021` — so the persisted
        snapshot can be the only reliable record of which model this is.
        """
        if model is not DeviceModel.UNKNOWN:
            self._model_hint = model

    def ble_device(self) -> Any | None:
        """Return the currently reachable connectable BLE device."""
        return self._connection.ble_device()

    async def async_connect(self) -> None:
        """Open the persistent connection."""
        await self._connection.connect()

    async def async_disconnect(self) -> None:
        """Close the persistent connection."""
        self._static = None
        self._toggle_discovery_failed.clear()
        await self._connection.disconnect()

    def observed_name_and_rssi(self) -> tuple[str, int | None]:
        """Return the advertised name and RSSI from Home Assistant's cache."""
        service_info = bluetooth.async_last_service_info(
            self._hass, self.address, connectable=True
        )
        name = (
            getattr(service_info, "name", None)
            or getattr(getattr(service_info, "device", None), "name", None)
            or self.name
        )
        rssi = getattr(service_info, "rssi", None)
        if rssi is not None and rssi <= WEAK_RSSI_THRESHOLD:
            _LOGGER.debug(
                "IQOS %s (%s) RSSI is weak (%s dBm); the link may be unstable",
                self.name,
                self.address,
                rssi,
            )
        return name, rssi

    async def async_read_static(self) -> _StaticInfo:
        """Read the immutable device facts once per connection."""
        if self._static is not None:
            return self._static

        name, _rssi = self.observed_name_and_rssi()
        device_info = await self._optional(
            self._connection.read_device_info, DeviceInfo()
        )
        static = _StaticInfo(device_info=device_info or DeviceInfo())
        # Try every candidate rather than `a or b or c`: the configured name is
        # often just the MAC address, which is truthy but identifies nothing, so
        # a single short-circuit chain never reaches the useful values. Getting
        # this wrong leaves the model UNKNOWN, which silently disables every
        # capability-gated read (brightness, FlexPuff, vibration, ...).
        static.model = DeviceModel.UNKNOWN
        for candidate in (
            name,
            self._model_hint_name,
            static.device_info.model_number,
            static.device_info.serial_number,
        ):
            static.model = model_from_local_name(candidate)
            if static.model is not DeviceModel.UNKNOWN:
                break
        if static.model is DeviceModel.UNKNOWN and self._model_hint is not None:
            static.model = self._model_hint
        static.product_number = await self._optional(
            lambda: self._read_product_number(ProductNumberKind.STICK)
        )
        static.stick_firmware = await self._optional(
            lambda: self._read_firmware(FirmwareKind.STICK)
        )
        if static.model.supports_holder_features:
            static.holder_product_number = await self._optional(
                lambda: self._read_product_number(ProductNumberKind.HOLDER)
            )
            static.holder_firmware = await self._optional(
                lambda: self._read_firmware(FirmwareKind.HOLDER)
            )

        # Only cache a positive identification. Caching an UNKNOWN model would
        # disable every capability-gated read for the rest of the connection.
        if static.model is not DeviceModel.UNKNOWN:
            self._static = static
        return static

    async def async_read_telemetry(self) -> IqosData:
        """Read the fast-changing values over the open connection."""
        static = await self.async_read_static()
        name, rssi = self.observed_name_and_rssi()

        data = IqosData(
            address=self.address,
            name=name,
            model=static.model,
            rssi=rssi,
            device_info=static.device_info,
            product_number=static.product_number,
            holder_product_number=static.holder_product_number,
            stick_firmware=static.stick_firmware,
            holder_firmware=static.holder_firmware,
            connected=self.connected,
        )

        data.battery_level = await self._optional(self._connection.read_battery_level)

        diagnosis = DiagnosticData()
        for command, header in (
            (LOAD_TELEMETRY_COMMAND, TELEMETRY_RESPONSE_HEADER),
            (LOAD_TIMESTAMP_COMMAND, TIMESTAMP_RESPONSE_HEADERS),
            (LOAD_BATTERY_VOLTAGE_COMMAND, BATTERY_VOLTAGE_RESPONSE_HEADER),
        ):
            frame = await self._optional(
                lambda command=command, header=header: self._connection.request(
                    command, header_matcher(header)
                )
            )
            if frame is None:
                continue
            try:
                diagnosis = parse_diagnosis_response(frame, diagnosis)
            except Exception as err:  # noqa: BLE001 - a bad frame is not fatal
                _LOGGER.debug("Ignoring malformed IQOS diagnosis frame: %s", err)

        data.total_smoking_count = diagnosis.total_smoking_count
        data.days_used = diagnosis.days_used
        data.battery_voltage = diagnosis.battery_voltage
        return data

    async def async_read_settings(self, data: IqosData) -> IqosData:
        """Read the user settings into an existing snapshot."""
        model = data.model
        if model.supports_brightness:
            data.brightness = await self._optional(self._read_brightness)
        if model.supports_flexpuff:
            data.flexpuff = await self._optional(self._read_flexpuff)
        if model.supports_flexbattery:
            data.flexbattery_mode = await self._optional(self._read_flexbattery_mode)
            data.pause_mode = await self._optional(self._read_pause_mode)
        if model.supports_autostart:
            data.autostart = await self._optional(self._read_autostart)
        if model.supports_smartgesture:
            data.smartgesture = await self._optional(self._read_smartgesture)
        if model.supports_vibration:
            settings = await self._optional(
                lambda: self._read_vibration_settings(model)
            )
            if settings is not None:
                data.vibration_heating_start = settings.heating_start
                data.vibration_starting_to_use = settings.starting_to_use
                data.vibration_puff_end = settings.puff_end
                data.vibration_manually_terminated = settings.manually_terminated
                data.vibration_charging_start = settings.charging_start
        return data

    async def async_set_brightness(self, level: str) -> None:
        """Set LED brightness."""
        await self._send_commands(brightness_commands(level))

    async def async_set_flexpuff(self, enabled: bool) -> None:
        """Enable or disable FlexPuff."""
        await self._send_commands((flexpuff_command(enabled),))

    async def async_set_flexbattery_mode(self, mode: str) -> None:
        """Set FlexBattery mode."""
        await self._send_commands(
            (flexbattery_mode_command(mode), LOAD_FLEXBATTERY_COMMAND)
        )

    async def async_set_pause_mode(self, enabled: bool) -> None:
        """Enable or disable Pause Mode."""
        await self._send_commands((pausemode_command(enabled), LOAD_PAUSEMODE_COMMAND))

    async def async_set_autostart(self, enabled: bool) -> None:
        """Enable or disable Auto Start."""
        await self._send_commands((autostart_command(enabled),))

    async def async_set_smartgesture(self, enabled: bool) -> None:
        """Enable or disable Smart Gesture."""
        await self._send_commands((smartgesture_command(enabled),))

    async def async_set_vibration_setting(
        self, current: IqosData, key: str, enabled: bool
    ) -> None:
        """Update one vibration setting while preserving the other settings."""
        settings = VibrationSettings(
            heating_start=current.vibration_heating_start or False,
            starting_to_use=current.vibration_starting_to_use or False,
            puff_end=current.vibration_puff_end or False,
            manually_terminated=current.vibration_manually_terminated or False,
            charging_start=(
                current.vibration_charging_start
                if current.model.supports_charge_start_vibration
                else None
            ),
        )
        settings = VibrationSettings(
            heating_start=enabled if key == "heating_start" else settings.heating_start,
            starting_to_use=(
                enabled if key == "starting_to_use" else settings.starting_to_use
            ),
            puff_end=enabled if key == "puff_end" else settings.puff_end,
            manually_terminated=(
                enabled
                if key == "manually_terminated"
                else settings.manually_terminated
            ),
            charging_start=(
                enabled if key == "charging_start" else settings.charging_start
            ),
        )
        await self._send_commands(vibration_commands(settings, current.model))

    async def async_find_my_iqos(self) -> None:
        """Vibrate the device briefly so it can be located."""
        await self._send_commands((START_VIBRATE_COMMAND,))
        try:
            await asyncio.sleep(FIND_MY_IQOS_SECONDS)
        finally:
            await self._send_commands((STOP_VIBRATE_COMMAND,))

    async def async_lock(self) -> None:
        """Lock the device."""
        await self._send_commands(LOCK_COMMANDS)

    async def async_unlock(self) -> None:
        """Unlock the device."""
        await self._send_commands(UNLOCK_COMMANDS)

    async def _send_commands(self, commands: tuple[bytes, ...]) -> None:
        """Send a command sequence over the persistent connection."""
        if not self.connected:
            raise IqosNotConnectedError(
                f"{self.name} is not connected; command not sent"
            )
        _LOGGER.debug(
            "Sending %s IQOS command(s) to %s (%s)",
            len(commands),
            self.name,
            self.address,
        )
        for command in commands:
            await self._connection.send(command)

    async def _read_product_number(self, kind: ProductNumberKind) -> str:
        """Read a product number."""
        frame = await self._connection.request(
            product_number_command(kind),
            parser_matcher(lambda value: parse_product_number(value, kind)),
        )
        return parse_product_number(frame, kind)

    async def _read_firmware(self, kind: FirmwareKind) -> str:
        """Read firmware version."""
        command = (
            LOAD_STICK_FIRMWARE_VERSION_COMMAND
            if kind is FirmwareKind.STICK
            else LOAD_HOLDER_FIRMWARE_VERSION_COMMAND
        )
        frame = await self._connection.request(
            command, parser_matcher(lambda value: parse_firmware_version(value, kind))
        )
        return parse_firmware_version(frame, kind)

    async def _read_brightness(self) -> str:
        """Read brightness."""
        return parse_brightness_response(
            await self._connection.request(
                LOAD_BRIGHTNESS_COMMAND, parser_matcher(parse_brightness_response)
            )
        )

    async def _read_flexpuff(self) -> bool:
        """Read FlexPuff state."""
        return parse_flexpuff_response(
            await self._connection.request(
                LOAD_FLEXPUFF_COMMAND, parser_matcher(parse_flexpuff_response)
            )
        )

    async def _read_flexbattery_mode(self) -> str:
        """Read FlexBattery mode."""
        return parse_flexbattery_mode_response(
            await self._connection.request(
                LOAD_FLEXBATTERY_COMMAND, parser_matcher(parse_flexbattery_mode_response)
            )
        )

    async def _read_pause_mode(self) -> bool:
        """Read Pause Mode state."""
        # Pause Mode shares the `00 08 87 24` toggle header with Auto Start and
        # Smart Gesture, so the matcher has to pin the subtype byte too —
        # otherwise a pushed Auto Start frame could be mistaken for this reply.
        return parse_pausemode_response(
            await self._connection.request(
                LOAD_PAUSEMODE_COMMAND,
                parser_matcher(
                    lambda value: parse_toggle_status_response(
                        value, PAUSEMODE_STATUS_SUBTYPE
                    )
                ),
            )
        )

    async def _read_autostart(self) -> bool:
        """Read Auto Start state."""
        return parse_autostart_response(
            await self._read_toggle_status(AUTOSTART_STATUS_SUBTYPE)
        )

    async def _read_smartgesture(self) -> bool:
        """Read Smart Gesture state."""
        return parse_smartgesture_response(
            await self._read_toggle_status(SMARTGESTURE_STATUS_SUBTYPE)
        )

    async def _read_toggle_status(self, subtype: int) -> bytes:
        """Read a toggle state, discovering the checksum only when needed."""
        matcher = parser_matcher(
            lambda value: parse_toggle_status_response(value, subtype)
        )
        command = self._status_commands[subtype]
        try:
            return await self._connection.request(
                command, matcher, STATUS_RESPONSE_TIMEOUT
            )
        except IqosNotConnectedError:
            raise
        except Exception:  # noqa: BLE001 - fall through to discovery
            pass

        if subtype in self._toggle_discovery_failed:
            raise IqosConnectionError(
                f"IQOS toggle subtype {subtype} is unsupported on this connection"
            )

        for checksum in STATUS_CHECKSUM_CANDIDATES:
            candidate = toggle_status_command(subtype, checksum)
            try:
                frame = await self._connection.request(
                    candidate, matcher, STATUS_RESPONSE_TIMEOUT
                )
            except IqosNotConnectedError:
                raise
            except Exception:  # noqa: BLE001 - try the next candidate
                continue
            self._status_commands[subtype] = candidate
            _LOGGER.debug(
                "Discovered IQOS toggle checksum 0x%02X for subtype %s",
                checksum,
                subtype,
            )
            return frame

        self._toggle_discovery_failed.add(subtype)
        _LOGGER.debug(
            "No IQOS toggle checksum answered for subtype %s; "
            "not retrying until the next connection",
            subtype,
        )
        raise IqosConnectionError(f"unable to read IQOS toggle subtype {subtype}")

    async def _read_vibration_settings(self, model: DeviceModel) -> VibrationSettings:
        """Read vibration settings."""
        charging_start = None
        if model.supports_charge_start_vibration:
            charging_start = parse_charge_start_vibration_response(
                await self._connection.request(
                    LOAD_VIBRATE_CHARGE_START_COMMAND,
                    parser_matcher(parse_charge_start_vibration_response),
                )
            )
        main_settings = parse_vibration_settings_response(
            await self._connection.request(
                LOAD_VIBRATION_SETTINGS_COMMAND,
                parser_matcher(
                    lambda value: parse_vibration_settings_response(value, model)
                ),
            ),
            model,
        )
        return VibrationSettings(
            heating_start=main_settings.heating_start,
            starting_to_use=main_settings.starting_to_use,
            puff_end=main_settings.puff_end,
            manually_terminated=main_settings.manually_terminated,
            charging_start=charging_start,
        )

    async def _optional(
        self,
        value_or_call: Awaitable[_T] | Callable[[], Awaitable[_T]],
        default: _T | None = None,
    ) -> _T | None:
        """Run an optional read and return default on failure."""
        try:
            if callable(value_or_call):
                return await value_or_call()
            return await value_or_call
        except IqosNotConnectedError:
            raise
        except Exception as err:  # noqa: BLE001 - optional reads degrade quietly
            _LOGGER.debug("Optional IQOS read failed for %s: %s", self.name, err)
            return default


def frame_suggests_state_change(frame: bytes) -> bool:
    """Return true if an unsolicited frame implies the device state moved on.

    Diagnosis frames carry telemetry directly. Anything else on the push channel
    still means "something happened", which is worth a telemetry re-read.
    """
    return diagnosis_response_header(frame) in DIAGNOSIS_RESPONSE_HEADERS
