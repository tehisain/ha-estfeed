"""Estfeed binary_sensor platform: data freshness diagnostic."""

from __future__ import annotations

from datetime import UTC, datetime

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import MeteringPoint
from .const import DATA_FRESH_THRESHOLD, DOMAIN
from .coordinator import EstfeedCoordinator, latest_interval_for_meter
from .entity import EstfeedEntity
from .statistics import eic_suffix


class DataFreshBinarySensor(EstfeedEntity, BinarySensorEntity):
    """ON if the newest cached interval is within DATA_FRESH_THRESHOLD."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "data_fresh"

    def __init__(self, coordinator: EstfeedCoordinator, meter: MeteringPoint) -> None:
        super().__init__(coordinator, meter)
        suffix = eic_suffix(meter.eic)
        self._attr_unique_id = f"{DOMAIN}_{coordinator.slug}_data_fresh_{suffix}"

    @property
    def is_on(self) -> bool | None:
        newest = latest_interval_for_meter(self.coordinator.cache, self._meter.eic)
        if newest is None:
            return None
        return (datetime.now(tz=UTC) - newest) <= DATA_FRESH_THRESHOLD


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: EstfeedCoordinator = (
        entry.runtime_data
        if getattr(entry, "runtime_data", None) is not None
        else hass.data[DOMAIN][entry.entry_id]
    )
    async_add_entities(DataFreshBinarySensor(coordinator, meter) for meter in coordinator.meters)
