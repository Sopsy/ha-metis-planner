"""Learn typical household power for each local quarter-hour."""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from copy import copy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, tzinfo
from itertools import count
from operator import itemgetter
from statistics import median

from .const import QUARTER, quarter_start

_MAX_GAP = timedelta(minutes=20)
_HOUR = timedelta(hours=1)
_QUARTER_SECONDS = QUARTER.total_seconds()
_QUARTERS_PER_DAY = 96
_DAY = timedelta(days=1).total_seconds()
# Quarters of the last 24 h needed to scale the routine to them.
_SCALE_QUARTERS = 72
_ROUTINE_HISTORY = timedelta(weeks=8).total_seconds()
_ROUTINE_HALF_LIFE = timedelta(weeks=3).total_seconds()
# Quarters with known heating needed to learn a slot without heating.
_NET_ROWS = 3
_START = itemgetter(0)
_REVISIONS = count()
type WorkdayAt = Callable[[datetime], bool]
# Quarter start (Unix seconds), household kW, workday, heating kW.
type LoadSample = tuple[float, float, bool, float | None]
type PowerForecast = dict[datetime, float]
# Quarter start, history revision, and sample count.
type _FitKey = tuple[float, int, int]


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

    def scaled(
        self, zone: tzinfo, start: datetime, is_workday: bool, baseline: float
    ) -> float:
        """Return the routine, scaled to the last 24 hours if they're known."""
        kw = self.gross(_local_slot(start.astimezone(zone)), is_workday, baseline)
        return kw if self.scale is None else kw * self.scale

    def predict(
        self,
        zone: tzinfo,
        start: datetime,
        is_workday: bool,
        baseline: float,
        heating_kw: float | None,
    ) -> float | None:
        """Return None for a slot learned without heating if its heating is unknown."""
        routine = self._routine(_local_slot(start.astimezone(zone)), is_workday)
        if routine is None:
            return baseline
        if routine.net_kw is None:
            return routine.kw
        if heating_kw is None:
            return None
        return max(0.0, routine.net_kw + heating_kw)


class _Fits:
    """Recent fits and deviation, shared with snapshots used in the executor."""

    __slots__ = ("deviation", "models")

    def __init__(self) -> None:
        # Replaced rather than mutated, so a snapshot can update them from a thread.
        self.models: tuple[tuple[_FitKey, _FittedModel], ...] = ()
        # The fit's key, whether the routine was scaled, and the deviation.
        self.deviation: tuple[_FitKey, bool, LoadDeviation | None] | None = None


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
        self._quarter = _QuarterAccumulator()
        self._heating_quarter = _QuarterAccumulator()
        self._revision = next(_REVISIONS)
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
        del samples[bisect_right(samples, stamp, key=_START) :]
        del samples[: bisect_right(samples, stamp - _ROUTINE_HISTORY, key=_START)]
        changed = len(samples) != size
        if changed:
            self._revision = next(_REVISIONS)
        return changed

    def observe(
        self,
        now: datetime,
        kw: float | None,
        workday: WorkdayAt | None = None,
        heating_kw: float | None = None,
    ) -> bool:
        """Record a reading; return whether a fully observed quarter was learned."""
        cursor, previous = self._seen, self.latest_kw
        self._seen, self.latest_kw = now, kw
        previous_heating, self._heating_kw = self._heating_kw, heating_kw
        if cursor is None or not timedelta() <= now - cursor <= _MAX_GAP:
            self._reset_quarter()
            return False

        learned = False
        for start, duration, ends_quarter in _quarter_spans(cursor, now):
            self._quarter.add(previous, duration)
            self._heating_quarter.add(previous_heating, duration)
            if ends_quarter:
                if (mean_kw := self._quarter.mean()) is not None:
                    seen = start.timestamp()
                    # After a clock step back, the quarter replaces any later ones.
                    while self.samples and self.samples[-1][0] >= seen:
                        self.samples.pop()
                    self.samples.append(
                        _rounded(
                            (
                                seen,
                                mean_kw,
                                (workday or self._weekday)(start),
                                self._heating_quarter.mean(),
                            )
                        )
                    )
                    learned = True
                self._reset_quarter()
        if learned:
            self._revision = next(_REVISIONS)
        return learned

    def _weekday(self, start: datetime) -> bool:
        return start.astimezone(self.zone).weekday() < 5

    def snapshot(self) -> LoadProfile:
        """Copy the observations for the executor, sharing the fitted models."""
        profile = copy(self)
        # Same revision, so the snapshot finds the fits cached for this history.
        profile._samples = self._samples.copy()
        profile._quarter = copy(self._quarter)
        return profile

    def _slot_lookup(self) -> Callable[[float], int]:
        cache: dict[int, int] = {}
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

    def _fit(self, stamp: float, slot_at: Callable[[float], int]) -> _FittedModel:
        """Fit each slot's routine to the quarters of the last 8 weeks before stamp."""
        buckets: dict[int, list[tuple[float, float, float | None]]] = defaultdict(list)
        samples = self.samples
        first = bisect_right(samples, stamp - _ROUTINE_HISTORY, key=_START)
        last = bisect_left(samples, stamp, first, key=_START)
        for seen, kw, is_workday, heating in samples[first:last]:
            slot = slot_at(seen) + _QUARTERS_PER_DAY * (not is_workday)
            weight = 2 ** ((seen - stamp) / _ROUTINE_HALF_LIFE)
            buckets[slot].append((weight, kw, heating))
        typical = {slot: _routine(rows) for slot, rows in buckets.items()}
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

    def _fit_key(self, stamp: float) -> _FitKey:
        # The count also catches rows added to the history directly.
        return stamp, self._revision, len(self.samples)

    def _model(self, stamp: float, slot_at: Callable[[float], int]) -> _FittedModel:
        """Reuse a fit while its quarter and training data stay the same."""
        key = self._fit_key(stamp)
        models = self._fits.models
        for fitted, model in models:
            if fitted == key:
                return model
        model = self._fit(stamp, slot_at)
        # Keep the current quarter's fit and the previous one's for its deviation.
        self._fits.models = (*models[-1:], (key, model))
        return model

    def _deviation(
        self, quarter: datetime, slot_at: Callable[[float], int], scaled: bool
    ) -> LoadDeviation | None:
        """Reuse a comparison, or its absence, while the history stays the same."""
        key = self._fit_key(quarter.timestamp())
        if (known := self._fits.deviation) is not None and known[:2] == (key, scaled):
            return known[2]
        deviation = self._compare(quarter, slot_at, scaled)
        self._fits.deviation = key, scaled, deviation
        return deviation

    def _compare(
        self, quarter: datetime, slot_at: Callable[[float], int], scaled: bool
    ) -> LoadDeviation | None:
        """Compare a completed quarter with the model fitted to earlier quarters."""
        stamp = quarter.timestamp()
        sample = next((row for row in reversed(self.samples) if row[0] <= stamp), None)
        if sample is None or sample[0] != stamp:
            return None
        _, measured_kw, is_workday, heating = sample
        model = self._model(stamp, slot_at)
        if model.baseline is None:
            return None
        forecast_kw = (
            model.scaled(self.zone, quarter, is_workday, model.baseline)
            if scaled
            else model.predict(self.zone, quarter, is_workday, model.baseline, heating)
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
        deviation: LoadDeviation | None = None,
    ) -> PowerForecasts:
        """Estimate household demand, adding forecast heating kW where it was learned.

        Without a heating forecast configured (None), the routine is instead
        scaled so that its last 24 hours match the measured use. Otherwise the
        forecast stops before the first quarter that needs heating the rows
        don't cover. Fits are reused until the quarter or the history changes,
        and a deviation already known for the previous quarter is reused as is.
        """
        slot_at = self._slot_lookup()
        workday_at = workday or self._weekday
        start = current = quarter_start(now)
        model = self._model(current.timestamp(), slot_at)
        baseline = model.baseline if model.baseline is not None else self.latest_kw
        if baseline is None:
            return PowerForecasts({})

        previous = current - QUARTER
        if deviation is None or deviation.start != previous:
            deviation = self._deviation(previous, slot_at, heating is None)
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
            elif steps is None:
                kw = model.scaled(self.zone, start, workday_at(start), baseline)
            elif (
                predicted := model.predict(
                    self.zone, start, workday_at(start), baseline, steps.mean(start)
                )
            ) is None:
                break
            else:
                kw = predicted
            result[start] = kw
            start += QUARTER
        return PowerForecasts(result, deviation)


def _routine(rows: list[tuple[float, float, float | None]]) -> _Routine:
    total = kw_sum = known = net_sum = 0.0
    known_rows = 0
    for weight, kw, heating in rows:
        total += weight
        kw_sum += weight * kw
        if heating is not None:
            known_rows += 1
            known += weight
            net_sum += weight * (kw - heating)
    return _Routine(
        kw_sum / total, net_sum / known if known_rows >= _NET_ROWS else None
    )
