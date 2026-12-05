"""Score the day-ahead household load forecast against measured quarters."""

import logging
from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from operator import itemgetter
from typing import TypedDict

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import QUARTER, entry_settings
from .forecast import number
from .load import LoadSample, PowerForecast
from .storage import DelayedStore

_LOGGER = logging.getLogger(__name__)
LEAD = timedelta(days=1)
# Forecasts are kept over this span past the lead, so a missed refresh loses nothing.
_CAPTURE = timedelta(hours=1)
WINDOW = timedelta(days=7)
_QUARTERS_PER_DAY = 96
# A day of scored quarters, so every time of day counts before a value is shown.
MIN_QUARTERS = _QUARTERS_PER_DAY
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
    """Day-ahead load forecast errors over the scored quarters of the window."""

    quarters: int = 0
    measured_kwh: float = 0.0
    forecast_kwh: float = 0.0
    absolute_error_kwh: float = 0.0
    # Only the quarters that also have a measurement from a week earlier.
    baseline_quarters: int = 0
    paired_error_kwh: float = 0.0
    baseline_error_kwh: float = 0.0

    @property
    def ready(self) -> bool:
        """Return whether enough quarters with demand were scored to judge them."""
        return self.quarters >= MIN_QUARTERS and self.measured_kwh > 0

    @property
    def error_percent(self) -> float | None:
        """Return the absolute error as a share of measured energy."""
        if not self.ready:
            return None
        return 100 * self.absolute_error_kwh / self.measured_kwh

    @property
    def bias_percent(self) -> float | None:
        """Return measured minus forecast energy as a share of measured energy."""
        if not self.ready:
            return None
        return 100 * (self.measured_kwh - self.forecast_kwh) / self.measured_kwh

    @property
    def skill_percent(self) -> float | None:
        """Return how much smaller the error is than repeating last week's demand."""
        if self.baseline_quarters < MIN_QUARTERS or self.baseline_error_kwh <= 0:
            return None
        return 100 * (1 - self.paired_error_kwh / self.baseline_error_kwh)

    @property
    def mean_absolute_error_kw(self) -> float | None:
        """Return the average absolute error per quarter."""
        if not self.quarters:
            return None
        return self.absolute_error_kwh / (self.quarters * _QUARTER_HOURS)

    @property
    def baseline_mean_absolute_error_kw(self) -> float | None:
        """Return the average absolute error of last week's demand per quarter."""
        if not self.baseline_quarters:
            return None
        return self.baseline_error_kwh / (self.baseline_quarters * _QUARTER_HOURS)

    @property
    def daily_bias_kwh(self) -> float | None:
        """Return measured minus forecast energy per day of scored quarters."""
        if not self.quarters:
            return None
        days = self.quarters / _QUARTERS_PER_DAY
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
        self.accuracy = ForecastAccuracy()

    async def async_load(self) -> None:
        """Restore captured forecasts and scores for the same household power."""
        try:
            stored = await self._store.async_load()
            if stored is not None and tuple(stored["source"]) == self._source:
                pending = {number(at): number(kw) for at, kw in stored["pending"]}
                scores: list[Score] = [
                    (
                        number(at),
                        number(measured),
                        number(forecast),
                        None if baseline is None else number(baseline),
                    )
                    for at, measured, forecast, baseline in stored["scores"]
                ]
                self._pending, self._scores = pending, scores
        except HomeAssistantError, OSError, KeyError, TypeError, ValueError:
            _LOGGER.warning("Could not restore load forecast accuracy", exc_info=True)
        self.accuracy = _summary(self._scores)

    def _storage_data(self) -> AccuracyStorage:
        return {
            "source": self._source,
            "pending": sorted(self._pending.items()),
            "scores": self._scores,
        }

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

        for at in sorted(self._pending):
            if (measured := _measured(samples, at)) is None:
                continue
            forecast_kw = self._pending.pop(at)
            baseline = _measured(
                samples,
                (datetime.fromtimestamp(at, zone) - _BASELINE_AGE).timestamp(),
            )
            self._scores.append((at, measured, forecast_kw, baseline))
            changed = True

        stamp = now.timestamp()
        # Quarters left unmeasured this long had a gap in household power readings.
        expired = stamp - LEAD.total_seconds()
        oldest = stamp - WINDOW.total_seconds()
        pending = {at: kw for at, kw in self._pending.items() if at >= expired}
        scores = [score for score in self._scores if score[0] >= oldest]
        if len(pending) != len(self._pending) or len(scores) != len(self._scores):
            self._pending, self._scores = pending, scores
            changed = True
        if not changed:
            return
        self._store.schedule()
        accuracy = _summary(self._scores)
        if accuracy != self.accuracy:
            self.accuracy = accuracy
            async_dispatcher_send(self._hass, self.signal)


def _measured(samples: Sequence[LoadSample], at: float) -> float | None:
    """Return the learned household kW of the quarter starting at a time."""
    i = bisect_left(samples, at, key=_START)
    return samples[i][1] if i < len(samples) and samples[i][0] == at else None


def _summary(scores: Sequence[Score]) -> ForecastAccuracy:
    measured = forecast = error = paired = baseline_error = 0.0
    baseline_quarters = 0
    for _, measured_kw, forecast_kw, baseline_kw in scores:
        measured += measured_kw
        forecast += forecast_kw
        miss = abs(measured_kw - forecast_kw)
        error += miss
        if baseline_kw is not None:
            baseline_quarters += 1
            paired += miss
            baseline_error += abs(measured_kw - baseline_kw)
    return ForecastAccuracy(
        len(scores),
        measured * _QUARTER_HOURS,
        forecast * _QUARTER_HOURS,
        error * _QUARTER_HOURS,
        baseline_quarters,
        paired * _QUARTER_HOURS,
        baseline_error * _QUARTER_HOURS,
    )
