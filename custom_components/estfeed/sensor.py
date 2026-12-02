"""Estfeed sensor entities and lagging-period helpers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import AccountingInterval, MeteringPoint, interval_value
from .const import DOMAIN, CommodityType, Kind
from .coordinator import EstfeedCoordinator, latest_interval_for_meter
from .entity import EstfeedEntity
from .statistics import eic_suffix

if TYPE_CHECKING:
    from collections import deque
    from collections.abc import Callable, Iterable


class LaggingPeriod(StrEnum):
    TODAY = "today"
    YESTERDAY = "yesterday"
    MONTH_TO_DATE = "month_to_date"
    PREVIOUS_MONTH = "previous_month"


def window_for_period(
    period: LaggingPeriod, *, now: datetime, tz: ZoneInfo
) -> tuple[datetime, datetime]:
    """Return [start, end) for the given period in the given tz."""
    local_now = now.astimezone(tz)
    today_local = datetime(local_now.year, local_now.month, local_now.day, tzinfo=tz)
    if period == LaggingPeriod.TODAY:
        return today_local, local_now
    if period == LaggingPeriod.YESTERDAY:
        return today_local - timedelta(days=1), today_local
    if period == LaggingPeriod.MONTH_TO_DATE:
        month_start = today_local.replace(day=1)
        return month_start, local_now
    if period == LaggingPeriod.PREVIOUS_MONTH:
        first_of_this_month = today_local.replace(day=1)
        last_month_end = first_of_this_month
        last_month_start = (first_of_this_month - timedelta(days=1)).replace(day=1)
        return last_month_start, last_month_end
    raise ValueError(f"unknown period: {period}")


def sum_for_period(
    intervals: Iterable[AccountingInterval],
    kind: Kind,
    period: LaggingPeriod,
    *,
    now: datetime,
    tz: ZoneInfo,
) -> float:
    """Sum kWh/m³ values that fall within the given local period."""
    start_local, end_local = window_for_period(period, now=now, tz=tz)
    start_utc = start_local.astimezone(now.tzinfo or ZoneInfo("UTC"))
    end_utc = end_local.astimezone(now.tzinfo or ZoneInfo("UTC"))
    total = 0.0
    for ival in intervals:
        if start_utc <= ival.period_start < end_utc:
            v = interval_value(ival, kind)
            if v is not None:
                total += float(v)
    return total


def sum_cost_for_period(
    intervals: Iterable[AccountingInterval],
    kind: Kind,
    period: LaggingPeriod,
    *,
    now: datetime,
    tz: ZoneInfo,
    price_lookup: Callable[[datetime], float | None],
    tariff: Callable[[float], float],
) -> float:
    """Sum EUR cost/compensation for intervals falling in the given local period."""
    start_local, end_local = window_for_period(period, now=now, tz=tz)
    start_utc = start_local.astimezone(now.tzinfo or ZoneInfo("UTC"))
    end_utc = end_local.astimezone(now.tzinfo or ZoneInfo("UTC"))
    total = 0.0
    for ival in intervals:
        if start_utc <= ival.period_start < end_utc:
            v = interval_value(ival, kind)
            if v is None:
                continue
            price = price_lookup(ival.period_start)
            if price is None:
                continue
            total += float(v) * tariff(price)
    return total


class LaggingSensor(EstfeedEntity, SensorEntity):
    """A consumption/production total over today / yesterday / MTD / previous month."""

    def __init__(
        self,
        coordinator: EstfeedCoordinator,
        meter: MeteringPoint,
        kind: Kind,
        period: LaggingPeriod,
        multi_meter: bool = False,
    ) -> None:
        super().__init__(coordinator, meter)
        del multi_meter
        self._kind = kind
        self._period = period
        suffix = eic_suffix(meter.eic)
        self._attr_unique_id = f"{DOMAIN}_{coordinator.slug}_{kind.value}_{period.value}_{suffix}"
        self._attr_translation_key = f"{kind.value}_{period.value}"
        self._attr_device_class = SensorDeviceClass.ENERGY
        if meter.commodity_type == CommodityType.ELECTRICITY:
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        else:
            self._attr_device_class = SensorDeviceClass.GAS
            self._attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
        # Production sensors disabled by default (most users don't generate).
        if kind == Kind.PRODUCTION:
            self._attr_entity_registry_enabled_default = False

    @property
    def _bucket(self) -> deque[AccountingInterval] | tuple[AccountingInterval, ...]:
        bucket = self.coordinator.cache.get((self._meter.eic, self._kind))
        return bucket if bucket is not None else ()

    @property
    def available(self) -> bool:
        return bool(self.coordinator.cache_warmed and self._bucket)

    @property
    def native_value(self) -> float:
        bucket = self._bucket
        tz = ZoneInfo(self.coordinator.hass.config.time_zone or "UTC")
        now = datetime.now(tz=UTC)
        return round(sum_for_period(bucket, self._kind, self._period, now=now, tz=tz), 3)

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        tz = ZoneInfo(self.coordinator.hass.config.time_zone or "UTC")
        now = datetime.now(tz=UTC)
        start, end = window_for_period(self._period, now=now, tz=tz)
        as_of = max((i.period_start for i in self._bucket), default=None)
        return {
            "meter_eic": self._meter.eic,
            "commodity_type": self._meter.commodity_type.value,
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "as_of": as_of.isoformat() if as_of else "",
        }


class CumulativeSinceResetSensor(EstfeedEntity, SensorEntity):
    """Total consumption/production since the last reset.

    Computed by summing raw cache intervals from ``baseline.reset_at`` to
    now, plus ``baseline.frozen_sum`` for intervals that have aged out of
    the 62-day cache. Reading from raw intervals (not the recorder's
    cumulative sum column) protects against historical sum-column
    corruption — a force_start backfill chaining off an already-inflated
    prior_sum can push the running total up by thousands of kWh, but the
    raw interval values remain correct. ``last_reset`` is surfaced so HA's
    Energy dashboard tolerates the reset without flagging a counter
    rollback.
    """

    _attr_state_class = SensorStateClass.TOTAL

    def __init__(
        self,
        coordinator: EstfeedCoordinator,
        meter: MeteringPoint,
        kind: Kind,
    ) -> None:
        super().__init__(coordinator, meter)
        self._kind = kind
        suffix = eic_suffix(meter.eic)
        self._attr_unique_id = f"{DOMAIN}_{coordinator.slug}_{kind.value}_cumulative_{suffix}"
        self._attr_translation_key = f"{kind.value}_cumulative"
        self._attr_device_class = SensorDeviceClass.ENERGY
        if meter.commodity_type == CommodityType.ELECTRICITY:
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        else:
            self._attr_device_class = SensorDeviceClass.GAS
            self._attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
        if kind == Kind.PRODUCTION:
            self._attr_entity_registry_enabled_default = False

    @property
    def _key(self) -> tuple[str, Kind]:
        return (self._meter.eic, self._kind)

    @property
    def available(self) -> bool:
        return bool(self.coordinator.cache_warmed and self._key in self.coordinator.baselines)

    @property
    def native_value(self) -> float | None:
        return self.coordinator.cumulative_since_reset(self._meter.eic, self._kind)

    @property
    def last_reset(self) -> datetime | None:
        baseline = self.coordinator.baselines.get(self._key)
        return baseline.reset_at if baseline else None

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        baseline = self.coordinator.baselines.get(self._key)
        return {
            "meter_eic": self._meter.eic,
            "commodity_type": self._meter.commodity_type.value,
            "reset_at": baseline.reset_at.isoformat() if baseline else "",
            "frozen_sum": f"{baseline.frozen_sum:.3f}" if baseline else "",
        }


class LaggingCostSensor(EstfeedEntity, SensorEntity):
    """Estimated EUR cost/compensation over today / yesterday / MTD / previous month."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2

    def __init__(
        self,
        coordinator: EstfeedCoordinator,
        meter: MeteringPoint,
        kind: Kind,
        period: LaggingPeriod,
    ) -> None:
        super().__init__(coordinator, meter)
        self._kind = kind
        self._period = period
        suffix = eic_suffix(meter.eic)
        prefix = "cost" if kind == Kind.CONSUMPTION else "compensation"
        self._attr_unique_id = f"{DOMAIN}_{coordinator.slug}_{prefix}_{period.value}_{suffix}"
        self._attr_translation_key = f"{prefix}_{period.value}"
        if kind == Kind.PRODUCTION:
            self._attr_entity_registry_enabled_default = False

    @property
    def _bucket(self) -> deque[AccountingInterval] | tuple[AccountingInterval, ...]:
        bucket = self.coordinator.cache.get((self._meter.eic, self._kind))
        return bucket if bucket is not None else ()

    @property
    def available(self) -> bool:
        return bool(
            self.coordinator.cache_warmed and self._bucket and self.coordinator.nps_cache_size > 0
        )

    @property
    def native_value(self) -> float:
        tz = ZoneInfo(self.coordinator.hass.config.time_zone or "UTC")
        now = datetime.now(tz=UTC)
        total = sum_cost_for_period(
            self._bucket,
            self._kind,
            self._period,
            now=now,
            tz=tz,
            price_lookup=self.coordinator.cached_nps_price,
            tariff=self.coordinator.tariff_for(self._kind),
        )
        return round(total, 2)

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        tz = ZoneInfo(self.coordinator.hass.config.time_zone or "UTC")
        now = datetime.now(tz=UTC)
        start, end = window_for_period(self._period, now=now, tz=tz)
        as_of = max((i.period_start for i in self._bucket), default=None)
        return {
            "meter_eic": self._meter.eic,
            "commodity_type": self._meter.commodity_type.value,
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "as_of": as_of.isoformat() if as_of else "",
        }


class LatestIntervalSensor(EstfeedEntity, SensorEntity):
    """Diagnostic: timestamp of the newest cached interval."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "latest_interval"

    def __init__(self, coordinator: EstfeedCoordinator, meter: MeteringPoint) -> None:
        super().__init__(coordinator, meter)
        suffix = eic_suffix(meter.eic)
        self._attr_unique_id = f"{DOMAIN}_{coordinator.slug}_latest_interval_{suffix}"

    @property
    def native_value(self) -> datetime | None:
        return latest_interval_for_meter(self.coordinator.cache, self._meter.eic)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create sensor entities for each meter."""
    coordinator: EstfeedCoordinator = (
        entry.runtime_data
        if getattr(entry, "runtime_data", None) is not None
        else hass.data[DOMAIN][entry.entry_id]
    )
    entities: list[SensorEntity] = []
    for meter in coordinator.meters:
        for kind in coordinator.kinds_for(meter):
            for period in LaggingPeriod:
                entities.append(LaggingSensor(coordinator, meter, kind, period))
                if meter.commodity_type == CommodityType.ELECTRICITY:
                    entities.append(LaggingCostSensor(coordinator, meter, kind, period))
            entities.append(CumulativeSinceResetSensor(coordinator, meter, kind))
        entities.append(LatestIntervalSensor(coordinator, meter))
    async_add_entities(entities)
