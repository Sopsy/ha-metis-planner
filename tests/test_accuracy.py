"""Check day-ahead load forecast scoring against known quarters."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util

from custom_components.metis_planner.accuracy import (
    LEAD,
    MIN_HOURS,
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
async def test_keeps_the_last_forecast_made_a_day_ahead(
    make_hass: Callable[[], HomeAssistant],
) -> None:
    hass = make_hass()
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
    assert tracker.accuracy.mean_absolute_error_kw is None
    assert tracker.accuracy.daily_bias_kwh is None
    assert tracker.accuracy.daily_error_percent is None

    # A single scored quarter is an incomplete hour and does not publish hourly stats.
    tracker.async_update(target + QUARTER, [], {}, zone)
    assert tracker.accuracy == ForecastAccuracy()
    tracker.async_update(
        target + QUARTER, [sample(target, 1.2), sample(later, 1.0)], {}, zone
    )
    assert tracker.accuracy == ForecastAccuracy()

    # Complete the remaining three quarters of that hour with opposite misses that
    # cancel within the hour (measured: 1.2, 2.0, 4.0, 2.0 -> 2.3 kWh vs 2.0 kWh forecast).
    hour_start = START + LEAD
    rest = [
        (hour_start, 1.0, 2.0),
        (hour_start + QUARTER, 1.0, 4.0),
        (hour_start + 3 * QUARTER, 1.0, 2.0),
    ]
    for q_at, fc_kw, _ in rest:
        tracker.async_update(q_at - LEAD, [], {q_at: fc_kw}, zone)
    tracker.async_update(
        hour_start + timedelta(hours=1),
        [sample(q_at, meas_kw) for q_at, _, meas_kw in rest],
        {},
        zone,
    )
    accuracy = tracker.accuracy
    assert accuracy.hours == 1
    assert accuracy.measured_kwh == pytest.approx(2.3)
    assert accuracy.forecast_kwh == pytest.approx(2.0)
    assert accuracy.mean_absolute_error_kw == pytest.approx(0.3)
    assert accuracy.daily_bias_kwh == pytest.approx(7.2)
    assert accuracy.baseline_hours == 0
    assert accuracy.days == 0
    # One hour is too few to judge.
    assert accuracy.error_percent is None
    assert accuracy.daily_error_percent is None
    assert accuracy.bias_percent is None
    assert accuracy.skill_percent is None
    assert accuracy.baseline_mean_absolute_error_kw is None


@pytest.mark.asyncio
async def test_scores_a_rolling_week_against_last_weeks_demand(
    make_hass: Callable[[], HomeAssistant],
) -> None:
    hass = make_hass()
    zone = dt_util.get_time_zone("Europe/Tallinn")
    assert zone is not None
    tracker = ForecastAccuracyTracker(hass, make_entry())
    await tracker.async_load()
    signals: list[None] = []
    async_dispatcher_connect(
        hass, tracker.signal, callback(lambda: signals.append(None))
    )

    # Start 15 min before local midnight (22:00 UTC in Tallinn winter) so the first
    # refresh at 21:46 captures 22:00 a day ahead and scores one exact local day.
    start = datetime(2026, 12, 1, 21, 45, tzinfo=UTC)
    first = start + QUARTER + LEAD
    # A week earlier the house used 1.5 kW; once scoring starts, alternating hours
    # use 1.4 kW and 1.0 kW (mean 1.2 kW; hourly MAE vs 1.0 kW forecast = 0.2 kW,
    # hourly MAE vs 1.5 kW baseline = (0.1 + 0.5) / 2 = 0.3 kW).
    history = [
        sample(
            at,
            (1.4 if int((at - first).total_seconds() // 3600) % 2 == 0 else 1.0)
            if at >= first
            else 1.5,
        )
        for at in (start - timedelta(days=8) + n * QUARTER for n in range(4 * 24 * 11))
    ]

    def learned(now: datetime) -> list[LoadSample]:
        stamp = quarter_start(now).timestamp()
        return [row for row in history if row[0] < stamp]

    def refresh(step: int) -> None:
        now = start + step * QUARTER + timedelta(minutes=1)
        ahead = quarter_start(now) + LEAD
        forecast = {ahead + n * QUARTER: 1.0 for n in range(8)}
        tracker.async_update(now, learned(now), forecast, zone)

    # The 24th complete hour finishes at step 1 + 2 * 96 = 193 (00:01 local on Dec 4).
    last = MIN_HOURS * 4 * 2 + 1
    for step in range(last):
        refresh(step)
    # Before local midnight (23:46 local, 95 quarters), today is still unfinished.
    assert tracker.accuracy.hours == MIN_HOURS - 1
    assert tracker.accuracy.days == 0
    assert tracker.accuracy.error_percent is None
    assert tracker.accuracy.daily_error_percent is None
    assert tracker.accuracy.skill_percent is None

    refresh(last)
    accuracy = tracker.accuracy
    assert accuracy.hours == MIN_HOURS
    assert accuracy.baseline_hours == MIN_HOURS
    assert accuracy.days == 1
    assert accuracy.measured_kwh == pytest.approx(28.8)
    assert accuracy.forecast_kwh == pytest.approx(24.0)
    assert accuracy.error_percent == pytest.approx(100 / 6)
    assert accuracy.daily_error_percent == pytest.approx(100 / 6)
    assert accuracy.bias_percent == pytest.approx(100 / 6)
    assert accuracy.daily_bias_kwh == pytest.approx(4.8)
    assert accuracy.mean_absolute_error_kw == pytest.approx(0.2)
    assert accuracy.baseline_mean_absolute_error_kw == pytest.approx(0.3)
    assert accuracy.skill_percent == pytest.approx(100 / 3)
    await hass.async_block_till_done()
    # Exactly one signal per completed hour, with no 15-min churn before midnight.
    assert len(signals) == MIN_HOURS

    # A refresh without changes publishes nothing.
    now = start + last * QUARTER + timedelta(minutes=2)
    tracker.async_update(now, learned(now), {}, zone)
    await hass.async_block_till_done()
    assert len(signals) == MIN_HOURS

    # Scores leave the window after a week: the partially evicted day drops from daily_error
    # and the oldest hour becomes incomplete.
    now = first + QUARTER + WINDOW + timedelta(minutes=1)
    tracker.async_update(now, [], {}, zone)
    assert tracker.accuracy.hours == MIN_HOURS - 1
    assert tracker.accuracy.days == 0
    assert tracker.accuracy.error_percent is None


@pytest.mark.asyncio
async def test_unmeasured_forecasts_expire(
    make_hass: Callable[[], HomeAssistant],
) -> None:
    hass = make_hass()
    tracker = ForecastAccuracyTracker(hass, make_entry())
    await tracker.async_load()
    target = START + LEAD
    tracker.async_update(START, [], {target: 1.0}, UTC)
    # A gap in household power readings means the quarter was never learned.
    tracker.async_update(target + LEAD + QUARTER, [], {}, UTC)
    tracker.async_update(target + LEAD + QUARTER, [sample(target, 1.2)], {}, UTC)
    assert tracker.accuracy == ForecastAccuracy()
    assert tracker.accuracy.mean_absolute_error_kw is None
    assert tracker.accuracy.daily_bias_kwh is None


@pytest.mark.asyncio
async def test_restores_forecasts_and_scores_for_the_same_source(
    make_hass: Callable[[], HomeAssistant], caplog
) -> None:
    hass = make_hass()
    entry = make_entry()
    tracker = ForecastAccuracyTracker(hass, entry)
    await tracker.async_load()
    scored_hour = START + LEAD
    pending = scored_hour + timedelta(hours=1)
    for q in range(4):
        at = scored_hour + q * QUARTER
        tracker.async_update(at - LEAD, [], {at: 1.0}, UTC)
    tracker.async_update(pending - LEAD, [], {pending: 2.0}, UTC)
    tracker.async_update(
        pending,
        [
            *[
                sample(scored_hour + q * QUARTER - timedelta(weeks=1), 0.5)
                for q in range(4)
            ],
            *[sample(scored_hour + q * QUARTER, 1.2) for q in range(4)],
        ],
        {},
        UTC,
    )
    assert tracker.accuracy.hours == 1
    assert tracker.accuracy.baseline_hours == 1
    # Storage snapshots copy live lists so deferred writes cannot race mutations.
    snapshot = tracker._storage_data()
    assert snapshot["scores"] is not tracker._scores
    await async_write_stores(hass)
    stored = await entry_store(hass, ENTRY_ID, "forecast_accuracy").async_load()
    assert stored == {
        "source": [LOAD, False],
        "pending": [[pending.timestamp(), 2.0]],
        "scores": [
            [(scored_hour + q * QUARTER).timestamp(), 1.2, 1.0, 0.5] for q in range(4)
        ],
    }

    restarted = ForecastAccuracyTracker(hass, entry)
    await restarted.async_load(zone=UTC)
    assert restarted.accuracy == tracker.accuracy
    # Passing `now` on restore prunes scores older than WINDOW and expired pending entries.
    pruned = ForecastAccuracyTracker(hass, entry)
    await pruned.async_load(scored_hour + timedelta(hours=1) + WINDOW, UTC)
    assert pruned.accuracy == ForecastAccuracy()
    assert not pruned._pending
    # Complete the pending hour after restart.
    for q in range(1, 4):
        at = pending + q * QUARTER
        restarted.async_update(at - LEAD, [], {at: 2.0}, UTC)
    restarted.async_update(
        pending + timedelta(hours=1),
        [sample(pending + q * QUARTER, 2.5) for q in range(4)],
        {},
        UTC,
    )
    assert restarted.accuracy.hours == 2
    assert restarted.accuracy.forecast_kwh == pytest.approx(3.0)

    for changed in (
        make_entry("sensor.replacement"),
        make_entry(invert_load=True),
    ):
        other = ForecastAccuracyTracker(hass, changed)
        await other.async_load()
        assert other.accuracy == ForecastAccuracy()

    for bad_payload in (
        {
            "source": [LOAD, False],
            "pending": [],
            "scores": [[scored_hour.timestamp(), "bad", 1.0, None]],
        },
        {
            "source": [LOAD, False],
            "pending": [[pending.timestamp(), -1.0]],
            "scores": [],
        },
        {
            "source": [LOAD, False],
            "pending": [],
            "scores": [[scored_hour.timestamp(), -0.1, 1.0, None]],
        },
    ):
        caplog.clear()
        await entry_store(hass, ENTRY_ID, "forecast_accuracy").async_save(bad_payload)
        broken = ForecastAccuracyTracker(hass, entry)
        await broken.async_load()
        assert broken.accuracy == ForecastAccuracy()
        assert "Could not restore load forecast accuracy" in caplog.text


@pytest.mark.asyncio
async def test_dst_spring_forward_and_low_energy_and_zero_baseline_guards(
    make_hass: Callable[[], HomeAssistant],
) -> None:
    hass = make_hass()
    for tz_name, local_hour, shifted_prev_hour in (
        # Europe/Tallinn skips 03:00–04:00 on 2026-03-29 (1-hour jump).
        ("Europe/Tallinn", (2026, 4, 5, 3, 0), (2026, 3, 29, 4, 0)),
        # Australia/Lord_Howe skips 02:00–02:30 on 2026-10-04 (30-min jump).
        ("Australia/Lord_Howe", (2026, 10, 11, 2, 0), (2026, 10, 4, 2, 30)),
    ):
        zone = dt_util.get_time_zone(tz_name)
        assert zone is not None
        tracker = ForecastAccuracyTracker(hass, make_entry())
        await tracker.async_load(zone=zone)
        hour_start = datetime(*local_hour, tzinfo=zone).astimezone(UTC)
        shifted_start = datetime(*shifted_prev_hour, tzinfo=zone).astimezone(UTC)
        samples = []
        for q in range(4):
            q_at = hour_start + q * QUARTER
            tracker.async_update(q_at - LEAD, [], {q_at: 1.0}, zone)
            samples.append(sample(shifted_start + q * QUARTER, 5.0))
            samples.append(sample(q_at, 1.2))
        samples.sort(key=lambda row: row[0])
        tracker.async_update(hour_start + timedelta(hours=1), samples, {}, zone)
        assert tracker.accuracy.hours == 1
        assert tracker.accuracy.baseline_hours == 0

    # Low measured energy (< 0.5 kWh over 24 hours) suppresses relative percentages.
    low = ForecastAccuracyTracker(hass, make_entry())
    await low.async_load(zone=UTC)
    base = datetime(2026, 12, 2, 0, 0, tzinfo=UTC)
    low_history = [
        sample(base - timedelta(weeks=1) + i * QUARTER, 0.01)
        for i in range(MIN_HOURS * 4)
    ] + [sample(base + i * QUARTER, 0.005) for i in range(MIN_HOURS * 4)]
    for i in range(MIN_HOURS * 4):
        at = base + i * QUARTER
        low.async_update(at - LEAD, [], {at: 0.005}, UTC)
    low.async_update(base + timedelta(days=1), low_history, {}, UTC)
    assert low.accuracy.hours == MIN_HOURS
    assert low.accuracy.baseline_hours == MIN_HOURS
    assert low.accuracy.days == 1
    assert low.accuracy.error_percent is None
    assert low.accuracy.daily_error_percent is None
    assert low.accuracy.bias_percent is None
    assert low.accuracy.skill_percent is None

    # Identical demand last week and this week (zero baseline error) guards division by zero.
    flat = ForecastAccuracyTracker(hass, make_entry())
    await flat.async_load(zone=UTC)
    flat_history = [
        sample(base - timedelta(weeks=1) + i * QUARTER, 1.0)
        for i in range(MIN_HOURS * 4)
    ] + [sample(base + i * QUARTER, 1.0) for i in range(MIN_HOURS * 4)]
    for i in range(MIN_HOURS * 4):
        at = base + i * QUARTER
        flat.async_update(at - LEAD, [], {at: 1.2}, UTC)
    flat.async_update(base + timedelta(days=1), flat_history, {}, UTC)
    assert flat.accuracy.hours == MIN_HOURS
    assert flat.accuracy.error_percent == pytest.approx(20.0)
    assert flat.accuracy.bias_percent == pytest.approx(-20.0)
    assert flat.accuracy.skill_percent is None

    # Crossing local midnight without any newly scored quarter still publishes
    # the newly finished day, and duplicate/out-of-order timestamps stay unique.
    tallinn = dt_util.get_time_zone("Europe/Tallinn")
    assert tallinn is not None
    spring = ForecastAccuracyTracker(hass, make_entry())
    await spring.async_load(zone=tallinn)
    spring_start = datetime(2026, 3, 28, 22, 0, tzinfo=UTC)
    spring_history = [sample(spring_start + i * QUARTER, 1.0) for i in range(23 * 4)]
    for i in range(23 * 4 - 1):
        at = spring_start + i * QUARTER
        spring.async_update(at - LEAD, [], {at: 1.5}, tallinn)
    # 91 quarters scored before midnight: still today, so days == 0.
    spring.async_update(
        spring_start + timedelta(hours=22, minutes=45), spring_history, {}, tallinn
    )
    assert spring.accuracy.days == 0
    # After midnight with no new quarter scored: 91 >= 88 finished quarters -> days == 1.
    spring.async_update(spring_start + timedelta(hours=23), [], {}, tallinn)
    assert spring.accuracy.days == 1
    assert spring.accuracy.daily_error_percent == pytest.approx(50.0)
    assert spring.accuracy.hours == 22
    assert spring.accuracy.error_percent is None

    # A partially evicted oldest day (> 7 days since its midnight, still >= 88 quarters
    # because 15 min remain before the window passes it) is excluded from daily_error.
    spring.async_update(spring_start + WINDOW + timedelta(minutes=15), [], {}, tallinn)
    assert spring.accuracy.days == 0

    # Duplicate and out-of-order timestamps (e.g. backward clock jump or stored dupes)
    # replace in place instead of inflating the hour's quarter count.
    dedup = ForecastAccuracyTracker(hass, make_entry())
    await dedup.async_load(zone=UTC)
    h = START + LEAD
    for q in (0, 2, 3, 1):
        at = h + q * QUARTER
        dedup.async_update(at - LEAD, [], {at: 1.0}, UTC)
        dedup.async_update(at + QUARTER, [sample(at, 1.2)], {}, UTC)
    # Re-score quarter 0 with a new value -> replaces in place, hour stays complete.
    dedup.async_update(h - LEAD, [], {h: 1.0}, UTC)
    dedup.async_update(h + QUARTER, [sample(h, 2.0)], {}, UTC)
    assert dedup.accuracy.hours == 1
    assert dedup.accuracy.measured_kwh == pytest.approx((2.0 + 1.2 * 3) * 0.25)
    # Duplicate stored scores are also deduplicated on load.
    await entry_store(hass, ENTRY_ID, "forecast_accuracy").async_save(
        {
            "source": [LOAD, False],
            "pending": [],
            "scores": [
                [h.timestamp(), 1.2, 1.0, None],
                [h.timestamp(), 2.0, 1.0, None],
                [(h + QUARTER).timestamp(), 1.2, 1.0, None],
                [(h + 2 * QUARTER).timestamp(), 1.2, 1.0, None],
                [(h + 3 * QUARTER).timestamp(), 1.2, 1.0, None],
            ],
        }
    )
    reloaded = ForecastAccuracyTracker(hass, make_entry())
    await reloaded.async_load(h + timedelta(days=1), UTC)
    assert reloaded.accuracy.hours == 1
    assert reloaded.accuracy.measured_kwh == pytest.approx((2.0 + 1.2 * 3) * 0.25)
