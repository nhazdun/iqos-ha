"""Tests for the IQOS BLE transport layer.

`device.py` imports Home Assistant and bleak, neither of which is available in a
bare checkout, so the handful of modules it touches are stubbed before import.
Only the pure logic — frame routing, snapshot merging, persistence — is covered.
"""

from __future__ import annotations

import asyncio
from importlib import util
from pathlib import Path
import sys
import types
import unittest

_ROOT = Path(__file__).parents[1] / "custom_components" / "iqos"


def _stub(name: str, **attributes: object) -> types.ModuleType:
    """Register a stub module so `device.py` can be imported standalone."""
    module = types.ModuleType(name)
    for key, value in attributes.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


class _FakeClient:
    """Stand-in for BleakClientWithServiceCache."""


_stub("bleak_retry_connector")
sys.modules["bleak_retry_connector"].BleakClientWithServiceCache = _FakeClient
sys.modules["bleak_retry_connector"].establish_connection = lambda *a, **k: None

_stub("homeassistant")
_stub("homeassistant.components")
_stub(
    "homeassistant.components.bluetooth",
    async_ble_device_from_address=lambda *a, **k: None,
    async_last_service_info=lambda *a, **k: None,
)
sys.modules["homeassistant.components"].bluetooth = sys.modules[
    "homeassistant.components.bluetooth"
]
_stub("homeassistant.core", HomeAssistant=object)

_PROTOCOL_SPEC = util.spec_from_file_location("iqos_protocol", _ROOT / "protocol.py")
assert _PROTOCOL_SPEC and _PROTOCOL_SPEC.loader
protocol = util.module_from_spec(_PROTOCOL_SPEC)
sys.modules["iqos_protocol"] = protocol
_PROTOCOL_SPEC.loader.exec_module(protocol)

_CONST_SPEC = util.spec_from_file_location("iqos_const", _ROOT / "const.py")
assert _CONST_SPEC and _CONST_SPEC.loader
const = util.module_from_spec(_CONST_SPEC)


# `const.py` only needs Platform from homeassistant.const.
class _Platform:
    SENSOR = "sensor"
    SELECT = "select"
    SWITCH = "switch"
    BUTTON = "button"


_stub("homeassistant.const", Platform=_Platform, CONF_ADDRESS="address", CONF_NAME="name")
sys.modules["iqos_const"] = const
_CONST_SPEC.loader.exec_module(const)

# device.py uses relative imports, so it is loaded as part of a package shim.
_package = types.ModuleType("iqos_pkg")
_package.__path__ = [str(_ROOT)]
sys.modules["iqos_pkg"] = _package
sys.modules["iqos_pkg.protocol"] = protocol
sys.modules["iqos_pkg.const"] = const

_DEVICE_SPEC = util.spec_from_file_location("iqos_pkg.device", _ROOT / "device.py")
assert _DEVICE_SPEC and _DEVICE_SPEC.loader
device = util.module_from_spec(_DEVICE_SPEC)
sys.modules["iqos_pkg.device"] = device
_DEVICE_SPEC.loader.exec_module(device)


def _snapshot(**overrides: object) -> object:
    """Build an IqosData with sensible defaults."""
    defaults = {
        "address": "AA:BB:CC:DD:EE:FF",
        "name": "IQOS ILUMA i PRIME",
        "model": protocol.DeviceModel.ILUMA_I_PRIME,
        "rssi": -60,
        "device_info": protocol.DeviceInfo(serial_number="SN123", model_number="M1"),
    }
    defaults.update(overrides)
    return device.IqosData(**defaults)


class MergeTest(unittest.TestCase):
    """Partial reads must never erase known values."""

    def test_partial_read_keeps_previous_values(self) -> None:
        """A failed telemetry read keeps the last puff count instead of None."""
        previous = _snapshot(total_smoking_count=650, battery_level=80, days_used=42)
        partial = _snapshot(total_smoking_count=None, battery_level=None)

        merged = previous.merged_with(partial)

        self.assertEqual(merged.total_smoking_count, 650)
        self.assertEqual(merged.battery_level, 80)
        self.assertEqual(merged.days_used, 42)

    def test_fresh_values_win(self) -> None:
        """A successful read replaces the previous value."""
        previous = _snapshot(total_smoking_count=650)
        fresh = _snapshot(total_smoking_count=651)

        self.assertEqual(previous.merged_with(fresh).total_smoking_count, 651)

    def test_zero_is_not_treated_as_missing(self) -> None:
        """A genuine zero must survive the merge."""
        previous = _snapshot(battery_level=80)
        fresh = _snapshot(battery_level=0)

        self.assertEqual(previous.merged_with(fresh).battery_level, 0)

    def test_model_survives_an_unknown_read(self) -> None:
        """Losing model detection must not downgrade a known device."""
        previous = _snapshot()
        fresh = _snapshot(model=protocol.DeviceModel.UNKNOWN)

        self.assertIs(
            previous.merged_with(fresh).model, protocol.DeviceModel.ILUMA_I_PRIME
        )

    def test_device_info_fields_are_merged_individually(self) -> None:
        """A blank device-info read keeps the previously known serial number."""
        previous = _snapshot()
        fresh = _snapshot(device_info=protocol.DeviceInfo())

        merged = previous.merged_with(fresh)

        self.assertEqual(merged.device_info.serial_number, "SN123")
        self.assertEqual(merged.device_info.model_number, "M1")


class PersistenceTest(unittest.TestCase):
    """Snapshots survive a Home Assistant restart."""

    def test_round_trip(self) -> None:
        """to_dict/from_dict preserve the values entities read."""
        original = _snapshot(
            total_smoking_count=650,
            battery_level=80,
            battery_voltage=3.9,
            brightness="high",
            flexpuff=True,
            connected=True,
        )

        restored = device.IqosData.from_dict(original.to_dict())

        self.assertEqual(restored.total_smoking_count, 650)
        self.assertEqual(restored.battery_voltage, 3.9)
        self.assertEqual(restored.brightness, "high")
        self.assertTrue(restored.flexpuff)
        self.assertIs(restored.model, protocol.DeviceModel.ILUMA_I_PRIME)
        self.assertEqual(restored.device_info.serial_number, "SN123")

    def test_connection_state_is_not_restored(self) -> None:
        """A stored snapshot must not claim the device is connected."""
        stored = _snapshot(connected=True).to_dict()

        self.assertNotIn("connected", stored)
        self.assertFalse(device.IqosData.from_dict(stored).connected)

    def test_payload_is_json_serialisable(self) -> None:
        """The store only accepts plain JSON types."""
        import json

        json.dumps(_snapshot(total_smoking_count=650).to_dict())

    def test_unknown_model_falls_back(self) -> None:
        """A snapshot written by a future version must not break restore."""
        payload = _snapshot().to_dict()
        payload["model"] = "some_future_model"

        self.assertIs(
            device.IqosData.from_dict(payload).model, protocol.DeviceModel.UNKNOWN
        )


class MatcherTest(unittest.TestCase):
    """Response matchers must not claim frames belonging to other requests."""

    def test_parser_matcher_accepts_only_its_own_frame(self) -> None:
        """The brightness matcher rejects a FlexPuff frame."""
        matcher = device.parser_matcher(protocol.parse_brightness_response)
        brightness = bytes([0x00, 0xC0, 0x86, 0x23, 0x64, 0x00, 0x00, 0x00, 0x00])
        flexpuff = bytes([0x00, 0x90, 0x85, 0x22, 0x03, 0x01, 0x00, 0x00, 0x00])

        self.assertTrue(matcher(brightness))
        self.assertFalse(matcher(flexpuff))

    def test_toggle_subtypes_do_not_collide(self) -> None:
        """Auto Start, Smart Gesture and Pause Mode share a header, not a matcher."""
        autostart_frame = bytes([0x00, 0x08, 0x87, 0x24, 0x01, 0x01, 0x00, 0x00, 0x00])
        pause_frame = bytes([0x00, 0x08, 0x87, 0x24, 0x02, 0x01, 0x00, 0x00, 0x00])

        autostart = device.parser_matcher(
            lambda frame: protocol.parse_toggle_status_response(
                frame, protocol.AUTOSTART_STATUS_SUBTYPE
            )
        )
        pause = device.parser_matcher(
            lambda frame: protocol.parse_toggle_status_response(
                frame, device.PAUSEMODE_STATUS_SUBTYPE
            )
        )

        self.assertTrue(autostart(autostart_frame))
        self.assertFalse(autostart(pause_frame))
        self.assertTrue(pause(pause_frame))
        self.assertFalse(pause(autostart_frame))

    def test_header_matcher_separates_diagnosis_frames(self) -> None:
        """Telemetry and battery-voltage replies are told apart."""
        telemetry = device.header_matcher(protocol.TELEMETRY_RESPONSE_HEADER)
        voltage_frame = bytes([0x00, 0xC0, 0x88, 0x21, 0x00, 0x10, 0x0F])
        telemetry_frame = bytes([0x00, 0xC9, 0x90, 0x22, 0x01, 0x01])

        self.assertTrue(telemetry(telemetry_frame))
        self.assertFalse(telemetry(voltage_frame))

    def test_header_matcher_accepts_a_tuple_of_headers(self) -> None:
        """The timestamp command has two known reply shapes across firmwares."""
        matcher = device.header_matcher(protocol.TIMESTAMP_RESPONSE_HEADERS)
        legacy = bytes([0x00, 0xC0, 0x80, 0x02, 0x2A, 0x00])
        # Observed on ILUMA i PRIME firmware v135.4.3.170.
        device_clock = bytes([0x00, 0xC0, 0x90, 0x0A, 0x00, 0x04, 0xDA, 0x07])
        voltage = bytes([0x00, 0xC0, 0x88, 0x21, 0x00, 0x10, 0x0F])

        self.assertTrue(matcher(legacy))
        self.assertTrue(matcher(device_clock))
        self.assertFalse(matcher(voltage))

    def test_device_clock_frame_yields_no_bogus_values(self) -> None:
        """The clock reply must not be mistaken for a day count."""
        frame = bytes(
            [0x00, 0xC0, 0x90, 0x0A, 0x00, 0x04, 0xDA, 0x07, 0x01, 0x01,
             0xC6, 0x93, 0x32, 0x1F, 0x9E, 0x03]
        )

        parsed = protocol.parse_diagnosis_response(frame)

        self.assertIsNone(parsed.days_used)
        self.assertIsNone(parsed.total_smoking_count)
        self.assertIsNone(parsed.battery_voltage)

    def test_state_change_detection(self) -> None:
        """Diagnosis frames are recognised as carrying state."""
        self.assertTrue(
            device.frame_suggests_state_change(
                bytes([0x00, 0xC9, 0x90, 0x22, 0x01, 0x01])
            )
        )
        self.assertFalse(device.frame_suggests_state_change(bytes([0x00, 0x01])))


class FrameRoutingTest(unittest.IsolatedAsyncioTestCase):
    """Unsolicited frames must not be consumed as request responses."""

    def _connection(self) -> tuple[object, list[bytes]]:
        events: list[bytes] = []
        connection = device.IqosConnection(
            hass=None,
            address="AA:BB:CC:DD:EE:FF",
            name="IQOS",
            on_event=events.append,
            on_disconnect=lambda: None,
        )
        return connection, events

    async def test_unsolicited_frame_goes_to_the_event_handler(self) -> None:
        """A frame arriving with no request in flight is an event."""
        connection, events = self._connection()

        connection._notification(None, bytearray([0x00, 0xC9, 0x90, 0x22, 0x01, 0x01]))

        self.assertEqual(len(events), 1)

    async def test_non_matching_frame_does_not_answer_a_request(self) -> None:
        """A foreign frame never satisfies a waiter expecting something else."""
        connection, events = self._connection()
        waiter: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
        connection._pending = (
            device.parser_matcher(protocol.parse_brightness_response),
            waiter,
        )

        connection._notification(None, bytearray([0x00, 0xC9, 0x90, 0x22, 0x01, 0x01]))

        self.assertFalse(waiter.done())
        self.assertEqual(events, [])

    async def test_unmatched_frame_during_a_request_is_not_an_event(self) -> None:
        """A reply in an unrecognised shape must not look like a device push.

        Routing it to the event handler schedules another read, which resends
        the same command, which produces the same frame — a refresh loop.
        """
        connection, events = self._connection()
        waiter: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
        connection._pending = (
            device.header_matcher(protocol.TELEMETRY_RESPONSE_HEADER),
            waiter,
        )

        # The device-clock reply the ILUMA i firmware sends for the timestamp
        # command, which is not the telemetry header being awaited.
        connection._notification(
            None, bytearray([0x00, 0xC0, 0x90, 0x0A, 0x00, 0x04, 0xDA, 0x07])
        )

        self.assertEqual(events, [])
        self.assertFalse(waiter.done())

    async def test_matching_frame_answers_the_request(self) -> None:
        """The awaited response is delivered and not leaked as an event."""
        connection, events = self._connection()
        waiter: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
        connection._pending = (
            device.parser_matcher(protocol.parse_brightness_response),
            waiter,
        )
        frame = bytes([0x00, 0xC0, 0x86, 0x23, 0x64, 0x00, 0x00, 0x00, 0x00])

        connection._notification(None, bytearray(frame))

        self.assertEqual(await waiter, frame)
        self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
