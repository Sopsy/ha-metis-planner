"""Score the day-ahead household load forecast against measured quarters."""

import logging
from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from operator import itemgetter
from typing import TypedDict

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .const import QUARTER, entry_settings, number, quarter_start
from .load import LoadSample, PowerForecast
from .storage import DelayedStore

_LOGGER = logging.getLogger(__name__)
LEAD = timedelta(days=1)
# Forecasts are kept over this span past the lead, so a missed refresh loses nothing.
_CAPTURE = timedelta(hours=1)
WINDOW = timedelta(days=7)
_HOUR_SECONDS = 3600.0
_HOURS_PER_DAY = 24
# A day of complete hours, so every time of day counts before a value is shown.
MIN_HOURS = _HOURS_PER_DAY
# Quarters of a local day before daily error counts it (covers 23 h DST days).
_DAY_QUARTERS = 88
# Measured kWh below which percentage metrics stay unknown so small totals don't skew them.
_MIN_KWH = 0.5
_BASELINE_AGE = timedelta(weeks=1)
_SAVE_DELAY = timedelta(minutes=15).total_seconds()
_QUARTER_HOURS = QUARTER.total_seconds() / 3600
_START = itemgetter(0)

# Quarter start (Unix seconds), measured kW, forecast kW, and kW a week earlier.
type Score = tuple[float, float, float, float | None]


class AccuracyStorage(TypedDict):
    """Captured forecasts and scored quarters for one household power source."""

    source: Sequence[object]
    pending: Sequence[tuple[float, float]]
    scores: Sequence[Score]


@dataclass(frozen=True, slots=True)
class ForecastAccuracy:
    """Day-ahead load forecast errors over complete hours and days of the window."""

    hours: int = 0
    measured_kwh: float = 0.0
    forecast_kwh: float = 0.0
    absolute_error_kwh: float = 0.0
    days: int = 0
    daily_measured_kwh: float = 0.0
    daily_error_kwh: float = 0.0
    # Only the complete hours where all four quarters also have a measurement
    # from a week earlier.
    baseline_hours: int = 0
    paired_measured_kwh: float = 0.0
    paired_error_kwh: float = 0.0
    baseline_error_kwh: float = 0.0

    @property
    def ready(self) -> bool:
        """Return whether enough complete hours with demand were scored to judge them."""
        return self.hours >= MIN_HOURS and self.measured_kwh >= _MIN_KWH

    @property
    def error_percent(self) -> float | None:
        """Return the hourly absolute error as a share of measured energy."""
        if not self.ready:
            return None
        return 100 * self.absolute_error_kwh / self.measured_kwh

    @property
    def daily_error_percent(self) -> float | None:
        """Return the daily absolute error over complete local days."""
        if not self.days or self.daily_measured_kwh < _MIN_KWH:
            return None
        return 100 * self.daily_error_kwh / self.daily_measured_kwh

    @property
    def bias_percent(self) -> float | None:
        """Return measured minus forecast energy as a share of measured energy."""
        if not self.ready:
            return None
        return 100 * (self.measured_kwh - self.forecast_kwh) / self.measured_kwh

    @property
    def skill_percent(self) -> float | None:
        """Return how much smaller the hourly error is than repeating last week."""
        if (
            self.baseline_hours < MIN_HOURS
            or self.paired_measured_kwh < _MIN_KWH
            or self.baseline_error_kwh <= 0
        ):
            return None
        return 100 * (1 - self.paired_error_kwh / self.baseline_error_kwh)

    @property
    def mean_absolute_error_kw(self) -> float | None:
        """Return the average hourly absolute error."""
        if not self.hours:
            return None
        return self.absolute_error_kwh / self.hours

    @property
    def baseline_mean_absolute_error_kw(self) -> float | None:
        """Return the average hourly absolute error of last week's demand."""
        if not self.baseline_hours:
            return None
        return self.baseline_error_kwh / self.baseline_hours

    @property
    def daily_bias_kwh(self) -> float | None:
        """Return measured minus forecast energy per day of scored hours."""
        if not self.hours:
            return None
        days = self.hours / _HOURS_PER_DAY
        return (self.measured_kwh - self.forecast_kwh) / days


class ForecastAccuracyTracker:
    """Keep each quarter's forecast from a day ahead until the quarter is measured."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        settings = entry_settings(entry)
        self._hass = hass
        self._source: tuple[object, ...] = (
            settings["load"],
            bool(settings.get("invert_load", False)),
        )
        self._store = DelayedStore(
            hass, entry, "forecast_accuracy", self._storage_data, delay=_SAVE_DELAY
        )
        self.signal = self._store.signal
        self._pending: dict[float, float] = {}
        self._scores: list[Score] = []
        self._summary_day: tuple[date, tzinfo] | None = None
        self.accuracy = ForecastAccuracy()

    async def async_load(
        self, now: datetime | None = None, zone: tzinfo | None = None
    ) -> None:
        """Restore captured forecasts and scores for the same household power."""
        try:
            stored = await self._store.async_load()
            if stored is not None and tuple(stored["source"]) == self._source:
                pending: dict[float, float] = {}
                for raw_at, raw_kw in stored["pending"]:
                    kw = number(raw_kw)
                    if kw < 0:
                        raise ValueError("Invalid stored pending forecast power")
                    pending[number(raw_at)] = kw
                deduped: dict[float, Score] = {}
                for raw_at, raw_measured, raw_forecast, raw_baseline in stored[
                    "scores"
                ]:
                    at = number(raw_at)
                    measured = number(raw_measured)
                    forecast = number(raw_forecast)
                    baseline = None if raw_baseline is None else number(raw_baseline)
                    if (
                        measured < 0
                        or forecast < 0
                        or (baseline is not None and baseline < 0)
                    ):
                        raise ValueError("Invalid stored accuracy score")
                    deduped[at] = (at, measured, forecast, baseline)
                self._pending = pending
                self._scores = [deduped[at] for at in sorted(deduped)]
        except HomeAssistantError, OSError, KeyError, TypeError, ValueError:
            _LOGGER.warning("Could not restore load forecast accuracy", exc_info=True)
        if now is not None and self._prune(now):
            self._store.schedule()
        resolved = dt_util.get_default_time_zone() if zone is None else zone
        self._summary_day = (
            None
            if now is None
            else (datetime.fromtimestamp(now.timestamp(), resolved).date(), resolved)
        )
        self.accuracy = _summary(self._scores, resolved, now)

    def _prune(self, now: datetime) -> bool:
        """Drop expired pending forecasts and scores outside the rolling window."""
        stamp = now.timestamp()
        # Quarters left unmeasured this long had a gap in household power readings.
        expired = stamp - LEAD.total_seconds()
        oldest = stamp - WINDOW.total_seconds()
        changed = False
        if any(at < expired for at in self._pending):
            self._pending = {
                at: kw for at, kw in self._pending.items() if at >= expired
            }
            changed = True
        if any(score[0] < oldest for score in self._scores):
            self._scores = [score for score in self._scores if score[0] >= oldest]
            changed = True
        return changed

    def _storage_data(self) -> AccuracyStorage:
        return {
            "source": self._source,
            "pending": sorted(self._pending.items()),
            "scores": self._scores.copy(),
        }

    def _record_score(self, score: Score) -> None:
        """Insert a scored quarter in timestamp order, replacing any duplicate."""
        at = score[0]
        if not self._scores or at > self._scores[-1][0]:
            self._scores.append(score)
            return
        idx = bisect_left(self._scores, at, key=_START)
        if idx < len(self._scores) and self._scores[idx][0] == at:
            self._scores[idx] = score
        else:
            self._scores.insert(idx, score)

    @callback
    def async_update(
        self,
        now: datetime,
        samples: Sequence[LoadSample],
        forecast: PowerForecast,
        zone: tzinfo,
    ) -> None:
        """Capture day-ahead forecasts and score the quarters measured since."""
        changed = False
        earliest, latest = now + LEAD, now + LEAD + _CAPTURE
        for start, kw in forecast.items():
            if earliest <= start < latest:
                at, kw = start.timestamp(), round(kw, 3)
                if self._pending.get(at) != kw:
                    self._pending[at] = kw
                    changed = True

        current_stamp = quarter_start(now).timestamp()
        for at in sorted(self._pending):
            if at >= current_stamp:
                break
            if (measured := _measured(samples, at)) is None:
                continue
            forecast_kw = self._pending.pop(at)
            previous = datetime.fromtimestamp(at, zone) - _BASELINE_AGE
            previous_stamp = previous.timestamp()
            # Skip nonexistent wall-clock times from a spring-forward gap a week earlier.
            baseline = (
                _measured(samples, previous_stamp)
                if datetime.fromtimestamp(previous_stamp, zone).replace(tzinfo=None)
                == previous.replace(tzinfo=None)
                else None
            )
            self._record_score((at, measured, forecast_kw, baseline))
            changed = True

        changed |= self._prune(now)
        if changed:
            self._store.schedule()
        day_key = (datetime.fromtimestamp(now.timestamp(), zone).date(), zone)
        if not changed and day_key == self._summary_day:
            return
        self._summary_day = day_key
        accuracy = _summary(self._scores, zone, now)
        if accuracy != self.accuracy:
            self.accuracy = accuracy
            async_dispatcher_send(self._hass, self.signal)


def _measured(samples: Sequence[LoadSample], at: float) -> float | None:
    """Return the learned household kW of the quarter starting at a time."""
    i = bisect_left(samples, at, key=_START)
    return samples[i][1] if i < len(samples) and samples[i][0] == at else None


def _summary(
    scores: Sequence[Score], zone: tzinfo, now: datetime | None = None
) -> ForecastAccuracy:
    today = (
        None if now is None else datetime.fromtimestamp(now.timestamp(), zone).date()
    )
    window_start = None if now is None else now.timestamp() - WINDOW.total_seconds()
    # Per UTC hour: [quarters, measured_kw_sum, forecast_kw_sum, base_quarters, base_kw_sum].
    hour_buckets: dict[int, list[float]] = {}
    # Per local date: [quarters, measured_kw_sum, forecast_kw_sum].
    day_buckets: dict[date, list[float]] = {}
    for at, measured_kw, forecast_kw, baseline_kw in scores:
        hour_key = int(at // _HOUR_SECONDS)
        if (bucket := hour_buckets.get(hour_key)) is None:
            hour_buckets[hour_key] = [
                1.0,
                measured_kw,
                forecast_kw,
                0.0 if baseline_kw is None else 1.0,
                0.0 if baseline_kw is None else baseline_kw,
            ]
        else:
            bucket[0] += 1.0
            bucket[1] += measured_kw
            bucket[2] += forecast_kw
            if baseline_kw is not None:
                bucket[3] += 1.0
                bucket[4] += baseline_kw
        day = datetime.fromtimestamp(at, zone).date()
        if (day_bucket := day_buckets.get(day)) is None:
            day_buckets[day] = [1.0, measured_kw, forecast_kw]
        else:
            day_bucket[0] += 1.0
            day_bucket[1] += measured_kw
            day_bucket[2] += forecast_kw

    hours = 0
    measured_kwh = forecast_kwh = error_kwh = 0.0
    baseline_hours = 0
    paired_measured_kwh = paired_error_kwh = baseline_error_kwh = 0.0
    for count, meas_sum, fc_sum, base_count, base_sum in hour_buckets.values():
        if count != 4:
            continue
        hours += 1
        meas_h = meas_sum * _QUARTER_HOURS
        fc_h = fc_sum * _QUARTER_HOURS
        miss = abs(meas_h - fc_h)
        measured_kwh += meas_h
        forecast_kwh += fc_h
        error_kwh += miss
        if base_count == 4:
            baseline_hours += 1
            paired_measured_kwh += meas_h
            paired_error_kwh += miss
            baseline_error_kwh += abs(meas_h - base_sum * _QUARTER_HOURS)

    days = 0
    daily_measured_kwh = daily_error_kwh = 0.0
    for day, (count, meas_sum, fc_sum) in day_buckets.items():
        if count < _DAY_QUARTERS:
            continue
        if today is not None and day >= today:
            continue
        if (
            window_start is not None
            and datetime(day.year, day.month, day.day, tzinfo=zone).timestamp()
            < window_start
        ):
            continue
        days += 1
        meas_d = meas_sum * _QUARTER_HOURS
        fc_d = fc_sum * _QUARTER_HOURS
        daily_measured_kwh += meas_d
        daily_error_kwh += abs(meas_d - fc_d)

    return ForecastAccuracy(
        hours,
        measured_kwh,
        forecast_kwh,
        error_kwh,
        days,
        daily_measured_kwh,
        daily_error_kwh,
        baseline_hours,
        paired_measured_kwh,
        paired_error_kwh,
        baseline_error_kwh,
    )
