"""Constants for the IQOS integration."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.const import Platform

DOMAIN = "iqos"

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.SELECT,
    Platform.SWITCH,
    Platform.BUTTON,
]

MANUFACTURER = "Philip Morris International"

CONF_DISCOVERY_NAME = "discovery_name"
CONF_MODEL = "model"

ATTR_ADDRESS = "address"

STORAGE_VERSION = 1
STORAGE_KEY = f"{DOMAIN}.snapshots"

# Snapshots are written through a delayed save so a 30s telemetry cadence does
# not mean a disk write every 30s. Home Assistant flushes pending delayed saves
# on shutdown, so nothing is lost on a clean stop.
SNAPSHOT_SAVE_DELAY = 60.0

# Safety-net only. The integration is push driven: telemetry is refreshed over an
# already-open connection and unsolicited device notifications trigger an
# immediate re-read, so this interval never gates how fresh the data is.
UPDATE_INTERVAL = timedelta(minutes=15)

CONNECT_TIMEOUT = 20.0
RESPONSE_TIMEOUT = 4.0
STATUS_RESPONSE_TIMEOUT = 0.4
FIND_MY_IQOS_SECONDS = 5.0

# How often telemetry (puff count, battery, voltage, days used) is re-read while
# the connection is already established. Cheap: no connect/discovery cost.
TELEMETRY_INTERVAL = 30.0

# User settings change rarely and are re-read after every write, so they only
# need an occasional background refresh to pick up changes made from the phone.
SETTINGS_INTERVAL = 900.0

# Reconnect backoff bounds. The device only accepts connections while it is
# advertising, so a failed attempt backs off instead of hammering the proxy.
RECONNECT_BACKOFF_MIN = 3.0
RECONNECT_BACKOFF_MAX = 300.0

# Unsolicited notifications are coalesced for this long before telemetry is
# re-read, so a burst of frames costs one round trip instead of many.
EVENT_DEBOUNCE = 1.0

# Floor between two telemetry reads. Bounds how much traffic a chatty device can
# provoke while still keeping push latency low.
MIN_REFRESH_INTERVAL = 3.0

# Entities keep their last known value for this long after the device goes out
# of range. Prevents `unknown`/`unavailable` gaps from corrupting long-term
# statistics and utility meters fed by these sensors.
STALE_DATA_GRACE = timedelta(hours=12)
