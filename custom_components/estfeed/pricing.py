"""Pure pricing helpers: tariff math and cost row construction."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.recorder.models import StatisticData

from .api import AccountingInterval, interval_value
from .const import Kind


def apply_tariff(
    spot_eur_per_kwh: float,
    vat_percent: float,
    margin_eur_per_kwh: float,
) -> float:
    """Apply VAT and a fixed per-kWh margin to a Nord Pool spot price.

    Formula: ``spot * (1 + vat_percent/100) + margin``. Negative margins are
    allowed (promotional discounts); negative spots are passed through (NPS
    occasionally settles negative).
    """
    return spot_eur_per_kwh * (1 + vat_percent / 100) + margin_eur_per_kwh


def make_tariff(
    vat_percent: float,
    margin_eur_per_kwh: float,
) -> Callable[[float], float]:
    """Curry apply_tariff so compute_cost_rows can call ``tariff(spot)``."""
    return lambda spot: apply_tariff(spot, vat_percent, margin_eur_per_kwh)


def compute_cost_rows(
    intervals: list[AccountingInterval],
    kind: Kind,
    prices: dict[datetime, float],
    tariff: Callable[[float], float],
    prior_sum: float,
    *,
    quarter_prices: dict[datetime, float] | None = None,
) -> list[StatisticData]:
    """Build cumulative-sum cost rows from raw intervals and a price map.

    When ``quarter_prices`` contains an exact match for a sub-hourly interval's
    ``period_start``, each interval is priced at its own 15-minute spot price
    and summed into its top-of-hour UTC bucket. Otherwise, intervals are summed
    into hourly buckets and multiplied by ``tariff(prices[hour])``. Skips hours
    where the price is missing. Rounds output to 4 decimal places (€0.0001).
    """
    if quarter_prices:
        hourly_cost: dict[datetime, float] = {}
        for ival in intervals:
            value = interval_value(ival, kind)
            if value is None:
                continue
            utc_start = ival.period_start.astimezone(UTC).replace(second=0, microsecond=0)
            bucket = utc_start.replace(minute=0)
            price = quarter_prices.get(utc_start)
            if price is None:
                price = prices.get(bucket)
            if price is None:
                continue
            hourly_cost[bucket] = hourly_cost.get(bucket, 0.0) + float(value) * tariff(price)
        rows: list[StatisticData] = []
        running = prior_sum
        for start in sorted(hourly_cost):
            running += hourly_cost[start]
            rounded = round(running, 4)
            rows.append({"start": start, "state": rounded, "sum": rounded})
        return rows

    hourly: dict[Any, float] = {}
    for ival in intervals:
        value = interval_value(ival, kind)
        if value is None:
            continue
        bucket = ival.period_start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        hourly[bucket] = hourly.get(bucket, 0.0) + float(value)

    return compute_cost_rows_from_hourly(hourly, prices, tariff, prior_sum)


def compute_cost_rows_from_hourly(
    hourly_energy: dict[datetime, float],
    prices: dict[datetime, float],
    tariff: Callable[[float], float],
    prior_sum: float,
    *,
    existing_hours: set[datetime] | None = None,
) -> list[StatisticData]:
    """Build cumulative-sum cost rows from a per-hour energy map.

    ``hourly_energy`` maps top-of-hour UTC to the kWh consumed/produced that
    hour. Each hour's energy is multiplied by ``tariff(prices[hour])`` and
    accumulated into a running EUR series. Hours with no matching price (NPS
    gap or future hour) are skipped unless they appear in ``existing_hours``
    (in which case a zero-delta row is emitted so stale pre-rebuild rows do
    not remain in the recorder with outdated cumulative sums). Rounds output
    to 4 decimals (€0.0001) while keeping full float precision in the running
    accumulator to avoid cumulative rounding drift.
    """
    rows: list[StatisticData] = []
    running = prior_sum
    all_hours = sorted(hourly_energy.keys() | (existing_hours or set()))
    for start in all_hours:
        energy = hourly_energy.get(start)
        price = prices.get(start)
        if energy is None or price is None:
            if existing_hours and start in existing_hours:
                rounded = round(running, 4)
                rows.append({"start": start, "state": rounded, "sum": rounded})
            continue
        running += energy * tariff(price)
        rounded = round(running, 4)
        rows.append({"start": start, "state": rounded, "sum": rounded})
    return rows
