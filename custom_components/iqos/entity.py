"""Shared IQOS entity helpers."""

from __future__ import annotations

from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN, MANUFACTURER, STALE_DATA_GRACE
from .coordinator import IqosCoordinator
from .protocol import DeviceModel


class IqosEntity(CoordinatorEntity[IqosCoordinator]):
    """Base class for IQOS entities."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: IqosCoordinator, key: str) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.address}_{key}".lower()

    @property
    def available(self) -> bool:
        """Return whether the last known state is still meaningful.

        An IQOS only advertises in bursts, so a disconnected stick is normal
        rather than a fault. Flipping every entity to `unavailable` on each gap
        would punch holes in recorder history and feed `unknown` into anything
        derived from these sensors, so the last snapshot is kept for a grace
        period instead.

        Availability also requires the device to have answered at least once.
        Seeing an advertisement proves the stick is nearby, not that any value
        has been read — going available on that alone would publish `unknown`
        for the seconds before the first read lands, resetting utility meters.
        """
        if self.coordinator.data is None or not self.coordinator.has_device_data:
            return False
        if self.coordinator.connected:
            return True

        last_seen = self.coordinator.last_seen
        if last_seen is None:
            return False
        return dt_util.utcnow() - last_seen <= STALE_DATA_GRACE

    @property
    def device_info(self) -> DeviceInfo:
        """Return Home Assistant device information."""
        data = self.coordinator.data
        model = data.model.display_name if data else None
        if model is None:
            model = DeviceModel.UNKNOWN.display_name

        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.address)},
            connections={(CONNECTION_BLUETOOTH, self.coordinator.address)},
            name=self.coordinator.device_name,
            manufacturer=MANUFACTURER,
            model=model,
            serial_number=data.device_info.serial_number if data else None,
            sw_version=data.stick_firmware if data else None,
        )

