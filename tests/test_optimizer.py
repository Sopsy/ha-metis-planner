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
    polish_pending = False

    def time_limit(self: highspy.Highs) -> highspy.HighsModelStatus:
        nonlocal polish_pending
        if self.getOptionValue("solve_relaxation")[1]:
            return status(self)
        stopped.append(True)
        polish_pending = True
        return highspy.HighsModelStatus.kTimeLimit

    def worse(self: highspy.Highs) -> highspy.HighsInfo:
        nonlocal polish_pending
        result = info(self)
        if not self.getOptionValue("solve_relaxation")[1]:
            result.objective_function_value += extra
        elif polish_pending:
            polish_pending = False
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
    due: int,
    ranks: dict[int, float],
    results: dict[int, optimizer._Result],
    *,
    exact_lp: bool = False,
) -> tuple[optimizer._Result | None, bool, list[int]]:
    """Search three hourly finish slots with stubbed relaxations and MILPs."""
    searched = []

    def solve(patch, *, relaxed=False, graded=True, cutoff=np.inf):
        cols, _, _ = patch
        finish = int(cols[0]) // optimizer._WIDTH
        searched.append(finish)
        if relaxed:
            rank = ranks[finish]
            if rank == -np.inf:
                return optimizer._Result("Time limit reached", bound=-np.inf)
            return optimizer._Result("Optimal", rank, bound=rank)
        return results[finish]

    result, on_time = optimizer._plan_full_charge(
        BATTERY,
        (1.0, 1.0, 1.0),
        0.0,
        None,
        due,
        0.0,
        solve,
        exact_lp=exact_lp,
        read_x=lambda: np.zeros(3 * optimizer._WIDTH),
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

    # A pure-LP sweep cut off mid-search also marks the best schedule unproven.
    lp_result, lp_on_time, _ = full_charge_search(
        2, {1: 1.5, 2: -np.inf}, {}, exact_lp=True
    )
    assert lp_on_time
    assert lp_result is not None
    assert lp_result.bound == -np.inf
    assert not lp_result.proven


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
    # Each clock reading advances three seconds.
    clock = iter(range(0, 1000, 3))
    monkeypatch.setattr(optimizer, "monotonic", lambda: next(clock))
    limits = []
    set_option = highspy.Highs.setOptionValue

    def record(self: highspy.Highs, option: str, value: object) -> object:
        if option == "time_limit":
            limits.append(value)
        return set_option(self, option, value)

    monkeypatch.setattr(highspy.Highs, "setOptionValue", record)
    runs = 0
    real_run = highspy.Highs.run

    def count_run(self: highspy.Highs) -> object:
        nonlocal runs
        runs += 1
        return real_run(self)

    monkeypatch.setattr(highspy.Highs, "run", count_run)
    slots = (slot(0, 0.1, 0), slot(1, 0.1, 0), slot(2, 0.1, 0))
    optimize(slots, replace(BATTERY, initial_soc=50, full_charge_credit=0.02))
    assert limits == [7, 4, 1]
    assert runs == 3


def test_negative_buy_with_pv_surplus_prevents_simultaneous_import_and_spill() -> None:
    plan = optimize(
        (slot(0, -0.2, -0.3, load=1, pv=4),),
        replace(BATTERY, initial_soc=100, terminal_soc=100, export_kw=0),
    )
    (step,) = plan.steps
    assert min(step.grid_import_kw, step.curtailed_pv_kw) < 1e-6


def test_milp_ranking_stops_early_when_relaxation_hits_time_limit() -> None:
    result, on_time, searched = full_charge_search(
        2, {1: -np.inf, 2: 1.0}, {}, exact_lp=False
    )
    assert not on_time
    assert result is not None and not result.success
    assert searched == [1]


def test_early_full_charge_fast_path_reuses_ordinary_plan_reaching_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = 0
    original_run = highspy.Highs.run

    def counted(self: highspy.Highs) -> object:
        nonlocal runs
        runs += 1
        return original_run(self)

    monkeypatch.setattr(highspy.Highs, "run", counted)
    slots = (slot(0, 0.1, 0.05, pv=5), slot(1, 0.3, 0.05, load=1))
    battery = replace(
        BATTERY,
        capacity=10,
        initial_soc=60,
        export_kw=0,
        full_charge_credit=0.0,
    )
    plan = optimize(slots, battery)
    assert plan.early_full_charge
    assert plan.full_charge_cost == 0.0
    assert plan.steps[0].end_soc == pytest.approx(100)
    assert runs == 1


def test_pure_lp_positive_prices_has_no_simultaneous_flows() -> None:
    rng = Random(42)
    slots = tuple(
        slot(
            i,
            (price := rng.uniform(0.01, 0.4)),
            price - 0.08,  # Negative sell prices allowed while buy >= 0.
            load=rng.uniform(0.5, 3.0),
            pv=rng.uniform(0.0, 6.0) if 32 <= i % 96 <= 64 else 0.0,
            minutes=15,
        )
        for i in range(96)
    )
    battery = replace(
        BATTERY,
        capacity=20,
        initial_soc=50,
        minimum_soc=10,
        terminal_soc=50,
        charge_efficiency=0.95,
        discharge_efficiency=0.95,
        wear=0.01,
    )
    plan = optimize(slots, battery)
    for step in plan.steps:
        assert min(step.grid_import_kw, step.grid_export_kw) < 1e-5
        assert min(step.charge_kw, step.discharge_kw) < 1e-5


def test_negative_buy_prunes_unnecessary_binaries_without_simultaneous_flows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Mildly negative night prices with wear > burn gain stay a pure LP (no binaries).
    models: list[highspy.HighsLp] = []
    pass_model = highspy.Highs.passModel

    def capture(self: highspy.Highs, model: highspy.HighsLp) -> object:
        models.append(model)
        return pass_model(self, model)

    monkeypatch.setattr(highspy.Highs, "passModel", capture)
    night = (
        slot(0, -0.05, -0.13, load=1, minutes=15),
        slot(1, -0.05, -0.13, load=1, minutes=15),
        slot(2, 0.25, 0.17, load=1, minutes=15),
    )
    battery = replace(
        BATTERY,
        initial_soc=100,
        charge_efficiency=0.96,
        discharge_efficiency=0.95,
        wear=0.01,
    )
    plan = optimize(night, battery)
    assert not models[-1].integrality_
    for step in plan.steps:
        assert min(step.grid_import_kw, step.grid_export_kw) < 1e-5
        assert min(step.charge_kw, step.discharge_kw) < 1e-5

    # Adding PV surplus on one negative-buy slot adds only that single buying binary.
    sunny = (replace(night[0], pv_kw=4), night[1], night[2])
    plan = optimize(sunny, battery)
    assert sum(v == highspy.HighsVarType.kInteger for v in models[-1].integrality_) == 1
    assert min(plan.steps[0].grid_import_kw, plan.steps[0].curtailed_pv_kw) < 1e-5
    for step in plan.steps:
        assert min(step.grid_import_kw, step.grid_export_kw) < 1e-5
        assert min(step.charge_kw, step.discharge_kw) < 1e-5

    # Deeply negative prices start with zero charging binaries in the initial LP and
    # add lazy charging binaries only for burn-eligible slots when violated.
    added_cols: list[int] = []
    real_add_col = highspy.Highs.addCol

    def spy_add_col(self: highspy.Highs, *args: object) -> object:
        added_cols.append(1)
        return real_add_col(self, *args)

    monkeypatch.setattr(highspy.Highs, "addCol", spy_add_col)

    deep_early = (slot(0, -0.4, -0.5, load=1, minutes=15), night[1], night[2])
    plan = optimize(deep_early, battery)
    assert not models[-1].integrality_
    assert len(added_cols) == 1
    for step in plan.steps:
        assert min(step.charge_kw, step.discharge_kw) < 1e-5
    added_cols.clear()
    deep_late = (night[0], night[1], slot(2, -0.4, -0.5, load=1, minutes=15))
    plan = optimize(deep_late, battery)
    assert not models[-1].integrality_
    assert len(added_cols) == 3
    for step in plan.steps:
        assert min(step.charge_kw, step.discharge_kw) < 1e-5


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


def test_resume_early_top_off_on_partial_first_slot() -> None:
    # A 10-minute partial first slot followed by 15-minute slots must finish at slot 2
    # (10 + 15 + 15 = 40 min >= 30 min) rather than rejecting start=0.
    first = Slot(START + timedelta(minutes=5), START + timedelta(minutes=15), 0.2, 0, 1)
    rest = tuple(slot(i, 0.2 if i < 4 else 0.1, 0, minutes=15) for i in range(1, 8))
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=99.5,
        top_off_hours=0.5,
        full_charge_credit=0.5,
    )
    plan = optimize((first, *rest), battery)
    assert plan.early_full_charge is True
    assert plan.steps[2].end_soc == pytest.approx(100)
    assert all(step.discharge_kw == 0 for step in plan.steps[:3])


def test_taper_constrained_top_off_is_feasible_and_learns_cost() -> None:
    # 10 kWh missing across a 1.25 h top-off needs 8 kW average, exceeding 5 kW
    # absorption at 100% if spread linearly, but feasible under the 90..100% taper.
    slots = tuple(slot(i, 0.1 if i < 6 else 0.3, 0, minutes=15) for i in range(12))
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=85,
        charge_kw=15,
        absorption_kw=5,
        inverter_kw=15,
        import_kw=20,
        charge_efficiency=1.0,
        discharge_efficiency=1.0,
        top_off_hours=1.25,
        soc_scale=SocScale(0, (99, 90)),
        maintenance_deadline=START + timedelta(hours=3),
        measure_full_charge_cost=True,
    )
    plan = optimize(slots, battery)
    assert max(step.end_soc for step in plan.steps) == pytest.approx(100)
    assert plan.full_charge_cost is not None
    # Verify every step respects the linear taper constraint above 90% stored SOC.
    for step in plan.steps:
        stored_soc = battery.soc_scale.to_stored(step.end_soc)
        if stored_soc > 90:
            max_kw = 15 - (15 - 5) * (stored_soc - 90) / 10
            assert step.charge_kw <= max_kw + 1e-4

    # A single long slot that cannot reach 100% under discrete taper returns None.
    assert optimizer._top_off_ramp(battery, 90.0, (1.15,), 1.15) is None

    # Sub-EPS exceedance above absorption_kw must still choose the taper-integrated ramp.
    boundary = replace(
        battery,
        initial_soc=99,
        charge_kw=15,
        absorption_kw=5.0 - 0.8e-6,
        top_off_hours=2.0,
        maintenance_deadline=START + timedelta(hours=2),
    )
    boundary_plan = optimize(slots[:8], boundary)
    assert boundary_plan.full_charge_cost is not None
    assert boundary_plan.steps[-1].end_soc == pytest.approx(100)


def test_milp_timeout_with_finite_bound_breaks_full_charge_search() -> None:
    calls = 0

    def fake_solve(
        _patch, *, relaxed: bool = False, graded: bool = True, cutoff: float = np.inf
    ):
        nonlocal calls
        if relaxed:
            return optimizer._Result("Optimal", 1.0, None, 1.0)
        calls += 1
        return optimizer._Result("Time limit reached", np.inf, np.zeros(1), 0.5)

    result, on_time = optimizer._plan_full_charge(
        replace(BATTERY, initial_soc=90),
        (0.25,) * 8,
        initial=9.0,
        top_off=None,
        due=7,
        soc_floor=1.0,
        solve=fake_solve,
    )
    assert result is not None and not result.success and not on_time
    assert calls == 1


@pytest.mark.parametrize(
    ("sell_0", "export_kw", "pv_0"),
    [(-0.01, 5.0, 4.0), (0.02, 2.0, 6.0)],
    ids=["negative-sell", "export-capped-positive-sell"],
)
def test_no_simultaneous_battery_discharge_and_elective_pv_spill_before_negative_buy(
    sell_0: float, export_kw: float, pv_0: float
) -> None:
    slots = (
        slot(0, 0.05, sell_0, load=1, pv=pv_0, minutes=15),
        slot(1, -0.10, -0.15, load=1, pv=0, minutes=15),
        slot(2, 0.25, 0.15, load=1, pv=0, minutes=15),
    )
    battery = replace(
        BATTERY,
        initial_soc=100,
        inverter_kw=6,
        export_kw=export_kw,
        charge_efficiency=0.96,
        discharge_efficiency=0.95,
        wear=0.01,
    )
    plan = optimize(slots, battery)
    step0 = plan.steps[0]
    assert min(step0.discharge_kw, step0.curtailed_pv_kw) < 1e-5


def test_price_inversion_respects_export_and_import_zero_limits() -> None:
    # Inverted prices (buy < sell) must never import and export simultaneously.
    inverted = (
        slot(0, 0.10, 0.20, load=1, minutes=15),
        slot(1, 0.15, 0.10, load=1, minutes=15),
    )
    for export_kw, import_kw in ((5.0, 5.0), (0.0, 5.0), (5.0, 0.0)):
        battery = replace(
            BATTERY, initial_soc=50, export_kw=export_kw, import_kw=import_kw
        )
        plan = optimize(inverted, battery)
        for step in plan.steps:
            assert min(step.grid_import_kw, step.grid_export_kw) < 1e-5


def test_milp_polish_eliminates_simultaneous_flows_from_primal_heuristics() -> None:
    # Realistic buy > sell schedules where MILP Feasibility Jump stops within
    # mip_abs_gap must be LP-polished so non-binary slots never leak simultaneous flows.
    rng = Random(42)
    for _ in range(50):
        spots = [rng.uniform(-0.15, 0.35) for _ in range(12)]
        slots = tuple(
            Slot(
                START + timedelta(minutes=15 * i),
                START + timedelta(minutes=15 * (i + 1)),
                spots[i] + 0.06,
                spots[i] - 0.02,
                rng.uniform(0.5, 3.0),
                pv_kw=rng.uniform(0, 5.0) if rng.random() < 0.5 else 0.0,
            )
            for i in range(12)
        )
        bat = Battery(
            10, rng.choice([5, 50, 100]), 10, 50, 5, 5, 5, 10, 5, 0.96, 0.95, 0.01
        )
        plan = optimize(slots, bat)
        for step in plan.steps:
            assert min(step.grid_import_kw, step.grid_export_kw) < 1e-4
            assert min(step.charge_kw, step.discharge_kw) < 1e-4
            assert min(step.grid_import_kw, step.curtailed_pv_kw) < 1e-4
            assert min(step.discharge_kw, step.curtailed_pv_kw) < 1e-4


def test_zero_wear_low_efficiency_does_not_burn_excess_pv() -> None:
    plan = optimize(
        (slot(0, 0.2, 0.1, load=1, pv=5, minutes=15),),
        Battery(10, 100, 10, 50, 5, 5, 5, 5, 0, 0.5, 0.5, 0.0),
    )
    (step,) = plan.steps
    assert min(step.charge_kw, step.discharge_kw) < 1e-6
    assert step.strategy == "passthrough"


def test_soc_scale_round_trip_with_floor_and_anchor() -> None:
    scale = SocScale(20, (80, 90))
    for reported in (20, 50, 80, 90, 100):
        stored = scale.to_stored(reported)
        assert scale.to_reported(stored) == pytest.approx(reported)
    assert scale.to_stored(10) == 0.0


def test_time_limited_milp_polish_improves_objective_and_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LP polish after a time-limited MILP must lower the objective and gap."""
    status, info = highspy.Highs.getModelStatus, highspy.Highs.getInfo
    stopped: list[bool] = []

    def time_limit(self: highspy.Highs) -> highspy.HighsModelStatus:
        if self.getOptionValue("solve_relaxation")[1]:
            return status(self)
        stopped.append(True)
        return highspy.HighsModelStatus.kTimeLimit

    def noisy_milp_only(self: highspy.Highs) -> highspy.HighsInfo:
        result = info(self)
        if not self.getOptionValue("solve_relaxation")[1]:
            result.objective_function_value += 1.1
        return result

    monkeypatch.setattr(highspy.Highs, "getModelStatus", time_limit)
    monkeypatch.setattr(highspy.Highs, "getInfo", noisy_milp_only)
    plan = optimize(PAID, LOSSY)
    assert stopped
    assert plan.steps[1].end_soc == pytest.approx(100)
    assert plan.steps[2].battery_export_kw == pytest.approx(4)


def test_headroom_limited_top_off_widens_ramp_and_learns_cost() -> None:
    """Top-off planning accounts for per-slot net AC charging headroom."""
    cheap = tuple(slot(i, 0.05, 0.01, load=2, minutes=15) for i in range(16))
    peak = tuple(slot(16 + i, 0.50, 0.40, load=2, minutes=15) for i in range(8))
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=99,
        minimum_soc=10,
        terminal_soc=10,
        inverter_kw=15,
        charge_kw=15,
        absorption_kw=15,
        import_kw=15,
        export_kw=15,
        charge_efficiency=1.0,
        discharge_efficiency=1.0,
        top_off_hours=2.1,
        soc_scale=SocScale(0, (99, 70)),
        maintenance_deadline=START + timedelta(hours=6),
        measure_full_charge_cost=True,
    )
    plan = optimize((*cheap, *peak), battery)
    assert plan.full_charge_cost is not None
    assert max(step.end_soc for step in plan.steps[:16]) == pytest.approx(100)
    assert all(step.discharge_kw > 0 for step in plan.steps[16:])

    # Starting below 99% hits the partial first-slot headroom branch when reaching `top`
    # mid-slot inside the widened ramp window.
    below_top = replace(
        battery,
        initial_soc=88,
        soc_scale=SocScale(0, (99, 70)),
        maintenance_deadline=START + timedelta(hours=3.5),
    )
    partial_plan = optimize(cheap[:14], below_top)
    assert partial_plan.full_charge_cost is not None
    assert max(step.end_soc for step in partial_plan.steps) == pytest.approx(100)


def test_headroom_limited_early_and_resumed_top_off_advances_to_feasible_slot() -> None:
    """Resumed early top-offs widen past slots that lack headroom or LP feasibility."""
    slots = tuple(slot(i, 0.05, 0.01, load=2, minutes=15) for i in range(12))
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=99,
        minimum_soc=10,
        terminal_soc=10,
        inverter_kw=15,
        charge_kw=15,
        absorption_kw=15,
        import_kw=15,
        charge_efficiency=1.0,
        discharge_efficiency=1.0,
        top_off_hours=2.1,
        soc_scale=SocScale(0, (99, 70)),
        full_charge_credit=10.0,
    )
    # Slot 8 (2.25 h * 13 kW = 29.25 kWh < 30 kWh) lacks headroom; slot 9 succeeds.
    plan = optimize(slots, battery)
    assert plan.early_full_charge is True
    assert plan.steps[9].end_soc == pytest.approx(100)
    assert plan.full_charge_cost is not None

    # Even when full_by(k) builds a ramp, an LP-infeasible finish slot advances to k+1.
    tried: list[int] = []

    def stub_solve(
        patch, *, relaxed: bool = False, graded: bool = True, cutoff: float = np.inf
    ):
        cols, _, _ = patch
        finish = (
            int(cols[cols % optimizer._WIDTH == optimizer._SOC].max())
            // optimizer._WIDTH
        )
        tried.append(finish)
        if finish == 8:
            return optimizer._Result("Infeasible", bound=np.inf)
        return optimizer._Result("Optimal", 1.0, np.zeros(12 * optimizer._WIDTH), 1.0)

    result, on_time = optimizer._plan_full_charge(
        battery,
        (0.25,) * 12,
        initial=70.0,
        top_off=2.1,
        due=11,
        soc_floor=10.0,
        solve=stub_solve,
        early=True,
        limit=10.0,
    )
    assert on_time and result is not None and result.success
    assert tried == [8, 9]


def test_top_off_ramp_sub_eps_cap_boundary_and_taper_envelope() -> None:
    """Reject untapered/sub-EPS ramps that HiGHS would find infeasible."""
    # Slot 0 net AC headroom is 5.0 - 0.8e-6 kW (within EPS of uniform 5.0 kW,
    # outside HiGHS's 1e-7 feasibility tolerance), so binary search must shift
    # energy to slot 1 rather than returning an infeasible uniform ramp.
    slots = (
        slot(0, 0.10, 0.05, load=5.0 + 0.8e-6, minutes=30),
        slot(1, 0.10, 0.05, load=0.0, minutes=30),
        slot(2, 0.30, 0.20, load=1.0, minutes=30),
    )
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=99,
        minimum_soc=10,
        terminal_soc=10,
        inverter_kw=10,
        charge_kw=10,
        absorption_kw=10,
        import_kw=10,
        export_kw=10,
        charge_efficiency=1.0,
        discharge_efficiency=1.0,
        top_off_hours=1.0,
        soc_scale=SocScale(0, (99, 95)),
        maintenance_deadline=START + timedelta(hours=1),
        measure_full_charge_cost=True,
    )
    plan = optimize(slots, battery)
    assert plan.full_charge_cost is not None
    assert plan.steps[1].end_soc == pytest.approx(100)

    # Starting below `top` with strong charging taper (15 -> 2 kW) cannot reach `top`
    # in one 15-min slot even though untapered cum_cap would claim it could.
    taper_slots = tuple(slot(i, 0.10, 0.05, load=1, minutes=15) for i in range(8))
    taper_bat = replace(
        BATTERY,
        capacity=100,
        initial_soc=96.5,
        minimum_soc=10,
        terminal_soc=10,
        inverter_kw=15,
        charge_kw=15,
        absorption_kw=2,
        import_kw=15,
        export_kw=15,
        charge_efficiency=1.0,
        discharge_efficiency=1.0,
        top_off_hours=1.5,
        soc_scale=SocScale(0, (99, 98)),
        maintenance_deadline=START + timedelta(hours=2),
        measure_full_charge_cost=True,
    )
    taper_plan = optimize(taper_slots, taper_bat)
    assert taper_plan.full_charge_cost is not None
    assert taper_plan.steps[6].end_soc == pytest.approx(100)

    # Without top_off_hours, full_by skips taper-unreachable slots instead of failing.
    no_top_off = replace(
        taper_bat,
        initial_soc=99.0,
        top_off_hours=None,
        soc_scale=SocScale(),
        maintenance_deadline=START + timedelta(hours=1),
    )
    no_top_off_plan = optimize(taper_slots[:4], no_top_off)
    assert no_top_off_plan.full_charge_cost is not None
    assert max(step.end_soc for step in no_top_off_plan.steps) == pytest.approx(100)

    # A resumed early top-off whose first candidate meets untapered cum_cap and
    # duration but fails discrete taper skips that slot and finishes at the next one.
    hourly_slots = tuple(slot(i, 0.10, 0.05, load=1, minutes=60) for i in range(4))
    resumed_taper = replace(
        taper_bat,
        initial_soc=99.0,
        top_off_hours=1.6,
        soc_scale=SocScale(0, (99, 90)),
        maintenance_deadline=None,
        full_charge_credit=10.0,
    )
    resumed_plan = optimize(hourly_slots, resumed_taper)
    assert resumed_plan.early_full_charge is True
    assert resumed_plan.steps[1].end_soc < 100 - 1e-3
    assert max(step.end_soc for step in resumed_plan.steps) == pytest.approx(100)


def test_objective_bound_pruning_and_suffix_min_buy_in_lp_and_milp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise LP and MILP objective_bound cutoffs and suffix_min_buy binary pruning."""
    statuses: list[highspy.HighsModelStatus] = []
    real_status = highspy.Highs.getModelStatus

    def spy_status(self: highspy.Highs) -> highspy.HighsModelStatus:
        st = real_status(self)
        statuses.append(st)
        return st

    monkeypatch.setattr(highspy.Highs, "getModelStatus", spy_status)

    # Pure LP early full-charge sweep hits kObjectiveBound on expensive finish slots.
    lp_slots = (
        slot(0, 0.20, 0.01, load=1, minutes=60),
        slot(1, 0.20, 0.01, load=1, minutes=60),
        slot(2, 0.40, 0.01, load=1, minutes=60),
        slot(3, 0.45, 0.01, load=1, minutes=60),
    )
    lp_plan = optimize(
        lp_slots,
        replace(
            BATTERY,
            initial_soc=50,
            minimum_soc=10,
            terminal_soc=50,
            full_charge_credit=0.02,
        ),
    )
    assert lp_plan.steps
    assert highspy.HighsModelStatus.kObjectiveBound in statuses

    # Negative buy only early in horizon prunes later charging binaries via suffix_min_buy,
    # while negative-buy MILP early full-charge exercises MILP cutoff handling cleanly.
    milp_slots = (
        slot(0, -0.30, -0.35, load=1, pv=3, minutes=60),
        slot(1, -0.25, -0.30, load=1, pv=3, minutes=60),
        slot(2, 0.25, 0.15, load=1, pv=4, minutes=60),
        slot(3, 0.35, 0.25, load=1, pv=4, minutes=60),
    )
    milp_bat = replace(
        LOSSY,
        initial_soc=50,
        minimum_soc=10,
        terminal_soc=50,
        full_charge_credit=0.05,
    )
    milp_plan = optimize(milp_slots, milp_bat)
    for step in milp_plan.steps:
        assert min(step.grid_import_kw, step.grid_export_kw) < 1e-5
        assert min(step.charge_kw, step.discharge_kw) < 1e-5
        assert min(step.grid_import_kw, step.curtailed_pv_kw) < 1e-5
        assert min(step.discharge_kw, step.curtailed_pv_kw) < 1e-5

    # MILP solves never pass a finite objective_bound (HiGHS uses it for dual
    # simplex only), while LP ranking still prunes expensive slots via kObjectiveBound.
    milp_bounds: list[float] = []
    lp_statuses: list[highspy.HighsModelStatus] = []
    real_run = highspy.Highs.run

    def spy_run(self: highspy.Highs) -> object:
        bound = float(self.getOptionValue("objective_bound")[1])
        is_lp = bool(self.getOptionValue("solve_relaxation")[1])
        res = real_run(self)
        if not is_lp:
            milp_bounds.append(bound)
        else:
            lp_statuses.append(real_status(self))
        return res

    monkeypatch.setattr(highspy.Highs, "getModelStatus", real_status)
    monkeypatch.setattr(highspy.Highs, "run", spy_run)
    early_milp = optimize(
        (
            slot(0, -0.40, -0.50, load=1, pv=4, minutes=15),
            slot(1, 0.20, 0.05, load=1, minutes=15),
            slot(2, 0.50, 0.05, load=1, minutes=15),
            slot(3, 0.50, 0.05, load=1, minutes=15),
        ),
        replace(LOSSY, initial_soc=75, full_charge_credit=0.05),
    )
    assert early_milp.steps
    assert milp_bounds and all(not np.isfinite(b) for b in milp_bounds)
    assert highspy.HighsModelStatus.kObjectiveBound in lp_statuses


def test_in_progress_maintenance_top_off_uses_full_duration_on_restart() -> None:
    """Discharging mid-top-off resets the top-off timer and requires the full restart duration."""
    # Expensive slots 0..3 (0.50 buy / 0.45 sell), cheap slots 4..11 (0.05 buy / 0.01 sell).
    slots = tuple(
        slot(
            i,
            0.50 if i < 4 else 0.05,
            0.45 if i < 4 else 0.01,
            load=1,
            minutes=15,
        )
        for i in range(12)
    )
    base = replace(
        BATTERY,
        capacity=100,
        initial_soc=99,
        minimum_soc=10,
        terminal_soc=10,
        inverter_kw=15,
        charge_kw=15,
        absorption_kw=15,
        import_kw=15,
        export_kw=15,
        top_off_hours=0.25,
        restart_top_off_hours=2.0,
    )

    # Deadline at +1.5h (6 slots): discharging in slot 0 leaves only 1.25h < 2.0h restart,
    # so the optimizer must continue without discharging and finish in slot 0.
    tight = optimize(slots, replace(base, maintenance_deadline=slots[5].end))
    assert tight.steps[0].discharge_kw < 1e-6
    assert tight.steps[0].end_soc == pytest.approx(100)

    # Deadline at +3h (12 slots): if the optimizer abandons the top-off during slots 0..3,
    # the restarted top-off must spend the full 2.0h (8 slots 4..11) with zero discharge.
    loose = optimize(slots, replace(base, maintenance_deadline=slots[-1].end))
    if loose.steps[0].discharge_kw > 1e-6:
        assert all(step.discharge_kw < 1e-6 for step in loose.steps[4:])
        assert loose.steps[4].end_soc == pytest.approx(99.125)
        assert loose.steps[-1].end_soc == pytest.approx(100)
    else:
        assert loose.steps[0].end_soc == pytest.approx(100)

    # Remaining top-off <= nominal charge time (hours=None) still requires full 2.0h on restart.
    scaled = replace(
        base,
        soc_scale=SocScale(0, (99, 85)),
        top_off_hours=0.25,
        restart_top_off_hours=2.0,
        maintenance_deadline=slots[5].end,
    )
    # 15 kWh at 14 kW net headroom needs 5 slots continuing with zero discharge,
    # whereas restarting after discharging needs 2.0h (infeasible by slot 5).
    nominal = optimize(slots, scaled)
    assert all(step.discharge_kw < 1e-6 for step in nominal.steps[:6])
    assert nominal.steps[5].end_soc == pytest.approx(100)
