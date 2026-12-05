"""Learn typical household power for each local quarter-hour."""

import logging
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterator, Sequence
from copy import copy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, tzinfo
from itertools import count
from math import exp, log
from operator import itemgetter
from statistics import median
from typing import Any, TypedDict, cast

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .const import QUARTER, entry_settings, number, quarter_start
from .storage import DelayedStore

_LOGGER = logging.getLogger(__name__)
_LOAD_SAVE_DELAY = timedelta(hours=1).total_seconds()

_MAX_GAP = timedelta(minutes=20)
_HOUR = timedelta(hours=1)
_QUARTER_SECONDS = QUARTER.total_seconds()
_QUARTERS_PER_DAY = 96
_SLOTS = 2 * _QUARTERS_PER_DAY
_DAY = timedelta(days=1).total_seconds()
# Quarters of the last 24 h needed to scale the routine to them.
_SCALE_QUARTERS = 72
_ROUTINE_HISTORY = timedelta(weeks=8).total_seconds()
_ROUTINE_HALF_LIFE = timedelta(weeks=3).total_seconds()
_DECAY = log(2.0) / _ROUTINE_HALF_LIFE
# Quarters with known heating needed to learn a slot without heating.
_NET_ROWS = 3
_MAX_SLOT_CACHE = 20_000
_START = itemgetter(0)
_REVISIONS = count()
type WorkdayAt = Callable[[datetime], bool]
type ObserveWorkdayAt = Callable[[datetime], bool | None]
# Quarter start (Unix seconds), household kW, workday, heating kW.
type LoadSample = tuple[float, float, bool, float | None]
type PowerForecast = dict[datetime, float]
# Quarter start, rollback epoch, training slice count, and boundary samples.
type _FitKey = tuple[float, int, int, LoadSample | None, LoadSample | None]
type _DeviationKey = tuple[_FitKey, LoadSample | None]


@dataclass(frozen=True, slots=True)
class LoadDeviation:
    """Measured and model-predicted household power in kW for a completed quarter."""

    start: datetime
    measured_kw: float
    forecast_kw: float


@dataclass(frozen=True, slots=True)
class PowerForecasts:
    """Quarter-hour household load in kW and the last quarter's deviation."""

    load: PowerForecast
    deviation: LoadDeviation | None = None


def _local_slot(local: datetime) -> int:
    return local.hour * 4 + local.minute // 15


def _rounded(sample: LoadSample) -> LoadSample:
    """Keep 1 W, which is all the stored history needs."""
    seen, kw, workday, heating = sample
    return seen, round(kw, 3), workday, None if heating is None else round(heating, 3)


def _quarter_spans(
    cursor: datetime, end: datetime
) -> Iterator[tuple[datetime, timedelta, bool]]:
    while cursor < end:
        begin = quarter_start(cursor)
        boundary = begin + QUARTER
        stop = min(end, boundary)
        yield begin, stop - cursor, stop == boundary
        cursor = stop


def average_load(forecast: PowerForecast, start: datetime, end: datetime) -> float:
    """Get the time-weighted load for a price interval, including a partial one."""
    weighted = 0.0
    for begin, duration, _ in _quarter_spans(start, end):
        weighted += forecast[begin] * duration.total_seconds()
    return weighted / (end - start).total_seconds()


class _Steps:
    """Forecast rows that each hold until the next, the last for the previous spacing."""

    def __init__(self, rows: Sequence[tuple[datetime, float]]) -> None:
        ordered = sorted(dict(rows).items())
        self._starts = [start for start, _ in ordered]
        self._kw = [kw for _, kw in ordered]
        self._ends = self._starts[1:]
        if ordered:
            step = self._starts[-1] - self._starts[-2] if len(ordered) > 1 else QUARTER
            self._ends.append(self._starts[-1] + step)

    def mean(self, start: datetime) -> float | None:
        """Return the time-weighted kW over a quarter, if the rows cover all of it."""
        end = start + QUARTER
        if not self._starts or start < self._starts[0] or end > self._ends[-1]:
            return None
        weighted = 0.0
        i = bisect_right(self._starts, start) - 1
        while i < len(self._starts) and self._starts[i] < end:
            overlap = min(end, self._ends[i]) - max(start, self._starts[i])
            weighted += self._kw[i] * overlap.total_seconds()
            i += 1
        return weighted / _QUARTER_SECONDS


@dataclass(slots=True)
class _QuarterAccumulator:
    """Integrate piecewise-constant readings across one 15-minute UTC quarter."""

    covered: timedelta = timedelta()
    weighted: float = 0.0

    def reset(self) -> None:
        self.covered = timedelta()
        self.weighted = 0.0

    def add(self, value: float | None, duration: timedelta) -> None:
        if value is not None:
            self.covered += duration
            self.weighted += value * duration.total_seconds()

    def mean(self) -> float | None:
        return self.weighted / _QUARTER_SECONDS if self.covered == QUARTER else None


class QuarterEnergy:
    """Split cumulative energy readings into fully observed UTC quarters."""

    def __init__(self) -> None:
        self._reading: tuple[datetime, float] | None = None
        self._quarter = _QuarterAccumulator()

    def observe(self, at: datetime, kwh: float | None) -> list[tuple[float, float]]:
        """Return completed quarters as (start timestamp, kWh) pairs."""
        previous = self._reading
        self._reading = (at, kwh) if kwh is not None else None
        if previous is not None and kwh is not None:
            cursor, old_kwh = previous
            if at == cursor and kwh == old_kwh:
                return []
            elapsed = at - cursor
            if timedelta() < elapsed <= _MAX_GAP and kwh >= old_kwh:
                kw = (kwh - old_kwh) / (elapsed / _HOUR)
                completed = []
                for start, duration, ends_quarter in _quarter_spans(cursor, at):
                    self._quarter.add(kw, duration)
                    if ends_quarter:
                        if (mean_kw := self._quarter.mean()) is not None:
                            completed.append((start.timestamp(), mean_kw / 4))
                        self._quarter.reset()
                return completed
        self._quarter.reset()
        return []


@dataclass(frozen=True, slots=True)
class _Routine:
    """Recent weighted mean power of a slot, and without heating where it is known."""

    kw: float
    net_kw: float | None


@dataclass(frozen=True, slots=True)
class _FittedModel:
    typical: dict[int, _Routine]
    baseline: float | None
    # Last 24 h measured over routine use, for setups without a heating forecast.
    scale: float | None = None

    def _routine(self, slot: int, is_workday: bool) -> _Routine | None:
        routine = self.typical.get(slot + _QUARTERS_PER_DAY * (not is_workday))
        if routine is None:
            routine = self.typical.get(slot + _QUARTERS_PER_DAY * is_workday)
        return routine

    def gross(self, slot: int, is_workday: bool, baseline: float) -> float:
        """Return a local slot's routine including heating, unscaled."""
        routine = self._routine(slot, is_workday)
        return baseline if routine is None else routine.kw

    def scaled(self, slot: int, is_workday: bool, baseline: float) -> float:
        """Return the routine, scaled to the last 24 hours if they're known."""
        kw = self.gross(slot, is_workday, baseline)
        return kw if self.scale is None else kw * self.scale

    def predict(
        self,
        slot: int,
        is_workday: bool,
        baseline: float,
        heating_kw: float | None = None,
        *,
        steps: _Steps | None = None,
        start: datetime | None = None,
    ) -> float | None:
        """Return None for a slot learned without heating if its heating is unknown."""
        routine = self._routine(slot, is_workday)
        if routine is None:
            return baseline
        if routine.net_kw is None:
            return routine.kw
        if steps is not None and start is not None:
            heating_kw = steps.mean(start)
        if heating_kw is None:
            return None
        return max(0.0, routine.net_kw + heating_kw)


class _Fits:
    """Recent fits, deviation, and slot lookup cache shared with snapshots."""

    __slots__ = ("deviation", "models", "slots")

    def __init__(self) -> None:
        # Replaced rather than mutated, so a snapshot can update them from a thread.
        self.models: tuple[tuple[_FitKey, _FittedModel], ...] = ()
        # The deviation key, whether the routine was scaled, and the deviation.
        self.deviation: tuple[_DeviationKey, bool, LoadDeviation | None] | None = None
        # Quarter index (Unix seconds // 900) to local 15-minute slot (0..95).
        self.slots: dict[int, int] = {}


class LoadProfile:
    """Learn from recent, complete quarters of household power readings.

    Samples are kept in time order and at their stored precision.
    """

    def __init__(
        self, zone: tzinfo, samples: Sequence[LoadSample] | None = None
    ) -> None:
        self.zone = zone
        self._samples = sorted(map(_rounded, samples or ()), key=_START)
        self.latest_kw: float | None = None
        self._heating_kw: float | None = None
        self._seen: datetime | None = None
        self._load_at: datetime | None = None
        self._quarter = _QuarterAccumulator()
        self._heating_quarter = _QuarterAccumulator()
        self._edit_epoch = next(_REVISIONS)
        self._fits = _Fits()

    @property
    def samples(self) -> list[LoadSample]:
        """Return learned quarters, oldest first."""
        return self._samples

    def _reset_quarter(self) -> None:
        self._quarter.reset()
        self._heating_quarter.reset()

    def prune(self, now: datetime) -> bool:
        """Drop samples outside the routine window, including from the stored history."""
        stamp = now.timestamp()
        samples = self.samples
        size = len(samples)
        tail = bisect_right(samples, stamp, key=_START)
        if tail < size:
            del samples[tail:]
            self._edit_epoch = next(_REVISIONS)
        del samples[: bisect_right(samples, stamp - _ROUTINE_HISTORY, key=_START)]
        return len(samples) != size

    def observe(
        self,
        now: datetime,
        kw: float | None,
        workday: ObserveWorkdayAt | None = None,
        heating_kw: float | None = None,
    ) -> bool:
        """Record a reading; return whether a fully observed quarter was learned."""
        cursor, previous, last_load = self._seen, self.latest_kw, self._load_at
        self._seen = self._load_at = now
        self.latest_kw = kw
        previous_heating, self._heating_kw = self._heating_kw, heating_kw
        if (
            cursor is None
            or last_load is None
            or not timedelta() <= now - cursor <= _MAX_GAP
            or not timedelta() <= now - last_load <= _MAX_GAP
        ):
            self._reset_quarter()
            return False

        learned = False
        for start, duration, ends_quarter in _quarter_spans(cursor, now):
            self._quarter.add(previous, duration)
            self._heating_quarter.add(previous_heating, duration)
            if ends_quarter:
                if (mean_kw := self._quarter.mean()) is not None:
                    day_type = (workday or self._weekday)(start)
                    if day_type is not None:
                        seen = start.timestamp()
                        # After a clock step back, the quarter replaces any later ones.
                        if self.samples and self.samples[-1][0] >= seen:
                            while self.samples and self.samples[-1][0] >= seen:
                                self.samples.pop()
                            self._edit_epoch = next(_REVISIONS)
                        self.samples.append(
                            _rounded(
                                (
                                    seen,
                                    mean_kw,
                                    day_type,
                                    self._heating_quarter.mean(),
                                )
                            )
                        )
                        learned = True
                self._reset_quarter()
        return learned

    def observe_heating(self, now: datetime, heating_kw: float | None) -> None:
        """Record a heating-power change inside the active quarter without extending load age."""
        previous_heating, self._heating_kw = self._heating_kw, heating_kw
        if (
            self._seen is None
            or self._load_at is None
            or self.latest_kw is None
            or now < self._seen
            or quarter_start(now) != quarter_start(self._seen)
        ):
            return
        duration = now - self._seen
        self._quarter.add(self.latest_kw, duration)
        self._heating_quarter.add(previous_heating, duration)
        self._seen = now

    def _weekday(self, start: datetime) -> bool:
        return start.astimezone(self.zone).weekday() < 5

    def snapshot(self) -> LoadProfile:
        """Copy the observations for the executor, sharing the fitted models."""
        profile = copy(self)
        profile._samples = self._samples.copy()
        profile._quarter = copy(self._quarter)
        return profile

    def _slot_lookup(self) -> Callable[[float], int]:
        cache = self._fits.slots
        if len(cache) > _MAX_SLOT_CACHE:
            self._fits.slots = cache = {}
        zone = self.zone

        def slot_at(seen: float) -> int:
            # Per quarter, as some daylight saving changes fall on :30 UTC.
            quarter = int(seen) // 900
            if (slot := cache.get(quarter)) is None:
                slot = cache[quarter] = _local_slot(
                    datetime.fromtimestamp(quarter * 900, zone)
                )
            return slot

        return slot_at

    def _slice(self, stamp: float) -> tuple[int, int]:
        samples = self.samples
        first = bisect_right(samples, stamp - _ROUTINE_HISTORY, key=_START)
        last = bisect_left(samples, stamp, first, key=_START)
        return first, last

    def _fit(
        self, stamp: float, first: int, last: int, slot_at: Callable[[float], int]
    ) -> _FittedModel:
        """Fit each slot's routine to the quarters of the last 8 weeks before stamp."""
        total = [0.0] * _SLOTS
        kw_sum = [0.0] * _SLOTS
        known = [0.0] * _SLOTS
        net_sum = [0.0] * _SLOTS
        known_rows = [0] * _SLOTS
        samples = self.samples
        decay = _DECAY
        for seen, kw, is_workday, heating in samples[first:last]:
            slot = slot_at(seen) + (0 if is_workday else _QUARTERS_PER_DAY)
            weight = exp((seen - stamp) * decay)
            total[slot] += weight
            kw_sum[slot] += weight * kw
            if heating is not None:
                known_rows[slot] += 1
                known[slot] += weight
                net_sum[slot] += weight * (kw - heating)
        typical = {
            slot: _Routine(
                kw_sum[slot] / weight_total,
                net_sum[slot] / known[slot] if known_rows[slot] >= _NET_ROWS else None,
            )
            for slot, weight_total in enumerate(total)
            if weight_total
        }
        gross = [routine.kw for routine in typical.values()]
        model = _FittedModel(typical, median(gross) if gross else None)
        since = bisect_left(samples, stamp - _DAY, first, last, key=_START)
        recent = samples[since:last]
        if len(recent) < _SCALE_QUARTERS or model.baseline is None:
            return model
        routine_kw = sum(
            model.gross(slot_at(seen), is_workday, model.baseline)
            for seen, _, is_workday, _ in recent
        )
        if routine_kw <= 0:
            return model
        return replace(model, scale=sum(row[1] for row in recent) / routine_kw)

    def _fit_key(self, stamp: float, first: int, last: int) -> _FitKey:
        # Key on the training slice before stamp so appending a new quarter never
        # invalidates the previous quarter's fit used for deviation.
        samples = self.samples
        return (
            stamp,
            self._edit_epoch,
            last - first,
            samples[first] if first < last else None,
            samples[last - 1] if first < last else None,
        )

    def _model(self, stamp: float, slot_at: Callable[[float], int]) -> _FittedModel:
        """Reuse a fit while its quarter and training slice stay the same."""
        first, last = self._slice(stamp)
        key = self._fit_key(stamp, first, last)
        models = self._fits.models
        for fitted, model in models:
            if fitted == key:
                return model
        model = self._fit(stamp, first, last, slot_at)
        # Keep up to three fits so a new quarter never evicts the prior one before deviation.
        self._fits.models = (*models[-2:], (key, model))
        return model

    def _deviation(
        self, quarter: datetime, slot_at: Callable[[float], int], scaled: bool
    ) -> LoadDeviation | None:
        """Reuse a comparison, or its absence, while the history stays the same."""
        stamp = quarter.timestamp()
        first, last = self._slice(stamp)
        samples = self.samples
        sample = (
            samples[last] if last < len(samples) and samples[last][0] == stamp else None
        )
        key: _DeviationKey = (self._fit_key(stamp, first, last), sample)
        if (known := self._fits.deviation) is not None and known[:2] == (key, scaled):
            return known[2]
        deviation = self._compare(quarter, stamp, sample, slot_at, scaled)
        self._fits.deviation = key, scaled, deviation
        return deviation

    def _compare(
        self,
        quarter: datetime,
        stamp: float,
        sample: LoadSample | None,
        slot_at: Callable[[float], int],
        scaled: bool,
    ) -> LoadDeviation | None:
        """Compare a completed quarter with the model fitted to earlier quarters."""
        if sample is None:
            return None
        _, measured_kw, is_workday, heating = sample
        model = self._model(stamp, slot_at)
        if model.baseline is None:
            return None
        slot = slot_at(stamp)
        forecast_kw = (
            model.scaled(slot, is_workday, model.baseline)
            if scaled
            else model.predict(slot, is_workday, model.baseline, heating)
        )
        if forecast_kw is None:
            return None
        return LoadDeviation(quarter, measured_kw, forecast_kw)

    def forecast(
        self,
        now: datetime,
        end: datetime,
        workday: WorkdayAt | None = None,
        heating: Sequence[tuple[datetime, float]] | None = None,
    ) -> PowerForecasts:
        """Estimate household demand, adding forecast heating kW where it was learned.

        Without a heating forecast configured (None), the routine is instead
        scaled so that its last 24 hours match the measured use. Otherwise the
        forecast stops before the first quarter that needs heating the rows
        don't cover. Fits and deviations are reused while their training data
        stay the same.
        """
        slot_at = self._slot_lookup()
        workday_at = workday or self._weekday
        start = current = quarter_start(now)
        model = self._model(current.timestamp(), slot_at)
        baseline = model.baseline if model.baseline is not None else self.latest_kw
        if baseline is None:
            return PowerForecasts({})

        deviation = self._deviation(current - QUARTER, slot_at, heating is None)
        steps = None if heating is None else _Steps(heating)
        result: PowerForecast = {}
        current_covered = (
            self._seen is not None
            and quarter_start(self._seen) == current
            and self._seen <= now
            and bool(self._quarter.covered)
        )
        while start < end:
            if start == current and current_covered:
                kw = self._quarter.weighted / self._quarter.covered.total_seconds()
            else:
                slot = slot_at(start.timestamp())
                is_workday = workday_at(start)
                if steps is None:
                    kw = model.scaled(slot, is_workday, baseline)
                elif (
                    predicted := model.predict(
                        slot, is_workday, baseline, steps=steps, start=start
                    )
                ) is None:
                    break
                else:
                    kw = predicted
            result[start] = kw
            start += QUARTER
        return PowerForecasts(result, deviation)


class LoadStorage(TypedDict):
    """Stored household load profile data and its source metadata."""

    source: str
    zone: str
    inverted: bool
    heating_source: str | None
    samples: Sequence[LoadSample]


class LoadTracker:
    """Persist and update a household LoadProfile for one config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        settings = entry_settings(entry)
        self._source: str = settings["load"]
        self._inverted = bool(settings.get("invert_load", False))
        self._heating_source: str | None = settings.get("heating_power")
        self.profile = LoadProfile(dt_util.get_default_time_zone())
        # The full history is rewritten on every save, so batch the learned quarters.
        self._store = DelayedStore(
            hass, entry, "load", self._storage_data, delay=_LOAD_SAVE_DELAY
        )

    def _scope(self, zone: tzinfo) -> dict[str, Any]:
        return {
            "source": self._source,
            "zone": str(zone),
            "inverted": self._inverted,
            "heating_source": self._heating_source,
        }

    def _storage_data(self) -> LoadStorage:
        return cast(
            "LoadStorage",
            {
                **self._scope(self.profile.zone),
                "samples": self.profile.samples.copy(),
            },
        )

    async def async_load(self) -> None:
        """Restore the household load profile for the current source and time zone."""
        zone = dt_util.get_default_time_zone()
        self.profile = LoadProfile(zone)
        changed = False
        try:
            if stored := await self._store.async_load():
                scope = self._scope(zone)
                heating_changed = stored["heating_source"] != scope["heating_source"]
                samples: list[LoadSample] | None = None
                if all(
                    stored[key] == scope[key] for key in ("source", "zone", "inverted")
                ):
                    samples = []
                    for at, kw, workday, heating in stored["samples"]:
                        if not isinstance(workday, bool):
                            raise TypeError("Invalid stored workday flag")
                        samples.append(
                            (
                                number(at),
                                number(kw),
                                workday,
                                None
                                if heating_changed or heating is None
                                else number(heating),
                            )
                        )
                self.profile = LoadProfile(zone, samples)
                changed = samples is None or heating_changed
        except HomeAssistantError, OSError, KeyError, TypeError, ValueError:
            _LOGGER.warning("Could not restore household load profile", exc_info=True)
        if self.profile.prune(dt_util.utcnow()) or changed:
            self._store.schedule()

    @callback
    def observe(
        self,
        now: datetime,
        kw: float | None,
        workday: ObserveWorkdayAt,
        heating_kw: float | None,
    ) -> None:
        """Record a load reading and schedule persistence when a quarter completes."""
        if self.profile.observe(now, kw, workday, heating_kw):
            # Keep one extra quarter so deviation reuses the previous quarter's fit.
            self.profile.prune(now - QUARTER)
            self._store.schedule()

    @callback
    def observe_heating(self, now: datetime, heating_kw: float | None) -> None:
        """Record a heating-power change for the in-progress quarter."""
        self.profile.observe_heating(now, heating_kw)
