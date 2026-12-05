"""Check that meter readings are normalized before they reach the models."""

import pytest
from homeassistant.core import State

from custom_components.metis_planner.meter import energy_kwh, power_kw, voltage_volts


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
    assert power_kw(state("-1500"), signed=True) == -1.5
    assert power_kw(state("1500"), signed=True, invert=True) == -1.5
    assert power_kw(state("1500"), invert=True) is None
    assert power_kw(state("1500", None)) is None
