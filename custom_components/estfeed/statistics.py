"""Statistics helpers for Estfeed: build statistic_ids, compute cumulative sums."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant

from .api import AccountingInterval, interval_value
from .const import DOMAIN, Kind
from .pricing import compute_cost_rows, compute_cost_rows_from_hourly

# HA 2026.11 will require `mean_type` in StatisticMetaData; older HA versions
# don't expose StatisticMeanType. Detect at import time and only set the field
# when the enum is available.
try:
    from homeassistant.components.recorder.models import (  # type: ignore[attr-defined]
        StatisticMeanType,
    )

    _MEAN_TYPE_NONE: Any = StatisticMeanType.NONE
except ImportError:
    _MEAN_TYPE_NONE = None

# HA 2026.11 requires `unit_class` in StatisticMetaData, while older HA versions
# (e.g. 2024.12 / 2025.1) reject unknown keys in StatisticsMeta(**metadata) with
# TypeError. Detect support at import time so both old and new HA versions work.
_SUPPORTS_UNIT_CLASS: bool = "unit_class" in getattr(StatisticMetaData, "__annotations__", {})

_UNIT_CLASS_BY_UNIT: dict[str, str] = {
    UnitOfEnergy.KILO_WATT_HOUR: "energy",
    UnitOfVolume.CUBIC_METERS: "volume",
}

# Public alias kept for backwards compatibility with callers / tests that import
# StatisticRow from this module. The recorder's StatisticData TypedDict already
# allows start/state/sum (plus optional fields), so we use it directly.
StatisticRow = StatisticData


def eic_suffix(eic: str) -> str:
    """Last 4 alphanumeric characters of an EIC, no hyphens, used to disambiguate."""
    # Lowercased: HA recorder validates statistic_id against
    # ^[a-z0-9_]+:[a-z0-9_]+$, so capitals like the trailing "N" of an EIC
    # would be rejected by async_add_external_statistics.
    return "".join(ch for ch in eic if ch.isalnum()).lower()[-4:]


def build_statistic_id(slug: str, kind: Kind, suffix: str, *, multi_meter: bool = False) -> str:
    """Construct a deterministic statistic_id for a (slug, kind, eic) combination."""
    # multi_meter is currently informational; the suffix is always included to keep
    # statistic_ids stable if the user later adds a second meter to the same entry.
    del multi_meter
    return f"{DOMAIN}:{slug}_{kind.value}_{suffix}"


def compute_statistic_rows(
    intervals: list[AccountingInterval],
    kind: Kind,
    prior_sum: float,
) -> list[StatisticData]:
    """Build cumulative-sum statistic rows from raw intervals.

    Skips intervals where the relevant value is None. Each row's ``start`` is
    snapped down to the top of the hour because HA's recorder requires
    statistics timestamps to have minute=second=microsecond=0. If multiple
    sub-hourly intervals fall in the same hour bucket, their values are
    summed before the cumulative running total advances. Output is sorted by
    start ascending. ``state`` equals ``sum`` (counter semantics).
    """
    # Aggregate values into hourly buckets keyed by snapped start.
    hourly: dict[Any, float] = {}
    for ival in intervals:
        value = interval_value(ival, kind)
        if value is None:
            continue
        bucket = ival.period_start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        hourly[bucket] = hourly.get(bucket, 0.0) + float(value)

    rows: list[StatisticData] = []
    running = prior_sum
    for start in sorted(hourly):
        running += hourly[start]
        rows.append({"start": start, "state": running, "sum": running})
    return rows


@dataclass(frozen=True, slots=True)
class StatisticStream:
    """Identifies one external statistics stream (one statistic_id)."""

    statistic_id: str
    name: str
    unit: str
    kind: Kind


def _build_metadata(
    statistic_id: str,
    name: str,
    unit: str,
    unit_class: str | None,
) -> StatisticMetaData:
    """Build StatisticMetaData compatible with HA 2024.12 through 2026.11+."""
    metadata: dict[str, Any] = {
        "source": DOMAIN,
        "statistic_id": statistic_id,
        "name": name,
        "unit_of_measurement": unit,
        "has_sum": True,
    }
    if _SUPPORTS_UNIT_CLASS:
        # Required from HA 2026.11 (must be present even when None); omitted on
        # older HA versions where StatisticsMeta rejects unknown keyword args.
        metadata["unit_class"] = unit_class
    if _MEAN_TYPE_NONE is not None:
        # Required from HA 2026.11; replaces deprecated has_mean.
        metadata["mean_type"] = _MEAN_TYPE_NONE
    else:
        metadata["has_mean"] = False
    return cast(StatisticMetaData, metadata)


async def async_write_meter_statistics(
    hass: HomeAssistant,
    stream: StatisticStream,
    intervals: list[AccountingInterval],
    prior_sum: float,
) -> float:
    """Compute and submit external statistics rows for one meter+kind.

    Returns the running cumulative sum after processing these intervals: equal
    to ``prior_sum`` when no rows are produced, otherwise the ``sum`` of the
    last (latest) row. Callers fetching multiple chunks should pass this back
    in as ``prior_sum`` for the next chunk to avoid a read-after-write hazard
    against HA's recorder (which may not flush statistics writes synchronously).
    """
    rows = compute_statistic_rows(intervals, stream.kind, prior_sum=prior_sum)
    if not rows:
        return prior_sum
    metadata = _build_metadata(
        statistic_id=stream.statistic_id,
        name=stream.name,
        unit=stream.unit,
        unit_class=_UNIT_CLASS_BY_UNIT.get(stream.unit),
    )
    # async_add_external_statistics is a synchronous @callback in this HA version
    # (inspect.iscoroutinefunction returned False); no await needed.
    async_add_external_statistics(hass, metadata, rows)
    last_sum = rows[-1].get("sum")
    return float(last_sum) if last_sum is not None else prior_sum


@dataclass(frozen=True, slots=True)
class CostStream:
    """Identifies one cost/compensation external statistics stream."""

    statistic_id: str
    name: str
    unit: str  # currency code, e.g. "EUR"
    kind: Kind  # CONSUMPTION → cost; PRODUCTION → compensation


def _publish_cost_rows(
    hass: HomeAssistant,
    stream: CostStream,
    rows: list[StatisticData],
    prior_sum: float,
) -> float:
    """Publish prebuilt cost rows and return the new running cumulative sum."""
    if not rows:
        return prior_sum
    # Currencies have no unit converter; HA 2026.11+ requires unit_class=None.
    metadata = _build_metadata(
        statistic_id=stream.statistic_id,
        name=stream.name,
        unit=stream.unit,
        unit_class=None,
    )
    async_add_external_statistics(hass, metadata, rows)
    last_sum = rows[-1].get("sum")
    return float(last_sum) if last_sum is not None else prior_sum


async def async_write_cost_statistics(
    hass: HomeAssistant,
    stream: CostStream,
    intervals: list[AccountingInterval],
    prices: dict[datetime, float],
    tariff: Callable[[float], float],
    prior_sum: float,
    *,
    quarter_prices: dict[datetime, float] | None = None,
) -> float:
    """Compute cost rows from raw intervals for one meter+kind and publish them.

    Used by the regular hourly tick, where energy and cost are derived from the
    same freshly-fetched intervals so they stay consistent. Returns the running
    cumulative sum after writing (equal to ``prior_sum`` if no priceable rows
    were produced). Caller chains the return value as the next chunk's
    ``prior_sum`` to avoid a read-after-write hazard against HA's recorder.
    """
    rows = compute_cost_rows(
        intervals,
        stream.kind,
        prices,
        tariff,
        prior_sum=prior_sum,
        quarter_prices=quarter_prices,
    )
    return _publish_cost_rows(hass, stream, rows, prior_sum)


async def async_write_cost_statistics_from_hourly(
    hass: HomeAssistant,
    stream: CostStream,
    hourly_energy: dict[datetime, float],
    prices: dict[datetime, float],
    tariff: Callable[[float], float],
    prior_sum: float,
    *,
    existing_hours: set[datetime] | None = None,
) -> float:
    """Publish cost rows derived from a per-hour energy map.

    Used by ``async_rebuild_cost``: pricing the *stored* hourly energy
    statistics rather than a fresh API fetch guarantees the cost series stays
    exactly consistent with the consumption/production the user already sees,
    even when Estfeed revises recent intervals between fetches.
    """
    rows = compute_cost_rows_from_hourly(
        hourly_energy,
        prices,
        tariff,
        prior_sum=prior_sum,
        existing_hours=existing_hours,
    )
    return _publish_cost_rows(hass, stream, rows, prior_sum)
