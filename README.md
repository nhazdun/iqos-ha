# IQOS for Home Assistant

Custom Home Assistant integration for IQOS ILUMA devices over Bluetooth Low
Energy. It is designed for HACS and uses Home Assistant's Bluetooth stack, so it
works through ESPHome Bluetooth Proxy devices already configured in Home
Assistant. It does not use USB, cloud APIs, the IQOS app, or an external CLI.

## Features

- Multiple IQOS devices, one Home Assistant config entry per device.
- Bluetooth discovery for devices advertising as `IQOS*` or the IQOS core
  service UUID.
- Battery level, battery voltage, puff count, days used, RSSI, firmware and
  product-number sensors.
- Brightness select.
- FlexPuff, FlexBattery, Pause Mode, Auto Start, Smart Gesture and vibration
  setting entities where the detected model supports them.
- Find My IQOS, Lock and Unlock buttons.

## Device Compatibility

The integration exposes the supported entities per detected model:

| Feature | ILUMA i | ILUMA i One | ILUMA i Prime | ILUMA | ILUMA ONE | ILUMA Prime |
|---|:---:|:---:|:---:|:---:|:---:|:---:|
| Battery Status | yes | yes | yes | yes | yes | yes |
| Device Info | yes | yes | yes | yes | yes | yes |
| Diagnosis | yes | yes | yes | yes | yes | yes |
| Find My IQOS | yes | yes | yes | yes | yes | yes |
| Device Lock/Unlock | yes | yes | yes | yes | yes | yes |
| Vibration Settings | yes | yes | yes | yes | yes | yes |
| Brightness | yes | yes | yes | yes | yes | yes |
| Auto Start | yes | yes | yes | no | no | no |
| Smart Gesture | yes | yes | yes | yes | no | yes |
| Flex Puff | yes | no | yes | no | no | no |
| Flex Battery | yes | no | yes | no | no | no |

Holder-based models expose the extra charge-start vibration setting.

## Installation with HACS

1. In HACS, add this repository as a custom repository of type `Integration`.
   Use this URL: `https://github.com/ugd/iqos-ha`
2. Install the `IQOS` integration.
3. Restart Home Assistant.
4. Go to **Settings > Devices & services > Add integration > IQOS**.
5. Read the pairing guide shown in the IQOS setup wizard.
6. Select **Search Bluetooth devices**.
7. Wait for the Bluetooth scan to finish.
8. Pick the discovered IQOS device from the list.
9. If no IQOS device is found, check the nearby Bluetooth devices shown by the
   wizard. If the proxy sees other devices but not the IQOS, restart the IQOS
   and retry. If you recognize the IQOS in the nearby list, select it manually.
10. Keep each IQOS device nearby and awake while adding it.

## Bluetooth Proxy

This integration is intended to work through Home Assistant's Bluetooth manager.
For an ESPHome Bluetooth Proxy, make sure the proxy has active BLE/GATT
connections enabled. Recent ESPHome versions default `bluetooth_proxy.active` to
`true`, but older or custom YAML may need it explicitly:

```yaml
esp32_ble_tracker:

bluetooth_proxy:
  active: true
```

In Home Assistant, the ESPHome device should be online and visible under
**Settings > Devices & services > Bluetooth**. If you add multiple IQOS devices,
keep them close enough to a proxy and avoid polling too aggressively because
ESP32 proxies have a limited number of simultaneous active BLE connections.

The setup wizard checks that Home Assistant has at least one connectable
Bluetooth scanner/proxy before it searches for IQOS devices. The scan result
also shows nearby connectable Bluetooth advertisements with name, address, RSSI,
service UUIDs, and manufacturer IDs. If the precheck fails, verify that:

- The ESPHome proxy is online in Home Assistant.
- `bluetooth_proxy.active` is enabled.
- The proxy appears under **Settings > Devices & services > Bluetooth**.
- Home Assistant was restarted after adding or updating the proxy.

## Debug Logging

If the IQOS is discovered but setup fails during connection, enable debug
logging and retry the setup:

```yaml
logger:
  default: info
  logs:
    custom_components.iqos: debug
    bleak_retry_connector: debug
    homeassistant.components.bluetooth: debug
    homeassistant.components.esphome.bluetooth: debug
```

Useful log lines include the IQOS address, Bluetooth proxy source, RSSI, service
UUIDs, connection stage, command writes, notifications, and GATT connection
errors. A very low RSSI, such as around `-96`, usually means the proxy can see
advertisements but cannot keep a stable GATT connection.

## Put IQOS In Bluetooth Pairing Mode

Home Assistant does not need classic phone-style pairing, but the IQOS device
must be awake and advertising/connectable so the Bluetooth proxy can see it.
Add one IQOS at a time and keep other IQOS devices switched off or farther away
during setup. The setup wizard shows these instructions before Bluetooth
scanning starts, scans for a short window, then lists the IQOS devices it found.
It does not connect to every nearby Bluetooth device automatically; unknown
devices are shown as diagnostics and can be selected manually only if you
recognize the IQOS.

For IQOS ILUMA / ILUMA i / ILUMA ONE devices:

1. Keep the IQOS close to the Bluetooth proxy.
2. Turn the device on: press and hold the ON/OFF button for about 4 seconds,
   then release.
3. Wait for the device lights to turn on slowly or pulse.
4. In Home Assistant, go to **Settings > Devices & services > Add integration >
   IQOS**.
5. Select **Search Bluetooth devices**.

If the device does not appear, reset Bluetooth advertising and retry quickly:

1. Press the device button twice quickly.
2. Press it a third time and hold until the LEDs pulse.
3. Keep the IQOS close to the Bluetooth proxy.
4. Start **Search Bluetooth devices** again immediately.

If the device does not appear:

- Move it closer to the ESPHome Bluetooth Proxy.
- Make sure `bluetooth_proxy.active` is enabled.
- Remove old IQOS Bluetooth pairings from phones/computers nearby.
- Do not connect it from phone or computer Bluetooth Settings before adding it
  in Home Assistant.
- Restart the IQOS and retry the add flow.
- Add only one IQOS at a time.

The IQOS App/WebApp is not required for this integration. If you use it only to
confirm that the IQOS can enter Bluetooth setup mode, start **Add device** /
**Connect device** there, but do not finish pairing from the phone's Bluetooth
Settings. On iPhone, the IQOS WebApp may need a Web Bluetooth browser such as
Bluefy in countries where Safari/Chrome cannot use Web Bluetooth.

Older IQOS models with a dedicated Bluetooth button can use that button instead:
press the Bluetooth button for about 3 seconds until the Bluetooth status light
blinks, then start the Home Assistant add flow.

## How updates arrive

The integration is push driven. It keeps one BLE connection open to the device —
the same approach the official IQOS mobile app takes — and:

- subscribes to the SCP control characteristic **and** the device's system-status
  channel, so state changes are pushed instead of polled;
- re-reads telemetry immediately when the device pushes a frame, and otherwise
  every 30 seconds over the already-open connection;
- reconnects with exponential backoff, waking instantly when Home Assistant sees
  a Bluetooth advertisement from the device.

Because the connection is only opened while the device is actually advertising,
no Bluetooth proxy connection slot is held while the IQOS is asleep or away.

Immutable facts (model, serial, firmware, product numbers) are read once per
connection rather than on every cycle, and the discovered toggle-status checksum
is cached, so a refresh costs a handful of round trips instead of ~25.

## Notes

A single IQOS normally accepts one BLE connection at a time. While Home
Assistant holds the connection, the official mobile app may not be able to
connect, and vice versa.

The last known state is stored and restored across restarts, and a partial read
never overwrites a good value with `unknown`. This keeps recorder history,
long-term statistics, and utility meters fed by these sensors continuous even
when the device drops out for a while. Entities only go unavailable after the
device has been unreachable for 12 hours.

The device protocol source of truth is the GPL-3.0
[`hauntedfail/iqos`](https://github.com/hauntedfail/iqos) Rust crate. It owns
the IQOS BLE UUIDs, command encoding, response parsing, and capability matrix.
This Home Assistant integration keeps a Python port of the protocol layer so it
can remain installable through HACS without compiling or packaging a Rust
extension for every Home Assistant platform.
