"""Normalize Home Assistant meter reports before feeding the models."""

from collections.abc import Callable
from datetime import datetime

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
from homeassistant.util.unit_conversion import (
    BaseUnitConverter,
    ElectricPotentialConverter,
    EnergyConverter,
    PowerConverter,
)

from .forecast import optional_number


def available(state: State | None) -> bool:
    """Return whether an entity reports a state other than unknown or unavailable."""
    return state is not None and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)


def sensor_number(state: State | None, *, invert: bool = False) -> float | None:
    """Return a finite numeric reading, or None for an invalid state."""
    if state is None or (value := optional_number(state.state)) is None:
        return None
    return -value if invert else value


def _measure(
    state: State | None,
    converter: type[BaseUnitConverter],
    units: tuple[str, str],
    valid: Callable[[float], bool],
    *,
    invert: bool = False,
) -> float | None:
    """Read a valid value in either unit, converted to the second one."""
    if (
        state is not None
        and (value := sensor_number(state, invert=invert)) is not None
        and valid(value)
        and (unit := state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)) in units
    ):
        return converter.convert(value, unit, units[1])
    return None


def energy_kwh(state: State | None) -> float | None:
    """Read a non-negative cumulative Wh or kWh sensor value."""
    return _measure(
        state,
        EnergyConverter,
        (UnitOfEnergy.WATT_HOUR, UnitOfEnergy.KILO_WATT_HOUR),
        lambda value: value >= 0,
    )


def voltage_volts(state: State | None) -> float | None:
    """Read positive electric potential in V or mV."""
    return _measure(
        state,
        ElectricPotentialConverter,
        (UnitOfElectricPotential.MILLIVOLT, UnitOfElectricPotential.VOLT),
        lambda value: value > 0,
    )


def power_kw(
    state: State | None, *, signed: bool = False, invert: bool = False
) -> float | None:
    """Read instantaneous power in W or kW."""
    return _measure(
        state,
        PowerConverter,
        (UnitOfPower.WATT, UnitOfPower.KILO_WATT),
        lambda value: signed or value >= 0,
        invert=invert,
    )


@callback
def async_track_meter(
    hass: HomeAssistant,
    entry: ConfigEntry,
    entity_id: str,
    read: Callable[[State | None], float | None],
    observe: Callable[[datetime, float | None, datetime | None], None],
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

    if (initial := hass.states.get(entity_id)) is not None:
        observe(initial.last_reported, read(initial), None)
    entry.async_on_unload(async_track_state_change_event(hass, entity_id, changed))
    entry.async_on_unload(async_track_state_report_event(hass, entity_id, reported))
