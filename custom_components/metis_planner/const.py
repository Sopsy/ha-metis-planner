"""Constants shared by the planner's modules."""

from datetime import datetime, timedelta
from typing import Any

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
    "pv_forecast",
    "pv_power",
    "heating_forecast",
    "workday_calendar",
)
# Forecast inputs and the integration whose get_forecast action serves them.
FORECAST_PROVIDERS = {
    "pv_forecast": "helios_forecast",
    "heating_forecast": "boreas_forecast",
}


def quarter_start(at: datetime) -> datetime:
    """Round a UTC timestamp down to its quarter-hour."""
    return at.replace(minute=at.minute // 15 * 15, second=0, microsecond=0)


def entry_settings(entry: ConfigEntry[Any]) -> dict[str, Any]:
    """Merge configured sources/hardware with user-tunable options."""
    return {**entry.data, **entry.options}
