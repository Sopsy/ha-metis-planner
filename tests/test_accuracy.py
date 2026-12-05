"""Check day-ahead load forecast scoring against known quarters."""

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util

from custom_components.metis_planner.accuracy import (
    LEAD,
    MIN_QUARTERS,
    WINDOW,
    ForecastAccuracy,
    ForecastAccuracyTracker,
)
from custom_components.metis_planner.const import QUARTER, quarter_start
from custom_components.metis_planner.load import LoadSample
from custom_components.metis_planner.storage import entry_store
from tests.common import ENTRY_ID, async_write_stores, config_entry

START = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
LOAD = "sensor.house_power"


def make_entry(load: str = LOAD, *, invert_load: bool = False) -> ConfigEntry:
    return config_entry({"load": load, "invert_load": invert_load}, entry_id=ENTRY_ID)


def sample(at: datetime, kw: float) -> LoadSample:
    return at.timestamp(), kw, True, None


@pytest.mark.asyncio
async def test_keeps_the_last_forecast_made_a_day_ahead(tmp_path) -> None:
    hass = HomeAssistant(str(tmp_path))
    zone = dt_util.get_time_zone("Europe/Tallinn")
    assert zone is not None
    tracker = ForecastAccuracyTracker(hass, make_entry())
    await tracker.async_load()
    target = START + LEAD + 2 * QUARTER
    later = target + timedelta(hours=2)

    for at, kw in (
        (START, 2.0),
        (START + QUARTER, 1.0),
        # Exactly a day ahead still counts.
        (START + 2 * QUARTER, 5.0),
        # Less than a day ahead does not replace it.
        (START + 2 * QUARTER + timedelta(minutes=1), 9.0),
    ):
        # Quarters further than the capture span are taken on a later refresh.
        tracker.async_update(at, [], {target: kw, later: 3.0}, zone)
    assert tracker.accuracy == ForecastAccuracy()

    # Nothing is scored before the quarter is learned.
    tracker.async_update(target + QUARTER, [], {}, zone)
    assert tracker.accuracy == ForecastAccuracy()
    tracker.async_update(
        target + QUARTER, [sample(target, 1.2), sample(later, 1.0)], {}, zone
    )
    accuracy = tracker.accuracy
    assert accuracy.quarters == 1
    assert accuracy.measured_kwh == pytest.approx(0.3)
    assert accuracy.forecast_kwh == pytest.approx(1.25)
    assert accuracy.mean_absolute_error_kw == pytest.approx(3.8)
    assert accuracy.baseline_quarters == 0
    # One quarter is too few to judge.
    assert accuracy.error_percent is None
    assert accuracy.bias_percent is None
    assert accuracy.skill_percent is None
    assert accuracy.baseline_mean_absolute_error_kw is None
    await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_scores_a_rolling_week_against_last_weeks_demand(tmp_path) -> None:
    hass = HomeAssistant(str(tmp_path))
    zone = dt_util.get_time_zone("Europe/Tallinn")
    assert zone is not None
    tracker = ForecastAccuracyTracker(hass, make_entry())
    await tracker.async_load()
    signals: list[None] = []
    async_dispatcher_connect(
        hass, tracker.signal, callback(lambda: signals.append(None))
    )

    first = START + LEAD
    # A week earlier the house used 1.5 kW, and 1.2 kW once scoring starts.
    history = [
        sample(at, 1.2 if at >= first else 1.5)
        for at in (START - timedelta(days=8) + n * QUARTER for n in range(4 * 24 * 11))
    ]

    def learned(now: datetime) -> list[LoadSample]:
        stamp = quarter_start(now).timestamp()
        return [row for row in history if row[0] < stamp]

    def refresh(step: int) -> None:
        now = START + step * QUARTER + timedelta(minutes=1)
        ahead = quarter_start(now) + LEAD
        forecast = {ahead + n * QUARTER: 1.0 for n in range(8)}
        tracker.async_update(now, learned(now), forecast, zone)

    # The first quarter caught a day ahead is learned two days and a quarter in.
    last = MIN_QUARTERS * 2 + 1
    for step in range(last):
        refresh(step)
    assert tracker.accuracy.quarters == MIN_QUARTERS - 1
    assert tracker.accuracy.error_percent is None
    assert tracker.accuracy.skill_percent is None

    refresh(last)
    accuracy = tracker.accuracy
    assert accuracy.quarters == MIN_QUARTERS
    assert accuracy.baseline_quarters == MIN_QUARTERS
    assert accuracy.measured_kwh == pytest.approx(28.8)
    assert accuracy.forecast_kwh == pytest.approx(24.0)
    assert accuracy.error_percent == pytest.approx(100 / 6)
    assert accuracy.bias_percent == pytest.approx(100 / 6)
    assert accuracy.daily_bias_kwh == pytest.approx(4.8)
    assert accuracy.mean_absolute_error_kw == pytest.approx(0.2)
    assert accuracy.baseline_mean_absolute_error_kw == pytest.approx(0.3)
    assert accuracy.skill_percent == pytest.approx(100 / 3)
    await hass.async_block_till_done()
    assert len(signals) == MIN_QUARTERS

    # A refresh without changes publishes nothing.
    now = START + last * QUARTER + timedelta(minutes=2)
    tracker.async_update(now, learned(now), {}, zone)
    await hass.async_block_till_done()
    assert len(signals) == MIN_QUARTERS

    # Scores leave the window after a week, starting with the first scored quarter.
    now = first + QUARTER + WINDOW + timedelta(minutes=1)
    tracker.async_update(now, [], {}, zone)
    assert tracker.accuracy.quarters == MIN_QUARTERS - 1
    assert tracker.accuracy.error_percent is None
    await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_unmeasured_forecasts_expire(tmp_path) -> None:
    hass = HomeAssistant(str(tmp_path))
    tracker = ForecastAccuracyTracker(hass, make_entry())
    await tracker.async_load()
    target = START + LEAD
    tracker.async_update(START, [], {target: 1.0}, UTC)
    # A gap in household power readings means the quarter was never learned.
    tracker.async_update(target + LEAD + QUARTER, [], {}, UTC)
    tracker.async_update(target + LEAD + QUARTER, [sample(target, 1.2)], {}, UTC)
    assert tracker.accuracy == ForecastAccuracy()
    await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_restores_forecasts_and_scores_for_the_same_source(
    tmp_path, caplog
) -> None:
    hass = HomeAssistant(str(tmp_path))
    entry = make_entry()
    tracker = ForecastAccuracyTracker(hass, entry)
    await tracker.async_load()
    scored, pending = START + LEAD, START + LEAD + QUARTER
    tracker.async_update(START, [], {scored: 1.0}, UTC)
    tracker.async_update(START + QUARTER, [], {pending: 2.0}, UTC)
    tracker.async_update(
        scored + QUARTER,
        [sample(scored - timedelta(weeks=1), 0.5), sample(scored, 1.2)],
        {},
        UTC,
    )
    assert tracker.accuracy.quarters == 1
    await async_write_stores(hass)
    stored = await entry_store(hass, ENTRY_ID, "forecast_accuracy").async_load()
    assert stored == {
        "source": [LOAD, False],
        "pending": [[pending.timestamp(), 2.0]],
        "scores": [[scored.timestamp(), 1.2, 1.0, 0.5]],
    }

    restarted = ForecastAccuracyTracker(hass, entry)
    await restarted.async_load()
    assert restarted.accuracy == tracker.accuracy
    restarted.async_update(
        pending + QUARTER, [sample(scored, 1.2), sample(pending, 2.5)], {}, UTC
    )
    assert restarted.accuracy.quarters == 2
    assert restarted.accuracy.forecast_kwh == pytest.approx(0.75)

    for changed in (
        make_entry("sensor.replacement"),
        make_entry(invert_load=True),
    ):
        other = ForecastAccuracyTracker(hass, changed)
        await other.async_load()
        assert other.accuracy == ForecastAccuracy()

    await entry_store(hass, ENTRY_ID, "forecast_accuracy").async_save(
        {
            "source": [LOAD, False],
            "pending": [],
            "scores": [[scored.timestamp(), "bad", 1.0, None]],
        }
    )
    broken = ForecastAccuracyTracker(hass, entry)
    await broken.async_load()
    assert broken.accuracy == ForecastAccuracy()
    assert "Could not restore load forecast accuracy" in caplog.text
    await hass.async_stop(force=True)
