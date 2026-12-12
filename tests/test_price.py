"""Tests for the electricity price sensors and their coordinator."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.estfeed.const import (
    CONF_MARGIN_EUR_PER_KWH,
    CONF_NETWORK_TARIFFS,
    CONF_PRICE_INTERVAL,
    CONF_SUPPLIER_TARIFFS,
    CONF_VAT_MODE,
    CONF_VAT_PERCENT,
    DOMAIN,
    VAT_MODE_CUSTOM,
)
from custom_components.estfeed.nps import NpsError
from custom_components.estfeed.price import (
    PriceCoordinator,
    PriceData,
    PriceKind,
    current_slot,
    day_slots,
    hourly_means,
    hourly_price_fn,
    local_day_bounds,
    monthly_fees,
    price_list,
)
from custom_components.estfeed.sensor import PriceSensor

TALLINN = ZoneInfo("Europe/Tallinn")


def _utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=TALLINN).astimezone(UTC)


OPTIONS = {
    CONF_VAT_MODE: VAT_MODE_CUSTOM,
    CONF_VAT_PERCENT: 24.0,
    CONF_MARGIN_EUR_PER_KWH: 0.05,
    CONF_SUPPLIER_TARIFFS: "- from: 2026-01-01\n  spot_margin: 0.00915\n",
    CONF_NETWORK_TARIFFS: (
        "- from: 2026-06-01\n  day: 0.0369\n  night: 0.021\n  per_kwh: 0.01808\n  monthly_fee: 20.64\n"
    ),
}


# ---- day bounds and lists ----


@pytest.mark.parametrize(
    ("now", "hours"),
    [
        (_utc(2026, 12, 11, 10), 24),
        (_utc(2026, 3, 29, 10), 23),  # clocks forward
        (_utc(2026, 10, 25, 10), 25),  # clocks back
    ],
)
def test_local_day_bounds_follow_estonian_days(now, hours):
    start, end = local_day_bounds(0, now)
    assert start == datetime(*now.astimezone(TALLINN).timetuple()[:3], tzinfo=TALLINN)
    assert (end - start) == timedelta(hours=hours)


def test_tomorrow_starts_at_local_midnight():
    # 23:30 UTC on 10 Dec is already 11 Dec in Tallinn.
    start, _ = local_day_bounds(1, datetime(2026, 12, 10, 23, 30, tzinfo=UTC))
    assert start == _utc(2026, 12, 12, 0)


def test_price_list_format_matches_entsoe():
    spot = {_utc(2026, 12, 11, h): 0.1 + h / 1000 for h in range(24)}
    spot[_utc(2026, 12, 10, 23)] = 9.9  # outside the window
    items = price_list(spot, *local_day_bounds(0, _utc(2026, 12, 11, 12)), lambda _h, s: s)
    assert len(items) == 24
    assert items[0] == {"time": "2026-12-11 00:00:00+02:00", "price": 0.1}
    assert items[7] == {"time": "2026-12-11 07:00:00+02:00", "price": 0.107}


def test_price_list_skips_unpriced_hours():
    spot = {_utc(2026, 12, 11, 0): 0.1, _utc(2026, 12, 11, 1): 0.2}
    items = price_list(
        spot, *local_day_bounds(0, _utc(2026, 12, 11, 12)), lambda _h, s: None if s > 0.15 else s
    )
    assert [i["price"] for i in items] == [0.1]


# ---- price functions ----


def test_spot_price_is_the_raw_price():
    assert hourly_price_fn(PriceKind.SPOT, OPTIONS)(_utc(2026, 12, 11, 10), 0.123) == 0.123


@pytest.mark.parametrize(
    ("local", "network"),
    [
        ((2026, 12, 11, 10), 0.0369),  # Friday daytime
        ((2026, 12, 11, 23), 0.021),  # night
        ((2026, 12, 12, 10), 0.021),  # Saturday
        ((2026, 12, 24, 10), 0.021),  # Christmas Eve
    ],
)
def test_total_price_uses_supplier_and_network_tariffs(local, network):
    price = hourly_price_fn(PriceKind.TOTAL, OPTIONS)(_utc(*local), 0.10)
    assert price == pytest.approx((0.10 + 0.00915 + network + 0.01808) * 1.24)


def test_total_price_without_tariffs_is_spot_plus_margin_with_vat():
    options = {
        CONF_VAT_MODE: VAT_MODE_CUSTOM,
        CONF_VAT_PERCENT: 24.0,
        CONF_MARGIN_EUR_PER_KWH: 0.01,
    }
    assert hourly_price_fn(PriceKind.TOTAL, options)(_utc(2026, 12, 11, 10), 0.10) == pytest.approx(
        0.11 * 1.24
    )


def test_total_price_with_a_fixed_contract_ignores_spot():
    options = {**OPTIONS, CONF_SUPPLIER_TARIFFS: "- from: 2026-12-01\n  fixed_price: 0.12\n"}
    fn = hourly_price_fn(PriceKind.TOTAL, options)
    hour = _utc(2026, 12, 11, 23)
    assert fn(hour, 0.10) == pytest.approx(fn(hour, 0.90))


# ---- coordinator ----


def _client(
    prices: dict[datetime, float] | Exception, quarters: dict[datetime, float] | None = None
) -> MagicMock:
    client = MagicMock()
    client.clear_cache = MagicMock()
    client.quarter_prices = MagicMock(return_value=quarters or {})
    if isinstance(prices, Exception):
        client.async_get_prices = AsyncMock(side_effect=prices)
    else:
        client.async_get_prices = AsyncMock(return_value=prices)
    return client


@pytest.mark.asyncio
async def test_coordinator_fetches_today_and_tomorrow(hass, freezer):
    freezer.move_to("2026-12-11T10:15:00+00:00")
    hour = _utc(2026, 12, 11, 12)
    quarters = {hour + timedelta(minutes=15 * i): 0.1 + i / 100 for i in range(4)}
    client = _client({}, quarters)
    coord = PriceCoordinator(hass, client, OPTIONS, "Home")
    data = await coord._async_update_data()
    assert data.spot == {hour: pytest.approx(0.115)}
    start, end = client.async_get_prices.await_args.args
    assert start == _utc(2026, 12, 10, 0)  # from yesterday
    assert end == _utc(2026, 12, 13, 0)
    # Starts from an empty cache so partly published hours are re-read.
    client.clear_cache.assert_called_once()


@pytest.mark.asyncio
async def test_coordinator_keeps_earlier_prices_when_a_fetch_fails(hass):
    coord = PriceCoordinator(hass, _client(NpsError("down")), OPTIONS, "Home")
    earlier = PriceData(
        spot={_utc(2026, 12, 11, 12): 0.1}, quarters={}, fetched_at=datetime.now(tz=UTC)
    )
    coord.data = earlier
    assert await coord._async_update_data() is earlier


@pytest.mark.asyncio
async def test_coordinator_first_fetch_failure_raises(hass):
    coord = PriceCoordinator(hass, _client(NpsError("down")), OPTIONS, "Home")
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()


# ---- sensor ----


def _sensor(
    hass,
    kind: PriceKind,
    spot: dict[datetime, float],
    quarters: dict[datetime, float] | None = None,
    options: dict | None = None,
) -> PriceSensor:
    coord = PriceCoordinator(hass, _client({}), options or OPTIONS, "Home")
    coord.data = PriceData(spot=spot, quarters=quarters or {}, fetched_at=datetime.now(tz=UTC))
    entry = MockConfigEntry(domain=DOMAIN, title="Home", data={}, options=OPTIONS)
    return PriceSensor(coord, entry, "home", kind)


def _two_days() -> dict[datetime, float]:
    spot = {}
    for day in (11, 12):
        for h in range(24):
            spot[_utc(2026, 12, day, h)] = round(0.05 + h / 100, 4)
    return spot


@pytest.mark.asyncio
async def test_sensor_state_is_current_hour_price(hass, freezer):
    freezer.move_to(_utc(2026, 12, 11, 10, 40).isoformat())
    spot = _two_days()
    assert _sensor(hass, PriceKind.SPOT, spot).native_value == pytest.approx(0.15)
    total = _sensor(hass, PriceKind.TOTAL, spot).native_value
    assert total == pytest.approx(round((0.15 + 0.00915 + 0.0369 + 0.01808) * 1.24, 5))


@pytest.mark.asyncio
async def test_sensor_attributes(hass, freezer):
    freezer.move_to(_utc(2026, 12, 11, 10, 40).isoformat())
    attrs = _sensor(hass, PriceKind.SPOT, _two_days()).extra_state_attributes
    assert len(attrs["prices_today"]) == 24
    assert len(attrs["prices_tomorrow"]) == 24
    assert attrs["prices"] == attrs["prices_today"] + attrs["prices_tomorrow"]
    assert attrs["prices_tomorrow"][0]["time"] == "2026-12-12 00:00:00+02:00"
    assert attrs["tomorrow_valid"] is True
    assert attrs["min_today"] == pytest.approx(0.05)
    assert attrs["max_today"] == pytest.approx(0.28)


@pytest.mark.asyncio
async def test_sensor_before_tomorrows_prices_are_published(hass, freezer):
    freezer.move_to(_utc(2026, 12, 11, 10, 40).isoformat())
    spot = {h: p for h, p in _two_days().items() if h < _utc(2026, 12, 12, 0)}
    attrs = _sensor(hass, PriceKind.TOTAL, spot).extra_state_attributes
    assert attrs["prices_tomorrow"] == []
    assert attrs["tomorrow_valid"] is False


@pytest.mark.asyncio
async def test_sensor_unavailable_without_current_hour(hass, freezer):
    freezer.move_to(_utc(2026, 12, 11, 10, 40).isoformat())
    sensor = _sensor(hass, PriceKind.SPOT, {_utc(2026, 12, 11, 9): 0.1})
    assert sensor.available is False
    assert sensor.native_value is None


def test_price_lists_are_not_recorded():
    assert {"prices_today", "prices_tomorrow", "prices"} <= PriceSensor._unrecorded_attributes


@pytest.mark.parametrize(
    ("interval", "expected"), [(60, _utc(2026, 12, 11, 10)), (15, _utc(2026, 12, 11, 10, 45))]
)
def test_current_slot_truncates_to_the_interval(interval, expected):
    assert current_slot(_utc(2026, 12, 11, 10, 59), interval) == expected


@pytest.mark.parametrize(
    ("now", "hours"),
    [
        (_utc(2026, 12, 10, 12), 24),
        (_utc(2026, 3, 28, 12), 23),  # tomorrow the clocks go forward
        (_utc(2026, 10, 24, 12), 25),  # tomorrow the clocks go back
    ],
)
def test_day_slots_for_tomorrow(now, hours):
    assert day_slots(1, now) == hours
    assert day_slots(1, now, 15) == hours * 4


@pytest.mark.asyncio
async def test_tomorrow_valid_needs_every_hour(hass, freezer):
    freezer.move_to(_utc(2026, 12, 11, 15).isoformat())
    spot = _two_days()
    del spot[_utc(2026, 12, 12, 13)]  # one hour of tomorrow missing
    assert _sensor(hass, PriceKind.SPOT, spot).extra_state_attributes["tomorrow_valid"] is False


@pytest.mark.asyncio
async def test_tomorrow_valid_on_the_short_dst_day(hass, freezer):
    freezer.move_to(_utc(2026, 3, 28, 15).isoformat())
    spot = {}
    for day in (28, 29):
        start, end = local_day_bounds(0 if day == 28 else 1, _utc(2026, 3, 28, 15))
        h = start
        while h < end:
            spot[h] = 0.1
            h += timedelta(hours=1)
    attrs = _sensor(hass, PriceKind.SPOT, spot).extra_state_attributes
    assert len(attrs["prices_tomorrow"]) == 23
    assert attrs["tomorrow_valid"] is True


@pytest.mark.asyncio
async def test_sensor_device_and_ids(hass):
    sensor = _sensor(hass, PriceKind.TOTAL, {})
    assert sensor.unique_id == "home_price_total"
    info = sensor.device_info
    assert info["name"] == "Home electricity price"
    assert info["entry_type"].value == "service"


@pytest.mark.asyncio
async def test_sensor_state_follows_the_hour(hass, freezer):
    from pytest_homeassistant_custom_component.common import (
        MockEntityPlatform,
        async_fire_time_changed,
    )

    freezer.move_to(_utc(2026, 12, 11, 10, 59, 30).isoformat())
    sensor = _sensor(hass, PriceKind.SPOT, _two_days())
    platform = MockEntityPlatform(hass)
    await platform.async_add_entities([sensor])
    await hass.async_block_till_done()
    assert float(hass.states.get(sensor.entity_id).state) == pytest.approx(0.15)

    freezer.move_to(_utc(2026, 12, 11, 11, 0, 0).isoformat())
    async_fire_time_changed(hass, _utc(2026, 12, 11, 11, 0, 0))
    await hass.async_block_till_done()
    assert float(hass.states.get(sensor.entity_id).state) == pytest.approx(0.16)


# ---- ENTSO-e compatible `prices` and the 15-minute interval ----


def _three_days(step_minutes: int = 60) -> dict[datetime, float]:
    """10-12 Dec, a price per interval: 0.05 + hour/100 + quarter/1000."""
    out = {}
    for day in (10, 11, 12):
        start = _utc(2026, 12, day, 0)
        for i in range(24 * 60 // step_minutes):
            at = start + timedelta(minutes=i * step_minutes)
            local = at.astimezone(TALLINN)
            out[at] = round(0.05 + local.hour / 100 + (local.minute // 15) / 1000, 4)
    return out


@pytest.mark.asyncio
async def test_prices_is_today_and_tomorrow_once_tomorrow_is_complete(hass, freezer):
    freezer.move_to(_utc(2026, 12, 11, 15).isoformat())
    attrs = _sensor(hass, PriceKind.SPOT, _three_days()).extra_state_attributes
    assert attrs["tomorrow_valid"] is True
    assert attrs["prices"][0]["time"] == "2026-12-11 00:00:00+02:00"
    assert len(attrs["prices"]) == 48


@pytest.mark.asyncio
async def test_prices_is_yesterday_and_today_before_tomorrow_is_complete(hass, freezer):
    freezer.move_to(_utc(2026, 12, 11, 9).isoformat())
    spot = {t: p for t, p in _three_days().items() if t < _utc(2026, 12, 12, 1)}
    attrs = _sensor(hass, PriceKind.SPOT, spot).extra_state_attributes
    assert attrs["tomorrow_valid"] is False
    assert attrs["prices"][0]["time"] == "2026-12-10 00:00:00+02:00"
    # yesterday + today + the one hour of tomorrow already published
    assert len(attrs["prices"]) == 49
    assert len(attrs["prices_today"]) == 24


QUARTER_OPTIONS = {**OPTIONS, CONF_PRICE_INTERVAL: "15"}


@pytest.mark.asyncio
async def test_quarter_hour_interval_lists_and_state(hass, freezer):
    freezer.move_to(_utc(2026, 12, 11, 10, 40).isoformat())
    sensor = _sensor(
        hass, PriceKind.SPOT, _three_days(), quarters=_three_days(15), options=QUARTER_OPTIONS
    )
    attrs = sensor.extra_state_attributes
    assert len(attrs["prices_today"]) == 96
    assert attrs["prices_today"][1] == {"time": "2026-12-11 00:15:00+02:00", "price": 0.051}
    assert attrs["tomorrow_valid"] is True
    # 10:40 is in the 10:30 quarter.
    assert sensor.native_value == pytest.approx(0.152)


@pytest.mark.asyncio
async def test_quarter_hour_total_price_uses_network_rate_of_its_hour(hass, freezer):
    freezer.move_to(_utc(2026, 12, 11, 21, 50).isoformat())  # Friday, last day-rate quarter
    sensor = _sensor(
        hass, PriceKind.TOTAL, _three_days(), quarters=_three_days(15), options=QUARTER_OPTIONS
    )
    assert sensor.native_value == pytest.approx(
        round((0.263 + 0.00915 + 0.0369 + 0.01808) * 1.24, 5)
    )


@pytest.mark.asyncio
async def test_coordinator_stores_quarters(hass, freezer):
    freezer.move_to("2026-12-11T10:15:00+00:00")
    quarters = {_utc(2026, 12, 11, 12, 15): 0.2}
    coord = PriceCoordinator(hass, _client({}, quarters), OPTIONS, "Home")
    data = await coord._async_update_data()
    assert data.quarters == quarters
    assert data.series(15) is data.quarters
    assert data.series(60) is data.spot
    assert data.spot == {}  # one quarter is not a complete hour


# ---- partial answers and complete hours ----


def test_hourly_means_need_all_four_quarters():
    h = _utc(2026, 12, 11, 12)
    quarters = {h + timedelta(minutes=15 * i): 0.1 * (i + 1) for i in range(4)}
    quarters.update({h + timedelta(hours=1, minutes=15 * i): 0.5 for i in range(3)})
    assert hourly_means(quarters) == {h: pytest.approx(0.25)}


def test_hourly_means_ignore_lone_full_hour_quarters():
    h = _utc(2026, 12, 11, 12)
    assert hourly_means({h: 0.1, h + timedelta(hours=1): 0.2}) == {}


@pytest.mark.asyncio
async def test_first_answer_with_only_full_hour_quarters_is_not_a_complete_day(hass, freezer):
    freezer.move_to(_utc(2026, 12, 11, 15).isoformat())
    tomorrow_hours = {_utc(2026, 12, 12, h): 0.1 for h in range(24)}
    coord = PriceCoordinator(hass, _client({}, tomorrow_hours), OPTIONS, "Home")
    data = await coord._async_update_data()
    assert data.spot == {}
    entry = MockConfigEntry(domain=DOMAIN, title="Home", data={}, options=OPTIONS)
    coord.data = data
    attrs = PriceSensor(coord, entry, "home", PriceKind.SPOT).extra_state_attributes
    assert attrs["prices_tomorrow"] == []
    assert attrs["tomorrow_valid"] is False


@pytest.mark.asyncio
async def test_empty_answer_keeps_earlier_prices(hass, freezer):
    freezer.move_to(_utc(2026, 12, 11, 15).isoformat())
    earlier = _three_days(15)
    coord = PriceCoordinator(hass, _client({}, {}), OPTIONS, "Home")
    coord.data = PriceData(
        spot=hourly_means(earlier), quarters=earlier, fetched_at=datetime.now(tz=UTC)
    )
    data = await coord._async_update_data()
    assert data.quarters == earlier
    assert len(data.spot) == 72


@pytest.mark.asyncio
async def test_partial_answer_is_merged_into_earlier_prices(hass, freezer):
    freezer.move_to(_utc(2026, 12, 11, 15).isoformat())
    earlier = {t: p for t, p in _three_days(15).items() if t < _utc(2026, 12, 12, 0)}
    tomorrow = {t: p for t, p in _three_days(15).items() if t >= _utc(2026, 12, 12, 0)}
    coord = PriceCoordinator(hass, _client({}, tomorrow), OPTIONS, "Home")
    coord.data = PriceData(
        spot=hourly_means(earlier), quarters=earlier, fetched_at=datetime.now(tz=UTC)
    )
    data = await coord._async_update_data()
    assert data.quarters == {**earlier, **tomorrow}


@pytest.mark.asyncio
async def test_first_empty_answer_raises(hass):
    coord = PriceCoordinator(hass, _client({}, {}), OPTIONS, "Home")
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()


@pytest.mark.asyncio
@pytest.mark.parametrize("interval_options", [OPTIONS, QUARTER_OPTIONS])
async def test_tomorrow_not_valid_with_one_quarter_missing(hass, freezer, interval_options):
    freezer.move_to(_utc(2026, 12, 11, 15).isoformat())
    quarters = _three_days(15)
    del quarters[_utc(2026, 12, 12, 13, 30)]
    sensor = _sensor(
        hass, PriceKind.SPOT, hourly_means(quarters), quarters=quarters, options=interval_options
    )
    assert sensor.extra_state_attributes["tomorrow_valid"] is False


# ---- monthly fees ----


def test_monthly_fees_include_vat():
    # OPTIONS: network monthly_fee 20.64, no supplier fee, 24 % VAT.
    assert monthly_fees(OPTIONS, _utc(2026, 12, 11, 12)) == pytest.approx(25.59)


@pytest.mark.asyncio
async def test_monthly_fees_only_on_the_total_price(hass, freezer):
    freezer.move_to(_utc(2026, 12, 11, 15).isoformat())
    assert _sensor(hass, PriceKind.TOTAL, _two_days()).extra_state_attributes["monthly_fees"] == (
        pytest.approx(25.59)
    )
    assert "monthly_fees" not in _sensor(hass, PriceKind.SPOT, _two_days()).extra_state_attributes
