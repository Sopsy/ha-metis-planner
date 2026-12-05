"""Check the battery duration estimates against known energy balances."""

from dataclasses import replace
from datetime import UTC, datetime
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
    solar = SolarForecast([(START, 7)], BATTERY.inverter_kw)
    load = {START: 1, START + QUARTER: 2}
    # First-quarter solar is clipped to 5 kW, and taper caps charging near 100% to 3.2 kW.
    battery = replace(BATTERY, initial_soc=99)
    assert backup_runtime(battery, START, load, solar, None) == pytest.approx(
        0.5 + 9 * 0.8 / 1.5
    )
    assert backup_runtime(BATTERY, START, {START: 6}, solar, None) == 0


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
