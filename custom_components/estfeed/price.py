"""Electricity price sensors' data: Elering spot prices for today and tomorrow.

The spot price is the hourly Nord Pool EE price excl. VAT (the mean of its
15-minute quarters). The total price is that hour's consumption price per kWh
under the entry's pricing options (supplier and network tariffs, or the plain
margin), incl. VAT; monthly fees are not per-kWh and are left out.

Price lists use ``{"time": <local ISO time>, "price": <EUR/kWh>}`` items at the
entry's price interval (60 or 15 minutes), the same shape and attribute rules
as the ENTSO-e integration, so price-window templates written for it work
unchanged.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import CONF_PRICE_INTERVAL, DEFAULT_PRICE_INTERVAL
from .nps import EleringNpsClient, NpsError
from .pricing import PricingConfig

_LOGGER = logging.getLogger(__name__)

_ESTONIA_TZ = ZoneInfo("Europe/Tallinn")

PRICE_UPDATE_INTERVAL = timedelta(minutes=15)


class PriceKind(StrEnum):
    """Which price a sensor shows."""

    SPOT = "spot"
    TOTAL = "total"


@dataclass(frozen=True, slots=True)
class PriceData:
    """Spot prices (EUR/kWh excl. VAT) from yesterday to tomorrow.

    ``spot`` is keyed by top-of-hour UTC (hourly means), ``quarters`` by
    quarter start UTC.
    """

    spot: dict[datetime, float]
    quarters: dict[datetime, float]
    fetched_at: datetime

    def series(self, interval: int) -> dict[datetime, float]:
        return self.quarters if interval == 15 else self.spot


def price_interval(options: Mapping[str, Any]) -> int:
    """The entry's price interval in minutes: 60 or 15."""
    return 15 if str(options.get(CONF_PRICE_INTERVAL, DEFAULT_PRICE_INTERVAL)) == "15" else 60


def local_day_bounds(day_offset: int, now: datetime) -> tuple[datetime, datetime]:
    """UTC start and end of the Estonian calendar day ``day_offset`` days from ``now``.

    23 or 25 hours long on the days daylight saving starts or ends.
    """
    local_today = now.astimezone(_ESTONIA_TZ).date()
    day = local_today + timedelta(days=day_offset)
    start = datetime(day.year, day.month, day.day, tzinfo=_ESTONIA_TZ)
    nxt = day + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=_ESTONIA_TZ)
    return start.astimezone(UTC), end.astimezone(UTC)


def hourly_means(quarters: Mapping[datetime, float]) -> dict[datetime, float]:
    """Hourly means of quarter-hour prices, for complete hours only.

    An hour needs all four quarters, so an hour caught mid-publication has no
    mean yet. If every price is at :00 (hourly data), each is its hour's price.
    """
    hourly_only = all(q.minute == 0 for q in quarters)
    by_hour: dict[datetime, list[float]] = {}
    for q, price in quarters.items():
        by_hour.setdefault(q.replace(minute=0), []).append(price)
    return {
        hour: sum(prices) / len(prices)
        for hour, prices in by_hour.items()
        if len(prices) == 4 or hourly_only
    }


def monthly_fees(options: Mapping[str, Any], at: datetime) -> float:
    """Supplier and network monthly fees at ``at``, EUR per month incl. VAT."""
    config = PricingConfig.from_options(options)
    model = config.cost_model()
    local_day = at.astimezone(_ESTONIA_TZ).date()
    fees = model.supplier_on(local_day).monthly_fee
    network = model.network_on(local_day)
    if network is not None:
        fees += network.monthly_fee
    return round(fees * (1 + config.vat_at(at) / 100), 2)


def hourly_price_fn(
    kind: PriceKind, options: Mapping[str, Any]
) -> Callable[[datetime, float], float | None]:
    """``(hour_utc, spot) -> EUR/kWh`` for one sensor kind."""
    if kind == PriceKind.SPOT:
        return lambda _hour, spot: spot
    config = PricingConfig.from_options(options)
    model = config.cost_model()

    def total(hour: datetime, spot: float) -> float | None:
        unit = model.unit_price(hour, spot)
        if unit is None:
            return None
        return unit * (1 + config.vat_at(hour) / 100)

    return total


def price_list(
    spot: Mapping[datetime, float],
    start: datetime,
    end: datetime,
    price_fn: Callable[[datetime, float], float | None],
) -> list[dict[str, Any]]:
    """``{time, price}`` items in [start, end), oldest first.

    ``time`` is the interval start in Estonian time, formatted like the
    ENTSO-e integration (``2026-12-11 07:00:00+02:00``). Intervals without a
    price are left out, so a list for a day not yet published is empty.
    """
    items: list[dict[str, Any]] = []
    for at in sorted(t for t in spot if start <= t < end):
        price = price_fn(at, spot[at])
        if price is None:
            continue
        local = at.astimezone(_ESTONIA_TZ)
        items.append({"time": local.isoformat(sep=" "), "price": round(price, 5)})
    return items


def day_slots(day_offset: int, now: datetime, interval: int = 60) -> int:
    """Number of price intervals in an Estonian calendar day.

    23, 24 or 25 hours; four times that with a 15-minute interval.
    """
    start, end = local_day_bounds(day_offset, now)
    return round((end - start).total_seconds() / 60 / interval)


def current_slot(now: datetime, interval: int = 60) -> datetime:
    """Start of the current 60- or 15-minute price interval, UTC."""
    now = now.astimezone(UTC)
    return now.replace(minute=now.minute - now.minute % interval, second=0, microsecond=0)


class PriceCoordinator(DataUpdateCoordinator[PriceData]):
    """Fetches today's and tomorrow's Elering spot prices every 15 minutes.

    Uses its own price client, so it never shares a cache with the cost
    statistics. A failed fetch keeps the last good data: day-ahead prices do
    not change once published.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        client: EleringNpsClient,
        options: Mapping[str, Any],
        name: str,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"Estfeed prices {name}",
            update_interval=PRICE_UPDATE_INTERVAL,
        )
        self._client = client
        self.options: Mapping[str, Any] = options

    async def _async_update_data(self) -> PriceData:
        now = datetime.now(tz=UTC)
        # Yesterday too: until tomorrow is complete, `prices` is yesterday + today.
        start, _ = local_day_bounds(-1, now)
        _, end = local_day_bounds(1, now)
        # Start from an empty client cache so every quarter is read again; the
        # client's own hourly means are not used (see hourly_means).
        self._client.clear_cache()
        try:
            await self._client.async_get_prices(start, end)
        except NpsError as err:
            if self.data is not None:
                _LOGGER.warning("Elering price fetch failed, keeping earlier prices: %s", err)
                return self.data
            raise UpdateFailed(str(err)) from err
        # Merge into the prices already held: an empty or partial answer must
        # not drop quarters that were published earlier.
        quarters = (
            {q: p for q, p in self.data.quarters.items() if start <= q < end}
            if self.data is not None
            else {}
        )
        quarters.update(self._client.quarter_prices(start, end))
        if not quarters:
            raise UpdateFailed("Elering returned no prices")
        return PriceData(spot=hourly_means(quarters), quarters=quarters, fetched_at=now)
