"""Check that meter readings are normalized before they reach the models."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State

from custom_components.metis_planner.meter import (
    async_track_meter,
    available,
    energy_kwh,
    power_kw,
    sensor_number,
    voltage_volts,
)
from tests.common import ENTRY_ID, config_entry


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        ("3000", "Wh", 3),
        ("0", "kWh", 0),
        ("-1", "kWh", None),
        ("2", "kW", None),
        ("unknown", "kWh", None),
        ("inf", "kWh", None),
        (None, None, None),
    ],
)
def test_energy_units_and_invalid_readings(value, unit, expected) -> None:
    state = (
        State("sensor.meter", value, {"unit_of_measurement": unit}) if value else None
    )
    assert energy_kwh(state) == expected


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        ("3300", "mV", 3.3),
        ("660", "V", 660),
        ("0", "V", None),
        ("3.3", "kV", None),
        ("3.3", None, None),
    ],
)
def test_voltage_units_and_invalid_readings(value, unit, expected) -> None:
    attributes = {"unit_of_measurement": unit} if unit else {}
    assert voltage_volts(State("sensor.voltage", value, attributes)) == expected


def test_power_units_and_sign() -> None:
    def state(value: str, unit: str | None = "W") -> State:
        return State(
            "sensor.power", value, {"unit_of_measurement": unit} if unit else {}
        )

    assert power_kw(state("1500")) == 1.5
    assert power_kw(state("2", "kW")) == 2
    assert power_kw(state("2", "kWh")) is None
    assert power_kw(state("-1500")) is None
    assert power_kw(state("-1500"), invert=True) == 1.5
    assert power_kw(state("-1500"), signed=True) == -1.5
    assert power_kw(state("1500"), signed=True, invert=True) == -1.5
    assert power_kw(state("1500"), invert=True) is None
    assert power_kw(state("1500", None)) is None


def test_available_and_sensor_number() -> None:
    assert not available(None)
    assert not available(State("sensor.x", STATE_UNAVAILABLE))
    assert not available(State("sensor.x", STATE_UNKNOWN))
    assert available(State("sensor.x", "42"))

    assert sensor_number(None) is None
    assert sensor_number(State("sensor.x", STATE_UNAVAILABLE)) is None
    assert sensor_number(State("sensor.x", "nan")) is None
    assert sensor_number(State("sensor.x", "inf")) is None
    assert sensor_number(State("sensor.x", "bad")) is None
    assert sensor_number(State("sensor.x", "12.5")) == 12.5


@pytest.mark.asyncio
async def test_track_meter_seeds_captures_repeats_removals_and_unloads(
    make_hass: Callable[[], HomeAssistant],
) -> None:
    hass = make_hass()
    start = datetime(2026, 12, 7, 12, tzinfo=UTC)
    entity = "sensor.power"
    hass.states.async_set(
        entity, "1000", {"unit_of_measurement": "W"}, timestamp=start.timestamp()
    )

    seeded: list[tuple[datetime, float | None, datetime | None]] = []
    unseeded: list[tuple[datetime, float | None, datetime | None]] = []
    entry = config_entry({}, entry_id=ENTRY_ID)
    async_track_meter(
        hass,
        entry,
        entity,
        power_kw,
        lambda at, val, prev: seeded.append((at, val, prev)),
        seed=True,
    )
    async_track_meter(
        hass,
        entry,
        entity,
        power_kw,
        lambda at, val, prev: unseeded.append((at, val, prev)),
        seed=False,
    )
    assert seeded == [(start, 1.0, None)]
    assert unseeded == []

    # Repeated identical value emits a state_reported event with previous timestamp.
    t1 = start + timedelta(minutes=1)
    hass.states.async_set(
        entity, "1000", {"unit_of_measurement": "W"}, timestamp=t1.timestamp()
    )
    await hass.async_block_till_done()
    assert seeded[-1] == (t1, 1.0, start)
    assert unseeded[-1] == (t1, 1.0, start)

    # Value change emits a state_changed event.
    t2 = t1 + timedelta(minutes=1)
    hass.states.async_set(
        entity, "2000", {"unit_of_measurement": "W"}, timestamp=t2.timestamp()
    )
    await hass.async_block_till_done()
    assert seeded[-1] == (t2, 2.0, t1)

    # State removal emits None.
    hass.states.async_remove(entity)
    await hass.async_block_till_done()
    assert seeded[-1][1] is None

    # Running unload callbacks stops further delivery.
    await entry._async_process_on_unload(hass)
    count = len(seeded)
    t3 = t2 + timedelta(minutes=1)
    hass.states.async_set(
        entity, "3000", {"unit_of_measurement": "W"}, timestamp=t3.timestamp()
    )
    await hass.async_block_till_done()
    assert len(seeded) == count
