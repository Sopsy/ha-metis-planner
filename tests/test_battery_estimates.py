"""Check the battery duration estimates against known energy balances."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from math import log

import pytest

from custom_components.metis_planner.battery_estimates import (
    backup_runtime,
    time_to_full,
)
from custom_components.metis_planner.const import QUARTER
from custom_components.metis_planner.forecast import SolarForecast
from custom_components.metis_planner.optimizer import Battery, SocScale

START = datetime(2026, 12, 7, 6, tzinfo=UTC)
BATTERY = Battery(10, 50, 10, 50, 5, 5, 3, 6, 5, 0.9, 0.8, 0)


def test_backup_extrapolates_household_load_without_extrapolating_solar() -> None:
    load = {START + i * QUARTER: 0.05 for i in range(192)}
    solar = SolarForecast([(START, 1), (START + QUARTER, 0)], BATTERY.inverter_kw)
    assert backup_runtime(BATTERY, START, load, None, None) == pytest.approx(64)
    assert backup_runtime(BATTERY, START, load, solar, None) == pytest.approx(67.67)


def test_backup_caps_solar_charging_and_available_discharge() -> None:
    load = {START: 1, START + QUARTER: 2}
    # Inverter clipping caps 7 kW solar to 5 kW (4 kW surplus after 1 kW load),
    # adding 0.9 kWh stored instead of 1.35 kWh despite a 10 kW charger.
    clipped_battery = replace(
        BATTERY, capacity=100, initial_soc=50, charge_kw=10, inverter_kw=5
    )
    clipped_solar = SolarForecast([(START, 7), (START + QUARTER, 0)], 5)
    assert backup_runtime(
        clipped_battery, START, load, clipped_solar, None
    ) == pytest.approx(0.5 + (40.9 - 0.625) * 0.8 / 1.5)

    # Upper-SOC taper caps 6 kW surplus at 95% SOC to 4 kW instead of 5 kW.
    tapered_battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=95,
        charge_kw=5,
        absorption_kw=3,
        inverter_kw=10,
    )
    unclipped_solar = SolarForecast([(START, 7), (START + QUARTER, 0)], 10)
    assert backup_runtime(
        tapered_battery, START, load, unclipped_solar, None
    ) == pytest.approx(0.5 + (85.9 - 0.625) * 0.8 / 1.5)

    assert backup_runtime(BATTERY, START, {START: 6}, clipped_solar, None) == 0


@pytest.mark.parametrize("load", [{}, {START: 0}])
def test_backup_needs_a_usable_demand_estimate(load) -> None:
    assert backup_runtime(BATTERY, START, load, None, None) is None


def test_time_to_full_integrates_taper_and_current_power_limits() -> None:
    assert time_to_full(BATTERY, 1, 0) == pytest.approx((4 / 5 + log(5 / 3) / 2) / 0.9)
    # Grid headroom is 3 kW until solar adds 1 kW.
    assert time_to_full(BATTERY, 3, 0) == pytest.approx(5 / 3 / 0.9)
    assert time_to_full(BATTERY, 3, 1) == pytest.approx(
        (4.5 / 4 + log(4 / 3) / 2) / 0.9
    )


def test_time_to_full_unavailable_without_charging_headroom() -> None:
    assert time_to_full(BATTERY, 6, 0) is None
    assert time_to_full(replace(BATTERY, initial_soc=100), 6, 0) == 0.0


def test_measured_top_off_uses_stored_energy_and_actual_charge_headroom() -> None:
    battery = replace(
        BATTERY,
        capacity=100,
        initial_soc=99,
        charge_kw=15,
        absorption_kw=15,
        import_kw=16,
        charge_efficiency=1,
        discharge_efficiency=1,
        top_off_hours=2,
        soc_scale=SocScale(50).with_top_off(100, 30),
    )
    load = {START: 5}
    assert backup_runtime(battery, START, load, None, None) == pytest.approx(12)
    assert time_to_full(battery, 1, 0) == pytest.approx(2)
    assert time_to_full(battery, 6, 0) == pytest.approx(3)
    assert time_to_full(replace(battery, charge_efficiency=0.8), 1, 0) == pytest.approx(
        2.5
    )

    # Half of the missing 30 kWh has been added while the battery still reports 99%.
    charging = replace(battery, top_off_hours=1, soc_scale=SocScale(50, (99, 85)))
    assert backup_runtime(charging, START, load, None, None) == pytest.approx(15)
    assert time_to_full(charging, 1, 0) == pytest.approx(1)
    # A top-off that outlasts its measured energy keeps the remaining learned time.
    lagging = replace(battery, top_off_hours=0.25, soc_scale=SocScale(50, (99, 98)))
    assert time_to_full(lagging, 1, 0) == pytest.approx(0.25)


def test_backup_in_horizon_exhaustion_partial_first_slot_and_live_pv() -> None:
    # 10 kWh at 15% SOC with 10% min => 0.5 kWh stored => 0.4 kWh AC usable.
    low = replace(BATTERY, initial_soc=15)
    load = {START: 4.0, START + QUARTER: 4.0}
    # Runs out within the first quarter: 0.4 kWh / 4 kW = 0.1 h.
    assert backup_runtime(low, START, load, None, None) == pytest.approx(0.1)

    # Partial first slot (10 minutes remaining) with 2 kW load consumes 2/6 / 0.8 kWh stored.
    now = START + timedelta(minutes=5)
    medium = replace(BATTERY, initial_soc=15)
    load2 = {START: 2.0, START + QUARTER: 2.0}
    assert backup_runtime(medium, now, load2, None, None) == pytest.approx(0.2)

    # Live PV overrides solar forecast for the remainder of the current quarter.
    solar = SolarForecast([(START, 0.0), (START + QUARTER, 0.0)], BATTERY.inverter_kw)
    assert backup_runtime(low, now, load2, solar, live_pv_kw=2.0) == pytest.approx(
        1 / 6 + 0.4 / 2.0
    )

    # reported_empty == 100 blocks discharge immediately; time_to_full combines bulk + top-off.
    blocked = replace(BATTERY, initial_soc=100, soc_scale=SocScale(100))
    assert backup_runtime(blocked, START, {START: 1.0}, None, None) == 0.0
    combined = replace(
        BATTERY,
        capacity=100,
        initial_soc=50,
        charge_kw=10,
        absorption_kw=10,
        import_kw=15,
        charge_efficiency=1.0,
        top_off_hours=2.0,
        soc_scale=SocScale(0, (99, 90)),
    )
    # 50% -> 99% (4500/99 -> 90 kWh at 10 kW = 49/11 h) + 2.0 h top-off = 71/11 h.
    assert time_to_full(combined, 1.0, 0.0) == pytest.approx(71 / 11)
