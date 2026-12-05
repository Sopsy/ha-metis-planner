"""Optimize AC energy flows over a finite price horizon."""

from bisect import bisect_left
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import accumulate
from math import log1p
from time import monotonic
from typing import Literal

import highspy
import numpy as np
from numpy.typing import NDArray

EPS = 1e-6
_TERMINAL_VALUE_FACTOR = 0.98
# EUR per stored kWh below the target battery level, per hour.
_TARGET_SHORTFALL_COST = 0.0005
# A plan may cost this many EUR more than the best one. Proving a closer optimum
# can take minutes when many schedules are worth almost the same, for example
# cycling the battery to absorb paid imports at negative prices.
_MIP_GAP = 0.05
_SOLVER_OPTIONS = {"output_flag": False, "mip_rel_gap": 0.0, "mip_abs_gap": _MIP_GAP}
# Seconds for all solves of one plan.
_TIME_LIMIT = 10.0
# EUR a schedule cut off by the time limit may cost over the best possible plan.
_TIME_LIMIT_GAP = 1.0
# Per-slot continuous variable count and positions in the dispatch model.
_WIDTH = 7
_DISCHARGE = 3
_SOC = 5

# Sparse column bound overrides: (column indices, lower bounds, upper bounds).
type BoundPatch = tuple[NDArray[np.int32], NDArray[np.float64], NDArray[np.float64]]


class NoPlanError(Exception):
    """No actionable schedule could be found."""


@dataclass(frozen=True, slots=True)
class Slot:
    """Forecast for one (possibly partial) market interval."""

    start: datetime
    end: datetime
    buy: float
    sell: float
    load_kw: float
    pv_kw: float = 0
    pv_clipping_kw: float = 0

    @property
    def hours(self) -> float:
        """Return the actual interval duration."""
        return (self.end - self.start).total_seconds() / 3600


@dataclass(frozen=True, slots=True)
class SocScale:
    """Map reported SOC to stored percent through empty, an optional anchor, and full."""

    reported_empty: float = 0.0
    anchor: tuple[float, float] | None = None  # Reported and stored percent.

    def with_anchor(
        self, reported: float, stored: float, min_stored: float = 0.0
    ) -> SocScale:
        """Pin a reading between empty and full to stored energy above the reserve."""
        return replace(
            self, anchor=(reported, min(99.5, max(stored, min_stored + 5.0)))
        )

    def with_top_off(
        self, capacity: float, kwh: float, min_stored: float = 0.0
    ) -> SocScale:
        """Lower the energy stored at a reported 99% by the learned top-off deficit."""
        if self.reported_empty >= 99:
            return self
        stored = max(100 * (capacity - kwh) / capacity, 10.0, min_stored + 5.0)
        return replace(self, anchor=(99.0, min(self.to_stored(99), stored)))

    def to_stored(self, reported: float) -> float:
        """Return stored energy percent, clamping readings below empty to zero."""
        empty = self.reported_empty
        if self.anchor is not None:
            pivot, stored = self.anchor
            if reported >= pivot:
                return min(
                    100.0,
                    stored + (reported - pivot) * (100 - stored) / (100 - pivot),
                )
            return stored * max(0.0, reported - empty) / (pivot - empty)
        if empty in (0, 100):
            return reported
        return max(0.0, (reported - empty) * 100 / (100 - empty))

    def to_reported(self, stored: float) -> float:
        """Return the BMS percentage corresponding to stored energy percent."""
        empty = self.reported_empty
        if self.anchor is not None:
            pivot, anchor = self.anchor
            if stored >= anchor:
                return pivot + (stored - anchor) * (100 - pivot) / (100 - anchor)
            return empty + (pivot - empty) * stored / anchor
        if empty in (0, 100):
            return stored
        return empty + (100 - empty) * stored / 100

    def discharge_floor(self, minimum: float) -> float:
        """Return the reported reserve, or block discharge if empty is 100%."""
        return max(self.reported_empty, self.to_reported(minimum))


@dataclass(frozen=True, slots=True)
class Battery:
    """Battery limits, with reported initial SOC and stored-energy SOC targets."""

    capacity: float
    initial_soc: float
    minimum_soc: float
    terminal_soc: float
    inverter_kw: float
    charge_kw: float
    absorption_kw: float
    import_kw: float
    export_kw: float
    charge_efficiency: float
    discharge_efficiency: float
    wear: float
    maintenance_deadline: datetime | None = None
    top_off_hours: float | None = None
    # Full active top-off hours required if an in-progress top-off is abandoned.
    restart_top_off_hours: float | None = None
    soc_scale: SocScale = SocScale()
    # EUR an early full charge may add to the plan while none is due.
    full_charge_credit: float | None = None
    # Whether to solve again for the extra cost of a full charge planned in time.
    measure_full_charge_cost: bool = True

    @property
    def reserve_energy(self) -> float:
        """Return stored kWh reserved by the minimum SOC and low-cell protection."""
        return self.capacity * (
            1 if self.soc_scale.reported_empty == 100 else self.minimum_soc / 100
        )

    def charge_power(self, soc: float) -> float:
        """Return the configured AC charge rate at the given stored percent."""
        return self.charge_kw - (self.charge_kw - self.absorption_kw) * (
            max(0, soc - 90) / 10
        )

    def charge_hours(self, low: float, high: float, limit: float) -> float:
        """Integrate charging between two stored percentages at the available power."""
        kwh_per_point = self.capacity / (100 * self.charge_efficiency)
        slope = (self.charge_kw - self.absorption_kw) / 10
        if slope == 0:
            return (high - low) * kwh_per_point / limit
        # Charge at the available limit, until the configured taper becomes lower.
        crossing = 90 + (self.charge_kw - limit) / slope
        taper_start = min(high, max(low, crossing))
        tapered_points = high - taper_start
        end_kw = self.charge_power(high)
        return kwh_per_point * (
            (taper_start - low) / limit + log1p(slope * tapered_points / end_kw) / slope
        )


@dataclass(frozen=True, slots=True)
class Dispatch:
    """Recommended average AC power for one slot."""

    slot: Slot
    grid_import_kw: float
    grid_export_kw: float
    charge_kw: float
    discharge_kw: float
    curtailed_pv_kw: float
    end_soc: float

    @property
    def grid_charge_kw(self) -> float:
        """Return the charge supplied by the grid after PV serves the house."""
        return min(self.grid_import_kw, self.charge_kw)

    @property
    def battery_export_kw(self) -> float:
        """Return the export beyond the PV surplus delivered after curtailment."""
        pv_surplus = max(0, self.slot.pv_kw - self.curtailed_pv_kw - self.slot.load_kw)
        return max(0, self.grid_export_kw - pv_surplus)

    @property
    def strategy(self) -> str:
        """Map dispatch to the four existing inverter strategy states."""
        if self.grid_charge_kw > EPS:
            return "import"
        if self.battery_export_kw > EPS:
            return "export"
        if self.discharge_kw > EPS:
            return "forbid"
        return "passthrough"


@dataclass(frozen=True, slots=True)
class Plan:
    """Dispatch and SOC targets on the scale reported by the battery."""

    steps: tuple[Dispatch, ...]
    terminal_target_soc: float
    initial_soc: float
    minimum_soc: float
    maintenance_deadline: datetime | None = None
    top_off_hours: float | None = None
    early_full_charge: bool = False
    # Planned EUR cost of the full charge over the same plan without one.
    full_charge_cost: float | None = None


@dataclass(frozen=True, slots=True)
class PlannedFlow:
    """Total EUR, slot count, and merged spans for one dispatch strategy."""

    total_eur: float
    slot_count: int
    spans: tuple[tuple[datetime, datetime], ...]


def planned_flow(plan: Plan, strategy: Literal["import", "export"]) -> PlannedFlow:
    """Summarize EUR value, slot count, and merged intervals for import or export."""
    total = 0.0
    count = 0
    spans: list[tuple[datetime, datetime]] = []
    for step in plan.steps:
        if step.strategy != strategy:
            continue
        slot = step.slot
        count += 1
        if strategy == "import":
            total += slot.hours * step.grid_charge_kw * slot.buy
        else:
            total += slot.hours * step.battery_export_kw * slot.sell
        if spans and spans[-1][1] == slot.start:
            spans[-1] = (spans[-1][0], slot.end)
        else:
            spans.append((slot.start, slot.end))
    return PlannedFlow(total, count, tuple(spans))


@dataclass(frozen=True, slots=True)
class _Result:
    """Solver outcome, with an objective if solved and values unless relaxed."""

    message: str
    fun: float = np.inf
    x: NDArray[np.float64] | None = None
    # The lowest cost any schedule searched could reach: infinite if there is
    # none, and minus infinity if unknown.
    bound: float = -np.inf

    @property
    def success(self) -> bool:
        """Return whether the solve found a schedule within the gap or time limit."""
        return self.fun < np.inf

    @property
    def gap(self) -> float:
        """Return the most EUR the schedule may cost over the best possible one."""
        return self.fun - self.bound if self.success else np.inf

    @property
    def proven(self) -> bool:
        """Return whether the schedule is within the accepted gap of the best."""
        return self.gap <= _MIP_GAP + EPS


def _active_top_off_hours(
    battery: Battery, initial: float, top_off: float | None
) -> tuple[float, float, float | None]:
    """Return top-off start energy, remaining band, and effective duration if active."""
    capacity = battery.capacity
    top = max(initial, capacity * battery.soc_scale.to_stored(99) / 100)
    band = capacity - top
    hours = (
        top_off
        if top_off is not None
        and band > EPS
        and battery.reserve_energy < top
        and top_off
        > battery.charge_hours(100 * top / capacity, 100, battery.charge_kw) + EPS
        else None
    )
    return top, band, hours


def _max_charge_soc(battery: Battery, soc: float, cap: float, hours: float) -> float:
    """Return the highest stored energy reachable after one charging slot."""
    eta_c = battery.charge_efficiency
    s_bulk = soc + eta_c * cap * hours
    taper_kw = battery.charge_kw - battery.absorption_kw
    if taper_kw <= 0:
        return min(battery.capacity, s_bulk)
    slope = taper_kw * hours / (0.1 * battery.capacity)
    s_taper = (
        soc + eta_c * (battery.charge_kw * hours + slope * battery.capacity * 0.9)
    ) / (1 + eta_c * slope)
    return min(battery.capacity, s_bulk, s_taper)


def _top_off_ramp(
    battery: Battery,
    top: float,
    slot_hours: Sequence[float],
    hours: float,
    slot_caps: Sequence[float] | None = None,
) -> tuple[NDArray[np.float64], float] | None:
    """Build a taper- and headroom-feasible ramp from `top` to full and its rate."""
    capacity = battery.capacity
    band = capacity - top
    eta_c = battery.charge_efficiency
    taper_kw = battery.charge_kw - battery.absorption_kw
    uniform_kw = band / (eta_c * hours)
    caps = (
        tuple(slot_caps)
        if slot_caps is not None
        else (battery.charge_kw,) * len(slot_hours)
    )
    if (taper_kw <= 0 or uniform_kw <= battery.absorption_kw) and min(
        caps, default=0.0
    ) >= uniform_kw:
        elapsed = np.cumsum(slot_hours, dtype=np.float64)
        return top + band * np.minimum(1.0, elapsed / hours), uniform_kw

    # Uniform power would exceed taper or slot headroom, so charge at a uniform cap
    # `rate` that respects per-slot headroom and the discrete taper curve to full.
    if taper_kw > 0:
        slope_per_h = taper_kw / (0.1 * capacity)
        taper_terms = tuple(
            (
                eta_c * h,
                eta_c
                * (battery.charge_kw * h + (slope := slope_per_h * h) * capacity * 0.9),
                1.0 / (1.0 + eta_c * slope),
                cap,
            )
            for h, cap in zip(slot_hours, caps, strict=True)
        )

        def integrate(rate: float) -> list[float]:
            soc = top
            profile: list[float] = []
            for eta_h, taper_add, taper_inv, cap in taper_terms:
                s_bulk = soc + eta_h * (rate if rate < cap else cap)
                s_taper = (soc + taper_add) * taper_inv
                soc = s_bulk if s_bulk < s_taper else s_taper
                if soc > capacity:
                    soc = capacity
                profile.append(soc)
            return profile
    else:
        plain_terms = tuple(
            (eta_c * h, cap) for h, cap in zip(slot_hours, caps, strict=True)
        )

        def integrate(rate: float) -> list[float]:
            soc = top
            profile: list[float] = []
            for eta_h, cap in plain_terms:
                soc += eta_h * (rate if rate < cap else cap)
                if soc > capacity:
                    soc = capacity
                profile.append(soc)
            return profile

    hi_rate = max(caps, default=0.0)
    hi_profile = integrate(hi_rate)
    if hi_profile[-1] < capacity - 1e-9:
        return None
    lo_rate = min(hi_rate, band / (eta_c * sum(slot_hours)))
    best = hi_profile
    for _ in range(32):
        mid = 0.5 * (lo_rate + hi_rate)
        profile = integrate(mid)
        if profile[-1] >= capacity - 1e-9:
            hi_rate, best = mid, profile
        else:
            lo_rate = mid
    best[-1] = capacity
    return np.asarray(best, dtype=np.float64), hi_rate


def _plan_full_charge(
    battery: Battery,
    durations: tuple[float, ...],
    initial: float,
    top_off: float | None,
    due: int,
    soc_floor: float,
    solve: Callable[..., _Result],
    *,
    restart_top_off: float | None = None,
    slot_caps: tuple[float, ...] | None = None,
    early: bool = False,
    limit: float = np.inf,
    exact_lp: bool = False,
    read_x: Callable[[], NDArray[np.float64]] | None = None,
) -> tuple[_Result | None, bool]:
    """Finish a full charge in the cheapest slot by `due`, else the earliest after.

    Also return whether the plan is full by `due`. An early full charge is only
    planned in time, costing at most `limit`, and one that has reached the top
    continues or is abandoned. A scheduled maintenance charge already at the top
    may either continue without discharging (using `top_off`) or restart later
    (using `restart_top_off`).
    """
    capacity = battery.capacity
    eta_c = battery.charge_efficiency
    caps = slot_caps if slot_caps is not None else (battery.charge_kw,) * len(durations)
    top_99 = capacity * battery.soc_scale.to_stored(99) / 100
    top, band, hours = _active_top_off_hours(battery, initial, top_off)
    resume = early and initial >= top - EPS
    restart_top, restart_band, restart_hours = _active_top_off_hours(
        battery, top_99, top_off if restart_top_off is None else restart_top_off
    )
    in_top_off = (
        not early
        and initial >= top_99 - EPS
        and restart_top_off is not None
        and restart_hours != hours
    )
    ends = tuple(accumulate(durations))
    ends_arr = np.asarray(ends, dtype=np.float64)
    starts = (0.0, *ends[:-1])
    # Prefix sum of untapered storable energy and taper-limited max SOC envelope.
    cum_cap = (
        0.0,
        *accumulate(eta_c * cap * h for cap, h in zip(caps, durations, strict=True)),
    )
    max_soc = [initial]
    for cap, h in zip(caps, durations, strict=True):
        max_soc.append(_max_charge_soc(battery, max_soc[-1], cap, h))
    soc_cols = np.arange(_SOC, len(durations) * _WIDTH, _WIDTH, dtype=np.int32)
    dis_cols = np.arange(_DISCHARGE, len(durations) * _WIDTH, _WIDTH, dtype=np.int32)
    cap_one = np.array([capacity], dtype=np.float64)
    unconstrained: dict[
        tuple[float, float, tuple[float, ...]], tuple[NDArray[np.float64], float] | None
    ] = {}
    ramps: dict[
        tuple[float, float, tuple[float, ...], tuple[float, ...]],
        NDArray[np.float64] | None,
    ] = {}

    def get_ramp(
        ramp_top: float,
        ramp_hours: float,
        slot_hours: tuple[float, ...],
        ramp_caps: tuple[float, ...],
    ) -> NDArray[np.float64] | None:
        base_key = (ramp_top, ramp_hours, slot_hours)
        if base_key not in unconstrained:
            unconstrained[base_key] = _top_off_ramp(
                battery, ramp_top, slot_hours, ramp_hours
            )
        if (base := unconstrained[base_key]) is None:
            return None
        if min(ramp_caps, default=0.0) >= base[1]:
            return base[0]
        key = (ramp_top, ramp_hours, slot_hours, ramp_caps)
        if key not in ramps:
            solved = _top_off_ramp(battery, ramp_top, slot_hours, ramp_hours, ramp_caps)
            ramps[key] = None if solved is None else solved[0]
        return ramps[key]

    def patch_from(
        k: int, start: int, ramp_top: float, ramp: NDArray[np.float64]
    ) -> BoundPatch:
        ramp_len = k - start + 1
        cols = np.empty(k + 1 + ramp_len, dtype=np.int32)
        lo = np.empty(cols.size, dtype=np.float64)
        hi = np.empty(cols.size, dtype=np.float64)
        # Slots before `start` stay at or below `ramp_top`; `start..k` ramp to
        # full with zero discharge.
        cols[: k + 1] = soc_cols[: k + 1]
        lo[:start] = soc_floor
        hi[:start] = ramp_top
        lo[start : k + 1] = ramp
        hi[start : k + 1] = ramp
        cols[k + 1 :] = dis_cols[start : k + 1]
        lo[k + 1 :] = 0.0
        hi[k + 1 :] = 0.0
        return cols, lo, hi

    def continue_by(k: int) -> BoundPatch | None:
        """Bound continuing an active top-off from slot 0 without discharging."""
        if hours is None:
            if max_soc[k + 1] < capacity - EPS:
                return None
            cols = np.empty(k + 2, dtype=np.int32)
            lo = np.zeros(k + 2, dtype=np.float64)
            hi = np.zeros(k + 2, dtype=np.float64)
            cols[0] = soc_cols[k]
            lo[0] = hi[0] = capacity
            cols[1:] = dis_cols[: k + 1]
            return cols, lo, hi
        if ends[k] < hours - EPS or cum_cap[k + 1] < band - EPS:
            return None
        if (ramp := get_ramp(top, hours, durations[: k + 1], caps[: k + 1])) is None:
            return None
        return patch_from(k, 0, top, ramp)

    def restart_by(
        k: int,
        *,
        min_start: int,
        ramp_top: float,
        ramp_band: float,
        ramp_hours: float | None,
    ) -> BoundPatch | None:
        """Bound a schedule finishing at slot k, starting no earlier than `min_start`."""
        if ramp_hours is None:
            if max_soc[k + 1] < capacity - EPS:
                return None
            return soc_cols[k : k + 1], cap_one, cap_one
        # Like the tracker, count active hours from the top until a discharge, and
        # let stored energy rise from the top to full only as those hours pass.
        # The slot that reaches the top counts, so charging continues through it.
        start = k
        ramp = None
        while start >= min_start:
            if (
                ends[k] - starts[start] >= ramp_hours - EPS
                and cum_cap[k + 1] - cum_cap[start] >= ramp_band - EPS
            ):
                head_before = max_soc[start]
                if head_before >= ramp_top - EPS:
                    ramp_caps = caps[start : k + 1]
                elif max_soc[start + 1] >= ramp_top - EPS:
                    first_cap = max(
                        0.0,
                        (max_soc[start + 1] - ramp_top) / (eta_c * durations[start]),
                    )
                    ramp_caps = (first_cap, *caps[start + 1 : k + 1])
                else:
                    return None
                if (
                    ramp := get_ramp(
                        ramp_top, ramp_hours, durations[start : k + 1], ramp_caps
                    )
                ) is not None:
                    break
            start -= 1
        if ramp is None:
            return None
        return patch_from(k, start, ramp_top, ramp)

    continued = False

    def patches_by(k: int) -> tuple[BoundPatch, ...]:
        """Return candidate bound patches that finish a full charge at slot k."""
        nonlocal continued
        if resume:
            return (p,) if (p := continue_by(k)) is not None else ()
        if not in_top_off:
            p = restart_by(
                k, min_start=0, ramp_top=top, ramp_band=band, ramp_hours=hours
            )
            return (p,) if p is not None else ()
        out: list[BoundPatch] = []
        if (hours is None or not continued) and (p := continue_by(k)) is not None:
            out.append(p)
            continued = True
        if (
            p := restart_by(
                k,
                min_start=1,
                ramp_top=restart_top,
                ramp_band=restart_band,
                ramp_hours=restart_hours,
            )
        ) is not None:
            out.append(p)
        return tuple(out)

    limit_cut = limit + EPS if limit < np.inf else np.inf
    if resume and hours is not None:
        # An in-progress early top-off continues from slot 0 and finishes at the
        # earliest feasible slot, rather than sweeping the whole horizon.
        best: _Result | None = None
        floor = np.inf
        for k in range(bisect_left(ends, hours - EPS), due + 1):
            if (patch := continue_by(k)) is None:
                continue
            result = solve(patch, graded=False, cutoff=limit_cut)
            if result.success:
                if result.fun <= limit:
                    best = result
                break
            floor = min(floor, result.bound)
            if result.bound < np.inf:
                break
    elif exact_lp:
        # Pure LP: every relaxation is exact, so one sweep finds the optimum directly.
        best = None
        floor = np.inf
        for k in range(due + 1):
            for patch in patches_by(k):
                cut = min(limit, best.fun) if best is not None else limit
                relaxed = solve(
                    patch,
                    relaxed=True,
                    graded=False,
                    cutoff=cut + EPS if cut < np.inf else np.inf,
                )
                if not relaxed.success:
                    floor = min(floor, relaxed.bound)
                    if relaxed.bound == -np.inf:
                        break
                    continue
                if relaxed.fun <= limit and (best is None or relaxed.fun < best.fun):
                    x = read_x() if read_x is not None else relaxed.x
                    best = _Result("Optimal", relaxed.fun, x, relaxed.fun)
            if floor == -np.inf:
                break
        if best is not None:
            best = replace(best, bound=min(best.bound, floor))
    else:
        # Sweep LP relaxations, promoting any physically valid solution immediately
        # to tighten the bound cutoff for later candidates; then solve MILPs only
        # for remaining fractional candidates that can still beat `best` by > _MIP_GAP.
        ranked: list[tuple[float, BoundPatch]] = []
        best = None
        floor = np.inf
        for k in range(due + 1):
            for patch in patches_by(k):
                cut = min(limit, best.fun - _MIP_GAP) if best is not None else limit
                relaxed = solve(
                    patch,
                    relaxed=True,
                    graded=False,
                    cutoff=cut + EPS if cut < np.inf else np.inf,
                )
                if not relaxed.success:
                    floor = min(floor, relaxed.bound)
                    if relaxed.bound == -np.inf:
                        break
                    continue
                if relaxed.fun <= limit:
                    if relaxed.x is not None:
                        if best is None or relaxed.fun < best.fun:
                            best = relaxed
                    else:
                        ranked.append((relaxed.fun, patch))
            if floor == -np.inf:
                break
        if floor > -np.inf and ranked:
            ranked.sort(key=lambda option: option[0])
            for bound, patch in ranked:
                if bound > limit or (best is not None and bound >= best.fun - _MIP_GAP):
                    break
                result = solve(patch, graded=False)
                floor = min(floor, max(bound, result.bound))
                if result.success and (best is None or result.fun < best.fun):
                    best = result
                if not result.success and result.bound < np.inf:
                    break
        if best is not None:
            best = replace(best, bound=min(best.bound, floor))

    if best is not None or early:
        return best, best is not None
    if floor < np.inf:
        # The search was cut short, so a full charge may still fit in time.
        return _Result("Time limit reached before a full charge was planned"), False

    # Too late for the deadline: finish as soon as possible, charging toward it.
    for k in range(due + 1, len(durations)):
        for patch in patches_by(k):
            result = solve(patch)
            # Stop at a cut-off solve rather than finish later than needed.
            if result.success or result.bound < np.inf:
                return result, False
    # Without room for the whole top-off, it can at best progress from now.
    if hours is not None:
        cap_ramp = np.minimum(capacity, top + band * ends_arr / hours)
        return solve((soc_cols, np.full(soc_cols.size, soc_floor), cap_ramp)), False
    return solve(None), False


def optimize(slots: tuple[Slot, ...], battery: Battery) -> Plan:
    """Minimize net energy cost, crediting usable charge left at the horizon."""
    if not slots:
        raise NoPlanError("No current price interval")

    # Per interval: AC import, export, charge, discharge and PV spill (kWh),
    # end-of-interval stored energy (kWh), and shortfall below the target level (kWh).
    width = _WIDTH
    n_slots = len(slots)
    variables = width * n_slots
    last_soc = variables - width + _SOC
    scale = battery.soc_scale
    reserve = battery.reserve_energy
    initial = battery.capacity * scale.to_stored(battery.initial_soc) / 100
    soc_floor = min(initial, reserve)
    target = battery.capacity * battery.terminal_soc / 100
    shortfall_cap = max(0.0, target - soc_floor)
    durations = tuple(slot.hours for slot in slots)

    deadline = battery.maintenance_deadline
    credit = battery.full_charge_credit if deadline is None else None
    due = n_slots - 1 if credit is not None else -1
    goals: list[tuple[int, float]] = []
    if deadline is not None:
        # Use the last slot ending by the deadline, or the first if already overdue.
        due = next(
            (i for i in range(n_slots - 1, -1, -1) if slots[i].end <= deadline), 0
        )
        goals.append((due * width + _SOC, battery.capacity))
    goals.append((last_soc, target))

    # Binary direction flags are only needed where the LP relaxation could choose
    # simultaneous flows or discharge below the reserve before recovering:
    # - `buying` prevents simultaneous paid import with elective PV spill (or export
    #   if buy < sell); it is sparse and seeded upfront when applicable.
    # - `charging` prevents discharging below reserve before recovery, burning
    #   stored energy via simultaneous charge+discharge when wear does not outweigh
    #   deeply negative buy prices, or curtailing PV to discharge/export battery
    #   energy ahead of negative-buy slots. These are added lazily only for slots
    #   that actually violate physical invariants (escalating to all candidates on
    #   a second MIP round to avoid iterative re-solves on heavily negative days).
    suffix_min_buy = [0.0] * n_slots
    running_min = np.inf
    for i in range(n_slots - 1, -1, -1):
        if slots[i].buy < running_min:
            running_min = slots[i].buy
        suffix_min_buy[i] = running_min
    min_buy = suffix_min_buy[0]
    pv_burn_profitable = (
        battery.wear * battery.charge_efficiency
        + EPS * (3 * battery.charge_efficiency * battery.discharge_efficiency - 1)
        <= 0
    )
    burn_factor = 1 / battery.charge_efficiency - battery.discharge_efficiency
    bin_start = variables + len(goals)
    buying_cols: dict[int, int] = {}
    burn_candidates: list[int] = []
    next_col = bin_start
    for index, (slot, h) in enumerate(zip(slots, durations, strict=True)):
        pv = slot.pv_kw * h
        net_load = slot.load_kw * h - pv
        clipping = max(slot.pv_clipping_kw * h, pv - battery.inverter_kw * h, 0.0)
        spill_cap = max(clipping, -net_load)
        elective_spill = spill_cap > clipping
        if battery.import_kw > 0 and (
            (slot.buy < 0 and elective_spill)
            or (slot.buy < slot.sell and battery.export_kw > 0)
        ):
            buying_cols[index] = next_col
            next_col += 1
        s_min = suffix_min_buy[index]
        burn_profitable = s_min < 0 and battery.wear + s_min * burn_factor <= EPS
        spill_dump_profitable = elective_spill and (
            pv_burn_profitable
            or (
                battery.export_kw > 0
                and s_min
                + battery.charge_efficiency
                * (battery.wear - min(0.0, slot.sell) * battery.discharge_efficiency)
                <= EPS
            )
        )
        if burn_profitable or spill_dump_profitable:
            burn_candidates.append(index)
    below_reserve = initial < reserve
    exact_lp = not buying_cols and not burn_candidates and not below_reserve

    lower, upper, cost = np.zeros((3, next_col), dtype=np.float64)
    upper[bin_start:] = 1.0
    starts: list[int] = [0]
    cols: list[int] = []
    values: list[float] = []
    lhs: list[float] = []
    rhs: list[float] = []

    def constraint(
        coefficients: dict[int, float], hi: float, *, lo: float = -np.inf
    ) -> None:
        coefficients = {col: value for col, value in coefficients.items() if value}
        cols.extend(coefficients)
        values.extend(coefficients.values())
        starts.append(len(cols))
        lhs.append(lo)
        rhs.append(hi)

    discharge_loss = 1 / battery.discharge_efficiency
    discharge_cost = battery.wear / battery.discharge_efficiency + EPS
    taper_kw = battery.charge_kw - battery.absorption_kw
    clip_arr = np.empty(n_slots, dtype=np.float64)
    slot_meta: list[tuple[float, float, float, float, float]] = []
    for index, (slot, h) in enumerate(zip(slots, durations, strict=True)):
        offset = index * width
        imp, exp, chg, dis, spill, soc, short = range(offset, offset + width)
        pv = slot.pv_kw * h
        net_load = slot.load_kw * h - pv
        import_cap, export_cap = battery.import_kw * h, battery.export_kw * h
        bulk_cap, inverter_cap = battery.charge_kw * h, battery.inverter_kw * h
        clipping = max(slot.pv_clipping_kw * h, pv - inverter_cap, 0.0)
        spill_cap = max(clipping, -net_load)
        clip_arr[index] = clipping
        slot_meta.append((net_load, bulk_cap, inverter_cap, clipping, spill_cap))
        lower[spill] = clipping
        lower[soc] = soc_floor
        upper[offset : offset + width] = (
            import_cap,
            export_cap,
            bulk_cap,
            inverter_cap,
            spill_cap,
            battery.capacity,
            shortfall_cap,
        )
        cost[offset : offset + 5] = (
            slot.buy + EPS,
            -slot.sell + EPS,
            EPS,
            discharge_cost,
            2 * EPS,
        )
        # Prefer to hold the target level, using the range below it when it pays.
        cost[short] = _TARGET_SHORTFALL_COST * h
        if shortfall_cap > 0:
            constraint({soc: 1, short: 1}, np.inf, lo=target)

        constraint({imp: 1, exp: -1, chg: -1, dis: 1, spill: -1}, net_load, lo=net_load)
        balance = {soc: 1, chg: -battery.charge_efficiency, dis: discharge_loss}
        if index:
            balance[soc - width] = -1
        starting_energy = 0.0 if index else initial
        constraint(balance, starting_energy, lo=starting_energy)
        if pv > 0:
            constraint({dis: 1, spill: -1}, inverter_cap - pv)

        if (buying := buying_cols.get(index)) is not None:
            # Import can coexist with unavoidable clipping, not elective PV spill.
            constraint({imp: 1, buying: -import_cap}, 0)
            if export_cap > 0:
                constraint({exp: 1, buying: export_cap}, export_cap)
            if spill_cap > clipping:
                constraint({spill: 1, buying: spill_cap - clipping}, spill_cap)
            surplus = net_load + clipping
            constraint({imp: 1, chg: -1, spill: -1, buying: -surplus}, -clipping)

        # Hold the bulk rate to 90%, then taper linearly to the absorption rate.
        slope = taper_kw * h / (0.1 * battery.capacity)
        if slope > 0:
            constraint({chg: 1, soc: slope}, bulk_cap + slope * battery.capacity * 0.9)

    # Value stored kWh at what it would cost to charge them again at the cheapest
    # import rate, discounted so known savings take precedence.
    cost[last_soc] = -max(
        0.0,
        min_buy * _TERMINAL_VALUE_FACTOR / battery.charge_efficiency,
    )
    # Soften SOC goals with prioritized slack so unreachable targets degrade cleanly:
    # the deadline SOC, if no full charge fits, takes precedence over the reserve.
    unit_bound = (
        max(abs(slot.buy) + abs(slot.sell) for slot in slots) + battery.wear + 1.0
    ) / min(battery.charge_efficiency, battery.discharge_efficiency)
    for priority, (soc_index, energy) in enumerate(reversed(goals), start=1):
        slack = variables + priority - 1
        upper[slack] = max(0.0, energy - soc_floor)
        cost[slack] = 4.0 * (2**priority) * unit_bound
        constraint({soc_index: 1, slack: 1}, np.inf, lo=energy)

    # Load the model once; solves only change modified variable bounds, the deadline
    # goal, and lazy charging flags, so HiGHS starts from the previous basis.
    model = highspy.HighsLp()
    model.num_col_, model.num_row_ = next_col, len(lhs)
    model.col_cost_ = cost
    model.col_lower_, model.col_upper_ = lower, upper
    model.row_lower_ = np.asarray(lhs, dtype=np.float64)
    model.row_upper_ = np.asarray(rhs, dtype=np.float64)
    if next_col > bin_start:
        model.integrality_ = [highspy.HighsVarType.kContinuous] * bin_start + [
            highspy.HighsVarType.kInteger
        ] * (next_col - bin_start)
    matrix = model.a_matrix_
    matrix.format_ = highspy.MatrixFormat.kRowwise
    matrix.num_col_, matrix.num_row_ = next_col, len(lhs)
    matrix.start_ = np.asarray(starts, dtype=np.int32)
    matrix.index_ = np.asarray(cols, dtype=np.int32)
    matrix.value_ = np.asarray(values, dtype=np.float64)
    highs = highspy.Highs()  # type: ignore[no-untyped-call]
    for option, setting in _SOLVER_OPTIONS.items():
        highs.setOptionValue(option, setting)
    highs.passModel(model)
    stop = monotonic() + _TIME_LIMIT
    goal_row, deadline_goal = len(lhs) - 1, lhs[-1]

    charging_cols: dict[int, int] = {}
    num_cols = next_col
    empty_idx = np.empty(0, dtype=np.int32)
    empty_val = np.empty(0, dtype=np.float64)

    def add_row(
        coefficients: dict[int, float], hi: float, *, lo: float = -np.inf
    ) -> None:
        items = [(c, v) for c, v in coefficients.items() if v]
        idx = np.array([c for c, _ in items], dtype=np.int32)
        val = np.array([v for _, v in items], dtype=np.float64)
        highs.addRow(lo, hi, idx.size, idx, val)

    def add_charging(index: int) -> None:
        nonlocal num_cols
        charging = charging_cols[index] = num_cols
        highs.addCol(0.0, 0.0, 1.0, 0, empty_idx, empty_val)
        highs.changeColIntegrality(charging, highspy.HighsVarType.kInteger)
        num_cols += 1
        offset = index * width
        _, exp, chg, dis, spill, soc, _ = range(offset, offset + width)
        net_load, bulk_cap, inverter_cap, clipping, spill_cap = slot_meta[index]
        add_row({chg: 1, charging: -bulk_cap}, 0.0)
        add_row({dis: 1, charging: inverter_cap}, inverter_cap)
        if spill_cap > clipping:
            # Never curtail free PV just to discharge or export battery energy.
            add_row({spill: 1, charging: -(spill_cap - clipping)}, clipping)
        add_row({dis: 1, exp: -1, spill: -1, charging: net_load + clipping}, net_load)
        if below_reserve:
            add_row({soc: 1, charging: reserve - initial}, np.inf, lo=reserve)

    def violations(
        x: NDArray[np.float64],
    ) -> tuple[NDArray[np.intp], NDArray[np.intp], NDArray[np.intp]]:
        rows = x[:variables].reshape(n_slots, width)
        imp, exp, chg, dis, spill, soc = (
            rows[:, 0],
            rows[:, 1],
            rows[:, 2],
            rows[:, 3],
            rows[:, 4],
            rows[:, 5],
        )
        elective = spill - clip_arr
        bad_buy = np.flatnonzero((imp > EPS) & ((exp > EPS) | (elective > EPS)))
        bad_burn = np.flatnonzero((dis > EPS) & ((chg > EPS) | (elective > EPS)))
        bad_res = (
            np.flatnonzero((dis > EPS) & (soc < reserve - EPS))
            if below_reserve
            else np.empty(0, dtype=np.intp)
        )
        return bad_buy, bad_burn, bad_res

    cur_lo = lower[:variables].copy()
    cur_hi = upper[:variables].copy()
    work_lo = lower[:variables].copy()
    work_hi = upper[:variables].copy()
    touched = np.zeros(variables, dtype=bool)
    dirty = np.empty(0, dtype=np.int32)
    cur_graded = True
    warm = False

    def apply_bounds(patch: BoundPatch | None) -> None:
        """Push only the columns whose bounds changed since the previous solve."""
        nonlocal dirty
        if dirty.size:
            work_lo[dirty] = lower[dirty]
            work_hi[dirty] = upper[dirty]
        if patch is None:
            candidates = dirty
            dirty = np.empty(0, dtype=np.int32)
        else:
            patch_cols, patch_lo, patch_hi = patch
            work_lo[patch_cols] = patch_lo
            work_hi[patch_cols] = patch_hi
            if not dirty.size:
                candidates = patch_cols
            elif dirty.size == 1 and patch_cols.size == 1:
                candidates = (
                    dirty
                    if dirty[0] == patch_cols[0]
                    else np.array((dirty[0], patch_cols[0]), dtype=np.int32)
                )
            else:
                touched[dirty] = True
                new_mask = ~touched[patch_cols]
                touched[dirty] = False
                candidates = (
                    np.concatenate((dirty, patch_cols[new_mask]))
                    if np.any(new_mask)
                    else dirty
                )
            dirty = patch_cols
        if not candidates.size:
            return
        changed = candidates[
            (work_lo[candidates] != cur_lo[candidates])
            | (work_hi[candidates] != cur_hi[candidates])
        ]
        if not changed.size:
            return
        new_lo = work_lo[changed]
        new_hi = work_hi[changed]
        cur_lo[changed] = new_lo
        cur_hi[changed] = new_hi
        if changed.size == 1:
            highs.changeColBounds(int(changed[0]), float(new_lo[0]), float(new_hi[0]))
        else:
            highs.changeColsBounds(changed.size, changed, new_lo, new_hi)

    def read_x() -> NDArray[np.float64]:
        return np.asarray(highs.getSolution().col_value, dtype=np.float64)

    cur_relaxed: bool | None = None
    cur_presolve: str | None = None
    cur_bound: float = np.inf

    def run(
        *, relaxed: bool, min_time: float = 0.0, cutoff: float = np.inf
    ) -> highspy.HighsModelStatus:
        """Solve the relaxation or the MILP within the plan's remaining time."""
        nonlocal cur_relaxed, cur_presolve, cur_bound
        remaining = stop - monotonic()
        if min_time <= 0.0 and remaining <= 0.0:
            return highspy.HighsModelStatus.kTimeLimit
        highs.setOptionValue("time_limit", max(min_time, remaining))
        bound = cutoff if relaxed else np.inf
        if bound != cur_bound:
            highs.setOptionValue("objective_bound", bound)
            cur_bound = bound
        if not exact_lp and relaxed != cur_relaxed:
            highs.setOptionValue("solve_relaxation", relaxed)
            cur_relaxed = relaxed
        presolve = "off" if relaxed and warm else "choose"
        if presolve != cur_presolve:
            highs.setOptionValue("presolve", presolve)
            cur_presolve = presolve
        highs.run()
        return highs.getModelStatus()

    burn_added = False
    reserve_escalated = False

    def add_charging_violations(
        bad_burn: NDArray[np.intp],
        bad_res: NDArray[np.intp],
        *,
        escalate_res: bool,
    ) -> bool:
        nonlocal burn_added, reserve_escalated
        added = False
        if bad_burn.size:
            # Add all burn/spill candidates once so tied negative-price slots
            # cannot shift violations across repeated MIP rounds.
            targets: Iterable[int] = (
                (*map(int, bad_burn), *burn_candidates)
                if not burn_added
                else map(int, bad_burn)
            )
            burn_added = True
            for i in targets:
                if i not in charging_cols:
                    add_charging(i)
                    added = True
        if bad_res.size:
            unadded = [int(i) for i in bad_res if int(i) not in charging_cols]
            if unadded:
                targets_r: Iterable[int] = (
                    range(n_slots)
                    if escalate_res and not reserve_escalated
                    else unadded
                )
                if escalate_res:
                    reserve_escalated = True
                for i in targets_r:
                    if i not in charging_cols:
                        add_charging(i)
                        added = True
        return added

    def solve(
        patch: BoundPatch | None,
        *,
        relaxed: bool = False,
        graded: bool = True,
        cutoff: float = np.inf,
    ) -> _Result:
        nonlocal cur_graded, warm
        # A full charge that is planned in time replaces the deadline SOC goal,
        # which is the last constraint added.
        if deadline is not None and graded != cur_graded:
            highs.changeRowBounds(
                goal_row, deadline_goal if graded else -np.inf, np.inf
            )
            cur_graded = graded
        apply_bounds(patch)

        while True:
            # Solve the LP relaxation first. It is exact for pure LPs and usually
            # physically valid (hence MILP-optimal) even when binaries are needed.
            status = run(relaxed=True, cutoff=cutoff)
            if status != highspy.HighsModelStatus.kOptimal:
                if status == highspy.HighsModelStatus.kObjectiveBound:
                    return _Result("Objective bound", bound=cutoff)
                infeasible = status == highspy.HighsModelStatus.kInfeasible
                return _Result(
                    highs.modelStatusToString(status),
                    bound=np.inf if infeasible else -np.inf,
                )
            warm = True
            objective = highs.getInfo().objective_function_value
            if exact_lp:
                if relaxed:
                    return _Result("Optimal", objective, bound=objective)
                return _Result("Optimal", objective, read_x(), objective)
            relaxation = read_x()
            bad_buy, bad_burn, bad_res = violations(relaxation)
            if not bad_buy.size and not bad_burn.size and not bad_res.size:
                return _Result("Optimal", objective, relaxation, objective)
            if relaxed:
                return _Result("Optimal", objective, bound=objective)

            added = add_charging_violations(bad_burn, bad_res, escalate_res=False)
            if added:
                warm = False
            # HiGHS would first try to complete the fractional relaxation as a
            # starting solution, which can take seconds, so clear it but keep its
            # basis for the next relaxation when the model dimensions didn't grow.
            basis = highs.getBasis() if not added else None
            highs.clearSolver()
            status = run(relaxed=False, cutoff=cutoff)
            info, solution = highs.getInfo(), highs.getSolution()
            # Keep the best schedule found if the time limit stops the search. The
            # dual bound, never below the relaxation, shows how far off it can be.
            bound = (
                np.inf
                if status == highspy.HighsModelStatus.kInfeasible
                else max(objective, info.mip_dual_bound)
            )
            if solution.value_valid and status in (
                highspy.HighsModelStatus.kOptimal,
                highspy.HighsModelStatus.kTimeLimit,
            ):
                mip_fun = info.objective_function_value
                mip_x = np.asarray(solution.col_value, dtype=np.float64)
                # Polish continuous flows with fixed integer flags so primal
                # heuristics stopping within mip_abs_gap cannot leave simultaneous flows.
                binary = np.arange(bin_start, num_cols, dtype=np.int32)
                fixed_bins = np.rint(mip_x[binary])
                highs.changeColsBounds(binary.size, binary, fixed_bins, fixed_bins)
                if basis is not None:
                    highs.setBasis(basis)
                if (
                    run(relaxed=True, min_time=0.05)
                    == highspy.HighsModelStatus.kOptimal
                ):
                    polished_fun = highs.getInfo().objective_function_value
                    if polished_fun <= mip_fun + EPS:
                        mip_fun = min(mip_fun, polished_fun)
                        mip_x = read_x()
                highs.changeColsBounds(
                    binary.size,
                    binary,
                    np.zeros(binary.size, dtype=np.float64),
                    np.ones(binary.size, dtype=np.float64),
                )
                if basis is not None:
                    highs.setBasis(basis)
                _, new_burn, new_res = violations(mip_x)
                has_unadded = any(
                    int(i) not in charging_cols for i in (*new_burn, *new_res)
                )
                if has_unadded:
                    if status == highspy.HighsModelStatus.kOptimal:
                        add_charging_violations(new_burn, new_res, escalate_res=True)
                        warm = False
                        continue
                    return _Result(highs.modelStatusToString(status), bound=bound)
                return _Result(highs.modelStatusToString(status), mip_fun, mip_x, bound)
            if basis is not None:
                highs.setBasis(basis)
            return _Result(highs.modelStatusToString(status), bound=bound)

    slot_caps = tuple(
        min(
            battery.charge_kw,
            max(
                0.0,
                battery.import_kw
                + slot.pv_kw
                - max(slot.pv_clipping_kw, slot.pv_kw - battery.inverter_kw, 0.0)
                - slot.load_kw,
            ),
        )
        for slot in slots
    )
    top_off = battery.top_off_hours if deadline is not None else None
    early = False
    full_charge_cost: float | None = None
    if deadline is not None:
        result, on_time = _plan_full_charge(
            battery,
            durations,
            initial,
            top_off,
            due,
            soc_floor,
            solve,
            restart_top_off=battery.restart_top_off_hours,
            slot_caps=slot_caps,
            exact_lp=exact_lp,
            read_x=read_x,
        )
        assert result is not None
        # Learn only from solves that finished within the accepted gap.
        if (
            on_time
            and battery.measure_full_charge_cost
            and result.proven
            and (baseline := solve(None, graded=False)).proven
        ):
            full_charge_cost = max(0.0, result.fun - baseline.fun)
    else:
        result = solve(None)
        if credit is not None and result.proven and result.x is not None:
            _, _, early_hours = _active_top_off_hours(
                battery, initial, battery.top_off_hours
            )
            if (
                early_hours is None
                and float(result.x[_SOC:variables:width].max())
                >= battery.capacity - EPS
            ):
                # The ordinary plan already reaches 100% with zero extra cost.
                early, full_charge_cost = True, 0.0
                top_off = battery.top_off_hours
            else:
                # Take an early full charge when it costs no more than it is worth.
                tolerance = 1e-4 * max(1.0, abs(result.fun))
                full, _ = _plan_full_charge(
                    battery,
                    durations,
                    initial,
                    battery.top_off_hours,
                    due,
                    soc_floor,
                    solve,
                    slot_caps=slot_caps,
                    early=True,
                    limit=result.fun + credit + tolerance,
                    exact_lp=exact_lp,
                    read_x=read_x,
                )
                if full is not None and full.proven:
                    extra = full.fun - result.fun
                    if extra <= credit + tolerance:
                        result, early, full_charge_cost = full, True, max(0.0, extra)
                        top_off = battery.top_off_hours
    if result.x is None:
        raise NoPlanError(result.message)
    if result.gap > _TIME_LIMIT_GAP:
        raise NoPlanError(
            f"Time limit reached with a plan up to {result.gap:.2f} EUR"
            " above the best possible"
        )
    solution: NDArray[np.float64] = result.x[:variables]

    steps = []
    for slot, h, row in zip(slots, durations, solution.reshape(-1, width), strict=True):
        grid_import, grid_export, charge, discharge, curtailed_pv = (
            max(0.0, float(energy)) / h for energy in row[:5]
        )
        steps.append(
            Dispatch(
                slot,
                grid_import,
                grid_export,
                charge,
                discharge,
                curtailed_pv,
                scale.to_reported(float(row[5]) * 100 / battery.capacity),
            )
        )
    return Plan(
        tuple(steps),
        scale.to_reported(battery.terminal_soc),
        battery.initial_soc,
        scale.discharge_floor(battery.minimum_soc),
        deadline,
        top_off,
        early,
        full_charge_cost,
    )
