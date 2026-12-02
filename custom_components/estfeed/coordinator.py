"""EstfeedCoordinator: fetches data and writes long-term statistics."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.components.recorder.statistics import (
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.recorder import get_instance
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    AccountingInterval,
    EstfeedAuthError,
    EstfeedClient,
    EstfeedError,
    MeteringPoint,
    interval_value,
)
from .const import (
    CONF_BACKFILL_MONTHS,
    CONF_MARGIN_EUR_PER_KWH,
    CONF_PRODUCTION_MARGIN_EUR_PER_KWH,
    CONF_PRODUCTION_VAT_PERCENT,
    CONF_RESOLUTION,
    CONF_VAT_PERCENT,
    DEFAULT_MARGIN_EUR_PER_KWH,
    DEFAULT_PRODUCTION_MARGIN_EUR_PER_KWH,
    DEFAULT_PRODUCTION_VAT_PERCENT,
    DEFAULT_VAT_PERCENT,
    DOMAIN,
    MAX_DAYS_PER_REQUEST,
    MAX_EICS_PER_REQUEST,
    ROLLING_CACHE_DAYS,
    UPDATE_INTERVAL,
    Kind,
    Resolution,
)
from .nps import NPS_PRICE_SETTLE_HOURS, EleringNpsClient, NpsError
from .pricing import make_tariff
from .statistics import (
    CostStream,
    StatisticStream,
    async_write_cost_statistics,
    async_write_cost_statistics_from_hourly,
    async_write_meter_statistics,
    build_statistic_id,
    eic_suffix,
)


@dataclass(frozen=True, slots=True)
class CumulativeBaseline:
    """Anchor timestamp for the cumulative-since-reset sensor.

    The sensor sums raw cache intervals whose ``period_start`` is at or after
    ``reset_at``. Computing from raw intervals rather than the recorder's
    cumulative ``sum`` column shields us from historical sum-column
    corruption (e.g., a force_start backfill that chained off an already-
    inflated prior_sum and pushed the running total up by thousands of kWh).

    ``frozen_sum`` accumulates consumption for intervals that have aged out
    of the 62-day rolling cache, so a long-running baseline reports
    ``frozen_sum + sum(cache slice)`` and stays correct past the cache window.
    ``reset_at`` is surfaced as HA's ``last_reset`` attribute so the Energy
    dashboard tolerates the reset without flagging it as a counter rollback.
    """

    reset_at: datetime
    frozen_sum: float = 0.0
    frozen_until: datetime | None = None

    @property
    def effective_frozen_until(self) -> datetime:
        """Earliest timestamp not yet folded into ``frozen_sum``."""
        return self.frozen_until if self.frozen_until is not None else self.reset_at


_LOGGER = logging.getLogger(__name__)


# Kind / unit mapping for electricity vs gas
_ELECTRICITY_KINDS = (Kind.CONSUMPTION, Kind.PRODUCTION)
_GAS_KINDS = (Kind.CONSUMPTION,)


def _filter_complete_quarter_hours(
    intervals: list[AccountingInterval],
    kind: Kind,
    resolution: Resolution,
) -> list[AccountingInterval]:
    """Drop incomplete hours when publishing quarter-hour intervals to recorder.

    HA's recorder stores whole hours. If Estfeed has only settled 1-3 of the 4
    quarters in the latest hour, publishing that partial hour would advance
    ``latest_seen`` past it and permanently drop the remaining quarters.
    """
    if resolution != Resolution.QUARTER_HOUR:
        return intervals
    quarters_per_hour: dict[datetime, set[int]] = defaultdict(set)
    for ival in intervals:
        if interval_value(ival, kind) is None:
            continue
        hour = ival.period_start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        quarters_per_hour[hour].add(ival.period_start.minute)
    complete_hours = {h for h, mins in quarters_per_hour.items() if len(mins) >= 4}
    return [
        ival
        for ival in intervals
        if ival.period_start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        in complete_hours
    ]


def latest_interval_for_meter(
    cache: dict[tuple[str, Kind], Any],
    eic: str,
) -> datetime | None:
    """Return the newest non-None interval timestamp for ``eic`` in O(1) amortized.

    Each cache deque is sorted ascending by ``period_start``, so scanning from
    the tail finds the latest settled reading immediately while ignoring
    unsettled placeholder intervals whose value is ``None``.
    """
    newest: datetime | None = None
    for kind in (Kind.CONSUMPTION, Kind.PRODUCTION):
        bucket = cache.get((eic, kind))
        if not bucket:
            continue
        for ival in reversed(bucket):
            if interval_value(ival, kind) is not None:
                if newest is None or ival.period_start > newest:
                    newest = ival.period_start
                break
    return newest


def _snap_to_resolution(dt: datetime, resolution: Resolution) -> datetime:
    """Snap a timestamp down to the nearest boundary the API expects."""
    if resolution == Resolution.QUARTER_HOUR:
        return dt.replace(minute=(dt.minute // 15) * 15, second=0, microsecond=0)
    if resolution == Resolution.DAY:
        return dt.replace(hour=0, minute=0, second=0, microsecond=0)
    # HOUR (default), WEEK, MONTH all snap to top of hour.
    return dt.replace(minute=0, second=0, microsecond=0)


class EstfeedCoordinator(DataUpdateCoordinator[None]):
    """Hourly poller + statistics ingester."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: EstfeedClient,
        slug: str,
        options: dict[str, Any],
        config_entry: ConfigEntry | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{slug}",
            update_interval=UPDATE_INTERVAL,
            config_entry=config_entry,
        )
        self._client = client
        self.slug = slug
        self.options = options
        self.meters: list[MeteringPoint] = []
        # rolling cache: {(eic, kind): deque[AccountingInterval]} sorted by period_start
        self.cache: dict[tuple[str, Kind], deque[AccountingInterval]] = defaultdict(lambda: deque())
        self.last_meter_errors: dict[str, str] = {}
        # Cumulative-since-reset tracking. The sensor sums raw cache intervals
        # from ``baseline.reset_at`` onwards plus ``baseline.frozen_sum`` for
        # intervals that have aged out of the 62-day cache. Baselines are
        # persisted via the optional ``_store`` so they survive HA restarts.
        self.baselines: dict[tuple[str, Kind], CumulativeBaseline] = {}
        self._store: Store[dict[str, Any]] | None = None
        self._baselines_dirty = False
        # NPS price client + last-fetch-error for diagnostics. Injected by
        # __init__.py during setup_entry (real session). Tests can leave this
        # as the default lazy client; production wiring overrides it via
        # ``attach_nps_client`` before any fetch happens.
        self._nps: EleringNpsClient | None = None
        self.last_nps_error: str | None = None
        # Serializes Estfeed/NPS fetch, statistics write, cache, and baseline
        # mutations across scheduled ticks, background tasks, and actions.
        self._work_lock = asyncio.Lock()
        # Set by async_setup_entry when every meter needs initial backfill so
        # async_config_entry_first_refresh skips the redundant 30-day write.
        self._defer_first_refresh = False
        # True once async_warm_cache or async_initial_backfill has populated
        # the rolling cache after startup, preventing transient drops/zeros in
        # cumulative and lagging sensors on restart.
        self.cache_warmed = False

    def attach_nps_client(self, nps: EleringNpsClient) -> None:
        """Inject the NPS price client. Called from setup_entry (production)
        or directly in tests with a mocked client."""
        self._nps = nps

    def attach_store(self, store: Store[dict[str, Any]]) -> None:
        """Attach the HA storage helper used to persist cumulative baselines.

        Kept off the constructor so tests can spin up a coordinator without
        touching HA's storage subsystem.
        """
        self._store = store

    @property
    def resolution(self) -> Resolution:
        raw = self.options.get(CONF_RESOLUTION, Resolution.HOUR.value)
        if raw == "fifteen_min":
            # Backwards-compatibility with options saved before #8 fixed the
            # Estfeed API enum value to "fifteen_minutes".
            return Resolution.QUARTER_HOUR
        return Resolution(raw)

    @property
    def backfill_months(self) -> int:
        return int(self.options.get(CONF_BACKFILL_MONTHS, 12))

    @property
    def recent_requests(self) -> deque[dict[str, Any]]:
        """Expose the underlying client's recent-request ring buffer for diagnostics."""
        return self._client.recent_requests

    @property
    def nps_cache_size(self) -> int:
        """Number of cached NPS hourly prices. Zero when no client is attached."""
        return self._nps.cache_size if self._nps is not None else 0

    def nps_cache_snapshot(self, hours: list[datetime]) -> dict[str, float | None]:
        """Cached EUR/kWh prices for the given hours, keyed by ISO string.

        Public accessor used by diagnostics so it does not need to reach
        into the private ``_nps`` client.
        """
        if self._nps is None:
            return {}
        return self._nps.cache_snapshot(hours)

    def cached_nps_price(self, ts: datetime) -> float | None:
        """Return cached EUR/kWh spot price for ``ts`` (quarter-hour if available, else hourly)."""
        if self._nps is None:
            return None
        return self._nps.get_cached_price(ts)

    def tariff_for(self, kind: Kind) -> Callable[[float], float]:
        """Public accessor returning the configured tariff function for ``kind``."""
        return self._build_tariff(kind)

    def cost_streams_for(self, meter: MeteringPoint) -> list[CostStream]:
        """Cost + compensation streams for one meter; empty list for gas.

        The unit is always EUR: NPS prices are EUR and no conversion is
        applied, so labelling the statistic with ``hass.config.currency``
        would mislabel EUR amounts as e.g. USD for non-EUR installations.
        """
        if meter.commodity_type.value != "ELECTRICITY":
            return []
        suffix = eic_suffix(meter.eic)
        return [
            CostStream(
                statistic_id=f"{DOMAIN}:{self.slug}_cost_{suffix}",
                name=f"{self.slug} cost ({meter.eic})",
                unit="EUR",
                kind=Kind.CONSUMPTION,
            ),
            CostStream(
                statistic_id=f"{DOMAIN}:{self.slug}_compensation_{suffix}",
                name=f"{self.slug} compensation ({meter.eic})",
                unit="EUR",
                kind=Kind.PRODUCTION,
            ),
        ]

    def _build_tariff(self, kind: Kind = Kind.CONSUMPTION) -> Callable[[float], float]:
        """Construct the curried tariff function from current options.

        Consumption uses ``vat_percent`` / ``margin_eur_per_kwh``; production
        export compensation uses ``production_vat_percent`` (default 0%) /
        ``production_margin_eur_per_kwh`` (default 0.0).
        """
        if kind == Kind.PRODUCTION:
            vat = float(
                self.options.get(CONF_PRODUCTION_VAT_PERCENT, DEFAULT_PRODUCTION_VAT_PERCENT)
            )
            margin = float(
                self.options.get(
                    CONF_PRODUCTION_MARGIN_EUR_PER_KWH, DEFAULT_PRODUCTION_MARGIN_EUR_PER_KWH
                )
            )
            return make_tariff(vat, margin)
        vat = float(self.options.get(CONF_VAT_PERCENT, DEFAULT_VAT_PERCENT))
        margin = float(self.options.get(CONF_MARGIN_EUR_PER_KWH, DEFAULT_MARGIN_EUR_PER_KWH))
        return make_tariff(vat, margin)

    def kinds_for(self, meter: MeteringPoint) -> tuple[Kind, ...]:
        """Return the metering kinds supported by ``meter``."""
        return _ELECTRICITY_KINDS if meter.commodity_type.value == "ELECTRICITY" else _GAS_KINDS

    def streams_for(self, meter: MeteringPoint) -> list[StatisticStream]:
        suffix = eic_suffix(meter.eic)
        unit = (
            UnitOfEnergy.KILO_WATT_HOUR
            if meter.commodity_type.value == "ELECTRICITY"
            else UnitOfVolume.CUBIC_METERS
        )
        return [
            StatisticStream(
                statistic_id=build_statistic_id(
                    self.slug, k, suffix, multi_meter=len(self.meters) > 1
                ),
                name=f"{self.slug} {k.value} ({meter.eic})",
                unit=unit,
                kind=k,
            )
            for k in self.kinds_for(meter)
        ]

    async def _async_update_data(self) -> None:
        """One hourly tick: fetch new intervals per meter, write statistics, update cache."""
        if self._defer_first_refresh:
            self._defer_first_refresh = False
            return
        if not self.meters:
            return
        async with self._work_lock:
            try:
                await self._fetch_window(
                    self._compute_default_start(),
                    datetime.now(tz=UTC),
                    write_stats=True,
                    force_start=False,
                )
            except EstfeedAuthError as err:
                # Credentials were rejected mid-flight (key rotated/revoked).
                # Surface the failure and hand the user the reauth flow instead
                # of retrying with the same dead credentials forever.
                if self.config_entry is not None:
                    self.config_entry.async_start_reauth(self.hass)
                raise UpdateFailed(str(err)) from err
            except EstfeedError as err:
                raise UpdateFailed(str(err)) from err
            await self.async_ensure_baselines()
            await self._flush_baselines_if_dirty()

    async def async_initial_backfill(
        self,
        months: int | None = None,
        *,
        meters: list[MeteringPoint] | None = None,
    ) -> None:
        """Run once at setup if no statistics exist for this entry's streams.

        Walks 12 months of history (or whatever `backfill_months` is set to;
        the ``months`` override is used by the backfill service without
        mutating the persisted options). Because no prior stats exist on
        first install, prior_sum starts at 0 and the cumulative counter is
        built correctly from the earliest backfilled interval.
        """
        async with self._work_lock:
            end = datetime.now(tz=UTC)
            # 12 months ≈ 365 days; backfill_months * 30 keeps things simple and bounded.
            span = months if months is not None else self.backfill_months
            start = end - timedelta(days=span * 30)
            await self._fetch_window(start, end, write_stats=True, force_start=True, meters=meters)
            await self.async_ensure_baselines()
            await self._flush_baselines_if_dirty()
            self.cache_warmed = True
            # Lagging sensors compute from the cache, not from coordinator.data. Fetch
            # paths that bypass _async_update_data (this method and async_warm_cache,
            # plus the backfill_history service) populate the cache without notifying
            # CoordinatorEntity listeners, so the sensor state stays frozen at the
            # value computed before the background fill finished. Nudge listeners.
            self.async_update_listeners()

    async def async_rebuild_cost(self) -> None:
        """Recompute cost/compensation statistics over the configured window.

        Used after VAT/margin option changes and on first run for entries
        upgraded from a pre-cost version. Does not touch energy statistics.

        Cost is derived from the *stored* hourly energy statistics (not a fresh
        Estfeed fetch) so it stays exactly consistent with the consumption the
        user already sees on the Energy dashboard. Re-fetching would let
        Estfeed's still-settling recent intervals drift the cost away from the
        published energy — the bug this method exists to avoid.

        Rows are chained onto the cumulative ``sum`` of the last existing row
        before the window start, so a rebuild over a window shorter than the
        existing history keeps the sum column monotonic (a restart-at-zero
        would read as a counter rollback on the Energy dashboard).
        """
        if not self.meters or self._nps is None:
            return
        async with self._work_lock:
            # Drop any prior cached prices so a rebuild can never re-use a
            # partial-data mean (Elering's 15-min quarters land progressively;
            # hours fetched before all 4 quarters settle would otherwise live
            # in the cache as a partial mean forever).
            self._nps.clear_cache()
            tariffs = {
                Kind.CONSUMPTION: self._build_tariff(Kind.CONSUMPTION),
                Kind.PRODUCTION: self._build_tariff(Kind.PRODUCTION),
            }
            end = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)
            start = end - timedelta(days=self.backfill_months * 30)

            # The client chunks the fetch internally (≤31 days per request) so a
            # single call here cannot trigger a months-spanning request. A total
            # failure aborts the rebuild: writing a partially-priced series would
            # advance latest_seen past the unpriced gap, which later ticks cannot
            # backfill. Re-running the rebuild (re-save options) retries cleanly.
            try:
                prices = await self._nps.async_get_prices(start, end)
                self.last_nps_error = None
            except NpsError as err:
                self.last_nps_error = str(err)
                _LOGGER.warning(
                    "NPS fetch failed for %s..%s, aborting cost rebuild: %s", start, end, err
                )
                return

            for meter in self.meters:
                cost_streams = self.cost_streams_for(meter)
                if not cost_streams:
                    continue
                energy_id_by_kind = {s.kind: s.statistic_id for s in self.streams_for(meter)}
                for cstream in cost_streams:
                    energy_id = energy_id_by_kind.get(cstream.kind)
                    if energy_id is None:
                        continue
                    hourly_energy = await self._hourly_energy_from_stats(energy_id, start, end)
                    prior_sum = await self._sum_before_window(cstream.statistic_id, start, end)
                    existing_cost_hours = set(
                        await self._hourly_energy_from_stats(cstream.statistic_id, start, end)
                    )
                    await async_write_cost_statistics_from_hourly(
                        self.hass,
                        cstream,
                        hourly_energy,
                        prices,
                        tariffs[cstream.kind],
                        prior_sum=prior_sum,
                        existing_hours=existing_cost_hours or None,
                    )
            self.async_update_listeners()

    async def _hourly_energy_from_stats(
        self, statistic_id: str, start: datetime, end: datetime
    ) -> dict[datetime, float]:
        """Read per-hour energy (kWh) for a stored statistic over [start, end).

        Returns top-of-hour UTC → energy delta for that hour, taken from the
        recorder's own ``change`` aggregation so it matches exactly what the
        Energy dashboard shows.
        """
        stats = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            start,
            end,
            {statistic_id},
            "hour",
            None,
            {"change"},
        )
        result: dict[datetime, float] = {}
        for row in stats.get(statistic_id, []):
            change = row.get("change")
            start_ts = row.get("start")
            if change is None or start_ts is None:
                continue
            hour = datetime.fromtimestamp(float(start_ts), tz=UTC).replace(
                minute=0, second=0, microsecond=0
            )
            result[hour] = float(change)
        return result

    async def _sum_before_window(self, statistic_id: str, start: datetime, end: datetime) -> float:
        """Cumulative ``sum`` of the last row strictly before ``start``.

        Rebuilds over a sub-window must chain onto the sum the series
        already had at the window start; restarting from 0 would create a
        mid-series drop that HA reads as a counter rollback.

        Uses ``first_row["sum"] - first_row["change"]`` from a single
        ``statistics_during_period`` query (exact, zero cumulative float drift,
        unaffected by rows at ``>= end``). Falls back to ``latest_sum -
        sum(changes)`` if a caller/mock omits ``sum``, and to ``0.0`` when no
        prior statistics exist.
        """
        window_stats = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            start,
            end,
            {statistic_id},
            "hour",
            None,
            {"sum", "change"},
        )
        window_rows = window_stats.get(statistic_id)
        if window_rows:
            first_sum = window_rows[0].get("sum")
            first_change = window_rows[0].get("change")
            if first_sum is not None and first_change is not None:
                return float(first_sum) - float(first_change)

        last_stats = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, statistic_id, True, {"sum"}
        )
        rows = last_stats.get(statistic_id)
        if not rows:
            return 0.0
        latest_sum = float(rows[0].get("sum") or 0.0)
        if not window_rows:
            last_start = rows[0].get("start")
            if last_start is not None and float(last_start) >= end.timestamp():
                return 0.0
            return latest_sum
        return latest_sum - sum(float(row.get("change") or 0.0) for row in window_rows)

    async def async_warm_cache(self) -> None:
        """Populate the rolling cache after a restart.

        Does NOT write statistics — they already exist from prior runs. Re-writing
        them mid-series with a fresh `prior_sum` lookup would corrupt cumulative
        counter semantics. We just refill `self.cache` for the lagging sensors.
        """
        async with self._work_lock:
            end = datetime.now(tz=UTC)
            start = end - timedelta(days=ROLLING_CACHE_DAYS)
            await self._fetch_window(start, end, write_stats=False, force_start=True)
            await self._warm_nps_cache(start, end)
            await self.async_ensure_baselines()
            await self._flush_baselines_if_dirty()
            self.cache_warmed = True
            self.async_update_listeners()

    async def async_reset_cache_and_warm(self) -> None:
        """Clear the rolling cache and re-warm it (used when resolution changes)."""
        async with self._work_lock:
            self.cache.clear()
            self.cache_warmed = False
            end = datetime.now(tz=UTC)
            start = end - timedelta(days=ROLLING_CACHE_DAYS)
            await self._fetch_window(start, end, write_stats=False, force_start=True)
            await self._warm_nps_cache(start, end)
            await self.async_ensure_baselines()
            await self._flush_baselines_if_dirty()
            self.cache_warmed = True
            self.async_update_listeners()

    async def _warm_nps_cache(self, start: datetime, end: datetime) -> None:
        """Warm NPS spot prices for the rolling window so lagging cost sensors work after restart."""
        if self._nps is None or not any(self.cost_streams_for(m) for m in self.meters):
            return
        try:
            await self._nps.async_get_prices(start, end)
            self.last_nps_error = None
        except NpsError as err:
            self.last_nps_error = str(err)
            _LOGGER.warning("NPS cache warm-up failed for %s..%s: %s", start, end, err)

    async def _fetch_window(
        self,
        start: datetime,
        end: datetime,
        *,
        write_stats: bool,
        force_start: bool,
        meters: list[MeteringPoint] | None = None,
    ) -> None:
        """Fetch [start, end] in 31-day chunks, optionally writing stats per chunk."""
        # Estfeed anchors hourly intervals to the requested start_datetime — if
        # we send a non-aligned timestamp, the API returns intervals at the
        # same minute/second offset, which HA's recorder rejects. Snap to the
        # resolution boundary so the API returns clean top-of-hour buckets.
        # Recorder rows cover whole hours. Publishing an incomplete hour at
        # quarter-hour resolution would advance the resume point past its
        # remaining quarters and permanently undercount that hour.
        boundary = Resolution.HOUR if write_stats else self.resolution
        start = _snap_to_resolution(start, boundary)
        end = _snap_to_resolution(end, boundary)
        target_meters = self.meters if meters is None else meters
        if (
            write_stats
            and self._nps is not None
            and any(self.cost_streams_for(m) for m in target_meters)
        ):
            # Evict unsettled NPS hours ONCE per window rather than per meter per chunk.
            self._nps.evict_after(datetime.now(tz=UTC) - timedelta(hours=NPS_PRICE_SETTLE_HOURS))
        for idx in range(0, len(target_meters), MAX_EICS_PER_REQUEST):
            batch = target_meters[idx : idx + MAX_EICS_PER_REQUEST]
            await self._fetch_batch_window(
                batch, start, end, write_stats=write_stats, force_start=force_start
            )

    async def _fetch_meter_window(
        self,
        meter: MeteringPoint,
        start: datetime,
        end: datetime,
        *,
        write_stats: bool,
        force_start: bool,
    ) -> None:
        """Single-meter entry point delegating to ``_fetch_batch_window``."""
        if write_stats and self._nps is not None and self.cost_streams_for(meter):
            self._nps.evict_after(datetime.now(tz=UTC) - timedelta(hours=NPS_PRICE_SETTLE_HOURS))
        await self._fetch_batch_window(
            [meter], start, end, write_stats=write_stats, force_start=force_start
        )

    async def _fetch_batch_window(
        self,
        batch: list[MeteringPoint],
        start: datetime,
        end: datetime,
        *,
        write_stats: bool,
        force_start: bool,
    ) -> None:
        """Fetch [start, end) for up to MAX_EICS_PER_REQUEST meters in batched API calls."""
        if not batch:
            return
        meter_by_eic = {m.eic: m for m in batch}
        streams_by_eic = {m.eic: self.streams_for(m) for m in batch}
        cost_streams_by_eic = {m.eic: self.cost_streams_for(m) for m in batch}
        any_cost_streams = any(cost_streams_by_eic.values())

        per_stream_start: dict[str, datetime | None] = {}
        prior_sums: dict[str, float] = {}
        cost_per_stream_start: dict[str, datetime | None] = {}
        cost_prior_sums: dict[str, float] = {}

        for meter in batch:
            for stream in streams_by_eic[meter.eic]:
                if force_start:
                    per_stream_start[stream.statistic_id] = None
                    if write_stats:
                        prior_sums[stream.statistic_id] = await self._sum_before_window(
                            stream.statistic_id, start, end
                        )
                elif write_stats:
                    seen_dt, prior_val = await self._last_stat_for_stream(stream)
                    per_stream_start[stream.statistic_id] = seen_dt
                    prior_sums[stream.statistic_id] = prior_val
                else:
                    per_stream_start[stream.statistic_id] = await self._latest_seen_for_stream(
                        stream
                    )

            if write_stats and cost_streams_by_eic[meter.eic] and self._nps is not None:
                for cstream in cost_streams_by_eic[meter.eic]:
                    if force_start:
                        cost_per_stream_start[cstream.statistic_id] = None
                        cost_prior_sums[cstream.statistic_id] = await self._sum_before_window(
                            cstream.statistic_id, start, end
                        )
                    else:
                        seen_dt, prior_val = await self._last_stat_for_stream(cstream)
                        cost_per_stream_start[cstream.statistic_id] = seen_dt
                        cost_prior_sums[cstream.statistic_id] = prior_val

        # Pick the earliest resume point across streams that have prior data,
        # bounded by caller's `start` on regular ticks (a consume-only meter's
        # production stream stays None forever and must not force a 30-day
        # re-fetch every tick).
        seen = [s for s in per_stream_start.values() if s is not None]
        fetch_start = start if force_start or not seen else max(start, min(seen))

        tariffs = (
            {
                Kind.CONSUMPTION: self._build_tariff(Kind.CONSUMPTION),
                Kind.PRODUCTION: self._build_tariff(Kind.PRODUCTION),
            }
            if any_cost_streams
            else None
        )
        batch_eics = [m.eic for m in batch]
        cursor = fetch_start
        while cursor < end:
            chunk_end = min(cursor + timedelta(days=MAX_DAYS_PER_REQUEST), end)
            results = await self._client.get_metering_data(
                cursor, chunk_end, self.resolution, eics=batch_eics
            )
            prices: dict[datetime, float] | None = None
            quarter_prices: dict[datetime, float] | None = None
            if write_stats and any_cost_streams and self._nps is not None:
                try:
                    prices = await self._nps.async_get_prices(cursor, chunk_end)
                    if self.resolution == Resolution.QUARTER_HOUR:
                        quarter_prices = await self._nps.async_get_quarter_prices(cursor, chunk_end)
                    self.last_nps_error = None
                except NpsError as err:
                    self.last_nps_error = str(err)
                    _LOGGER.warning("NPS fetch failed for %s..%s: %s", cursor, chunk_end, err)
                    prices = None
                    quarter_prices = None
            for md in results:
                meter_opt = meter_by_eic.get(md.eic)
                if meter_opt is None:
                    continue
                if md.error is not None:
                    self.last_meter_errors[md.eic] = md.error.code
                    _LOGGER.warning(
                        "Estfeed returned error for meter %s: %s (traceId=%s)",
                        md.eic,
                        md.error.code,
                        md.error.trace_id,
                    )
                    continue
                self.last_meter_errors.pop(md.eic, None)
                chunk_intervals = [i for i in md.intervals if cursor <= i.period_start < chunk_end]
                for stream in streams_by_eic[md.eic]:
                    threshold = per_stream_start[stream.statistic_id]
                    relevant = (
                        chunk_intervals
                        if threshold is None
                        else [i for i in chunk_intervals if i.period_start >= threshold]
                    )
                    if write_stats:
                        publishable = _filter_complete_quarter_hours(
                            relevant, stream.kind, self.resolution
                        )
                        prior_sums[stream.statistic_id] = await async_write_meter_statistics(
                            self.hass,
                            stream,
                            publishable,
                            prior_sum=prior_sums[stream.statistic_id],
                        )
                    self._update_cache(md.eic, stream.kind, relevant)
                cstreams = cost_streams_by_eic[md.eic]
                if write_stats and cstreams and prices is not None and tariffs is not None:
                    for cstream in cstreams:
                        threshold = cost_per_stream_start[cstream.statistic_id]
                        relevant_c = (
                            chunk_intervals
                            if threshold is None
                            else [i for i in chunk_intervals if i.period_start >= threshold]
                        )
                        publishable_c = _filter_complete_quarter_hours(
                            relevant_c, cstream.kind, self.resolution
                        )
                        cost_prior_sums[cstream.statistic_id] = await async_write_cost_statistics(
                            self.hass,
                            cstream,
                            publishable_c,
                            prices,
                            tariffs[cstream.kind],
                            prior_sum=cost_prior_sums[cstream.statistic_id],
                            quarter_prices=quarter_prices,
                        )
            cursor = chunk_end

    async def _last_stat_for_stream(
        self, stream: StatisticStream | CostStream
    ) -> tuple[datetime | None, float]:
        """Fetch latest-seen timestamp and cumulative sum in one recorder query."""
        # Preserve compatibility with tests that patch the legacy split helpers.
        if "_latest_seen_for_stream" in self.__dict__ or "_prior_sum_for_stream" in self.__dict__:
            shim = StatisticStream(
                statistic_id=stream.statistic_id,
                name=stream.name,
                unit=stream.unit,
                kind=stream.kind,
            )
            return (
                await self._latest_seen_for_stream(shim),
                await self._prior_sum_for_stream(shim),
            )
        last_stats = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, stream.statistic_id, True, {"sum"}
        )
        rows = last_stats.get(stream.statistic_id)
        if not rows:
            return None, 0.0
        end_ts = rows[0].get("end")
        seen = datetime.fromtimestamp(float(end_ts), tz=UTC) if end_ts is not None else None
        prior = float(rows[0].get("sum") or 0.0)
        return seen, prior

    async def _latest_seen_for_stream(self, stream: StatisticStream) -> datetime | None:
        # `get_last_statistics` is a synchronous DB query; HA expects callers to
        # offload it to the recorder's executor.
        last_stats = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, stream.statistic_id, True, set()
        )
        rows = last_stats.get(stream.statistic_id)
        if not rows:
            return None
        end_ts = rows[0].get("end")
        if end_ts is None:
            return None
        return datetime.fromtimestamp(float(end_ts), tz=UTC)

    async def _prior_sum_for_stream(self, stream: StatisticStream) -> float:
        last_stats = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, stream.statistic_id, True, {"sum"}
        )
        rows = last_stats.get(stream.statistic_id)
        if not rows:
            return 0.0
        return float(rows[0].get("sum") or 0.0)

    def _compute_default_start(self) -> datetime:
        """For the regular hourly tick, start window = now - 30 days as a fallback.

        Only used when no prior statistics exist (meter was just added). The
        initial-backfill flow uses backfill_months instead, computed by callers.
        """
        return datetime.now(tz=UTC) - timedelta(days=30)

    def _update_cache(
        self,
        eic: str,
        kind: Kind,
        intervals: list[AccountingInterval],
    ) -> None:
        # Newer fetch wins per period_start. Estfeed returns recent intervals
        # with `consumption_kwh=None` while the hour is still being settled, and
        # later fetches replace the null with the real value. A period_start-only
        # dedup that *skips* duplicates would freeze the original null and the
        # lagging sensors would silently lose hours as today→yesterday rolls
        # over (observed live: today=0.374 / yesterday=6.383 while recorder
        # stats had the same window at 11.5 kWh). Resort after replace because
        # backfill chunks can land older rows behind newer ones — the trim
        # below relies on the deque being ascending by period_start.
        bucket = self.cache[(eic, kind)]
        by_start: dict[datetime, AccountingInterval] = {i.period_start: i for i in bucket}
        for i in intervals:
            by_start[i.period_start] = i
        ordered = sorted(by_start.values(), key=lambda i: i.period_start)
        bucket.clear()
        bucket.extend(ordered)
        cutoff = datetime.now(tz=UTC) - timedelta(days=ROLLING_CACHE_DAYS)
        baseline = self.baselines.get((eic, kind))
        while bucket and bucket[0].period_start < cutoff:
            expiring = bucket.popleft()
            # If a baseline exists and this interval falls at or after
            # effective_frozen_until (never yet folded into frozen_sum),
            # preserve its contribution before it ages out — without a
            # frozen_until watermark, backfills or restart cache warmups
            # would re-insert and double-add already-frozen intervals.
            if baseline is None or expiring.period_start < baseline.effective_frozen_until:
                continue
            value = interval_value(expiring, kind)
            if value is None:
                continue
            next_frozen_until = expiring.period_start + timedelta(microseconds=1)
            self.baselines[(eic, kind)] = CumulativeBaseline(
                reset_at=baseline.reset_at,
                frozen_sum=baseline.frozen_sum + float(value),
                frozen_until=next_frozen_until,
            )
            baseline = self.baselines[(eic, kind)]
            self._baselines_dirty = True

    def cumulative_since_reset(self, eic: str, kind: Kind) -> float | None:
        """Return the cumulative consumption/production since the baseline reset.

        Sums raw cache intervals at or after ``baseline.effective_frozen_until``
        and adds ``baseline.frozen_sum`` for intervals that have already aged
        out of the rolling cache. Returns ``None`` when no baseline exists yet
        so the sensor can report unavailable rather than fabricating a zero.
        """
        baseline = self.baselines.get((eic, kind))
        if baseline is None:
            return None
        threshold = baseline.effective_frozen_until
        total = baseline.frozen_sum
        for ival in self.cache.get((eic, kind), ()):
            if ival.period_start < threshold:
                continue
            value = interval_value(ival, kind)
            if value is None:
                continue
            total += float(value)
        return round(total, 3)

    async def async_ensure_baselines(self) -> None:
        """Capture a baseline for every (meter, kind) that lacks one.

        Per the install-time design choice, the cumulative sensor starts at
        zero and counts forward from the install moment. We capture
        ``reset_at = now`` unconditionally — backfilled historical intervals
        are filtered out by the ``period_start >= reset_at`` check in
        ``cumulative_since_reset``, so capturing before data arrives is safe.
        Idempotent: existing baselines (including user-triggered resets) are
        left alone.
        """
        now = datetime.now(tz=UTC)
        for meter in self.meters:
            for kind in self.kinds_for(meter):
                key = (meter.eic, kind)
                if key in self.baselines:
                    continue
                self.baselines[key] = CumulativeBaseline(reset_at=now)
                self._baselines_dirty = True

    async def async_reset_cumulative(self, eic: str, kind: Kind) -> None:
        """Move ``reset_at`` to now so the cumulative sensor reads 0 again."""
        async with self._work_lock:
            self.baselines[(eic, kind)] = CumulativeBaseline(reset_at=datetime.now(tz=UTC))
            self._baselines_dirty = True
            await self._flush_baselines_if_dirty()
            self.async_update_listeners()

    async def async_set_cumulative_reset_at(
        self,
        reset_at: datetime,
        *,
        kinds: tuple[Kind, ...] = (Kind.CONSUMPTION, Kind.PRODUCTION),
    ) -> None:
        """Service-driven baseline rewind/forward.

        Lets the user restore a previous ``reset_at`` (e.g., after an
        unrelated HA restart unintentionally recreated the baseline) without
        the cumulative jumping back to zero. ``frozen_sum`` is also reset
        since the rebuild walks the cache forward from the new anchor.
        """
        async with self._work_lock:
            for meter in self.meters:
                supported = self.kinds_for(meter)
                for kind in kinds:
                    if kind not in supported:
                        continue
                    self.baselines[(meter.eic, kind)] = CumulativeBaseline(reset_at=reset_at)
                    self._baselines_dirty = True
            await self._flush_baselines_if_dirty()
            self.async_update_listeners()

    async def async_load_baselines(self) -> None:
        """Hydrate ``self.baselines`` from the Store, if one is attached."""
        if self._store is None:
            return
        data = await self._store.async_load()
        if not data:
            _LOGGER.info("No persisted baselines found; starting fresh")
            return
        entries = (data.get("baselines") or {}).items()
        loaded = 0
        for raw_key, raw_val in entries:
            try:
                eic, kind_value = raw_key.rsplit("|", 1)
                kind = Kind(kind_value)
                raw_frozen_until = raw_val.get("frozen_until")
                self.baselines[(eic, kind)] = CumulativeBaseline(
                    reset_at=datetime.fromisoformat(raw_val["reset_at"]),
                    frozen_sum=float(raw_val.get("frozen_sum", 0.0)),
                    frozen_until=(
                        datetime.fromisoformat(raw_frozen_until)
                        if raw_frozen_until is not None
                        else None
                    ),
                )
                loaded += 1
            except (KeyError, ValueError) as err:
                _LOGGER.warning("Skipping malformed baseline entry %r: %s", raw_key, err)
        _LOGGER.info("Loaded %d baseline(s) from storage", loaded)

    async def _flush_baselines_if_dirty(self) -> None:
        if not self._baselines_dirty:
            return
        await self._save_baselines()
        self._baselines_dirty = False

    async def _save_baselines(self) -> None:
        if self._store is None:
            return
        payload = {
            "baselines": {
                f"{eic}|{kind.value}": {
                    "reset_at": b.reset_at.isoformat(),
                    "frozen_sum": b.frozen_sum,
                    **(
                        {"frozen_until": b.frozen_until.isoformat()}
                        if b.frozen_until is not None
                        else {}
                    ),
                }
                for (eic, kind), b in self.baselines.items()
            }
        }
        await self._store.async_save(payload)
