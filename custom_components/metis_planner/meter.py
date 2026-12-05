"""Normalize Home Assistant meter reports before feeding the models."""

from collections.abc import Callable
from datetime import datetime
from math import isfinite

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    EventStateReportedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
)

_UNAVAILABLE_STATES = (STATE_UNAVAILABLE, STATE_UNKNOWN)


def available(state: State | None) -> bool:
    """Return whether an entity reports a state other than unknown or unavailable."""
    return state is not None and state.state not in _UNAVAILABLE_STATES


def sensor_number(state: State | None, *, invert: bool = False) -> float | None:
    """Return a finite numeric reading, or None for an invalid state."""
    if state is None or state.state in _UNAVAILABLE_STATES:
        return None
    try:
        value = float(state.state)
    except ValueError:
        return None
    if not isfinite(value):
        return None
    return -value if invert else value


def energy_kwh(state: State | None) -> float | None:
    """Read a non-negative cumulative Wh or kWh sensor value."""
    if (value := sensor_number(state)) is None or value < 0:
        return None
    assert state is not None
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    if unit == UnitOfEnergy.KILO_WATT_HOUR:
        return value
    if unit == UnitOfEnergy.WATT_HOUR:
        return value / 1000
    return None


def voltage_volts(state: State | None) -> float | None:
    """Read positive electric potential in V or mV."""
    if (value := sensor_number(state)) is None or value <= 0:
        return None
    assert state is not None
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    if unit == UnitOfElectricPotential.VOLT:
        return value
    if unit == UnitOfElectricPotential.MILLIVOLT:
        return value / 1000
    return None


def power_kw(
    state: State | None, *, signed: bool = False, invert: bool = False
) -> float | None:
    """Read instantaneous power in W or kW."""
    if (value := sensor_number(state, invert=invert)) is None or (
        not signed and value < 0
    ):
        return None
    assert state is not None
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    if unit == UnitOfPower.KILO_WATT:
        return value
    if unit == UnitOfPower.WATT:
        return value / 1000
    return None


@callback
def async_track_meter(
    hass: HomeAssistant,
    entry: ConfigEntry,
    entity_id: str,
    read: Callable[[State | None], float | None],
    observe: Callable[[datetime, float | None, datetime | None], None],
    *,
    seed: bool = True,
) -> None:
    """Forward changes and repeated reports without rereading the state machine."""

    @callback
    def changed(event: Event[EventStateChangedData]) -> None:
        previous, state = event.data["old_state"], event.data["new_state"]
        observe(
            state.last_updated if state else event.time_fired,
            read(state),
            previous.last_reported if previous else None,
        )

    @callback
    def reported(event: Event[EventStateReportedData]) -> None:
        data = event.data
        observe(
            data["last_reported"], read(data["new_state"]), data["old_last_reported"]
        )

    if seed and (initial := hass.states.get(entity_id)) is not None:
        observe(initial.last_reported, read(initial), None)
    entry.async_on_unload(async_track_state_change_event(hass, entity_id, changed))
    entry.async_on_unload(async_track_state_report_event(hass, entity_id, reported))
