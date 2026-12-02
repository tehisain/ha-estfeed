"""Shared base entity for the Estfeed integration."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import MeteringPoint
from .const import ATTRIBUTION, DOMAIN
from .coordinator import EstfeedCoordinator


class EstfeedEntity(CoordinatorEntity[EstfeedCoordinator]):
    """Base entity sharing device metadata and attribution across platforms."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True

    def __init__(self, coordinator: EstfeedCoordinator, meter: MeteringPoint) -> None:
        super().__init__(coordinator)
        self._meter = meter

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._meter.eic)},
            name=f"{self.coordinator.slug} ({self._meter.eic})",
            manufacturer="Elering Estfeed",
            model=self._meter.commodity_type.value,
        )
