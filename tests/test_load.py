"""Test how the planner learns and uses a household load profile."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.metis_planner.const import QUARTER
from custom_components.metis_planner.load import (
    LoadDeviation,
    LoadProfile,
    LoadSample,
    QuarterEnergy,
)

ZONE = ZoneInfo("Europe/Tallinn")
MONDAY = datetime(2026, 12, 7, 6, tzinfo=UTC)


def load_at(profile, at, heating=()):
    return profile.forecast(at, at + QUARTER, heating=heating).load[at]


def workday(_: datetime) -> bool:
    return True


def history(
    start: datetime,
    kw: float,
    heating: float | None,
    *,
    days: int = 3,
    quarters: int = 1,
) -> list[LoadSample]:
    """The same quarters on each of the previous days."""
    return [
        ((start - timedelta(days=day) + i * QUARTER).timestamp(), kw, True, heating)
        for day in range(1, days + 1)
        for i in range(quarters)
    ]


def last_day_doubled(at: datetime) -> list[LoadSample]:
    """A week of 1 and 2 kW quarters, all doubled on the last day."""
    return [
        (
            (at - timedelta(days=day) + i * QUARTER).timestamp(),
            (1 + i % 2) * (2.0 if day == 1 else 1.0),
            True,
            None,
        )
        for day in range(7, 0, -1)
        for i in range(96)
    ]


# The routine learned from those, relative to the days before the last one.
_WEIGHTS = [2 ** (-day / 21) for day in range(1, 8)]
DOUBLED_ROUTINE = (_WEIGHTS[0] + sum(_WEIGHTS)) / sum(_WEIGHTS)


def count_calls(monkeypatch, name: str) -> list[float]:
    calls: list[float] = []
    original = getattr(LoadProfile, name)

    def counted(self, stamp, *args, **kwargs):
        calls.append(stamp)
        return original(self, stamp, *args, **kwargs)

    monkeypatch.setattr(LoadProfile, name, counted)
    return calls


def test_cumulative_meter_prorates_crossing_a_boundary_and_drops_partial_data() -> None:
    start = MONDAY + 2 * QUARTER
    meter = QuarterEnergy()
    assert meter.observe(start, 100) == []
    assert meter.observe(start + timedelta(minutes=10), 101) == []
    assert dict(meter.observe(start + timedelta(minutes=20), 103)) == pytest.approx(
        {start.timestamp(): 2}
    )
    assert meter.observe(start + timedelta(minutes=22), 0) == []  # Counter reset.
    assert meter.observe(start + 2 * QUARTER, 1) == []
    assert meter.observe(start + 3 * QUARTER, None) == []
    assert meter.observe(start + 4 * QUARTER, 5) == []
    assert meter.observe(start + 6 * QUARTER, 11) == []  # Unobserved gap.
    assert meter.observe(start + 7 * QUARTER, 11) == [
        ((start + 6 * QUARTER).timestamp(), 0)
    ]


def test_learns_time_weighted_quarters_and_distinguishes_weekends():
    profile = LoadProfile(ZONE)
    profile.observe(MONDAY, 1)
    profile.observe(MONDAY + timedelta(minutes=14), 7)
    assert profile.observe(MONDAY + QUARTER, 2)
    assert profile.observe(MONDAY + 2 * QUARTER, 2)

    saturday = MONDAY + timedelta(days=5)
    profile.observe(saturday, 5)
    assert profile.observe(saturday + QUARTER, 5)

    # A reloaded profile retains its history, not the previous live reading.
    reloaded = LoadProfile(ZONE, profile.samples)
    next_monday = MONDAY + timedelta(days=7)
    reloaded.observe(next_monday, 9)
    forecast = reloaded.forecast(next_monday, next_monday + 2 * QUARTER).load
    assert forecast[next_monday] == pytest.approx(1.4)
    assert forecast[next_monday + QUARTER] == pytest.approx(2)
    assert load_at(reloaded, saturday + timedelta(days=7)) == 5

    assert reloaded.observe(next_monday + QUARTER, 3)
    following_monday = next_monday + timedelta(days=7)
    estimate = load_at(reloaded, following_monday)
    assert 1.4 < estimate < 9
    assert estimate > (1.4 + 9) / 2


def test_cold_start_partial_quarter_and_unavailable_readings():
    profile = LoadProfile(ZONE)
    now = MONDAY + timedelta(minutes=5)
    assert profile.forecast(now, now + QUARTER).load == {}
    profile.observe(now, 2)
    assert profile.forecast(now, now + QUARTER).load == {
        MONDAY: 2,
        MONDAY + QUARTER: 2,
    }
    profile.observe(now + timedelta(minutes=5), None)
    assert not profile.observe(MONDAY + QUARTER, 3)
    assert not profile.observe(MONDAY + timedelta(hours=2), 3)
    assert profile.samples == []


def test_weekday_holiday_and_working_saturday_use_calendar_profiles():
    holiday = MONDAY + timedelta(days=7)
    saturday = MONDAY + timedelta(days=12)
    next_holiday = MONDAY + timedelta(days=14)

    def workday(at):
        return at in (MONDAY, saturday)

    profile = LoadProfile(ZONE)
    for start, kw in ((MONDAY, 2), (holiday, 5)):
        profile.observe(start, kw, workday)
        profile.observe(start + QUARTER, kw, workday)

    forecast = profile.forecast(saturday, next_holiday + QUARTER, workday).load
    assert forecast[saturday] == 2
    assert forecast[next_holiday] == 5


def test_heating_samples_are_time_weighted_and_outages_are_unknown():
    profile = LoadProfile(ZONE)
    profile.observe(MONDAY, 3, heating_kw=0)
    profile.observe(MONDAY + timedelta(minutes=5), 3, heating_kw=6)
    profile.observe(MONDAY + QUARTER, 3, heating_kw=None)
    profile.observe(MONDAY + 2 * QUARTER, 3, heating_kw=0)
    profile.observe(MONDAY + 3 * QUARTER, 3, heating_kw=0)
    assert [row[-1] for row in profile.samples] == [4, None, 0]


def test_slot_without_heating_needs_three_quarters_with_known_heating():
    gross = MONDAY + QUARTER
    samples = [
        *history(MONDAY, 6.0, 4.0),
        # Two quarters with heating are too few, so the slot keeps all of its load.
        *history(gross, 9.0, 4.0, days=2),
        ((gross - timedelta(days=3)).timestamp(), 9.0, True, None),
    ]
    profile = LoadProfile(ZONE, samples)
    rows = [(MONDAY, 1.5), (gross, 0.5)]
    load = profile.forecast(MONDAY, MONDAY + 2 * QUARTER, workday, rows).load
    assert load == pytest.approx({MONDAY: 2 + 1.5, gross: 9})

    # Quarters without heating don't change the load without heating.
    mixed = [*samples, ((MONDAY - timedelta(days=4)).timestamp(), 20.0, True, None)]
    assert load_at(LoadProfile(ZONE, mixed), MONDAY, rows) == pytest.approx(3.5)

    # A slot that needs heating ends a forecast without it; others use the median.
    start = MONDAY - QUARTER
    assert profile.forecast(start, gross + QUARTER, workday, ()).load == pytest.approx(
        {start: 7.5}
    )
    assert profile.forecast(gross, gross + QUARTER, workday, ()).load == pytest.approx(
        {gross: 9}
    )


def test_forecast_adds_the_time_weighted_heating_forecast():
    profile = LoadProfile(ZONE, history(MONDAY, 6.0, 4.0, quarters=12))
    end = MONDAY + 12 * QUARTER

    def forecast(rows):
        return profile.forecast(MONDAY, end, workday, rows).load

    quarters = [(MONDAY + i * QUARTER, i / 4) for i in range(12)]
    assert forecast(reversed(quarters)) == pytest.approx(
        {start: 2 + kw for start, kw in quarters}
    )
    # Each row holds until the next, and the last one for the spacing before it.
    hourly = forecast([(MONDAY, 1.0), (MONDAY + timedelta(hours=1), 3.0)])
    assert hourly == pytest.approx(
        {MONDAY + i * QUARTER: 3.0 if i < 4 else 5.0 for i in range(8)}
    )
    assert forecast([(MONDAY, 1.0)]) == pytest.approx({MONDAY: 3.0})
    uneven = forecast(
        [
            (MONDAY, 1.0),
            (MONDAY + timedelta(minutes=5), 4.0),
            (MONDAY + QUARTER, 2.0),
            (MONDAY + 2 * QUARTER, 0.0),
        ]
    )
    assert uneven == pytest.approx(
        {MONDAY: 2 + 3.0, MONDAY + QUARTER: 4.0, MONDAY + 2 * QUARTER: 2.0}
    )
    # A partly covered quarter has no heating forecast.
    assert forecast([(MONDAY + timedelta(minutes=5), 1.0)]) == {}
    assert forecast([]) == {}


def test_deviation_compares_completed_quarters_against_prior_trained_model() -> None:
    profile = LoadProfile(ZONE)
    assert profile.forecast(MONDAY, MONDAY + QUARTER).deviation is None

    # The very first learned quarter has no prior trained history to compare against.
    profile.observe(MONDAY, 2)
    assert profile.observe(MONDAY + QUARTER, 5)
    assert profile.forecast(MONDAY + QUARTER, MONDAY + 2 * QUARTER).deviation is None

    # Once at least one earlier quarter is trained, completed quarters report deviation
    # across the next quarter without leaking the new sample into its own forecast.
    assert profile.observe(MONDAY + 2 * QUARTER, 3)
    for offset in (0, 5, 10):
        at = MONDAY + 2 * QUARTER + timedelta(minutes=offset)
        deviation = profile.forecast(at, at + QUARTER).deviation
        assert deviation == LoadDeviation(MONDAY + QUARTER, 5, 2)
    # Repeated calls reuse the cached deviation object.
    assert profile.forecast(at, at + QUARTER).deviation is deviation

    # An incomplete quarter clears the deviation once that quarter ends.
    profile.observe(MONDAY + 2 * QUARTER + timedelta(minutes=5), None)
    assert not profile.observe(MONDAY + 3 * QUARTER, 3)
    assert (
        profile.forecast(MONDAY + 3 * QUARTER, MONDAY + 4 * QUARTER).deviation is None
    )

    # Next week's matching slot compares measured load against the learned routine,
    # even though forecast.load during the quarter was overridden by live load.
    next_monday = MONDAY + timedelta(days=7)
    profile.observe(next_monday, 8)
    mid_quarter = next_monday + timedelta(minutes=5)
    profile.observe(mid_quarter, 8)
    assert profile.forecast(mid_quarter, mid_quarter + QUARTER).load[
        next_monday
    ] == pytest.approx(8)
    assert profile.observe(next_monday + QUARTER, 2)
    after_spike = profile.forecast(next_monday + QUARTER, next_monday + 2 * QUARTER)
    assert after_spike.deviation is not None
    assert after_spike.deviation.start == next_monday
    assert after_spike.deviation.measured_kw == pytest.approx(8)
    assert after_spike.deviation.forecast_kw == pytest.approx(2)


@pytest.mark.parametrize(
    ("learned_heating", "measured_heating", "expected_kw"),
    [(4.0, 3.0, 5.0), (4.0, None, None), (None, 3.0, 6.0), (None, None, 6.0)],
)
def test_deviation_adds_the_quarters_heating_to_a_routine_without_heating(
    learned_heating: float | None,
    measured_heating: float | None,
    expected_kw: float | None,
) -> None:
    measured = (MONDAY.timestamp(), 7.0, True, measured_heating)
    profile = LoadProfile(ZONE, [*history(MONDAY, 6.0, learned_heating), measured])
    deviation = profile.forecast(
        MONDAY + QUARTER, MONDAY + 2 * QUARTER, heating=()
    ).deviation
    if expected_kw is None:
        # Without the quarter's heating, there's nothing to compare it with.
        assert deviation is None
    else:
        assert deviation is not None
        assert deviation.measured_kw == 7.0
        assert deviation.forecast_kw == pytest.approx(expected_kw)


def test_fit_is_reused_within_a_quarter_until_the_history_changes(monkeypatch):
    fits = count_calls(monkeypatch, "_fit")
    profile = LoadProfile(ZONE, history(MONDAY, 2.0, None, days=7))
    profile.observe(MONDAY, 3)
    end = MONDAY + timedelta(hours=6)
    forecasts = []
    for minutes in (1, 6, 11):
        now = MONDAY + timedelta(minutes=minutes)
        profile.observe(now, 3)
        # Like the coordinator, fit and predict on a snapshot.
        forecasts.append(profile.snapshot().forecast(now, end))
    assert len(fits) == 1
    assert forecasts[0] == forecasts[1] == forecasts[2]

    # A newly learned quarter fits the new quarter, while deviation reuses the
    # previous quarter's already-cached fit without refitting it.
    now = MONDAY + QUARTER
    assert profile.observe(now, 3)
    first = profile.snapshot().forecast(now, end)
    assert fits[1:] == [now.timestamp()]
    assert first.deviation == LoadDeviation(MONDAY, 3, 2)
    assert profile.snapshot().forecast(now, end) == first
    assert len(fits) == 2

    # Rows added or removed directly invalidate the fit as well.
    older = (MONDAY - timedelta(days=8)).timestamp()
    profile.samples.insert(0, (older, 9.0, True, None))
    assert profile.forecast(now, end).load != first.load
    count = len(fits)
    profile.samples[:] = [(seen, 2.0, *rest) for seen, _, *rest in profile.samples[1:]]
    assert profile.forecast(now, end).load[now + QUARTER] == pytest.approx(2)
    assert len(fits) > count

    # Front-pruning an 8-week-old sample must not invalidate the prior quarter's fit.
    eight_weeks = [
        ((MONDAY - timedelta(weeks=8) + i * QUARTER).timestamp(), 1.5, True, None)
        for i in range(8 * 7 * 96)
    ]
    full = LoadProfile(ZONE, eight_weeks)
    full.observe(MONDAY, 2.0)
    full.forecast(MONDAY, MONDAY + QUARTER)
    fits.clear()
    assert full.observe(MONDAY + QUARTER, 2.0)
    assert full.prune(MONDAY)
    next_forecast = full.forecast(MONDAY + QUARTER, MONDAY + 2 * QUARTER)
    assert fits == [(MONDAY + QUARTER).timestamp()]
    assert next_forecast.deviation == LoadDeviation(MONDAY, 2.0, 1.5)


def test_observe_skips_learning_when_workday_is_unknown() -> None:
    profile = LoadProfile(ZONE)
    profile.observe(MONDAY, 2.0, lambda _: None)
    assert not profile.observe(MONDAY + QUARTER, 2.0, lambda _: None)
    assert profile.samples == []
    assert profile.latest_kw == 2.0


def test_missing_deviation_is_remembered_for_the_quarter(monkeypatch) -> None:
    target = MONDAY + timedelta(days=21)
    # The completed quarter lacks the heating its slot was learned without.
    samples = [
        *history(target, 5.0, 2.0, days=20),
        (target.timestamp(), 6.0, True, None),
    ]
    profile = LoadProfile(ZONE, samples)
    fits = count_calls(monkeypatch, "_fit")
    comparisons = count_calls(monkeypatch, "_compare")
    for minutes in (0, 5, 10):
        now = target + QUARTER + timedelta(minutes=minutes)
        forecasts = profile.snapshot().forecast(now, now + QUARTER, heating=())
        assert forecasts.deviation is None
    assert len(comparisons) == 1
    assert len(fits) == 2


def test_routine_is_scaled_to_the_last_day_without_a_heating_forecast() -> None:
    profile = LoadProfile(ZONE, last_day_doubled(MONDAY))
    end = MONDAY + timedelta(days=1)
    routine = profile.forecast(MONDAY, end, workday, ()).load
    assert routine == pytest.approx(
        {MONDAY + i * QUARTER: (1 + i % 2) * DOUBLED_ROUTINE for i in range(96)}
    )
    # Scaled by the last day's measured over routine use, it matches the last day.
    scale = sum(kw for _, kw, *_ in profile.samples[-96:]) / sum(routine.values())
    scaled = profile.forecast(MONDAY, end, workday).load
    assert scaled == pytest.approx({start: kw * scale for start, kw in routine.items()})
    assert scaled == pytest.approx(
        {MONDAY + i * QUARTER: 2 * (1 + i % 2) for i in range(96)}
    )

    # The current quarter's measured part stays as it is.
    profile.observe(MONDAY, 7)
    now = MONDAY + timedelta(minutes=5)
    profile.observe(now, 7)
    assert profile.forecast(now, end, workday).load[MONDAY] == 7


@pytest.mark.parametrize(("missing", "scaled"), [(24, True), (25, False)])
def test_scaling_needs_72_quarters_of_the_last_day(missing: int, scaled: bool) -> None:
    samples = last_day_doubled(MONDAY)
    del samples[-96 : missing - 96]
    profile = LoadProfile(ZONE, samples)
    end = MONDAY + timedelta(days=1)
    routine = profile.forecast(MONDAY, end, workday, ()).load
    recent = samples[missing - 96 :]
    scale = sum(kw for _, kw, *_ in recent) / sum(
        routine[datetime.fromtimestamp(seen, UTC) + timedelta(days=1)]
        for seen, *_ in recent
    )
    assert profile.forecast(MONDAY, end, workday).load == pytest.approx(
        {start: kw * scale if scaled else kw for start, kw in routine.items()}
    )


def test_routine_without_use_is_not_scaled() -> None:
    samples = [(seen, 0.0, *rest) for seen, _, *rest in last_day_doubled(MONDAY)]
    load = LoadProfile(ZONE, samples).forecast(MONDAY, MONDAY + QUARTER, workday)
    assert load.load == {MONDAY: 0}


def test_routine_is_not_scaled_with_a_heating_forecast() -> None:
    end = MONDAY + timedelta(days=1)
    routine = {MONDAY + i * QUARTER: (1 + i % 2) * DOUBLED_ROUTINE for i in range(96)}
    last_day = {MONDAY + i * QUARTER: 2 * (1 + i % 2) for i in range(96)}
    profile = LoadProfile(ZONE, last_day_doubled(MONDAY))
    # Even without rows, a configured heating forecast keeps the routine as learned.
    assert profile.forecast(MONDAY, end, workday, ()).load == pytest.approx(routine)
    assert profile.forecast(MONDAY, end, workday, [(MONDAY, 3.0)]).load == (
        pytest.approx(routine)
    )
    # Slots learned without heating add the forecast heating, unscaled.
    heated = LoadProfile(
        ZONE, [(seen, kw, True, 0.5) for seen, kw, *_ in last_day_doubled(MONDAY)]
    )
    rows = [(MONDAY + i * QUARTER, 0.5) for i in range(96)]
    assert heated.forecast(MONDAY, end, workday, rows).load == pytest.approx(routine)
    assert heated.forecast(MONDAY, end, workday, ()).load == {}
    # Without a heating forecast, both scale the routine including heating.
    for unconfigured in (profile, heated):
        assert unconfigured.forecast(MONDAY, end, workday).load == (
            pytest.approx(last_day)
        )


def test_deviation_compares_with_the_scaled_routine_without_heating_forecast() -> None:
    measured = (MONDAY.timestamp(), 5.0, True, None)
    profile = LoadProfile(ZONE, [*last_day_doubled(MONDAY), measured])
    after = MONDAY + QUARTER

    def compared(heating=None):
        deviation = profile.forecast(after, after + QUARTER, workday, heating).deviation
        assert deviation is not None
        assert deviation.start == MONDAY
        assert deviation.measured_kw == 5.0
        return deviation.forecast_kw

    assert compared() == pytest.approx(2)
    # With a heating forecast, it's compared with the routine as learned.
    assert compared(()) == pytest.approx(DOUBLED_ROUTINE)
    assert compared() == pytest.approx(2)


def test_prune_keeps_only_the_routine_window() -> None:
    routine = timedelta(weeks=8).total_seconds()
    start = MONDAY - timedelta(weeks=9)
    samples: list[LoadSample] = [
        (start.timestamp() + i * 900, 1.0, True, None if i % 5 else 0.5)
        for i in range(0, 10 * 7 * 96, 7)
    ]
    profile = LoadProfile(ZONE, samples)

    def expected(stamp):
        nonlocal samples
        samples = [sample for sample in samples if 0 <= stamp - sample[0] < routine]
        return samples

    for offset in (timedelta(), QUARTER, timedelta(hours=5), timedelta(days=3)):
        now = MONDAY + offset
        before = len(profile.samples)
        changed = profile.prune(now)
        assert profile.samples == expected(now.timestamp())
        assert changed == (len(samples) != before)
    assert not profile.prune(now)
    # Rows learned after the clock steps back replace any later stored quarters.
    rollback = MONDAY - timedelta(days=2)
    assert profile.samples[-1][0] > rollback.timestamp()
    profile.observe(rollback, 1.0)
    assert profile.observe(rollback + QUARTER, 1.0)
    assert profile.samples[-1][0] == rollback.timestamp()


def test_dst_slot_mapping_negative_net_load_clamping_and_multi_quarter_energy() -> None:
    # Spring-forward (23h) and fall-back (25h) days forecast every real UTC quarter.
    for day_start, expected_quarters in (
        (datetime(2026, 3, 29, 0, 0, tzinfo=ZONE), 92),
        (datetime(2026, 10, 25, 0, 0, tzinfo=ZONE), 100),
    ):
        start_utc = day_start.astimezone(UTC)
        end_utc = (day_start + timedelta(days=1)).astimezone(UTC)
        profile = LoadProfile(ZONE, history(start_utc, 2.0, None, days=3, quarters=96))
        forecast = profile.forecast(start_utc, end_utc).load
        assert len(forecast) == expected_quarters

    # Negative net_kw + heating_kw (when measured heating exceeded load) clamps to 0.
    clamped = LoadProfile(ZONE, history(MONDAY, 1.0, 3.0, days=3))
    load = clamped.forecast(MONDAY, MONDAY + QUARTER, workday, [(MONDAY, 1.0)]).load
    assert load[MONDAY] == 0.0
    load_pos = clamped.forecast(MONDAY, MONDAY + QUARTER, workday, [(MONDAY, 3.5)]).load
    assert load_pos[MONDAY] == pytest.approx(1.5)

    # QuarterEnergy ignores duplicate timestamps and splits boundary-crossing spans cleanly.
    meter = QuarterEnergy()
    assert meter.observe(MONDAY, 10.0) == []
    assert meter.observe(MONDAY, 10.0) == []
    first = dict(meter.observe(MONDAY + timedelta(minutes=18), 11.8))
    assert first == pytest.approx({MONDAY.timestamp(): 1.5})
    second = dict(meter.observe(MONDAY + timedelta(minutes=30), 13.0))
    assert second == pytest.approx({(MONDAY + QUARTER).timestamp(): 1.5})

    # Opposite-day-type fallback uses weekday history when no weekend samples exist yet.
    weekday_only = LoadProfile(ZONE, history(MONDAY, 3.0, None, days=3))
    saturday = MONDAY + timedelta(days=5)
    assert load_at(weekday_only, saturday) == pytest.approx(3.0)

    # Backward clock jump resets the in-progress quarter without corrupting history.
    live = LoadProfile(ZONE)
    live.observe(MONDAY + timedelta(minutes=10), 2.0)
    assert not live.observe(MONDAY + timedelta(minutes=5), 4.0)
    assert live.latest_kw == 4.0
    assert live.samples == []


def test_observe_heating_never_extends_load_freshness_or_fabricates_quarters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = LoadProfile(ZONE)
    profile.observe_heating(MONDAY, 0.5)  # Before any load reading.
    profile.observe(MONDAY, 2.0, heating_kw=0.0)
    profile.observe_heating(MONDAY + timedelta(minutes=5), 0.6)
    # Crossing a quarter boundary with heating alone must not complete a quarter.
    profile.observe_heating(MONDAY + QUARTER, 1.0)
    assert profile.samples == []
    # A load report > 20 min after the last load reading still drops the quarter even
    # though heating changed 5 min into the quarter.
    assert not profile.observe(MONDAY + timedelta(minutes=21), 2.0, heating_kw=1.0)
    assert profile.samples == []

    # Exceeding _MAX_SLOT_CACHE replaces the slot lookup dict instead of mutating it.
    from custom_components.metis_planner import load as load_mod

    monkeypatch.setattr(load_mod, "_MAX_SLOT_CACHE", 2)
    old_cache = profile._fits.slots
    profile.forecast(MONDAY, MONDAY + timedelta(hours=1))
    assert profile._fits.slots is old_cache and len(old_cache) > 2
    profile.forecast(MONDAY, MONDAY + timedelta(hours=1))
    assert profile._fits.slots is not old_cache
