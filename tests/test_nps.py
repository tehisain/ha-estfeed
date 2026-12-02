"""Tests for the Elering NPS price client."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import aiohttp
import pytest
from aioresponses import aioresponses

from custom_components.estfeed.nps import EleringNpsClient, NpsError

# Match the NPS endpoint regardless of query string — aiohttp percent-encodes
# the start/end ISO timestamps, which makes literal URL matching brittle.
NPS_URL_RE = re.compile(r"^https://dashboard\.elering\.ee/api/nps/price")


@pytest.fixture
async def session():
    connector = aiohttp.TCPConnector(force_close=True)
    async with aiohttp.ClientSession(connector=connector) as s:
        yield s


def _stub_response(prices_by_hour: dict[datetime, float]) -> dict:
    return {
        "success": True,
        "data": {
            "ee": [
                {"timestamp": int(ts.timestamp()), "price": price_eur_per_mwh}
                for ts, price_eur_per_mwh in prices_by_hour.items()
            ]
        },
    }


@pytest.mark.asyncio
async def test_async_get_prices_happy_path(session):
    start = datetime(2026, 5, 21, 0, tzinfo=UTC)
    end = datetime(2026, 5, 21, 3, tzinfo=UTC)
    # NPS returns EUR/MWh; client converts to EUR/kWh.
    raw = {
        datetime(2026, 5, 21, 0, tzinfo=UTC): 50.0,  # → 0.050
        datetime(2026, 5, 21, 1, tzinfo=UTC): 45.5,  # → 0.0455
        datetime(2026, 5, 21, 2, tzinfo=UTC): 60.0,  # → 0.060
    }
    with aioresponses() as m:
        m.get(
            NPS_URL_RE,
            payload=_stub_response(raw),
        )
        client = EleringNpsClient(session)
        prices = await client.async_get_prices(start, end)
    assert prices == {
        datetime(2026, 5, 21, 0, tzinfo=UTC): pytest.approx(0.050),
        datetime(2026, 5, 21, 1, tzinfo=UTC): pytest.approx(0.0455),
        datetime(2026, 5, 21, 2, tzinfo=UTC): pytest.approx(0.060),
    }


@pytest.mark.asyncio
async def test_async_get_prices_caches_per_hour(session):
    start = datetime(2026, 5, 21, 0, tzinfo=UTC)
    end = datetime(2026, 5, 21, 2, tzinfo=UTC)
    raw = {
        datetime(2026, 5, 21, 0, tzinfo=UTC): 50.0,
        datetime(2026, 5, 21, 1, tzinfo=UTC): 50.0,
    }
    with aioresponses() as m:
        m.get(
            NPS_URL_RE,
            payload=_stub_response(raw),
        )
        client = EleringNpsClient(session)
        first = await client.async_get_prices(start, end)
        # Second call covering the same hours must NOT hit the network.
        second = await client.async_get_prices(start, end)
    assert first == second
    # aioresponses only stubbed one match — a second call would raise.


@pytest.mark.asyncio
async def test_async_get_prices_partial_cache_miss(session):
    """Asking for a range that overlaps the cache should only fetch the gap."""
    raw_first = {datetime(2026, 5, 21, h, tzinfo=UTC): 50.0 for h in range(2)}
    raw_second = {datetime(2026, 5, 21, h, tzinfo=UTC): 60.0 for h in range(2, 5)}
    with aioresponses() as m:
        m.get(NPS_URL_RE, payload=_stub_response(raw_first))
        m.get(NPS_URL_RE, payload=_stub_response(raw_second))
        client = EleringNpsClient(session)
        await client.async_get_prices(
            datetime(2026, 5, 21, 0, tzinfo=UTC),
            datetime(2026, 5, 21, 2, tzinfo=UTC),
        )
        prices = await client.async_get_prices(
            datetime(2026, 5, 21, 0, tzinfo=UTC),
            datetime(2026, 5, 21, 5, tzinfo=UTC),
        )
    # All five hours returned, mixing cache + fresh fetch
    assert len(prices) == 5
    assert prices[datetime(2026, 5, 21, 0, tzinfo=UTC)] == pytest.approx(0.050)
    assert prices[datetime(2026, 5, 21, 4, tzinfo=UTC)] == pytest.approx(0.060)


@pytest.mark.asyncio
async def test_async_get_prices_5xx_raises_nps_error(session):
    with aioresponses() as m:
        m.get(NPS_URL_RE, status=502)
        client = EleringNpsClient(session)
        with pytest.raises(NpsError):
            await client.async_get_prices(
                datetime(2026, 5, 21, 0, tzinfo=UTC),
                datetime(2026, 5, 21, 1, tzinfo=UTC),
            )


@pytest.mark.asyncio
async def test_async_get_prices_empty_range_no_http(session):
    """start == end means nothing to fetch; cache or not, return empty without HTTP."""
    with aioresponses():
        client = EleringNpsClient(session)
        result = await client.async_get_prices(
            datetime(2026, 5, 21, 0, tzinfo=UTC),
            datetime(2026, 5, 21, 0, tzinfo=UTC),
        )
    assert result == {}


@pytest.mark.asyncio
async def test_async_get_prices_aggregates_quarter_hour_to_hourly_mean(session):
    """Elering switched to 15-min resolution: 4 quarter rows per hour. Aggregate
    them to the hourly mean instead of letting later quarters overwrite earlier ones.
    """
    hour0 = datetime(2026, 5, 24, 12, tzinfo=UTC)
    # Four quarter-hour rows in the same hour with very different prices
    # (May 24 EE saw prices swing within the hour). Mean = (2.86+2.34+6.85+6.85)/4 = 4.725 €/MWh.
    raw_rows = [
        {"timestamp": int((hour0).timestamp()), "price": 2.86},
        {"timestamp": int((hour0 + timedelta(minutes=15)).timestamp()), "price": 2.34},
        {"timestamp": int((hour0 + timedelta(minutes=30)).timestamp()), "price": 6.85},
        {"timestamp": int((hour0 + timedelta(minutes=45)).timestamp()), "price": 6.85},
    ]
    with aioresponses() as m:
        m.get(
            NPS_URL_RE,
            payload={"success": True, "data": {"ee": raw_rows}},
        )
        client = EleringNpsClient(session)
        prices = await client.async_get_prices(hour0, hour0 + timedelta(hours=1))
    # Hourly mean in EUR/kWh = 4.725 / 1000 = 0.004725
    assert prices == {hour0: pytest.approx(0.004725)}


@pytest.mark.asyncio
async def test_clear_cache_empties_internal_dict(session):
    raw = {datetime(2026, 5, 21, h, tzinfo=UTC): 50.0 for h in range(3)}
    with aioresponses() as m:
        m.get(NPS_URL_RE, payload=_stub_response(raw))
        client = EleringNpsClient(session)
        await client.async_get_prices(
            datetime(2026, 5, 21, 0, tzinfo=UTC),
            datetime(2026, 5, 21, 3, tzinfo=UTC),
        )
        assert client.cache_size == 3
        client.clear_cache()
        assert client.cache_size == 0


@pytest.mark.asyncio
async def test_async_get_prices_cache_size_property(session):
    raw = {datetime(2026, 5, 21, h, tzinfo=UTC): 50.0 for h in range(3)}
    with aioresponses() as m:
        m.get(NPS_URL_RE, payload=_stub_response(raw))
        client = EleringNpsClient(session)
        assert client.cache_size == 0
        await client.async_get_prices(
            datetime(2026, 5, 21, 0, tzinfo=UTC),
            datetime(2026, 5, 21, 3, tzinfo=UTC),
        )
        assert client.cache_size == 3


@pytest.mark.asyncio
async def test_evict_after_drops_only_recent_hours(session):
    """Regression: an hour cached mid-settlement keeps a partial-quarter mean
    for the process lifetime. evict_after must drop exactly the hours at or
    after the cutoff so the next async_get_prices re-fetches them complete."""
    raw = {datetime(2026, 5, 21, h, tzinfo=UTC): 50.0 for h in range(4)}
    with aioresponses() as m:
        m.get(NPS_URL_RE, payload=_stub_response(raw))
        client = EleringNpsClient(session)
        await client.async_get_prices(
            datetime(2026, 5, 21, 0, tzinfo=UTC),
            datetime(2026, 5, 21, 4, tzinfo=UTC),
        )
        assert client.cache_size == 4

        client.evict_after(datetime(2026, 5, 21, 2, tzinfo=UTC))
        assert client.cache_size == 2

        # Re-requesting the evicted hours hits the network again with the
        # now-complete quarter data and overwrites the partial means.
        updated = {
            datetime(2026, 5, 21, 2, tzinfo=UTC): 70.0,
            datetime(2026, 5, 21, 3, tzinfo=UTC): 70.0,
        }
        m.get(NPS_URL_RE, payload=_stub_response(updated))
        prices = await client.async_get_prices(
            datetime(2026, 5, 21, 0, tzinfo=UTC),
            datetime(2026, 5, 21, 4, tzinfo=UTC),
        )
    assert prices[datetime(2026, 5, 21, 0, tzinfo=UTC)] == pytest.approx(0.050)
    assert prices[datetime(2026, 5, 21, 3, tzinfo=UTC)] == pytest.approx(0.070)


@pytest.mark.asyncio
async def test_async_get_prices_chunks_long_ranges(session):
    """A months-spanning gap must be fetched in ≤31-day requests — a single
    request returns ~35k quarter rows and risks an Elering timeout."""
    start = datetime(2026, 1, 1, 0, tzinfo=UTC)
    end = datetime(2026, 3, 12, 0, tzinfo=UTC)  # 70 days → 3 chunks
    with aioresponses() as m:
        # One stub per expected chunk; a fourth call would raise (no match).
        for _ in range(3):
            m.get(NPS_URL_RE, payload=_stub_response({}))
        client = EleringNpsClient(session)
        await client.async_get_prices(start, end)
    assert sum(len(v) for v in m.requests.values()) == 3


@pytest.mark.parametrize(
    "response",
    [
        [],
        {"success": False, "data": {"ee": []}},
        {"data": None},
        {"data": {"ee": {}}},
        {"data": {"ee": ["invalid"]}},
        {"data": {"ee": [{"timestamp": "invalid", "price": 50}]}},
        {"data": {"ee": [{"timestamp": 1779321600, "price": "invalid"}]}},
        {"data": {"ee": [{"timestamp": 1779321600, "price": "NaN"}]}},
    ],
)
async def test_invalid_price_data_raises_nps_error_without_caching(session, response):
    client = EleringNpsClient(session)
    with aioresponses() as mocked:
        mocked.get(NPS_URL_RE, payload=response)
        with pytest.raises(NpsError):
            await client.async_get_prices(
                datetime(2026, 5, 21, tzinfo=UTC), datetime(2026, 5, 22, tzinfo=UTC)
            )
    assert client.cache_size == 0


async def test_non_json_price_response_raises_nps_error(session):
    with aioresponses() as mocked:
        mocked.get(NPS_URL_RE, body="<html>Maintenance</html>")
        with pytest.raises(NpsError):
            await EleringNpsClient(session).async_get_prices(
                datetime(2026, 5, 21, tzinfo=UTC), datetime(2026, 5, 22, tzinfo=UTC)
            )


async def test_price_cache_excludes_rows_outside_requested_range(session):
    start = datetime(2026, 5, 21, tzinfo=UTC)
    end = start + timedelta(hours=1)
    with aioresponses() as mocked:
        mocked.get(NPS_URL_RE, payload=_stub_response({start: 50.0, end: 100.0}))
        client = EleringNpsClient(session)
        assert await client.async_get_prices(start, end) == {start: 0.05}
    assert client.cache_snapshot([end]) == {end.isoformat(): None}


@pytest.mark.asyncio
async def test_nps_requests_only_ee_field_and_fetches_contiguous_gaps(session):
    """NPS requests pass fields=ee and fetch disjoint missing spans separately (#25)."""
    base = datetime(2026, 5, 1, 0, tzinfo=UTC)
    client = EleringNpsClient(session)
    # Pre-populate hours 1..48 in cache; hours 0 and 49 are missing.
    for h in range(1, 49):
        client._cache[base + timedelta(hours=h)] = 0.05

    with aioresponses() as mocked:
        mocked.get(NPS_URL_RE, payload=_stub_response({base: 40.0}))
        mocked.get(NPS_URL_RE, payload=_stub_response({base + timedelta(hours=49): 60.0}))
        prices = await client.async_get_prices(base, base + timedelta(hours=50))

    assert len(prices) == 50
    assert prices[base] == pytest.approx(0.04)
    assert prices[base + timedelta(hours=49)] == pytest.approx(0.06)
    reqs = [call for calls in mocked.requests.values() for call in calls]
    assert len(reqs) == 2
    for req in reqs:
        assert req.kwargs["params"]["fields"] == "ee"
