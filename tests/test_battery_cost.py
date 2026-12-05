"""Verify measured battery cost, accounting and persistence."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from custom_components.metis_planner.battery_cost import (
    BatteryCostTracker,
    CostEstimate,
    Inventory,
)
from custom_components.metis_planner.forecast import PricedInterval
from custom_components.metis_planner.storage import entry_store
from tests.common import ENTRY_ID, async_write_stores, config_entry

START = datetime(2026, 12, 7, tzinfo=UTC)
STEP = timedelta(minutes=5)


def _entry(
    *,
    invert: bool = False,
    capacity: float = 10,
    charge_efficiency: float = 80,
) -> ConfigEntry:
    return config_entry(
        {
            "soc": "sensor.soc",
            "load": "sensor.house",
            "battery_power": "sensor.battery",
            "invert_battery_power": invert,
            "pv_power": "sensor.solar",
            "capacity": capacity,
            "charge_efficiency": charge_efficiency,
            "discharge_efficiency": 90,
            "wear": 0.01,
        },
        entry_id=ENTRY_ID,
    )


@pytest.mark.asyncio
async def test_blends_grid_and_solar_cost_and_converts_to_ac(
    make_hass: Callable[[], HomeAssistant],
) -> None:
    hass = make_hass()
    tracker = BatteryCostTracker(hass, _entry())
    prices = (
        PricedInterval(START - STEP, START, 0.1, 0.15, 0.20, 0.1),
        PricedInterval(START, START + STEP / 2, 0.1, 0.15, 0.24, 0.1),
        PricedInterval(START + STEP / 2, START + STEP, 0.2, 0.25, 0.40, 0.2),
    )
    # No guessed acquisition price for the starting charge.
    assert tracker.update(START, 20, 4, 0, prices) == CostEstimate(None, 0)
    # 4 kW DC needs 5 kW AC, of which half is solar. The mixed buy rate is .32.
    cost = tracker.update(START + STEP, 40, 4, 2.5, prices)
    assert cost.value == pytest.approx((0.32 / 2 / 0.8 + 0.01) / 0.9)
    assert cost.priced_fraction == 0.5
    # Another 20 points all from PV, even if there is no current grid price.
    cost = tracker.update(START + 2 * STEP, 60, 4, 5, ())
    expected = (0.1 + 0.01) / 0.9
    assert cost.value == pytest.approx(expected)
    assert cost.priced_fraction == pytest.approx(2 / 3)
    cost = tracker.update(START + 3 * STEP, 30, -4, 0, ())
    assert cost.value == pytest.approx(expected)
    assert cost.priced_fraction == pytest.approx(2 / 3)

    await async_write_stores(hass)
    restored = make_hass()
    tracker = BatteryCostTracker(restored, _entry())
    await tracker.async_load()
    # A gain while offline adds unknown inventory, not free solar.
    cost = tracker.update(START + timedelta(hours=1), 40, 4, 5, ())
    assert cost.value == pytest.approx(expected)
    assert cost.priced_fraction == pytest.approx(0.5)
    emptied = tracker.update(START + timedelta(hours=1) + STEP, 0, -4, 0, ())
    assert emptied == CostEstimate()
    # BMS jitter from 0% while idle leaves stored energy unpriced.
    assert tracker.update(START + timedelta(hours=1) + 2 * STEP, 2, 0, 0, ()) == (
        CostEstimate(None, 0.0)
    )


@pytest.mark.asyncio
async def test_paid_charging_and_gaps_do_not_invent_costs(
    make_hass: Callable[[], HomeAssistant],
) -> None:
    hass = make_hass()
    tracker = BatteryCostTracker(hass, _entry())
    prices = (PricedInterval(START, START + 2 * STEP, -0.7, -0.5, -0.4, -0.7),)
    tracker.update(START, 0, None, None, prices)
    cost = tracker.update(START + STEP, 10, 4, 0, prices)
    expected = (-0.4 / 0.8 + 0.01) / 0.9
    assert cost.value == pytest.approx(expected)
    assert cost.priced_fraction == 1

    # Missing solar or load.
    cost = tracker.update(START + 2 * STEP, 20, 4, None, prices)
    assert cost.value == pytest.approx(expected)
    assert cost.priced_fraction == 0.5
    # No published price.
    cost = tracker.update(START + 3 * STEP, 30, 4, 0, prices)
    assert cost.priced_fraction == pytest.approx(1 / 3)
    later = (PricedInterval(START + 5 * STEP, START + 7 * STEP, 0, 0, 0, 0),)
    # The price starts in the future.
    assert tracker.update(START + 4 * STEP, 40, 4, 0, later).priced_fraction == 0.25
    # Missed refresh.
    assert tracker.update(START + 6 * STEP, 50, 4, 5, later).priced_fraction == 0.2
    assert tracker.update(START + 7 * STEP, None, None, None, later) == CostEstimate()
    # Do not bridge invalid SOC.
    cost = tracker.update(START + 8 * STEP, 60, 4, 5, later)
    assert cost.value == pytest.approx(expected)
    assert cost.priced_fraction == pytest.approx(1 / 6)


@pytest.mark.asyncio
async def test_incompatible_or_invalid_persisted_inventory(
    make_hass: Callable[[], HomeAssistant], caplog
) -> None:
    hass = make_hass()
    store = entry_store(hass, ENTRY_ID, "battery_cost")
    scope = (
        "sensor.soc",
        "sensor.battery",
        False,
        "sensor.solar",
        False,
        "sensor.house",
        False,
        80,
    )
    await store.async_save({"scope": scope, "inventory": (50, 50, 0.25)})

    async def restored_cost(**changes: float) -> float | None:
        tracker = BatteryCostTracker(hass, _entry(**changes))
        await tracker.async_load()
        return tracker.update(START, 50, 4, 0, ()).value

    # Changing rated capacity keeps cost history; changing sign or efficiency resets it.
    assert await restored_cost(capacity=20) == pytest.approx((0.25 + 0.01) / 0.9)
    assert await restored_cost(charge_efficiency=90) is None
    assert await restored_cost(invert=True) is None

    await store.async_save({"scope": scope, "inventory": (20, 30, 0.25)})
    assert await restored_cost() is None
    assert "Could not restore battery energy cost" in caplog.text


@pytest.mark.asyncio
async def test_unchanged_soc_idle_rise_and_mid_window_price_gap(
    make_hass: Callable[[], HomeAssistant],
) -> None:
    # Unchanged SOC returns the exact Inventory without 1-ULP rounding drift or saves.
    inv = Inventory(22, 15, 0.2)
    assert inv.scaled(22) is inv

    hass = make_hass()
    tracker = BatteryCostTracker(hass, _entry())
    prices = (PricedInterval(START, START + STEP, 0.1, 0.15, 0.20, 0.1),)
    tracker.update(START, 22, 0, 0, prices)
    with patch.object(tracker._store, "schedule") as schedule:
        tracker.update(START + STEP, 22, 0, 0, prices)
        schedule.assert_not_called()

    # Idle SOC rise on a priced non-empty battery preserves priced_fraction and average.
    tracker2 = BatteryCostTracker(hass, _entry())
    p2 = (
        PricedInterval(START, START + 2 * STEP, 0.1, 0.15, 0.20, 0.1),
        PricedInterval(
            START + 2 * STEP,
            START + 2 * STEP + STEP / 4,
            0.1,
            0.15,
            0.20,
            0.1,
        ),
        # Gap from START+2.25*STEP to START+2.5*STEP inside the charging window.
        PricedInterval(
            START + 2 * STEP + STEP / 2,
            START + 3 * STEP,
            0.1,
            0.15,
            0.20,
            0.1,
        ),
    )
    tracker2.update(START, 25, 4, 0, p2)
    priced = tracker2.update(START + STEP, 50, 4, 0, p2)
    assert priced.priced_fraction == pytest.approx(0.5)
    idle_rise = tracker2.update(START + 2 * STEP, 55, 0, 0, p2)
    assert idle_rise == priced

    # A mid-window price gap leaves the charged energy unpriced instead of extrapolating.
    gap_charge = tracker2.update(START + 3 * STEP, 65, 4, 0, p2)
    assert gap_charge.value == pytest.approx(priced.value)
    assert gap_charge.priced_fraction == pytest.approx(27.5 / 65)
