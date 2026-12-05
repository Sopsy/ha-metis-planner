"""Combine market intervals, solar and load into a contiguous set of solver slots."""

from bisect import bisect_left, bisect_right
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from itertools import pairwise
from operator import itemgetter

from homeassistant.util import dt as dt_util

from .const import QUARTER, quarter_start
from .load import PowerForecast, average_load
from .optimizer import Slot

type Workdays = tuple[tuple[datetime, datetime], ...] | None

PV_WINDOW = timedelta(minutes=1)
PV_MAX_AGE = timedelta(minutes=2)
_HOUR = timedelta(hours=1)


class LiveAverage:
    """Time-weight live readings, retaining gaps and a bounded change history."""

    def __init__(self, retention: timedelta, max_age: timedelta) -> None:
        self._retention = retention
        self._max_age = max_age
        self._samples: deque[tuple[datetime, float | None]] = deque()

    def observe(
        self, at: datetime, value: float | None, previous_report: datetime | None
    ) -> None:
        """Record a reading without planning or persisting it."""
        if (
            previous_report is None
            or previous_report > at
            or (self._samples and at < self._samples[-1][0])
        ):
            self._samples.clear()
        elif self._samples and at - previous_report > self._max_age:
            gap = max(self._samples[-1][0], previous_report + self._max_age)
            self._samples.append((gap, None))
        if not self._samples:
            self._samples.append((at, value))
        elif at == self._samples[-1][0]:
            self._samples[-1] = (at, value)
        elif self._samples[-1][1] != value:
            self._samples.append((at, value))
        while len(self._samples) > 1 and self._samples[1][0] <= at - self._retention:
            self._samples.popleft()

    def average(
        self,
        end: datetime,
        reported_at: datetime | None,
        window: timedelta = PV_WINDOW,
    ) -> float | None:
        """Use only fresh data with a complete averaging window."""
        if reported_at is None or end - reported_at > self._max_age:
            return None
        start = cursor = end - window
        value = None
        total = 0.0
        for at, next_value in self._samples:
            if at <= start:
                value = next_value
                continue
            if at >= end:
                break
            if at > cursor:
                if value is None:
                    return None
                total += (at - cursor).total_seconds() * value
                cursor = at
            value = next_value
        if value is None:
            return None
        return (total + (end - cursor).total_seconds() * value) / window.total_seconds()


def is_workday(at: datetime, zone: tzinfo, workdays: Workdays) -> bool:
    """Use the same workday definition for tariffs and household demand."""
    if workdays is None:
        return at.astimezone(zone).weekday() < 5
    return any(begin <= at < end for begin, end in workdays)


def timestamp(value: object, local: tzinfo | None = None) -> datetime:
    """Normalize timestamps to UTC, using local time for date-only values."""
    try:
        parsed: object = (
            dt_util.parse_datetime(value, raise_on_error=True)
            if isinstance(value, str)
            else value
        )
        if not isinstance(parsed, datetime):
            raise ValueError("Expected a timestamp")
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            if local is None:
                raise ValueError("Forecast timestamps must include an offset")
            parsed = parsed.replace(tzinfo=local)
        return parsed.astimezone(UTC)
    except OverflowError as err:
        raise ValueError("Invalid timestamp") from err


@dataclass(frozen=True, slots=True, order=True)
class Price:
    """A Nord Pool delivery interval with raw spot price in EUR/kWh."""

    start: datetime
    end: datetime
    spot: float


@dataclass(frozen=True, slots=True)
class PricedInterval(Price):
    """Market interval with the configured import and export tariffs applied."""

    before_vat: float
    buy: float
    sell: float


@dataclass(frozen=True, slots=True)
class Tariff:
    """Import costs excluding VAT, and the per-kWh export fee."""

    buy_fee: float
    tax: float
    day_transfer: float
    night_transfer: float
    vat_percent: float
    sell_fee: float

    def price(self, interval: Price, daytime: bool) -> PricedInterval:
        """Calculate the import subtotal, import total, and net export price.

        Network charges and taxes always carry VAT, and the energy price (spot
        plus supplier fee) only while it is positive.
        """
        transfer = self.day_transfer if daytime else self.night_transfer
        energy = interval.spot + self.buy_fee
        subtotal = energy + self.tax + transfer
        taxed = max(0.0, energy) + self.tax + transfer
        return PricedInterval(
            interval.start,
            interval.end,
            interval.spot,
            subtotal,
            subtotal + taxed * self.vat_percent / 100,
            interval.spot - self.sell_fee,
        )


def price_intervals(
    prices: list[Price],
    zone: tzinfo,
    tariff: Tariff,
    workdays: Workdays,
) -> tuple[PricedInterval, ...]:
    """Apply tariffs to the ordered market schedule."""
    result: list[PricedInterval] = []
    for price in prices:
        local = price.start.astimezone(zone)
        daytime = 7 <= local.hour < 22 and (
            local.weekday() < 5
            if workdays is None
            else any(begin <= price.start < end for begin, end in workdays)
        )
        result.append(tariff.price(price, daytime))
    return tuple(result)


def _sample_spans(
    samples: Sequence[tuple[datetime, float]],
) -> list[tuple[datetime, datetime, float]]:
    ordered = sorted(dict(samples).items())
    return [
        (start, start + min(end - start, _HOUR), kw)
        for (start, kw), (end, _) in pairwise(
            [*ordered, (datetime.max.replace(tzinfo=UTC), 0.0)]
        )
    ]


def _merge_spans(
    all_spans: Sequence[list[tuple[datetime, datetime, float]]],
) -> list[tuple[datetime, datetime, float]]:
    if not all_spans:
        return []
    if len(all_spans) == 1:
        return all_spans[0]
    boundaries = sorted(
        {
            point
            for spans in all_spans
            for begin, finish, _ in spans
            for point in (begin, finish)
        }
    )
    indices = [0] * len(all_spans)
    merged: list[tuple[datetime, datetime, float]] = []
    for begin, finish in pairwise(boundaries):
        total_kw = 0.0
        covered = False
        for i, spans in enumerate(all_spans):
            idx = indices[i]
            while idx < len(spans) and spans[idx][1] <= begin:
                idx += 1
            indices[i] = idx
            if idx < len(spans) and spans[idx][0] <= begin:
                total_kw += spans[idx][2]
                covered = True
        if covered:
            if merged and merged[-1][1] == begin and merged[-1][2] == total_kw:
                merged[-1] = (merged[-1][0], finish, total_kw)
            else:
                merged.append((begin, finish, total_kw))
    return merged


class SolarForecast:
    """Average the same PV inputs over price slots or backup forecast quarters."""

    def __init__(
        self, samples: Sequence[tuple[datetime, float]], inverter_kw: float
    ) -> None:
        """Build ordered, bounded intervals, keeping the last sample per timestamp."""
        self._inverter_kw = inverter_kw
        self._spans = _sample_spans(samples)

    @classmethod
    def from_series(
        cls,
        series: Sequence[Sequence[tuple[datetime, float]]],
        inverter_kw: float,
    ) -> SolarForecast:
        """Sum one or more PV forecast series before applying inverter clipping."""
        forecast = cls((), inverter_kw)
        forecast._spans = _merge_spans(
            [spans for samples in series if (spans := _sample_spans(samples))]
        )
        return forecast

    def power(
        self, start: datetime, end: datetime, live_kw: float | None = None
    ) -> tuple[float, float]:
        """Return average PV and inverter clipping, with optional live PV first."""
        pv = clipping = 0.0
        forecast_start = start
        if live_kw is not None:
            forecast_start = min(end, quarter_start(start) + QUARTER)
            live_seconds = (forecast_start - start).total_seconds()
            pv = live_kw * live_seconds
            clipping = max(0, live_kw - self._inverter_kw) * live_seconds
        if forecast_start < end:
            left = bisect_right(self._spans, forecast_start, key=itemgetter(1))
            right = bisect_left(self._spans, end, key=itemgetter(0), lo=left)
            for begin, finish, kw in self._spans[left:right]:
                overlap = (
                    min(end, finish) - max(forecast_start, begin)
                ).total_seconds()
                pv += kw * overlap
                clipping += max(0, kw - self._inverter_kw) * overlap
        seconds = (end - start).total_seconds()
        return pv / seconds, clipping / seconds


def build_slots(
    prices: tuple[PricedInterval, ...],
    now: datetime,
    load: PowerForecast,
    solar: SolarForecast,
    *,
    live_pv_kw: float | None = None,
) -> tuple[Slot, ...]:
    """Clip the current interval, and stop before a gap or overlap in prices."""
    slots = []
    cursor = now
    for price in prices:
        if price.end <= now:
            continue
        start = max(price.start, now)
        if start != cursor:
            break
        pv, clipping = solar.power(
            start, price.end, live_pv_kw if start == now else None
        )
        slots.append(
            Slot(
                start,
                price.end,
                price.buy,
                price.sell,
                average_load(load, start, price.end),
                pv,
                clipping,
            )
        )
        cursor = price.end
    return tuple(slots)
