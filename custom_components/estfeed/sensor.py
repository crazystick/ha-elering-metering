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
from homeassistant.const import EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import AccountingInterval, MeteringPoint, interval_value
from .const import ATTRIBUTION, DOMAIN, CommodityType, Kind
from .coordinator import EstfeedCoordinator
from .entity import meter_device_info
from .price import (
    PriceCoordinator,
    PriceKind,
    current_slot,
    day_slots,
    hourly_price_fn,
    local_day_bounds,
    monthly_fees,
    price_interval,
    price_list,
)
from .statistics import eic_suffix

if TYPE_CHECKING:
    from collections import deque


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
    intervals: list[AccountingInterval] | deque[AccountingInterval],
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


class _EstfeedEntity(CoordinatorEntity[EstfeedCoordinator]):
    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True

    def __init__(self, coordinator: EstfeedCoordinator, meter: MeteringPoint) -> None:
        super().__init__(coordinator)
        self._meter = meter

    @property
    def device_info(self) -> DeviceInfo:
        return meter_device_info(self.coordinator, self._meter)


class LaggingSensor(_EstfeedEntity, SensorEntity):
    """A consumption/production total over yesterday / MTD / previous month."""

    def __init__(
        self,
        coordinator: EstfeedCoordinator,
        meter: MeteringPoint,
        kind: Kind,
        period: LaggingPeriod,
        multi_meter: bool,
    ) -> None:
        super().__init__(coordinator, meter)
        self._kind = kind
        self._period = period
        self._multi_meter = multi_meter
        suffix = eic_suffix(meter.eic)
        self._attr_unique_id = f"{DOMAIN}_{coordinator.slug}_{kind.value}_{period.value}_{suffix}"
        self._attr_translation_key = f"{kind.value}_{period.value}"
        self._attr_device_class = SensorDeviceClass.ENERGY
        if meter.commodity_type == CommodityType.ELECTRICITY:
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        else:
            self._attr_device_class = SensorDeviceClass.GAS
            self._attr_native_unit_of_measurement = "m³"
        # Production sensors disabled by default (most users don't generate).
        if kind == Kind.PRODUCTION:
            self._attr_entity_registry_enabled_default = False

    @property
    def _bucket(self) -> list[AccountingInterval]:
        return list(self.coordinator.cache.get((self._meter.eic, self._kind), []))

    @property
    def available(self) -> bool:
        return bool(self._bucket)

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


class CumulativeSinceResetSensor(_EstfeedEntity, SensorEntity):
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
            self._attr_native_unit_of_measurement = "m³"
        if kind == Kind.PRODUCTION:
            self._attr_entity_registry_enabled_default = False

    @property
    def _key(self) -> tuple[str, Kind]:
        return (self._meter.eic, self._kind)

    @property
    def available(self) -> bool:
        return self._key in self.coordinator.baselines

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


class LatestIntervalSensor(_EstfeedEntity, SensorEntity):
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
        all_intervals = [
            ival
            for (eic, _kind), bucket in self.coordinator.cache.items()
            if eic == self._meter.eic
            for ival in bucket
        ]
        return max((i.period_start for i in all_intervals), default=None)


class PriceSensor(CoordinatorEntity[PriceCoordinator], SensorEntity):
    """Current electricity price, with today's and tomorrow's price lists.

    The state is the current interval's price in EUR/kWh, at the entry's
    price interval (60 or 15 minutes). ``prices_today``, ``prices_tomorrow``
    and ``prices`` hold ``{time, price}`` items at the same interval; they are
    kept out of the recorder. As in the ENTSO-e integration, ``prices`` is
    today and tomorrow once tomorrow is complete, else yesterday and today.
    """

    _attr_attribution = "Prices provided by Elering (Nord Pool EE day-ahead)"
    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "EUR/kWh"
    _attr_suggested_display_precision = 4
    _attr_icon = "mdi:cash"
    _unrecorded_attributes = frozenset({"prices_today", "prices_tomorrow", "prices"})

    def __init__(
        self, coordinator: PriceCoordinator, entry: ConfigEntry, slug: str, kind: PriceKind
    ) -> None:
        super().__init__(coordinator)
        self._kind = kind
        self._entry = entry
        self._attr_unique_id = f"{slug}_price_{kind.value}"
        self._attr_translation_key = f"price_{kind.value}"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self._entry.entry_id}_price")},
            name=f"{self._entry.title} electricity price",
            manufacturer="Elering",
            model="Nord Pool EE day-ahead price",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # The state is the current interval's price, so it must change at each
        # interval start even when no fetch happens then.
        self.async_on_remove(
            async_track_time_change(self.hass, self._on_interval, minute=[0, 15, 30, 45], second=0)
        )

    @callback
    def _on_interval(self, _now: datetime) -> None:
        self.async_write_ha_state()

    @property
    def _interval(self) -> int:
        return price_interval(self.coordinator.options)

    def _lists(
        self,
    ) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
        """Yesterday's, today's and tomorrow's price lists."""
        data = self.coordinator.data
        if data is None:
            return [], [], []
        now = datetime.now(tz=UTC)
        series = data.series(self._interval)
        fn = hourly_price_fn(self._kind, self.coordinator.options)
        return (
            price_list(series, *local_day_bounds(-1, now), fn),
            price_list(series, *local_day_bounds(0, now), fn),
            price_list(series, *local_day_bounds(1, now), fn),
        )

    @property
    def available(self) -> bool:
        data = self.coordinator.data
        slot = current_slot(datetime.now(tz=UTC), self._interval)
        return data is not None and slot in data.series(self._interval)

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.data
        if data is None:
            return None
        slot = current_slot(datetime.now(tz=UTC), self._interval)
        spot = data.series(self._interval).get(slot)
        if spot is None:
            return None
        price = hourly_price_fn(self._kind, self.coordinator.options)(slot, spot)
        return None if price is None else round(price, 5)

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        yesterday, today, tomorrow = self._lists()
        values = [float(i["price"]) for i in today]  # type: ignore[arg-type]
        tomorrow_valid = len(tomorrow) == day_slots(1, datetime.now(tz=UTC), self._interval)
        attrs: dict[str, object] = {
            "prices_today": today,
            "prices_tomorrow": tomorrow,
            "prices": today + tomorrow if tomorrow_valid else yesterday + today + tomorrow,
            "tomorrow_valid": tomorrow_valid,
        }
        if values:
            attrs.update(
                min_today=min(values),
                max_today=max(values),
                average_today=round(sum(values) / len(values), 5),
            )
        if self._kind == PriceKind.TOTAL:
            # Per month, not per kWh, so not part of the price.
            attrs["monthly_fees"] = monthly_fees(self.coordinator.options, datetime.now(tz=UTC))
        return attrs


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create sensor entities for each meter."""
    coordinator: EstfeedCoordinator = hass.data[DOMAIN][entry.entry_id]
    multi_meter = len(coordinator.meters) > 1
    entities: list[SensorEntity] = []
    for meter in coordinator.meters:
        for kind in (Kind.CONSUMPTION, Kind.PRODUCTION):
            for period in LaggingPeriod:
                entities.append(LaggingSensor(coordinator, meter, kind, period, multi_meter))
            entities.append(CumulativeSinceResetSensor(coordinator, meter, kind))
        entities.append(LatestIntervalSensor(coordinator, meter))
    if coordinator.price_coordinator is not None:
        entities.extend(
            PriceSensor(coordinator.price_coordinator, entry, coordinator.slug, kind)
            for kind in PriceKind
        )
    async_add_entities(entities)
