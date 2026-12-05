"""Test full-charge tracking against real Home Assistant state and storage."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.metis_planner.full_charge import FullChargeTracker
from custom_components.metis_planner.optimizer import Plan, SocScale
from custom_components.metis_planner.storage import entry_store
from tests.common import ENTRY_ID, async_write_stores, config_entry

CELL = "sensor.minimum_cell_voltage"
SOC = "sensor.battery"
POWER = "sensor.battery_power"
KW = {"unit_of_measurement": "kW"}
PCT = {"unit_of_measurement": "%"}


async def setup(
    make_hass: Callable[[], HomeAssistant],
    soc: str,
    cell: str | None = None,
    *,
    source: str = SOC,
    power_source: str | None = None,
    invert_power: bool = False,
    capacity: float = 100,
) -> tuple[HomeAssistant, FullChargeTracker]:
    hass = make_hass()
    data: dict[str, object] = {
        "soc": source,
        "capacity": capacity,
        "low_cell_voltage": 2.95,
        "invert_battery_power": invert_power,
    }
    if cell is not None:
        data["min_cell_voltage"] = CELL
    if power_source is not None:
        data["battery_power"] = power_source
    hass.states.async_set(source, soc, PCT)
    if cell is not None:
        hass.states.async_set(CELL, cell, {"unit_of_measurement": "mV"})
    tracker = FullChargeTracker(hass, config_entry(data, entry_id=ENTRY_ID))
    await tracker.async_setup()
    await hass.async_block_till_done()
    return hass, tracker


def saved_state(**changes: object) -> dict[str, object]:
    """Return stored tracker state for the default SOC and power sensors."""
    return {
        "source": SOC,
        "last_full": None,
        "at_full": False,
        "deadline": None,
        "low_cell_floor": 0,
        "cell_trip_captured": False,
        "top_off_scope": [POWER, False, 100],
        "partial_top_off_kwh": 0,
        "top_off_sessions": [],
        "full_charge_costs": [],
        **changes,
    }


async def _set_reading(
    hass: HomeAssistant,
    entity: str,
    value: str,
    unit: str | None = None,
    *,
    at: datetime | None = None,
) -> None:
    hass.states.async_set(
        entity,
        value,
        {"unit_of_measurement": unit} if unit else None,
        timestamp=at.timestamp() if at else None,
    )
    await hass.async_block_till_done()


def plan(
    tracker: FullChargeTracker,
    now: datetime,
    interval_days: int = 14,
    eur: float | None = None,
) -> datetime | None:
    """Commit a plan for the tracker's goals, as the coordinator does after a solve."""
    deadline = tracker.plan_inputs(now, interval_days).deadline
    tracker.async_commit_plan(
        now, interval_days, Plan((), 0, 0, 0, deadline, full_charge_cost=eur)
    )
    return deadline


@pytest.mark.asyncio
async def test_full_charge_history_across_restart_and_source_change(
    make_hass: Callable[[], HomeAssistant], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = now = datetime(2026, 12, 6, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)

    hass, tracker = await setup(make_hass, "unavailable")
    assert tracker.low_cell_floor == 0
    assert plan(tracker, now) is None
    for invalid in ("0", "101", "nan", "-1"):
        await _set_reading(hass, SOC, invalid, "%")
        assert tracker.soc is None
        assert plan(tracker, now) is None
    # SOC readings without "%" unit of measurement are rejected.
    for bad_unit in (None, "kWh"):
        await _set_reading(hass, SOC, "50", bad_unit)
        assert tracker.soc is None
        assert plan(tracker, now) is None

    await _set_reading(hass, SOC, "99.9", "%")
    assert tracker.last_full is None
    assert plan(tracker, now, 0) is None
    deadline = first + timedelta(days=1)
    assert plan(tracker, now) == deadline
    await async_write_stores(hass)

    now += timedelta(hours=12)
    hass, tracker = await setup(make_hass, "unavailable")
    # Without a valid SOC, no full charge is planned but the window keeps running.
    assert plan(tracker, now) is None
    await _set_reading(hass, SOC, "99.9", "%")
    assert plan(tracker, now) == deadline
    now = deadline + timedelta(hours=1)
    assert plan(tracker, now) == deadline

    hass.states.async_set(SOC, "100", PCT, timestamp=now.timestamp())
    hass.states.async_set(SOC, "99.9", PCT, timestamp=now.timestamp())
    await async_write_stores(hass)
    assert tracker.last_full == now
    assert plan(tracker, now) is None

    full_at = now
    now += timedelta(days=14)
    hass, restored = await setup(make_hass, "99.9")
    assert restored.last_full == full_at
    assert plan(restored, now - timedelta(seconds=1)) is None
    assert plan(restored, now) == now + timedelta(days=1)
    assert plan(restored, now, 0) is None
    await async_write_stores(hass)

    _, replacement = await setup(make_hass, "80", source="sensor.other_battery")
    assert replacement.last_full is None
    assert plan(replacement, now) == now + timedelta(days=1)


@pytest.mark.asyncio
async def test_maintenance_window_starts_with_the_first_committed_plan(
    make_hass: Callable[[], HomeAssistant], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 6, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    hass, tracker = await setup(make_hass, "60")
    deadline = now + timedelta(days=1)
    assert tracker.plan_inputs(now, 14) == (deadline, None, True)
    # Until a plan is used, for example while planning fails, nothing is saved.
    later = now + timedelta(hours=5)
    assert tracker.plan_inputs(later, 14).deadline == later + timedelta(days=1)
    await async_write_stores(hass)
    _, restarted = await setup(make_hass, "60")
    assert restarted.plan_inputs(later, 14).deadline == later + timedelta(days=1)

    # A plan whose goal has changed meanwhile is ignored.
    goals = tracker.plan_inputs(later, 14)
    await _set_reading(hass, SOC, "100", "%", at=later)
    tracker.async_commit_plan(
        later, 14, Plan((), 0, 0, 0, goals.deadline, full_charge_cost=1.0)
    )
    assert tracker.last_full == later
    await _set_reading(hass, SOC, "99.9", "%", at=later)
    assert tracker.plan_inputs(later + timedelta(days=14), 14).measure_cost
    assert tracker.plan_inputs(later + timedelta(days=7), 14).credit == 0

    assert plan(tracker, later + timedelta(days=14), eur=1.0) is not None
    await async_write_stores(hass)
    _, restarted = await setup(make_hass, "60")
    goals = restarted.plan_inputs(later + timedelta(days=15), 14)
    assert goals == (later + timedelta(days=15), None, False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("minutes", "invert", "end_kw"), [(120, False, 15), (420, False, 3), (90, True, 15)]
)
async def test_top_off_learns_completed_active_charge_time_and_energy(
    make_hass, monkeypatch, minutes, invert, end_kw
):
    now = datetime(2026, 11, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    hass, tracker = await setup(
        make_hass, "100", power_source=POWER, invert_power=invert
    )
    sign = -1 if invert else 1
    charge, finish = str(sign * 15000), str(sign * end_kw * 1000)

    async def report(entity, value, attributes=None):
        attrs = PCT if attributes is None and entity == SOC else attributes
        hass.states.async_set(entity, value, attrs, timestamp=now.timestamp())
        await hass.async_block_till_done()

    now += timedelta(days=14)
    await report(SOC, "98")
    assert tracker.top_off_hours(now) == 2
    watts = {"unit_of_measurement": "W"}
    await report(POWER, charge, watts)
    await report(SOC, "99")
    for i in range(1, minutes // 5 + 1):
        now += timedelta(minutes=5)
        await report(POWER, charge if i * 5 < minutes / 2 else finish, watts)
    assert tracker.top_off_hours(now) == pytest.approx(max(0.25, 2 - minutes / 60))
    assert tracker.top_off_hours(now, remaining=False) == pytest.approx(2.0)
    await report(POWER, "0", watts)  # Power can stop before the SOC report arrives.
    now += timedelta(seconds=5)
    await report(SOC, "100")
    assert tracker.last_full == now
    await async_write_stores(hass)

    _, restored = await setup(make_hass, "98", power_source=POWER, invert_power=invert)
    hours, kwh = minutes / 60 * 1.2, minutes / 120 * (15 + end_kw)
    assert restored.top_off_hours(now) == 0
    assert restored.top_off_hours(now + timedelta(days=14)) == pytest.approx(hours)
    assert restored.top_off_hours(now + timedelta(days=1)) < hours
    assert restored.top_off_hours(now + timedelta(days=28)) == pytest.approx(hours)
    assert restored.top_off_kwh(now) == 0
    assert restored.top_off_kwh(now + timedelta(days=14)) == pytest.approx(kwh)
    for changes in (
        {"power_source": "sensor.other_power"},
        {"power_source": POWER, "invert_power": not invert},
        {"power_source": POWER, "invert_power": invert, "capacity": 50},
    ):
        _, changed = await setup(make_hass, "98", **changes)
        assert changed.last_full == now
        assert changed.top_off_hours(now + timedelta(days=14)) == 2
        assert changed.top_off_kwh(now + timedelta(days=14)) is None

    now += timedelta(days=14)
    await report(SOC, "98")
    await report(POWER, charge, watts)
    await report(SOC, "99")
    for step in range(1, minutes // 5 + 21):
        now += timedelta(minutes=5)
        await report(POWER, charge, watts)
        if step == 12:
            # An hour at 15 kW is credited while the battery still reports 99%.
            scale = tracker.soc_scale(now, 100, 0)
            assert scale is not None
            assert scale.to_stored(99) == pytest.approx(100 - kwh + 15)
    # A top-off that outlasts the learned time and energy does not report full early.
    assert tracker.top_off_hours(now) == 0.25
    assert tracker.soc_scale(now, 100, 0) == SocScale(0, (99, 99))
    assert tracker.last_full < now


@pytest.mark.asyncio
async def test_top_off_falls_back_to_linear_only_without_history(
    make_hass, monkeypatch
):
    now = datetime(2026, 11, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    _, tracker = await setup(make_hass, "98", power_source=POWER)
    assert tracker.top_off_hours(now) == 2  # Unknown age.

    _, tracker = await setup(make_hass, "100", power_source=POWER)
    # Like a learned estimate, it stops growing beyond the ages it covers.
    for days, hours in [(0, 0), (7, 1), (14, 2), (28, 4), (60, 4), (180, 4)]:
        assert tracker.top_off_hours(now + timedelta(days=days)) == hours
    assert tracker.top_off_kwh(now + timedelta(days=14)) is None
    _, unmeasured = await setup(make_hass, "100")
    assert unmeasured.top_off_hours(now + timedelta(days=14)) is None


@pytest.mark.asyncio
async def test_top_off_uses_observed_curve_and_expires_old_sessions(
    make_hass, monkeypatch
):
    now = datetime(2026, 11, 30, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    hass = make_hass()

    def session(days_ago: int, drift_days: float, hours: float):
        at = now - timedelta(days=days_ago)
        return at.isoformat(), drift_days, hours, 10 * hours

    await entry_store(hass, ENTRY_ID, "full_charge").async_save(
        saved_state(
            last_full=now.isoformat(),
            top_off_sessions=[
                session(731, 60, 11),
                session(400, 28, 3),
                session(380, 28, 3),
                session(360, 28, 7),
                *[session(14 * i, 14, 2.5) for i in range(18, 0, -1)],
                session(0, 7, 0.5),
            ],
        )
    )
    _, tracker = await setup(make_hass, "98", power_source=POWER)
    # Beyond the oldest observed age, the last typical top-off is held.
    for days, hours in [(7, 0.5), (14, 2.5), (21, 2.75), (28, 3), (60, 3)]:
        at = now + timedelta(days=days)
        assert tracker.top_off_hours(at) == pytest.approx(1.2 * hours)
        assert tracker.top_off_kwh(at) == pytest.approx(10 * hours)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interrupt", ["idle", "discharge", "gap", "unavailable", "restart"]
)
async def test_top_off_does_not_learn_from_interrupted_charge(
    make_hass, monkeypatch, interrupt
):
    now = datetime(2026, 11, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    hass, tracker = await setup(make_hass, "98", power_source=POWER)

    async def report(entity, value, attributes=None):
        attrs = PCT if attributes is None and entity == SOC else attributes
        hass.states.async_set(entity, value, attrs, timestamp=now.timestamp())
        await hass.async_block_till_done()

    await report(POWER, "12", KW)
    await report(SOC, "99")
    now += timedelta(minutes=4)
    if interrupt == "gap":
        now += timedelta(minutes=6)
    elif interrupt == "restart":
        hass, tracker = await setup(make_hass, "99", power_source=POWER)
    else:
        value = {"idle": "0", "discharge": "-1", "unavailable": "unavailable"}[
            interrupt
        ]
        await report(POWER, value, KW)
        now += timedelta(minutes=1)
    await report(POWER, "12", KW)
    now += timedelta(minutes=4)
    await report(SOC, "100")
    assert tracker.last_full == now
    assert tracker.top_off_hours(now + timedelta(days=14)) == 2
    assert tracker.top_off_kwh(now + timedelta(days=14)) is None


@pytest.mark.asyncio
async def test_low_cell_floor_survives_outage_and_only_clears_after_full(
    make_hass: Callable[[], HomeAssistant],
) -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    hass, tracker = await setup(make_hass, "24", "3200")
    assert tracker.low_cell_floor == 0
    assert tracker.soc_scale(now, 100, 10) == SocScale()

    async def voltage(value: str, unit: str = "mV") -> None:
        await _set_reading(hass, CELL, value, unit)

    async def soc(value: str) -> None:
        await _set_reading(hass, SOC, value, "%")

    await voltage("2950")
    assert tracker.cell_low is True and tracker.low_cell_floor == 24
    assert tracker.soc_scale(now, 100, 10) == SocScale(24)
    await soc("26")
    for value, unit in (("unavailable", "mV"), ("2940", "A"), ("0", "mV")):
        await voltage(value, unit)
        assert tracker.cell_low is None and not tracker.floor_ready
        assert tracker.low_cell_floor == 24
        assert tracker.soc_scale(now, 100, 10) is None
    await async_write_stores(hass)

    hass, tracker = await setup(make_hass, "26", "2940")
    assert tracker.cell_low is True and tracker.low_cell_floor == 24
    await voltage("3.1", "V")
    await soc("23")
    await voltage("2940")
    assert tracker.low_cell_floor == 24
    await voltage("3100")
    await soc("28")
    await voltage("2940")
    assert tracker.low_cell_floor == tracker.reported_empty == 28
    await soc("100")
    await voltage("3100")
    assert tracker.low_cell_floor == 28
    await soc("99.9")
    await soc("100")
    assert tracker.low_cell_floor == 0
    await async_write_stores(hass)
    _, restored = await setup(make_hass, "100", "3100")
    assert restored.low_cell_floor == 0


@pytest.mark.asyncio
async def test_invalid_stored_floor_discards_history_and_uses_live_trip(
    make_hass: Callable[[], HomeAssistant], caplog: pytest.LogCaptureFixture
) -> None:
    hass = make_hass()
    await entry_store(hass, ENTRY_ID, "full_charge").async_save(
        saved_state(
            last_full="2026-12-02T00:00:00+00:00",
            at_full=True,
            low_cell_floor=101,
            cell_trip_captured=True,
        )
    )

    _, tracker = await setup(make_hass, "24", "2900")

    assert "Could not restore battery full-charge history" in caplog.text
    assert tracker.last_full is None
    assert tracker.cell_low is True and tracker.low_cell_floor == 24


@pytest.mark.asyncio
async def test_top_off_interpolates_between_typical_ages_from_zero(
    make_hass: Callable[[], HomeAssistant], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    hass, tracker = await setup(make_hass, "98.8", power_source=POWER)

    async def report(entity: str, value: str, attributes: dict[str, str] | None = None):
        attrs = PCT if attributes is None and entity == SOC else attributes
        hass.states.async_set(entity, value, attrs, timestamp=now.timestamp())
        await hass.async_block_till_done()

    # The first uninterrupted top-off, crossing 98.8% to 99.1%, counts as two weeks.
    await report(POWER, "15", KW)
    await report(SOC, "99.1")
    for _ in range(24):
        now += timedelta(minutes=5)
        await report(POWER, "15", KW)
    await report(SOC, "100")
    assert tracker.last_full == now
    assert tracker.top_off_kwh(now) == 0.0

    # Five minutes after the full charge, almost none of the 30 kWh is missing again.
    assert tracker.top_off_kwh(now + timedelta(minutes=5)) == pytest.approx(
        30 * (5 / (14 * 24 * 60))
    )
    assert tracker.top_off_kwh(now + timedelta(days=7)) == pytest.approx(15.0)
    assert tracker.top_off_kwh(now + timedelta(days=20)) == pytest.approx(30.0)

    # A 5 kWh top-off after one week bends the curve through that point.
    now += timedelta(days=7)
    await report(SOC, "98")
    await report(POWER, "10", KW)
    await report(SOC, "99")
    for _ in range(6):
        now += timedelta(minutes=5)
        await report(POWER, "10", KW)
    await report(SOC, "100")
    for days, kwh in ((3.5, 2.5), (7, 5), (10.5, 17.5), (14, 30), (20, 30)):
        assert tracker.top_off_kwh(now + timedelta(days=days)) == pytest.approx(kwh)


@pytest.mark.asyncio
async def test_top_off_progress_survives_gaps_restart_and_discharge(
    make_hass: Callable[[], HomeAssistant], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    await entry_store(make_hass(), ENTRY_ID, "full_charge").async_save(
        saved_state(
            last_full=(now - timedelta(days=14)).isoformat(),
            top_off_sessions=[(now.isoformat(), 14, 2, 30)],
        )
    )
    hass, tracker = await setup(make_hass, "98", power_source=POWER)

    async def report(entity: str, value: str, attributes: dict[str, str] | None = None):
        attrs = PCT if attributes is None and entity == SOC else attributes
        hass.states.async_set(entity, value, attrs, timestamp=now.timestamp())
        await hass.async_block_till_done()

    def stored(reported: float, source: FullChargeTracker = tracker) -> float:
        scale = source.soc_scale(now, 100, 0)
        assert scale is not None
        return scale.to_stored(reported)

    assert tracker.top_off_kwh(now) == pytest.approx(30)
    assert stored(99) == pytest.approx(70)
    # The learned energy needs the capacity that turns it into a share of the battery.
    assert tracker.soc_scale(now, None, 0) is None

    # Power that starts after the battery reports 99% still counts as progress.
    await report(SOC, "99")
    now += timedelta(seconds=10)
    await report(POWER, "15", KW)
    for _ in range(12):
        now += timedelta(minutes=5)
        await report(POWER, "15", KW)
    assert stored(99) == pytest.approx(85)
    # A reading that creeps up before it stalls does not mean more was stored.
    await report(SOC, "99.9")
    assert stored(99.9) == pytest.approx(85)
    for _ in range(4):
        now += timedelta(minutes=5)
        await report(POWER, "15", KW)
    assert stored(99.9) == pytest.approx(90)

    # Neither a power nor an SOC dropout forgets the measured 20 kWh.
    await report(POWER, "unavailable")
    await report(SOC, "unavailable")
    await report(SOC, "99")
    assert stored(99) == pytest.approx(90)
    await async_write_stores(hass)
    # Nor does a restart, even one that the SOC sensor is not ready for.
    for initial in ("99", "unavailable"):
        later, restarted = await setup(make_hass, initial, power_source=POWER)
        later.states.async_set(SOC, "99", PCT, timestamp=now.timestamp())
        await later.async_block_till_done()
        assert stored(99, restarted) == pytest.approx(90)

    # Discharging below 99% keeps the credit until the next confirmed full charge.
    now += timedelta(minutes=2)
    await report(SOC, "98")
    assert tracker.top_off_kwh(now) == pytest.approx(10)
    assert stored(99) == pytest.approx(90)
    await async_write_stores(hass)
    _, restarted = await setup(make_hass, "98", power_source=POWER)
    assert restarted.top_off_kwh(now) == pytest.approx(10)
    await report(SOC, "100")
    assert tracker.top_off_kwh(now + timedelta(days=14)) == pytest.approx(30)


@pytest.mark.asyncio
async def test_early_full_charge_credit_learns_scheduled_costs(
    make_hass: Callable[[], HomeAssistant], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 6, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    # Restore saved state without learned full-charge costs.
    await entry_store(make_hass(), ENTRY_ID, "full_charge").async_save(
        saved_state(last_full=(now - timedelta(days=3)).isoformat())
    )
    hass, tracker = await setup(make_hass, "60")
    assert tracker.last_full == now - timedelta(days=3)
    # Too soon after a full charge, or without scheduled full charges.
    assert tracker.plan_inputs(now, 14) == (None, None, False)
    assert tracker.plan_inputs(now + timedelta(days=4), 0).credit is None
    # Without a measured cost, only a free early full charge is worth taking,
    # and nothing is scheduled, so there is no cost to measure.
    assert tracker.plan_inputs(now + timedelta(days=4), 14) == (None, 0, False)

    now += timedelta(days=11)
    deadline = now + timedelta(days=1)
    assert tracker.plan_inputs(now, 14) == (deadline, None, True)
    assert plan(tracker, now, eur=1.6) == deadline
    # Later plans for the same deadline change nothing.
    assert tracker.plan_inputs(now, 14) == (deadline, None, False)
    plan(tracker, now, eur=9.0)
    now += timedelta(hours=1)
    await _set_reading(hass, SOC, "100", "%", at=now)
    assert tracker.last_full == now
    # While still at 100%, no early full charge is sought.
    assert tracker.plan_inputs(now + timedelta(days=7), 14).credit is None
    assert tracker.plan_inputs(now + timedelta(days=20), 14).credit is None
    await _set_reading(hass, SOC, "90", "%", at=now + timedelta(minutes=5))
    goals = tracker.plan_inputs(now + timedelta(days=7), 14)
    assert goals.credit == pytest.approx(0.8)
    await async_write_stores(hass)

    _, restarted = await setup(make_hass, "60")
    goals = restarted.plan_inputs(now + timedelta(days=7), 14)
    assert goals.credit == pytest.approx(0.8)
    # The median of recent costs ignores a single unusual full charge.
    for days, eur in ((14, 2.0), (28, 40.0), (42, None)):
        restarted.last_full = full = now + timedelta(days=days - 14)
        assert plan(restarted, full) is None
        if eur is not None:
            assert plan(restarted, full + timedelta(14), eur=eur) is not None
    goals = restarted.plan_inputs(now + timedelta(days=35), 14)
    assert goals.credit == pytest.approx(1.0)
    # Once a full charge is due, an early one is no longer sought.
    assert restarted.plan_inputs(now + timedelta(days=42), 14).credit is None


@pytest.mark.asyncio
async def test_minor_timestamp_skew_keeps_fresh_power_valid(
    make_hass: Callable[[], HomeAssistant], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 6, 12, 0, 10, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    hass, tracker = await setup(make_hass, "80", power_source=POWER)
    await _set_reading(hass, POWER, "2.5", "kW", at=now)
    assert tracker._fresh_power(now - timedelta(seconds=3)) == 2.5
    assert tracker._fresh_power(now - timedelta(seconds=6)) is None
    # An out-of-order older power report is ignored.
    await _set_reading(hass, POWER, "9.0", "kW", at=now - timedelta(seconds=2))
    assert tracker._fresh_power(now) == 2.5


@pytest.mark.asyncio
async def test_storage_validation_callbacks_cost_cap_trip_recovery_and_discharge_reset(
    make_hass: Callable[[], HomeAssistant],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = datetime(2026, 12, 6, 12, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)

    # Corrupted stored booleans and non-positive/negative top-off numbers are rejected.
    store = entry_store(make_hass(), ENTRY_ID, "full_charge")
    for bad in (
        {"at_full": "yes"},
        {"cell_trip_captured": 1},
        {"top_off_sessions": [[now.isoformat(), -1, 1, 1]]},
        {"top_off_sessions": [[now.isoformat(), 0, 1, 1]]},
        {"top_off_sessions": [[now.isoformat(), 1, 0, 1]]},
        {"top_off_sessions": [[now.isoformat(), 1, 1, -1]]},
        {"partial_top_off_kwh": -0.5},
    ):
        caplog.clear()
        await store.async_save(saved_state(last_full=now.isoformat(), **bad))
        _, tracker = await setup(make_hass, "80", power_source=POWER)
        assert "Could not restore battery full-charge history" in caplog.text
        assert tracker.last_full is None

    # on_power and on_input fire on sensor reports, and discharging at 99% resets session.hours.
    hass = make_hass()
    power_events: list[float | None] = []
    input_events: list[str] = []
    hass.states.async_set(SOC, "99", PCT, timestamp=now.timestamp())
    hass.states.async_set(POWER, "5", KW, timestamp=now.timestamp())
    hass.states.async_set(
        CELL, "3200", {"unit_of_measurement": "mV"}, timestamp=now.timestamp()
    )
    tracker = FullChargeTracker(
        hass,
        config_entry(
            {
                "soc": SOC,
                "battery_power": POWER,
                "min_cell_voltage": CELL,
                "low_cell_voltage": 2.95,
                "capacity": 100,
            },
            entry_id=ENTRY_ID,
        ),
        on_power=lambda _at, kw, _prev: power_events.append(kw),
        on_input=input_events.append,
    )
    await tracker.async_setup()
    assert power_events == [5.0]
    now += timedelta(minutes=4)
    await _set_reading(hass, POWER, "5", "kW", at=now)
    assert tracker._top_off is not None and tracker._top_off.hours > 0
    now += timedelta(minutes=4)
    await _set_reading(hass, POWER, "-2", "kW", at=now)
    assert tracker._top_off is not None and tracker._top_off.hours == 0.0
    assert POWER in input_events

    # Low-cell trip while SOC is unavailable waits until SOC recovers to capture floor.
    await _set_reading(hass, SOC, "unavailable", "%", at=now)
    await _set_reading(hass, CELL, "2900", "mV", at=now)
    assert tracker.cell_low is True and not tracker.floor_ready
    await _set_reading(hass, SOC, "32", "%", at=now)
    assert tracker.floor_ready and tracker.low_cell_floor == 32
    assert CELL in input_events and SOC in input_events

    # Cost history is capped at the 5 most recent deadlines.
    await _set_reading(hass, CELL, "3300", "mV", at=now)
    # Out-of-order older min_cell_voltage report must not flip cell_low or latch a floor.
    await _set_reading(hass, CELL, "2800", "mV", at=now - timedelta(seconds=5))
    assert tracker.cell_low is False and tracker.low_cell_floor == 32

    for idx in range(7):
        full = now + timedelta(days=14 * idx)
        tracker.last_full = full
        tracker._deadline = None
        plan(tracker, full + timedelta(days=14), 14, eur=float(idx + 1))
    assert len(tracker._full_charge_costs) == 5
    assert [eur for _, eur in tracker._full_charge_costs] == [3.0, 4.0, 5.0, 6.0, 7.0]

    # Disabling scheduled full charges clears a previously latched deadline on commit.
    assert plan(tracker, now + timedelta(days=100), 14, eur=1.0) is not None
    assert tracker._deadline is not None
    assert plan(tracker, now + timedelta(days=100), 0) is None
    assert tracker._deadline is None

    # Power dropping to 0 kW at 99% and staying idle > 1 min before 100% does not learn top-off.
    pause_hass, pause_tracker = await setup(make_hass, "80", power_source=POWER)
    t0 = now + timedelta(days=1)
    pause_tracker.last_full = t0 - timedelta(days=7)
    await _set_reading(pause_hass, POWER, "5", "kW", at=t0)
    await _set_reading(pause_hass, SOC, "99", "%", at=t0)
    await _set_reading(pause_hass, POWER, "5", "kW", at=t0 + timedelta(minutes=3))
    await _set_reading(pause_hass, POWER, "5", "kW", at=t0 + timedelta(minutes=6))
    await _set_reading(pause_hass, POWER, "0", "kW", at=t0 + timedelta(minutes=7))
    assert pause_tracker._top_off is not None and pause_tracker._top_off.continuous
    await _set_reading(pause_hass, SOC, "100", "%", at=t0 + timedelta(minutes=9))
    assert not pause_tracker._top_off_history

    # A top-off finishing with zero elapsed days (e.g. clock rollback) is not recorded,
    # and _estimate_top_off skips non-increasing day points without dividing by zero.
    t1 = t0 + timedelta(hours=1)
    pause_tracker.last_full = t1 + timedelta(hours=2)
    await _set_reading(pause_hass, SOC, "98", "%", at=t1)
    await _set_reading(pause_hass, POWER, "5", "kW", at=t1)
    await _set_reading(pause_hass, SOC, "99", "%", at=t1)
    await _set_reading(pause_hass, POWER, "5", "kW", at=t1 + timedelta(minutes=4))
    await _set_reading(pause_hass, POWER, "5", "kW", at=t1 + timedelta(minutes=8))
    await _set_reading(pause_hass, SOC, "100", "%", at=t1 + timedelta(minutes=8))
    assert not pause_tracker._top_off_history
    pause_tracker.last_full = t1
    pause_tracker._top_off_history.extend([(t1, 0.0, 1.0, 5.0), (t1, 7.0, 2.0, 10.0)])
    assert pause_tracker.top_off_hours(t1 + timedelta(days=7)) == pytest.approx(2.4)
