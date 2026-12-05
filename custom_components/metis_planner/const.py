"""Constants shared by the planner's modules."""

from collections.abc import Sequence
from datetime import datetime, timedelta
from math import isfinite
from typing import Any, SupportsFloat

from homeassistant.config_entries import ConfigEntry

DOMAIN = "metis_planner"
QUARTER = timedelta(minutes=15)
DEFAULT_LOW_CELL_VOLTAGE = 2.95
GRID_METERS = ("grid_import_energy", "grid_export_energy")
ENTITY_INPUTS = (
    "soc",
    "load",
    "battery_health",
    "battery_voltage",
    "min_cell_voltage",
    "max_cell_voltage",
    "battery_power",
    *GRID_METERS,
    "pv_power",
    "heating_power",
    "workday_calendar",
)
# Forecast inputs, each one or more config entries of the integration whose
# get_forecast action serves it.
FORECAST_PROVIDERS = {
    "pv_forecast": "helios_forecast",
    "heating_forecast": "boreas_forecast",
}
FORECAST_INTEGRATIONS = frozenset({DOMAIN, *FORECAST_PROVIDERS.values()})


def forecast_entry_ids(value: object) -> tuple[str, ...]:
    """Normalize a stored forecast provider entry ID or list of unique IDs."""
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, Sequence):
        return tuple(
            dict.fromkeys(item for item in value if isinstance(item, str) and item)
        )
    return ()


def quarter_start(at: datetime) -> datetime:
    """Round a UTC timestamp down to its quarter-hour."""
    return at.replace(minute=at.minute // 15 * 15, second=0, microsecond=0)


def entry_settings(entry: ConfigEntry[Any]) -> dict[str, Any]:
    """Merge configured sources/hardware with user-tunable options."""
    return {**entry.data, **entry.options}


def number(value: object) -> float:
    """Parse a finite sensor or service value."""
    if isinstance(value, bool):
        raise TypeError("Boolean is not a number")
    if not isinstance(value, str | SupportsFloat):
        raise TypeError(f"Not a number: {value!r}")
    try:
        result = float(value)
    except OverflowError as err:
        raise ValueError(f"Not a finite number: {value}") from err
    if not isfinite(result):
        raise ValueError(f"Not a finite number: {value}")
    return result
