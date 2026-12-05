"""Verify calendar, price, and solar interval handling."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from custom_components.metis_planner.const import QUARTER, forecast_entry_ids, number
from custom_components.metis_planner.forecast import (
    PV_MAX_AGE,
    LiveAverage,
    Price,
    SolarForecast,
    Tariff,
    build_slots,
    is_workday,
    price_intervals,
    timestamp,
)
from custom_components.metis_planner.load import LoadProfile
from custom_components.metis_planner.optimizer import Battery, optimize

ZONE = ZoneInfo("Europe/Tallinn")
TARIFF = Tariff(0.02, 0.01, 0.04, 0.02, 24, 0.03)
MORNING = datetime(2026, 12, 7, 10, tzinfo=UTC)


def test_number_parses_sensor_strings_and_numeric_objects() -> None:
    assert number(" -1.25 ") == -1.25
    assert number(Decimal("0.125")) == 0.125
    assert number(7) == 7.0
    for invalid in (None, b"2", [1]):
        with pytest.raises(TypeError, match="Not a number"):
            number(invalid)
    with pytest.raises(TypeError, match="Boolean"):
        number(True)


@pytest.mark.parametrize("value", ["NaN", "inf", float("-inf"), 10**400])
def test_number_rejects_nonfinite_values(value: object) -> None:
    with pytest.raises(ValueError, match="Not a finite number"):
        number(value)


def test_timestamp_rejects_missing_offsets_and_non_timestamps() -> None:
    with pytest.raises(ValueError, match="must include an offset"):
        timestamp("2026-12-07T07:00:00")
    with pytest.raises(ValueError, match="Expected a timestamp"):
        timestamp(None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "value", ["not a time", "9999-12-31T24:00:00", "0001-01-01T00:00:00+05:00"]
)
def test_timestamp_rejects_unparseable_and_out_of_range_values(value: str) -> None:
    with pytest.raises(ValueError):
        timestamp(value)


def test_partial_slot_local_tariff_and_time_weighted_pv():
    start = timestamp("2026-12-07T07:00:00+02:00")
    now = start + timedelta(minutes=5)
    end = start + timedelta(minutes=15)
    solar = [(start, 4), (start + timedelta(minutes=10), 2)]
    load = {start: 1}
    (slot,) = build_slots(
        price_intervals([Price(start, end, 0.10)], ZONE, TARIFF, None),
        now,
        load,
        SolarForecast(solar, 5),
    )
    assert slot.start == now
    assert slot.hours == pytest.approx(1 / 6)
    assert slot.buy == pytest.approx((0.10 + 0.02 + 0.01 + 0.04) * 1.24)
    assert slot.sell == pytest.approx(0.07)
    assert slot.pv_kw == pytest.approx(3)
    (nonworkday,) = price_intervals([Price(start, end, 0.10)], ZONE, TARIFF, ())
    assert nonworkday.buy == pytest.approx((0.10 + 0.02 + 0.01 + 0.02) * 1.24)


@pytest.mark.parametrize(
    ("spot", "expected_buy"),
    [
        (-0.01, (-0.01 + 0.02 + 0.01 + 0.04) * 1.24),
        (-0.5, -0.5 + 0.02 + (0.01 + 0.04) * 1.24),
    ],
    ids=["energy-positive", "energy-negative"],
)
def test_vat_applies_to_energy_price_only_while_positive(spot, expected_buy):
    (price,) = price_intervals(
        [Price(MORNING, MORNING + QUARTER, spot)], ZONE, TARIFF, None
    )
    assert price.before_vat == pytest.approx(spot + 0.02 + 0.01 + 0.04)
    assert price.buy == pytest.approx(expected_buy)
    assert price.buy > price.sell


def test_repeated_dst_hour_preserves_real_delivery_duration_and_stops_at_gap():
    first = timestamp("2026-10-25T03:00:00+03:00")
    second = timestamp("2026-10-25T03:00:00+02:00")
    end = second + timedelta(hours=1)
    prices = price_intervals(
        [
            Price(first, second, 0.1),
            Price(second, end, 0.2),
            Price(end + timedelta(minutes=15), end + timedelta(minutes=30), 0.3),
        ],
        ZONE,
        TARIFF,
        None,
    )
    profile = LoadProfile(ZONE)
    profile.observe(first, 1)
    load = profile.forecast(first, end).load
    assert len(load) == 8
    solar = SolarForecast([], 5)
    slots = build_slots(prices, first, load, solar)
    assert [slot.hours for slot in slots] == [1, 1]
    assert slots[-1].end == end
    assert build_slots(prices, end, load, solar) == ()
    assert timestamp("2026-10-25", ZONE) == datetime(2026, 10, 24, 21, tzinfo=UTC)


def test_applies_load_forecast_to_partial_hour_and_next_quarter():
    start = datetime(2026, 12, 7, 6, tzinfo=UTC)
    hourly_end = start + timedelta(hours=1)
    prices = price_intervals(
        [Price(start, hourly_end, 0.1), Price(hourly_end, hourly_end + QUARTER, 0.2)],
        ZONE,
        TARIFF,
        None,
    )
    load = {start + i * QUARTER: i + 1 for i in range(5)}
    now = start + timedelta(minutes=10)
    current, following = build_slots(prices, now, load, SolarForecast([], 5))
    assert current.load_kw == pytest.approx((5 * 1 + 15 * (2 + 3 + 4)) / 50)
    assert following.load_kw == 5


@pytest.mark.parametrize(
    ("readings", "expected"),
    [
        ([(-60, 8), (0, 4), (90, 2)], [(2, 0.5), (1, 0), (1, 0)]),
        ([(30, 4), (90, 8), (15, 2), (90, 2)], [(2, 0.5), (3, 0.5), (1, 0)]),
    ],
    ids=["ordered", "out-of-order-with-duplicate"],
)
def test_solar_spans_expire_and_skip_gaps(readings, expected):
    hour = timedelta(hours=1)
    prices = price_intervals(
        [Price(MORNING + i * hour, MORNING + (i + 1) * hour, 0.1) for i in range(3)],
        ZONE,
        TARIFF,
        None,
    )
    load = {MORNING + i * QUARTER: 1 for i in range(12)}
    solar = SolarForecast(
        [(MORNING + timedelta(minutes=offset), kw) for offset, kw in readings], 3
    )
    slots = build_slots(prices, MORNING + 2 * QUARTER, load, solar, live_pv_kw=0)
    assert len(slots) == len(expected)
    for slot, (pv, clipping) in zip(slots, expected, strict=True):
        assert slot.pv_kw == pytest.approx(pv)
        assert slot.pv_clipping_kw == pytest.approx(clipping)


def test_live_solar_weights_time_not_number_of_reports():
    start = MORNING
    meter = LiveAverage(timedelta(minutes=1), PV_MAX_AGE)
    meter.observe(start, 1, None)
    meter.observe(start + timedelta(seconds=40), 4, start)
    meter.observe(start + timedelta(seconds=55), 0, start + timedelta(seconds=40))
    assert meter.average(start + timedelta(seconds=59), start) is None
    assert meter.average(start + timedelta(seconds=60), start) == pytest.approx(
        100 / 60
    )
    assert meter.average(start + timedelta(seconds=100), start) == 1


def test_live_average_excludes_gaps_and_changes_after_the_completed_quarter():
    start = MORNING
    meter = LiveAverage(retention=2 * QUARTER, max_age=timedelta(minutes=10))
    midpoint, end = start + timedelta(minutes=5), start + QUARTER
    meter.observe(start, 300, None)
    meter.observe(midpoint, 600, start)
    meter.observe(end, None, midpoint)
    assert meter.average(end, end, QUARTER) == 500

    next_reading = end + timedelta(minutes=1)
    meter.observe(next_reading, 800, end)
    recovery = end + QUARTER
    meter.observe(recovery, 800, next_reading)
    assert meter.average(recovery, recovery, QUARTER) is None
    assert meter.average(end, recovery, QUARTER) == 500


def test_live_average_collapses_identical_timestamp_transitions() -> None:
    start = MORNING
    meter = LiveAverage(timedelta(minutes=1), PV_MAX_AGE)
    meter.observe(start, 2.0, None)
    # A None sample overwritten at the exact same timestamp leaves zero duration.
    meter.observe(start + timedelta(seconds=30), None, start)
    meter.observe(start + timedelta(seconds=30), 4.0, start)
    meter.observe(start + timedelta(seconds=60), 4.0, start + timedelta(seconds=30))
    assert meter.average(
        start + timedelta(seconds=60), start + timedelta(seconds=60)
    ) == pytest.approx(3.0)
    # A None right at the window start replaced at the same instant is not a gap.
    meter2 = LiveAverage(timedelta(minutes=1), PV_MAX_AGE)
    meter2.observe(start, None, None)
    meter2.observe(start, 5.0, None)
    meter2.observe(start + timedelta(seconds=60), 5.0, start)
    assert meter2.average(
        start + timedelta(seconds=60), start + timedelta(seconds=60)
    ) == pytest.approx(5.0)


def test_live_solar_can_change_dispatch_but_keeps_future_helios_forecast():
    start = MORNING
    boundary = start + QUARTER
    end = boundary + QUARTER
    now = boundary - timedelta(minutes=5)
    prices = price_intervals(
        [Price(start, boundary, 0.20), Price(boundary, end, 0.10)], ZONE, TARIFF, None
    )
    load = {start: 3, boundary: 3}
    solar = SolarForecast([(start, 4), (boundary, 2)], 5)
    battery = Battery(10, 100, 0, 0, 5, 5, 5, 5, 0, 1, 1, 0)
    original = build_slots(prices, now, load, solar)
    corrected = build_slots(prices, now, load, solar, live_pv_kw=1)
    assert original[0].pv_kw == 4
    assert corrected[0].pv_kw == 1
    assert corrected[1] == original[1]
    assert optimize(original, battery).steps[0].discharge_kw == 0
    assert optimize(corrected, battery).steps[0].discharge_kw == pytest.approx(2)
    assert build_slots(prices, now, load, solar, live_pv_kw=0)[0].pv_kw == 0


def test_daytime_tariff_boundaries_overlapping_prices_and_live_average_edges() -> None:
    # Daytime transfer applies for 07:00 <= local hour < 22:00 on workdays.
    times = (
        ("2026-12-07T06:45:00+02:00", False),
        ("2026-12-07T07:00:00+02:00", True),
        ("2026-12-07T21:45:00+02:00", True),
        ("2026-12-07T22:00:00+02:00", False),
    )
    intervals = price_intervals(
        [Price(timestamp(iso), timestamp(iso) + QUARTER, 0.10) for iso, _ in times],
        ZONE,
        TARIFF,
        None,
    )
    for interval, (_, is_day) in zip(intervals, times, strict=True):
        transfer = TARIFF.day_transfer if is_day else TARIFF.night_transfer
        assert interval.before_vat == pytest.approx(0.10 + 0.02 + 0.01 + transfer)

    # build_slots stops at the first overlapping price interval.
    t0 = MORNING
    overlapping = price_intervals(
        [
            Price(t0, t0 + QUARTER, 0.1),
            Price(t0 + timedelta(minutes=10), t0 + 2 * QUARTER, 0.2),
        ],
        ZONE,
        TARIFF,
        None,
    )
    slots = build_slots(
        overlapping, t0, {t0: 1.0, t0 + QUARTER: 1.0}, SolarForecast([], 5)
    )
    assert len(slots) == 1

    # LiveAverage resets on clock jump backward, evicts beyond retention, and rejects gaps/stale reports.
    meter = LiveAverage(timedelta(minutes=1), PV_MAX_AGE)
    meter.observe(t0, 2.0, None)
    earlier = t0 - timedelta(seconds=10)
    # Clock stepping backward clears previous history and starts fresh at `earlier`.
    meter.observe(earlier, 9.0, earlier - timedelta(seconds=5))
    meter.observe(earlier + timedelta(seconds=60), 5.0, earlier)
    assert meter.average(
        earlier + timedelta(seconds=60), earlier + timedelta(seconds=60)
    ) == pytest.approx(9.0)
    # Retention eviction drops samples older than retention.
    meter.observe(
        earlier + timedelta(seconds=130), 3.0, earlier + timedelta(seconds=60)
    )
    assert (
        meter.average(earlier + timedelta(seconds=60), earlier + timedelta(seconds=130))
        is None
    )
    assert meter.average(
        earlier + timedelta(seconds=130), earlier + timedelta(seconds=130)
    ) == pytest.approx(5.0)
    # Gap larger than max_age invalidates the window until new data fills it.
    after_gap = earlier + timedelta(seconds=130) + PV_MAX_AGE + timedelta(seconds=10)
    meter.observe(after_gap, 3.0, earlier + timedelta(seconds=130))
    assert meter.average(after_gap + timedelta(seconds=10), after_gap) is None
    # Stale last_reported beyond max_age returns None.
    assert meter.average(after_gap + timedelta(minutes=10), after_gap) is None

    # Direct is_workday check and live PV inverter clipping in SolarForecast.power().
    assert is_workday(t0, ZONE, None) is True
    assert is_workday(t0 + timedelta(days=5), ZONE, None) is False
    assert is_workday(t0, ZONE, ((t0, t0 + QUARTER),)) is True
    assert is_workday(t0 + QUARTER, ZONE, ((t0, t0 + QUARTER),)) is False
    pv_kw, clip_kw = SolarForecast([], 5.0).power(t0, t0 + QUARTER, live_kw=7.0)
    assert pv_kw == pytest.approx(7.0)
    assert clip_kw == pytest.approx(2.0)


def test_forecast_entry_ids_and_multi_series_solar_summing() -> None:
    assert forecast_entry_ids(None) == ()
    assert forecast_entry_ids(42) == ()
    assert forecast_entry_ids("") == ()
    assert forecast_entry_ids("helios_a") == ("helios_a",)
    assert forecast_entry_ids(["helios_a", "", "helios_b", "helios_a"]) == (
        "helios_a",
        "helios_b",
    )

    t0 = MORNING
    assert SolarForecast.from_series((), 5.0).power(t0, t0 + QUARTER) == (0.0, 0.0)
    single = SolarForecast.from_series([[(t0, 3.0)]], 5.0)
    assert single.power(t0, t0 + QUARTER) == (3.0, 0.0)

    # Sum East + West arrays before applying the shared 5 kW inverter limit,
    # coalesce adjacent equal-sum spans, and leave uncovered gaps at 0 kW.
    east = [
        (t0, 0.0),
        (t0 + QUARTER, 0.0),
        (t0 + 2 * QUARTER, 3.5),
        (t0 + 3 * QUARTER, 2.0),
        (t0 + timedelta(hours=3), 1.0),
    ]
    west = [
        (t0, 0.0),
        (t0 + QUARTER, 0.0),
        (t0 + 2 * QUARTER, 3.5),
        (t0 + 4 * QUARTER, 1.5),
        (t0 + timedelta(hours=3), 2.0),
    ]
    combined = SolarForecast.from_series([east, west], 5.0)
    assert combined.power(t0, t0 + 2 * QUARTER) == (0.0, 0.0)
    # 3.5 + 3.5 = 7.0 kW -> 2.0 kW inverter clipping.
    assert combined.power(t0 + 2 * QUARTER, t0 + 3 * QUARTER) == (
        pytest.approx(7.0),
        pytest.approx(2.0),
    )
    # Gap between t0 + 2 h (when the 1-h cap on t0 + 4 * QUARTER ends) and t0 + 3 h has 0 PV.
    assert combined.power(t0 + timedelta(hours=2), t0 + timedelta(hours=3)) == (
        0.0,
        0.0,
    )
    assert combined.power(t0 + timedelta(hours=3), t0 + timedelta(hours=4)) == (
        pytest.approx(3.0),
        0.0,
    )
