"""Tests for entry setup and service targeting."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed, ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.estfeed import _async_register_services, async_setup_entry
from custom_components.estfeed.api import EstfeedAuthError
from custom_components.estfeed.const import CONF_CLIENT_ID, CONF_CLIENT_SECRET, DOMAIN


@pytest.mark.parametrize("service", ["backfill_history", "set_cumulative_reset_at"])
@pytest.mark.parametrize("target", [None, "first", "missing", ""])
async def test_service_targets_only_selected_loaded_entries(hass, service, target):
    first, second = MagicMock(), MagicMock()
    for coordinator in (first, second):
        coordinator.async_initial_backfill = AsyncMock()
        coordinator.async_set_cumulative_reset_at = AsyncMock()
    hass.data[DOMAIN] = {"first": first, "second": second}
    _async_register_services(hass)
    data = {"reset_at": "2026-05-18T12:00:00+00:00"} if service == "set_cumulative_reset_at" else {}
    if target is not None:
        data["entry_id"] = target
    if target in ("missing", ""):
        with pytest.raises(ServiceValidationError, match="not loaded"):
            await hass.services.async_call(DOMAIN, service, data, blocking=True)
    else:
        await hass.services.async_call(DOMAIN, service, data, blocking=True)
    method = (
        "async_initial_backfill"
        if service == "backfill_history"
        else "async_set_cumulative_reset_at"
    )
    assert getattr(first, method).await_count == (1 if target in (None, "first") else 0)
    assert getattr(second, method).await_count == (1 if target is None else 0)


async def test_reset_action_interprets_naive_timestamp_in_local_timezone(hass):
    coordinator = MagicMock()
    coordinator.async_set_cumulative_reset_at = AsyncMock()
    hass.data[DOMAIN] = {"first": coordinator}
    _async_register_services(hass)
    with patch.object(dt_util, "DEFAULT_TIME_ZONE", ZoneInfo("Europe/Tallinn")):
        await hass.services.async_call(
            DOMAIN,
            "set_cumulative_reset_at",
            {"reset_at": "2026-05-18T12:00:00", "entry_id": "first"},
            blocking=True,
        )
    coordinator.async_set_cumulative_reset_at.assert_awaited_once_with(
        datetime(2026, 5, 18, 9, tzinfo=UTC)
    )


async def test_setup_rejected_credentials_trigger_auth_failure(hass):
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_CLIENT_ID: "cid", CONF_CLIENT_SECRET: "secret"}
    )
    with (
        patch(
            "custom_components.estfeed.EstfeedClient.list_metering_points",
            new=AsyncMock(side_effect=EstfeedAuthError("Rejected key")),
        ),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await async_setup_entry(hass, entry)


async def test_setup_consume_only_meter_does_not_trigger_cost_rebuild_on_restart(hass):
    """Consume-only meters have no production energy rows, so missing
    compensation cost stats must NOT trigger async_rebuild_cost on restart (#13)."""
    from custom_components.estfeed.api import MeteringPoint, Period
    from custom_components.estfeed.const import CONF_FRIENDLY_NAME, CommodityType

    meter = MeteringPoint(
        eic="38ZEE-00720089-N",
        commodity_type=CommodityType.ELECTRICITY,
        periods=[Period(start=datetime(2020, 1, 1, tzinfo=UTC), end=None)],
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_CLIENT_ID: "cid",
            CONF_CLIENT_SECRET: "secret",
            CONF_FRIENDLY_NAME: "Home",
        },
        unique_id="cid",
    )
    entry.add_to_hass(hass)

    def _fake_last_stats(_hass, _n, stat_id, _conv, _types):
        # Consumption and cost exist; production and compensation do not.
        if stat_id in ("estfeed:home_consumption_089n", "estfeed:home_cost_089n"):
            return {stat_id: [{"sum": 100.0}]}
        return {}

    fake_recorder = MagicMock()

    async def _exec(func, *args, **kwargs):
        return func(*args, **kwargs)

    fake_recorder.async_add_executor_job = _exec

    with (
        patch(
            "custom_components.estfeed.EstfeedClient.list_metering_points",
            new=AsyncMock(return_value=[meter]),
        ),
        patch("custom_components.estfeed.get_instance", return_value=fake_recorder),
        patch("custom_components.estfeed.get_last_statistics", side_effect=_fake_last_stats),
        patch(
            "custom_components.estfeed.EstfeedCoordinator.async_config_entry_first_refresh",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.estfeed.EstfeedCoordinator.async_warm_cache",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.estfeed.EstfeedCoordinator.async_rebuild_cost",
            new=AsyncMock(),
        ) as mock_rebuild,
        patch.object(
            hass.config_entries, "async_forward_entry_setups", new=AsyncMock(return_value=True)
        ),
    ):
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done()

    mock_rebuild.assert_not_awaited()


async def test_setup_newly_added_meter_gets_targeted_backfill(hass):
    """Adding a second meter later should backfill only the new meter (#13)."""
    from custom_components.estfeed.api import MeteringPoint, Period
    from custom_components.estfeed.const import CONF_FRIENDLY_NAME, CommodityType

    m1 = MeteringPoint(
        eic="38ZEE-00720089-N",
        commodity_type=CommodityType.ELECTRICITY,
        periods=[Period(start=datetime(2020, 1, 1, tzinfo=UTC), end=None)],
    )
    m2 = MeteringPoint(
        eic="38ZEE-00720099-X",
        commodity_type=CommodityType.ELECTRICITY,
        periods=[Period(start=datetime(2020, 1, 1, tzinfo=UTC), end=None)],
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_CLIENT_ID: "cid",
            CONF_CLIENT_SECRET: "secret",
            CONF_FRIENDLY_NAME: "Home",
        },
        unique_id="cid",
    )
    entry.add_to_hass(hass)

    def _fake_last_stats(_hass, _n, stat_id, _conv, _types):
        if stat_id in ("estfeed:home_consumption_089n", "estfeed:home_cost_089n"):
            return {stat_id: [{"sum": 100.0}]}
        return {}

    fake_recorder = MagicMock()

    async def _exec(func, *args, **kwargs):
        return func(*args, **kwargs)

    fake_recorder.async_add_executor_job = _exec

    with (
        patch(
            "custom_components.estfeed.EstfeedClient.list_metering_points",
            new=AsyncMock(return_value=[m1, m2]),
        ),
        patch("custom_components.estfeed.get_instance", return_value=fake_recorder),
        patch("custom_components.estfeed.get_last_statistics", side_effect=_fake_last_stats),
        patch(
            "custom_components.estfeed.EstfeedCoordinator.async_config_entry_first_refresh",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.estfeed.EstfeedCoordinator.async_warm_cache",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.estfeed.EstfeedCoordinator.async_initial_backfill",
            new=AsyncMock(),
        ) as mock_backfill,
        patch.object(
            hass.config_entries, "async_forward_entry_setups", new=AsyncMock(return_value=True)
        ),
    ):
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done()

    mock_backfill.assert_awaited_once_with(meters=[m2])
