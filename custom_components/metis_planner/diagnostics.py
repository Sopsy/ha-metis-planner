"""Provide diagnostics without exporting configuration or private data."""

from typing import Literal, TypedDict

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, valid_entity_id

from .const import ENTITY_INPUTS, FORECAST_PROVIDERS, entry_settings
from .coordinator import PlannerConfigEntry
from .meter import available
from .repairs import NordPoolSourceStatus, async_nordpool_source_status

type InputStatus = Literal[
    "not_configured", "invalid_reference", "missing_state", "unavailable", "available"
]
type ProviderStatus = Literal["not_configured", "missing_entry", "not_loaded", "loaded"]
type UpdateStatus = Literal["not_started", "pending", "failed", "succeeded"]


class PlannerDiagnostics(TypedDict):
    """Allowlisted and JSON-serializable integration diagnostics."""

    entry_state: str
    update_status: UpdateStatus
    dispatch_available: bool
    nordpool_source: NordPoolSourceStatus
    nordpool_price_service_registered: bool
    input_state_availability: dict[str, InputStatus]
    forecast_provider_status: dict[str, ProviderStatus]


def _input_status(hass: HomeAssistant, entity_id: object) -> InputStatus:
    if entity_id is None:
        return "not_configured"
    if not isinstance(entity_id, str) or not valid_entity_id(entity_id):
        return "invalid_reference"
    state = hass.states.get(entity_id)
    if state is None:
        return "missing_state"
    return "available" if available(state) else "unavailable"


def _provider_status(
    hass: HomeAssistant, entry_id: object, domain: str
) -> ProviderStatus:
    if entry_id is None:
        return "not_configured"
    entry = (
        hass.config_entries.async_get_entry(entry_id)
        if isinstance(entry_id, str)
        else None
    )
    if entry is None or entry.domain != domain:
        return "missing_entry"
    return "loaded" if entry.state is ConfigEntryState.LOADED else "not_loaded"


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: PlannerConfigEntry
) -> PlannerDiagnostics:
    """Report only statuses, never raw values from inputs or the coordinator."""
    settings = entry_settings(entry)
    update_status: UpdateStatus = "not_started"
    dispatch_available = False
    if hasattr(entry, "runtime_data"):
        coordinator = entry.runtime_data
        data = coordinator.data_or_none
        if not coordinator.last_update_success:
            update_status = "failed"
        elif data is None:
            update_status = "pending"
        else:
            update_status = "succeeded"
            dispatch_available = data.plan is not None

    return {
        "entry_state": entry.state.value,
        "update_status": update_status,
        "dispatch_available": dispatch_available,
        "nordpool_source": async_nordpool_source_status(hass, settings["area"]),
        "nordpool_price_service_registered": hass.services.has_service(
            "nordpool", "get_prices_for_date"
        ),
        "input_state_availability": {
            key: _input_status(hass, settings.get(key)) for key in ENTITY_INPUTS
        },
        "forecast_provider_status": {
            key: _provider_status(hass, settings.get(key), domain)
            for key, domain in FORECAST_PROVIDERS.items()
        },
    }
