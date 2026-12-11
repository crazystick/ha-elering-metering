"""Electricity price sensors' data: Elering spot prices for today and tomorrow.

The spot price is the hourly Nord Pool EE price excl. VAT (the mean of its
15-minute quarters). The total price is that hour's consumption price per kWh
under the entry's pricing options (supplier and network tariffs, or the plain
margin), incl. VAT; monthly fees are not per-kWh and are left out.

Price lists use ``{"time": <local ISO time>, "price": <EUR/kWh>}`` items, the
same shape as the ENTSO-e integration, so price-window templates written for
it work unchanged.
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
    """Hourly spot prices (EUR/kWh excl. VAT) keyed by top-of-hour UTC."""

    spot: dict[datetime, float]
    fetched_at: datetime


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
    """Hourly ``{time, price}`` items in [start, end), oldest first.

    ``time`` is the hour start in Estonian time, formatted like the ENTSO-e
    integration (``2026-12-11 07:00:00+02:00``). Hours without a price are
    left out, so a list for a day not yet published is empty.
    """
    items: list[dict[str, Any]] = []
    for hour in sorted(h for h in spot if start <= h < end):
        price = price_fn(hour, spot[hour])
        if price is None:
            continue
        local = hour.astimezone(_ESTONIA_TZ)
        items.append({"time": local.isoformat(sep=" "), "price": round(price, 5)})
    return items


def day_hours(day_offset: int, now: datetime) -> int:
    """Number of hours in an Estonian calendar day (23, 24 or 25)."""
    start, end = local_day_bounds(day_offset, now)
    return round((end - start).total_seconds() / 3600)


def current_hour(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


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
        start, _ = local_day_bounds(0, now)
        _, end = local_day_bounds(1, now)
        # The client caches an hour's mean even when only some of its quarters
        # are published; starting empty re-reads every hour on each refresh.
        self._client.clear_cache()
        try:
            spot = await self._client.async_get_prices(start, end)
        except NpsError as err:
            if self.data is not None:
                _LOGGER.warning("Elering price fetch failed, keeping earlier prices: %s", err)
                return self.data
            raise UpdateFailed(str(err)) from err
        return PriceData(spot=spot, fetched_at=now)
