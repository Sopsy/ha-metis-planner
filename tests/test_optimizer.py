"""Exercise the dispatch model against small schedules with known optima."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from random import Random

import highspy
import numpy as np
import pytest

from custom_components.metis_planner import optimizer
from custom_components.metis_planner.optimizer import (
    Battery,
    Dispatch,
    NoPlanError,
    Plan,
    Slot,
    SocScale,
    optimize,
    planned_flow,
)

START = datetime(2026, 12, 5, tzinfo=UTC)
BATTERY = Battery(10, 0, 0, 0, 5, 5, 5, 5, 5, 1, 1, 0)


def slot(
    index: int,
    buy: float,
    sell: float,
    load: float = 0,
    pv: float = 0,
    *,
    minutes: int = 60,
) -> Slot:
    start = START + timedelta(minutes=index * minutes)
    return Slot(
        start,
        start + timedelta(minutes=minutes),
        buy,
        sell,
        load,
        pv,
    )


@pytest.mark.parametrize(("buy", "sell_price"), [(0.06, 0.02), (-0.1, -0.14)])
def test_chooses_best_export_and_saves_energy_for_more_expensive_load(buy, sell_price):
    plan = optimize(
        (slot(0, buy, sell_price), slot(1, 0.3, 0.21), slot(2, 0.5, 0.40, 2)), BATTERY
    )
    charge, early, sell = plan.steps
    assert charge.strategy == "import"
    assert charge.grid_charge_kw == pytest.approx(5)
    assert charge.grid_export_kw == 0
    assert early.grid_export_kw == 0
    assert sell.strategy == "export"
    assert sell.grid_export_kw == pytest.approx(3)
    assert sell.discharge_kw == pytest.approx(5)
    assert charge.end_soc == pytest.approx(50)


def test_wear_and_round_trip_loss_make_small_spread_unprofitable():
    battery = replace(
        BATTERY, charge_efficiency=0.9, discharge_efficiency=0.9, wear=0.02
    )
    plan = optimize((slot(0, 0.10, 0.06), slot(1, 0.22, 0.14)), battery)
    assert all(step.strategy == "passthrough" for step in plan.steps)


@pytest.mark.parametrize(
    ("sell_price", "expected_export"), [(-0.5, 4.56), (0, 4.56), (-1.2, 0)]
)
def test_export_to_make_room_for_paid_charging_only_when_worthwhile(
    sell_price, expected_export
):
    plan = optimize(
        (slot(0, -1, -1.1), slot(1, 0.04, sell_price), slot(2, -1, -1.1)),
        replace(
            BATTERY,
            capacity=4.8,
            charge_efficiency=0.96,
            discharge_efficiency=0.95,
            wear=0.01,
        ),
    )
    first_charge, sale, next_charge = plan.steps
    assert first_charge.grid_export_kw == next_charge.grid_export_kw == 0
    assert sale.grid_import_kw == 0
    assert sale.battery_export_kw == pytest.approx(expected_export)
    assert first_charge.grid_charge_kw + next_charge.grid_charge_kw == pytest.approx(
        10 if expected_export else 5
    )
    assert next_charge.end_soc == pytest.approx(100)
    assert sale.strategy == ("export" if expected_export else "passthrough")


@pytest.mark.parametrize("buy", [0.3, -0.5])
def test_can_import_to_serve_load_while_clipping_pv_at_inverter_limit(buy):
    plan = optimize(
        (slot(0, buy, buy - 0.1, load=6, pv=6),),
        replace(BATTERY, initial_soc=100, terminal_soc=100),
    )
    (step,) = plan.steps
    assert step.curtailed_pv_kw == pytest.approx(1)
    assert step.grid_import_kw == pytest.approx(1)


def test_pv_forecast_reduces_grid_charge_and_respects_end_reserve():
    plan = optimize(
        (slot(0, 0.10, 0.05), slot(1, 0.2, 0.05, 1, 4)),
        replace(BATTERY, terminal_soc=40),
    )
    assert plan.steps[0].grid_charge_kw == pytest.approx(1)
    assert plan.steps[1].charge_kw == pytest.approx(3)
    assert plan.steps[-1].end_soc == pytest.approx(40)


def test_below_reserve_can_only_discharge_after_recovery():
    plan = optimize(
        (slot(0, 1, 1), slot(1, -0.1, -0.2), slot(2, 1, 0.9)),
        replace(BATTERY, initial_soc=10, minimum_soc=30, terminal_soc=30),
    )
    assert plan.steps[0].discharge_kw == 0
    assert plan.steps[1].end_soc == pytest.approx(60)
    assert plan.steps[2].end_soc == pytest.approx(30)


@pytest.mark.parametrize(("initial", "end"), [(22, 22), (24, 24), (30, 24)])
def test_final_slot_respects_a_discharge_floor_above_the_end_reserve(initial, end):
    plan = optimize(
        (slot(0, 0.5, 0.2, load=1),),
        replace(BATTERY, initial_soc=initial, minimum_soc=24, terminal_soc=20),
    )
    assert plan.terminal_target_soc == 20
    assert plan.steps[0].end_soc == pytest.approx(end)
    assert plan.steps[0].grid_charge_kw == 0
    assert plan.steps[0].discharge_kw == pytest.approx((initial - end) / 10)
    assert plan.steps[0].strategy == ("forbid" if initial > end else "passthrough")


@pytest.mark.parametrize(
    ("reserve", "reported_target", "discharge"), [(10, 55, 70), (50, 75, 30)]
)
def test_low_cell_calibration_preserves_capacity_and_reports_targets(
    reserve, reported_target, discharge
):
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=90,
        minimum_soc=10,
        terminal_soc=reserve,
        inverter_kw=100,
        export_kw=100,
        soc_scale=SocScale(50),
    )
    plan = optimize((slot(0, 1, 0.99),), battery)
    assert plan.initial_soc == 90
    assert plan.minimum_soc == 55
    assert plan.terminal_target_soc == reported_target
    (step,) = plan.steps
    assert step.end_soc == pytest.approx(reported_target)
    assert step.discharge_kw == pytest.approx(discharge)


@pytest.mark.parametrize(("empty", "reported"), [(50, 49), (50, 54), (100, 100)])
def test_low_cell_calibration_blocks_discharge_below_corrected_floor(empty, reported):
    battery = replace(
        BATTERY, initial_soc=reported, minimum_soc=10, soc_scale=SocScale(empty)
    )
    plan = optimize((slot(0, 1, 0.95, load=1),), battery)
    assert plan.steps[0].discharge_kw == 0
    assert plan.minimum_soc == (55 if empty == 50 else 100)


def test_maintenance_target_uses_best_reachable_soc_and_tapers():
    battery = replace(
        BATTERY,
        initial_soc=90,
        absorption_kw=0.5,
        maintenance_deadline=slot(1, 0.1, 0.08).end,
    )
    plan = optimize((slot(0, 0.5, 0.2),), battery)
    assert plan.steps[0].charge_kw == pytest.approx(5 / 5.5, abs=2e-6)
    assert 90 < plan.steps[0].end_soc < 100
    assert plan.terminal_target_soc == battery.terminal_soc
    assert optimize((slot(0, 0.5, 0.2), slot(1, 0.1, 0.08)), battery).steps[
        1
    ].end_soc == pytest.approx(100)


@pytest.mark.parametrize("absorption_kw", [5, 4])
def test_maintenance_top_off_charges_across_multiple_slots_before_deadline(
    absorption_kw,
):
    slots = tuple(slot(i, 0.2 if i < 8 else 0.01, 0, minutes=15) for i in range(9))
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=99,
        terminal_soc=50,
        absorption_kw=absorption_kw,
        maintenance_deadline=slots[7].end,
        top_off_hours=1.5,
    )
    plan = optimize(slots, battery)
    assert plan.top_off_hours == 1.5
    charging = [step for step in plan.steps[:8] if step.grid_charge_kw > 1e-6]
    assert len(charging) >= 6
    assert 99 < charging[0].end_soc < 100  # A whole-percent controller requests 100%.
    assert plan.steps[7].end_soc == pytest.approx(100)
    assert plan.steps[8].charge_kw == 0
    # Only the missing 1 kWh is charged, spread evenly over the estimated duration.
    assert [step.charge_kw for step in charging] == pytest.approx([1 / 1.5] * 6)
    ordinary = replace(battery, maintenance_deadline=None)
    assert optimize(slots, ordinary) == optimize(
        slots, replace(ordinary, top_off_hours=None)
    )


def test_maintenance_top_off_starts_at_reported_99_with_calibration():
    current = slot(0, 0.5, 0.2, minutes=15)
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=99,
        maintenance_deadline=current.end,
        top_off_hours=2,
        soc_scale=SocScale(50),
    )
    (step,) = optimize((current,), battery).steps
    assert step.grid_charge_kw == pytest.approx(1)  # 2 kWh over two hours.
    assert step.end_soc == pytest.approx(99.125)


def test_low_start_reserves_the_whole_top_off_and_reports_stored_energy():
    slots = tuple(
        slot(i, 0.3 if i < 16 else 0.1, 0, load=1, minutes=15) for i in range(32)
    )
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=20,
        minimum_soc=10,
        terminal_soc=20,
        inverter_kw=20,
        charge_kw=20,
        absorption_kw=20,
        import_kw=25,
        charge_efficiency=0.95,
        discharge_efficiency=0.96,
        maintenance_deadline=slots[-1].end,
        top_off_hours=2,
    )
    plan = optimize(slots, battery)
    soc = [step.end_soc for step in plan.steps]
    at_top = next(i for i, value in enumerate(soc) if value >= 99 - 1e-6)
    full = next(i for i, value in enumerate(soc) if value >= 100 - 1e-6)
    assert full - at_top == 7  # Two hours, starting in the slot that reaches 99%.
    stored = battery.initial_soc
    for step in plan.steps:
        stored += (step.charge_kw * 0.95 - step.discharge_kw / 0.96) * step.slot.hours
        assert step.end_soc == pytest.approx(stored)


def test_top_off_finishes_before_an_expensive_deadline_peak():
    slots = tuple(slot(i, 0.1 if i < 3 else 0.5, 0, load=2) for i in range(5))
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=99,
        minimum_soc=10,
        terminal_soc=10,
        import_kw=10,
        maintenance_deadline=slots[-1].end,
        top_off_hours=2,
    )
    plan = optimize(slots, battery)
    assert max(step.end_soc for step in plan.steps[:3]) == pytest.approx(100)
    peak = plan.steps[3:]
    assert [step.discharge_kw for step in peak] == pytest.approx([2, 2])
    assert [step.grid_import_kw for step in peak] == pytest.approx([0, 0], abs=1e-6)


def test_discharge_restarts_the_top_off():
    quiet = tuple(slot(i, 0.2, 0, minutes=15) for i in range(13))
    battery = replace(BATTERY, capacity=100, initial_soc=99, top_off_hours=2)
    plan = optimize(quiet, replace(battery, maintenance_deadline=quiet[7].end))
    assert plan.steps[7].end_soc == pytest.approx(100)

    # Serving 6 kW through the 5 kW grid limit forces a discharge in the fourth slot,
    # so the two hours restart and finish one slot after the deadline.
    spike = tuple(replace(s, load_kw=6) if i == 3 else s for i, s in enumerate(quiet))
    plan = optimize(spike, replace(battery, maintenance_deadline=spike[10].end))
    assert plan.steps[3].discharge_kw >= 1 - 1e-6
    assert plan.steps[10].end_soc == pytest.approx(99.875)
    assert plan.steps[11].end_soc == pytest.approx(100)


def test_learned_top_off_calibrates_ordinary_and_maintenance_plans():
    scale = SocScale(50).with_top_off(100, 30)
    assert scale == SocScale(50, (99, 70))
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=99,
        minimum_soc=10,
        terminal_soc=10,
        inverter_kw=100,
        export_kw=100,
        charge_kw=15,
        absorption_kw=15,
        import_kw=15,
        soc_scale=scale,
        top_off_hours=3,  # Only a maintenance charge allows for the top-off duration.
    )
    sell = (slot(0, 1, 0.99),)
    plan = optimize(sell, battery)
    assert plan.top_off_hours is None
    assert plan.steps[0].discharge_kw == pytest.approx(60)
    assert plan.steps[0].end_soc == pytest.approx(57)
    assert plan.minimum_soc == pytest.approx(57)
    assert plan.terminal_target_soc == pytest.approx(57)
    assert optimize(sell, replace(battery, initial_soc=100)).steps[
        0
    ].discharge_kw == pytest.approx(90)

    # The missing 30 kWh already take the two hours that the learned duration allows.
    refill = (slot(0, 0.5, 0), slot(1, 0.5, 0))
    for hours in (None, 2):
        plan = optimize(
            refill,
            replace(battery, top_off_hours=hours, maintenance_deadline=refill[-1].end),
        )
        assert plan.top_off_hours == hours
        assert [step.charge_kw for step in plan.steps] == pytest.approx([15, 15])
        assert [step.end_soc for step in plan.steps] == pytest.approx([99.5, 100])


def test_soc_anchors_stay_between_the_reserve_and_full():
    # A low-cell floor at or above 99% leaves no range for a top-off anchor.
    for empty in (99, 100):
        assert SocScale(empty).with_top_off(100, 30) == SocScale(empty)
    # An implausible deficit still leaves the reserve reachable below a reported 99%.
    for kwh in (95, 100, 110):
        scale = SocScale().with_top_off(100, kwh, min_stored=10)
        assert scale == SocScale(0, (99, 15))
        assert scale.discharge_floor(10) == pytest.approx(66)
    # A learned deficit never raises the stored energy above the nominal reading.
    assert SocScale(50).with_top_off(100, 0.5) == SocScale(50, (99, 98))
    assert SocScale().with_anchor(82, 99.9, 10) == SocScale(0, (82, 99.5))
    assert SocScale().with_anchor(99, 3, 10) == SocScale(0, (99, 15))


def test_leftover_value_keeps_solar_but_does_not_buy_extra_grid_energy():
    plan = optimize(
        (slot(0, 0.16, 0.05, pv=2), slot(1, 0.17, 0.06)),
        replace(BATTERY, charge_efficiency=0.96, discharge_efficiency=0.95, wear=0.01),
    )
    solar, later = plan.steps
    assert solar.charge_kw == pytest.approx(2)
    assert solar.grid_export_kw == 0
    assert solar.grid_import_kw == later.grid_import_kw == 0
    assert later.end_soc == pytest.approx(19.2)


@pytest.mark.parametrize(("sell", "export"), [(0.195, 0), (0.197, 5)])
def test_leftover_value_discounts_the_cheapest_import_price(sell: float, export: int):
    plan = optimize(
        (slot(0, 0.20, 0), slot(1, 0.40, sell)), replace(BATTERY, initial_soc=50)
    )
    assert plan.steps[-1].battery_export_kw == pytest.approx(export)


def test_overdue_full_charge_takes_priority_and_keeps_best_reachable_reserve():
    plan = optimize(
        (slot(0, 0.5, 0.2), slot(1, 0.1, 0.05)),
        replace(
            BATTERY,
            maintenance_deadline=START,
            terminal_soc=80,
            charge_kw=3,
            absorption_kw=3,
        ),
    )
    assert [step.end_soc for step in plan.steps] == pytest.approx([30, 60])


def test_empty_horizon_reports_missing_current_price_interval() -> None:
    with pytest.raises(NoPlanError, match="No current price interval"):
        optimize((), BATTERY)


def test_solver_limit_does_not_return_a_partial_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def time_limit(self: highspy.Highs) -> highspy.HighsModelStatus:
        return highspy.HighsModelStatus.kTimeLimit

    monkeypatch.setattr(highspy.Highs, "getModelStatus", time_limit)
    with pytest.raises(NoPlanError, match="Time limit"):
        optimize((slot(0, 0.1, 0.05),), BATTERY)


# Paid imports make the relaxation charge and discharge at once, so the MILP runs.
PAID = (
    slot(0, -0.4, -0.5, load=1, minutes=15),
    slot(1, -0.4, -0.5, load=1, minutes=15),
    slot(2, 0.2, 0.1, load=1, minutes=15),
)
LOSSY = replace(
    BATTERY, initial_soc=100, charge_efficiency=0.9, discharge_efficiency=0.9, wear=0.01
)


def stop_milp_early(monkeypatch: pytest.MonkeyPatch, extra: float) -> list[bool]:
    """Report MILP solves as cut off with a schedule `extra` EUR above the found one."""
    status, info = highspy.Highs.getModelStatus, highspy.Highs.getInfo
    stopped = []

    def time_limit(self: highspy.Highs) -> highspy.HighsModelStatus:
        if self.getOptionValue("solve_relaxation")[1]:
            return status(self)
        stopped.append(True)
        return highspy.HighsModelStatus.kTimeLimit

    def worse(self: highspy.Highs) -> highspy.HighsInfo:
        result = info(self)
        if not self.getOptionValue("solve_relaxation")[1]:
            result.objective_function_value += extra
        return result

    monkeypatch.setattr(highspy.Highs, "getModelStatus", time_limit)
    monkeypatch.setattr(highspy.Highs, "getInfo", worse)
    return stopped


@pytest.mark.parametrize("extra", [0, 0.9])
def test_solver_limit_keeps_a_whole_schedule_within_one_euro_of_the_best(
    monkeypatch: pytest.MonkeyPatch, extra: float
) -> None:
    stopped = stop_milp_early(monkeypatch, extra)
    plan = optimize(PAID, LOSSY)
    assert stopped
    assert all(min(step.charge_kw, step.discharge_kw) < 1e-6 for step in plan.steps)
    assert plan.steps[1].end_soc == pytest.approx(100)
    assert plan.steps[2].battery_export_kw == pytest.approx(4)


def test_solver_limit_rejects_a_schedule_over_one_euro_from_the_best(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop_milp_early(monkeypatch, 1.1)
    with pytest.raises(NoPlanError, match=r"Time limit reached .* 1\.1\d EUR"):
        optimize(PAID, LOSSY)


def test_cut_off_solves_never_price_a_full_charge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    battery = replace(LOSSY, maintenance_deadline=PAID[-1].end)
    assert optimize(PAID, battery).full_charge_cost == pytest.approx(0)
    stopped = stop_milp_early(monkeypatch, 0.5)
    plan = optimize(PAID, battery)
    assert stopped
    assert plan.full_charge_cost is None


def test_cut_off_solves_never_take_an_early_full_charge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    battery = replace(LOSSY, full_charge_credit=1.0)
    assert optimize(PAID, battery).early_full_charge
    stopped = stop_milp_early(monkeypatch, 0.5)
    plan = optimize(PAID, battery)
    assert stopped
    assert not plan.early_full_charge
    assert plan.full_charge_cost is None


def full_charge_search(
    due: int, ranks: dict[int, float], results: dict[int, optimizer._Result]
) -> tuple[optimizer._Result | None, bool, list[int]]:
    """Search three hourly finish slots with stubbed relaxations and MILPs."""
    columns = 3 * optimizer._WIDTH
    lower, upper = np.zeros(columns), np.full(columns, BATTERY.capacity)
    searched = []

    def solve(lo, hi, *, relaxed=False, graded=True):
        finish = next(k for k in range(3) if lo[k * optimizer._WIDTH + optimizer._SOC])
        searched.append(finish)
        if relaxed:
            return optimizer._Result("Optimal", ranks[finish], bound=ranks[finish])
        return results[finish]

    result, on_time = optimizer._plan_full_charge(
        BATTERY, (1.0, 1.0, 1.0), 0.0, None, due, lower, upper, solve
    )
    return result, on_time, searched


def test_finish_slots_left_unsearched_count_toward_the_gap() -> None:
    # Full by the end of hour 1 or 2. Hour 2 ranks first, then time runs out.
    result, on_time, _ = full_charge_search(
        2,
        {1: 1.5, 2: 1.0},
        {
            1: optimizer._Result("Time limit reached"),
            2: optimizer._Result("Optimal", 3.0, bound=2.98),
        },
    )
    assert on_time
    assert result is not None
    assert result.fun == 3.0
    assert result.gap == pytest.approx(1.5)
    assert not result.proven


def test_cut_off_full_charge_search_does_not_settle_for_a_late_finish() -> None:
    result, on_time, searched = full_charge_search(
        1, {1: 1.0}, {1: optimizer._Result("Time limit reached")}
    )
    assert not on_time
    assert result is not None
    assert not result.success
    assert result.message == "Time limit reached before a full charge was planned"
    assert 2 not in searched


def test_one_time_budget_covers_every_solve_of_a_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each clock reading advances four seconds.
    clock = iter(range(0, 1000, 4))
    monkeypatch.setattr(optimizer, "monotonic", lambda: next(clock))
    limits = []
    set_option = highspy.Highs.setOptionValue

    def record(self: highspy.Highs, option: str, value: object) -> object:
        if option == "time_limit":
            limits.append(value)
        return set_option(self, option, value)

    monkeypatch.setattr(highspy.Highs, "setOptionValue", record)
    slots = (slot(0, 0.1, 0), slot(1, 0.1, 0))
    optimize(slots, replace(BATTERY, initial_soc=50, full_charge_credit=0.02))
    assert len(limits) > 3
    assert limits[:3] == [6, 2, 0]
    assert not any(limits[3:])


def test_full_market_horizon_stays_within_energy_and_power_limits():
    rng = Random(202612)
    slots = tuple(
        slot(
            i,
            (price := rng.uniform(-0.1, 0.4)) + 0.04,
            price - 0.02,
            load=2,
            minutes=15,
        )
        for i in range(192)
    )
    battery = replace(
        BATTERY,
        initial_soc=75,
        terminal_soc=20,
        minimum_soc=10,
        charge_efficiency=0.96,
        discharge_efficiency=0.95,
    )
    plan = optimize(slots, battery)
    soc = battery.capacity * battery.initial_soc / 100
    for step in plan.steps:
        assert min(step.grid_import_kw, step.grid_export_kw) < 1e-5
        assert min(step.charge_kw, step.discharge_kw) < 1e-5
        assert step.grid_export_kw <= battery.export_kw + 1e-5
        assert step.charge_kw <= battery.charge_kw + 1e-5
        assert (
            step.grid_import_kw
            - step.grid_export_kw
            + step.discharge_kw
            - step.charge_kw
            == pytest.approx(2)
        )
        soc += (
            step.charge_kw * battery.charge_efficiency
            - step.discharge_kw / battery.discharge_efficiency
        ) * step.slot.hours
        assert step.end_soc == pytest.approx(soc / battery.capacity * 100)
        assert battery.minimum_soc - 1e-5 <= step.end_soc <= 100 + 1e-5
    assert plan.steps[-1].end_soc >= battery.terminal_soc - 1e-5


def test_full_charge_on_a_full_market_horizon_is_planned_in_time():
    rng = Random(202612)
    slots = tuple(
        slot(i, (price := rng.uniform(0.1, 0.4)), price - 0.1, load=2, minutes=15)
        for i in range(192)
    )
    battery = replace(
        BATTERY,
        capacity=120,
        initial_soc=60,
        minimum_soc=10,
        terminal_soc=20,
        inverter_kw=15,
        charge_kw=15,
        absorption_kw=14,
        import_kw=20,
        export_kw=10,
        charge_efficiency=0.95,
        discharge_efficiency=0.96,
        wear=0.02,
        maintenance_deadline=slots[95].end,
        top_off_hours=2,
    )
    plan = optimize(slots, battery)
    assert max(step.end_soc for step in plan.steps[:96]) == pytest.approx(100)


@pytest.mark.parametrize(("later", "refill"), [(0.0995, 0), (0.05, 2)])
def test_target_level_is_refilled_early_unless_waiting_saves_more(later, refill):
    slots = (slot(0, 0.1, 0), slot(1, 0.1, 0), slot(2, later, 0))
    plan = optimize(slots, replace(BATTERY, initial_soc=10, terminal_soc=50))
    # Waiting two hours below the target costs 0.002 EUR per kWh.
    charging = [step.grid_charge_kw for step in plan.steps]
    assert charging[refill] == pytest.approx(4)
    assert sum(charging) == pytest.approx(4)
    assert plan.steps[-1].end_soc == pytest.approx(50)


@pytest.mark.parametrize(("before", "soc"), [(0.1, [90, 50, 50]), (0.3, [50, 10, 50])])
def test_target_level_gives_way_to_a_price_spike(before, soc):
    slots = (slot(0, before, 0), slot(1, 0.5, 0, load=4), slot(2, 0.1, 0))
    plan = optimize(slots, replace(BATTERY, initial_soc=50, terminal_soc=50))
    # The spike is served from the battery, refilled before it if that is as cheap.
    assert [step.end_soc for step in plan.steps] == pytest.approx(soc)
    assert plan.steps[1].discharge_kw == pytest.approx(4)


def test_scheduled_full_charge_reports_its_extra_cost():
    slots = tuple(slot(i, 0.2 if i < 8 else 0.01, 0, minutes=15) for i in range(9))
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=99,
        terminal_soc=50,
        maintenance_deadline=slots[7].end,
        top_off_hours=1.5,
    )
    plan = optimize(slots, battery)
    # One kWh at 0.2 EUR, less what it is worth at the end of the plan.
    assert plan.full_charge_cost == pytest.approx(0.2 - 0.98 * 0.01, abs=1e-4)
    assert not plan.early_full_charge
    ordinary = optimize(slots, replace(battery, maintenance_deadline=None))
    assert ordinary.full_charge_cost is None
    # Once the cost is learned, replans skip the solve that measures it.
    learned = optimize(slots, replace(battery, measure_full_charge_cost=False))
    assert learned.full_charge_cost is None
    assert learned.steps == plan.steps


@pytest.mark.parametrize("credit", [None, 0])
def test_sunny_day_finishes_a_free_early_full_charge(credit):
    slots = tuple(
        slot(i, 0.1, 0.05, pv=5) if i < 3 else slot(i, 0.3, 0.05, load=1)
        for i in range(6)
    )
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=90,
        terminal_soc=10,
        inverter_kw=20,
        charge_kw=20,
        absorption_kw=20,
        import_kw=20,
        export_kw=0,
        top_off_hours=2,
        full_charge_credit=credit,
    )
    plan = optimize(slots, battery)
    assert plan.early_full_charge is (credit is not None)
    assert plan.top_off_hours == (2 if credit is not None else None)
    soc = [step.end_soc for step in plan.steps]
    assert soc[2] == pytest.approx(100)
    if credit is not None:
        # The solar top-off takes two hours from 99% without a discharge.
        assert soc[0] <= 99 + 1e-6
        assert soc[1] == pytest.approx(99.5)
        assert plan.full_charge_cost == pytest.approx(0, abs=1e-4)


@pytest.mark.parametrize(("credit", "early"), [(0.1, False), (10, True)])
def test_early_full_charge_waits_when_it_would_miss_a_peak(credit, early):
    peak = tuple(slot(i, 0.5, 0.05, load=2) for i in range(4))
    slots = (*peak, slot(4, 0.1, 0.05))
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=97,
        minimum_soc=10,
        terminal_soc=10,
        charge_kw=5,
        absorption_kw=5,
        import_kw=10,
        top_off_hours=2,
        full_charge_credit=credit,
    )
    plan = optimize(slots, battery)
    assert plan.early_full_charge is early
    if early:
        assert max(step.end_soc for step in plan.steps) == pytest.approx(100)
        assert plan.full_charge_cost > 0.1
    else:
        discharge = [step.discharge_kw for step in plan.steps]
        assert discharge == pytest.approx([2, 2, 2, 2, 0])
        assert plan.full_charge_cost is None


@pytest.mark.parametrize(("credit", "early"), [(0.1, True), (0.01, False)])
def test_started_early_top_off_continues_now_or_not_at_all(credit, early):
    # Finishing the remaining 30 minutes later would be cheaper, but a discharge
    # or a pause in between would restart it.
    slots = tuple(slot(i, 0.2 if i < 4 else 0.1, 0, minutes=15) for i in range(8))
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=99.5,
        top_off_hours=0.5,
        full_charge_credit=credit,
    )
    plan = optimize(slots, battery)
    assert plan.early_full_charge is early
    soc = [step.end_soc for step in plan.steps]
    if early:
        assert soc[:2] == pytest.approx([99.75, 100])
    else:
        assert soc == pytest.approx([99.5] * 8)


def test_planned_flow_counts_battery_mode_slots_and_merges_contiguous_spans() -> None:
    first_start = START + timedelta(minutes=5)
    q1 = START + timedelta(minutes=15)
    q2 = START + timedelta(minutes=30)
    q3 = START + timedelta(minutes=45)
    q4 = START + timedelta(minutes=60)
    q5 = START + timedelta(minutes=75)
    q6 = START + timedelta(minutes=90)
    steps = (
        # Two contiguous import slots (10 min + 15 min), charging 3 kW while house uses 2 kW.
        Dispatch(Slot(first_start, q1, -0.30, -0.40, 2), 5, 0, 3, 0, 0, 40),
        Dispatch(Slot(q1, q2, 0.08, 0.04, 1), 5, 0, 4, 0, 0, 50),
        # Passthrough slot with house grid import and PV-only export: excluded from both.
        Dispatch(Slot(q2, q3, 0.20, 0.15, 1, pv_kw=3), 0, 2, 0, 0, 0, 50),
        # Non-contiguous import slot.
        Dispatch(Slot(q3, q4, 0.04, 0.01, 1), 3, 0, 2, 0, 0, 55),
        # Two contiguous export slots, including PV surplus alongside battery export.
        Dispatch(Slot(q4, q5, 0.50, 0.40, 1, pv_kw=2), 0, 4, 0, 3, 0, 45),
        Dispatch(Slot(q5, q6, 0.60, -0.20, 1), 0, 2, 0, 3, 0, 35),
    )
    plan = Plan(steps, 35, 40, 10)

    imports = planned_flow(plan, "import")
    assert imports.slot_count == 3
    assert imports.spans == ((first_start, q2), (q3, q4))
    assert imports.total_eur == pytest.approx(
        (1 / 6) * 3 * -0.30 + 0.25 * 4 * 0.08 + 0.25 * 2 * 0.04
    )

    exports = planned_flow(plan, "export")
    assert exports.slot_count == 2
    assert exports.spans == ((q4, q6),)
    # First export slot has 1 kW PV surplus (2 kW PV - 1 kW load), so battery export is 3 kW.
    assert exports.total_eur == pytest.approx(0.25 * 3 * 0.40 + 0.25 * 2 * -0.20)

    empty = Plan((steps[2],), 50, 50, 10)
    assert planned_flow(empty, "import") == optimizer.PlannedFlow(0.0, 0, ())
    assert planned_flow(empty, "export") == optimizer.PlannedFlow(0.0, 0, ())
