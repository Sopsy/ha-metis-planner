"""Exercise diagnostics and the repairs with HA Core."""

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from homeassistant import bootstrap, loader
from homeassistant.components.repairs import (
    FlowType,
    issue_handler,
    repairs_flow_manager,
)
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntries,
    ConfigEntry,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.metis_planner.battery_cost import CostEstimate
from custom_components.metis_planner.battery_estimates import BatteryEstimates
from custom_components.metis_planner.const import DOMAIN
from custom_components.metis_planner.coordinator import (
    PlannerConfigEntry,
    PlannerCoordinator,
    PlannerData,
)
from custom_components.metis_planner.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.metis_planner.load import PowerForecasts
from custom_components.metis_planner.optimizer import Plan
from custom_components.metis_planner.repairs import (
    async_sync_helios_limits_issue,
    async_sync_nordpool_issue,
    helios_has_grid_limits,
)
from tests.common import async_add_entry, config_entry


@pytest_asyncio.fixture
async def hass(tmp_path: Path) -> AsyncIterator[HomeAssistant]:
    """Set up the real registries and flow managers, without loading Nord Pool."""
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    hass.config.skip_pip = True
    hass.config_entries = ConfigEntries(hass, {})
    assert await bootstrap.async_load_base_functionality(hass)
    issue_handler.async_setup(hass)
    for domain in ("calendar", "nordpool", DOMAIN):
        hass.config.components.add(domain)
    await hass.async_start()
    try:
        yield hass
    finally:
        await hass.async_stop()


def _entry(
    domain: str,
    data: dict[str, object],
    *,
    options: dict[str, object] | None = None,
    disabled_by: ConfigEntryDisabler | None = None,
) -> ConfigEntry:
    return config_entry(
        data,
        options,
        domain=domain,
        title="private entry title",
        unique_id="private registry identifier",
        disabled_by=disabled_by,
    )


@pytest.mark.asyncio
async def test_diagnostics_snapshot_allowlists_status(hass: HomeAssistant) -> None:
    await async_add_entry(hass, _entry("nordpool", {"areas": ["FI"]}))
    helios = await async_add_entry(hass, _entry("helios_forecast", {}))
    entry: PlannerConfigEntry = _entry(
        DOMAIN,
        {
            "area": "FI",
            "soc": "sensor.private_battery",
            "load": "sensor.private_household",
            "battery_health": "sensor.private_health",
            "heating_power": "sensor.private_heating",
            "heating_forecast": "private boreas entry",
            "pv_forecast": helios.entry_id,
            "workday_calendar": "not-an-entity-id",
            "min_cell_voltage": "sensor.private_cell_voltage",
            "low_cell_voltage": 2.95,
            "pv_power": "sensor.private_pv_power",
            "location": "private location",
            "capacity": 37.265,
        },
        options={"pv_power": None, "secret_option": "private option"},
    )
    hass.states.async_set(
        "sensor.private_battery", "79.425", {"history": ["private history"]}
    )
    hass.states.async_set("sensor.private_household", "1228.715")
    hass.states.async_set("sensor.private_health", STATE_UNAVAILABLE)
    hass.states.async_set("sensor.private_cell_voltage", STATE_UNKNOWN)

    expected: dict[str, object] = {
        "entry_state": "not_loaded",
        "update_status": "not_started",
        "dispatch_available": False,
        "nordpool_source": "valid",
        "nordpool_price_service_registered": False,
        "input_state_availability": {
            "soc": "available",
            "load": "available",
            "battery_health": "unavailable",
            "battery_voltage": "not_configured",
            "min_cell_voltage": "unavailable",
            "max_cell_voltage": "not_configured",
            "battery_power": "not_configured",
            "grid_import_energy": "not_configured",
            "grid_export_energy": "not_configured",
            "pv_power": "not_configured",
            "heating_power": "missing_state",
            "workday_calendar": "invalid_reference",
        },
        "forecast_provider_status": {
            "pv_forecast": "not_loaded",
            "heating_forecast": "missing_entry",
        },
    }
    snapshot = await async_get_config_entry_diagnostics(hass, entry)
    assert json.loads(json.dumps(snapshot)) == expected

    async def _no_fetch(_call: ServiceCall) -> None:
        pytest.fail("Diagnostics must not call the Nord Pool price service")

    hass.services.async_register("nordpool", "get_prices_for_date", _no_fetch)
    entry.runtime_data = coordinator = PlannerCoordinator(hass, entry)
    expected["update_status"] = "pending"
    expected["nordpool_price_service_registered"] = True
    assert await async_get_config_entry_diagnostics(hass, entry) == expected

    start = datetime(2026, 12, 5, 13, 45, tzinfo=UTC)
    coordinator.data = PlannerData(
        Plan((), 36.125, 79.425, 12.5, start),
        35.75,
        PowerForecasts({start: 1.21}),
        37.265,
        BatteryEstimates(4.75, 1.25),
        CostEstimate(0.123, 0.5),
    )
    expected["update_status"] = "succeeded"
    expected["dispatch_available"] = True
    assert await async_get_config_entry_diagnostics(hass, entry) == expected

    coordinator.last_update_success = False
    coordinator.last_exception = ValueError(
        f"private error for {entry.entry_id} at {start}"
    )
    expected["update_status"] = "failed"
    expected["dispatch_available"] = False
    assert await async_get_config_entry_diagnostics(hass, entry) == expected

    helios._async_set_state(hass, ConfigEntryState.LOADED, None)
    expected["forecast_provider_status"] = {
        "pv_forecast": "loaded",
        "heating_forecast": "missing_entry",
    }
    assert await async_get_config_entry_diagnostics(hass, entry) == expected
    bare = await async_get_config_entry_diagnostics(
        hass, _entry(DOMAIN, {"area": "FI"})
    )
    assert bare["forecast_provider_status"] == {
        "pv_forecast": "not_configured",
        "heating_forecast": "not_configured",
    }

    # Multi-entry pv_forecast aggregates status across all configured entries.
    helios2 = await async_add_entry(hass, _entry("helios_forecast", {}))
    multi = await async_add_entry(
        hass,
        _entry(
            DOMAIN, {"area": "FI", "pv_forecast": [helios.entry_id, helios2.entry_id]}
        ),
    )
    assert (await async_get_config_entry_diagnostics(hass, multi))[
        "forecast_provider_status"
    ]["pv_forecast"] == "not_loaded"
    helios2._async_set_state(hass, ConfigEntryState.LOADED, None)
    assert (await async_get_config_entry_diagnostics(hass, multi))[
        "forecast_provider_status"
    ]["pv_forecast"] == "loaded"

    # Helios export/AC limit detection handles blank/invalid values and manages repair warnings.
    assert not helios_has_grid_limits(
        _entry("helios_forecast", {"export_limit_kw": "", "ac_limit_kw": "bad"})
    )
    assert helios_has_grid_limits(_entry("helios_forecast", {"export_limit_kw": 0}))
    assert helios_has_grid_limits(
        _entry("helios_forecast", {}, options={"ac_limit_kw": 5.0})
    )
    assert not async_sync_helios_limits_issue(hass, multi)
    hass.config_entries.async_update_entry(helios2, options={"export_limit_kw": 0.0})
    assert async_sync_helios_limits_issue(hass, multi)
    limit_issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"helios_limits_{multi.entry_id}"
    )
    assert limit_issue is not None
    assert limit_issue.severity is ir.IssueSeverity.WARNING
    assert not limit_issue.is_fixable
    assert limit_issue.translation_placeholders == {"entries": helios2.title}
    hass.config_entries.async_update_entry(helios2, options={})
    assert not async_sync_helios_limits_issue(hass, multi)
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, f"helios_limits_{multi.entry_id}")
        is None
    )


@pytest.mark.asyncio
async def test_setup_retries_without_the_nord_pool_time_zone(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = {
        "area": "FI",
        "soc": "sensor.battery",
        "load": "sensor.load",
        "capacity": 10,
    }
    entry = _entry(DOMAIN, {**settings, "low_cell_voltage": 2.95})
    monkeypatch.setattr(dt_util, "async_get_time_zone", AsyncMock(return_value=None))
    await hass.config_entries.async_add(entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.error_reason_translation_key == "market_time_zone"
    assert not hasattr(entry, "runtime_data")
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["update_status"] == "not_started"
    await hass.config_entries.async_unload(entry.entry_id)
    assert not hasattr(entry, "runtime_data")


@pytest.mark.asyncio
async def test_repair_tracks_saved_area_not_service_availability(
    hass: HomeAssistant,
) -> None:
    entry = await async_add_entry(hass, _entry(DOMAIN, {"area": "FI"}))
    registry = ir.async_get(hass)
    issue_id = f"nordpool_source_{entry.entry_id}"

    # Reconfiguring the planner cannot bring Nord Pool back, so there is no fix flow.
    assert async_sync_nordpool_issue(hass, entry) == "entry_missing"
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.config_entry_id == entry.entry_id
    assert issue.translation_key == "nordpool_entry_missing"
    assert issue.severity is ir.IssueSeverity.ERROR
    assert not issue.is_fixable and not issue.is_persistent
    assert not issue.data and not issue.translation_placeholders

    await async_add_entry(
        hass,
        _entry("nordpool", {"areas": ["FI"]}, disabled_by=ConfigEntryDisabler.USER),
    )
    assert async_sync_nordpool_issue(hass, entry) == "entry_missing"
    assert registry.async_get_issue(DOMAIN, issue_id) is issue

    nordpool = await async_add_entry(hass, _entry("nordpool", {"areas": ["EE"]}))
    assert async_sync_nordpool_issue(hass, entry) == "area_invalid"
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.translation_key == "nordpool_area_invalid"
    assert issue.is_fixable

    hass.config_entries.async_update_entry(nordpool, data={"areas": ["FI", "EE"]})
    assert not hass.services.has_service("nordpool", "get_prices_for_date")
    assert async_sync_nordpool_issue(hass, entry) == "valid"
    assert registry.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.asyncio
async def test_repair_hands_off_to_target_config_entry(hass: HomeAssistant) -> None:
    nordpool = await async_add_entry(hass, _entry("nordpool", {"areas": ["EE"]}))
    entry = await async_add_entry(hass, _entry(DOMAIN, {"area": "FI"}))
    async_sync_nordpool_issue(hass, entry)
    issue_id = f"nordpool_source_{entry.entry_id}"
    repair_manager = repairs_flow_manager(hass)

    form = await repair_manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert form["type"] is FlowResultType.FORM
    assert form["step_id"] == "confirm"
    handoff = await repair_manager.async_configure(form["flow_id"], {})
    assert handoff["type"] is FlowResultType.ABORT
    assert handoff["reason"] == "reconfigure_started"
    assert handoff["result"] is entry
    flow_type, config_flow_id = handoff["next_flow"]
    assert flow_type is FlowType.CONFIG_FLOW
    assert (
        hass.config_entries.flow.async_get(config_flow_id)["context"]["source"]
        == SOURCE_RECONFIGURE
    )
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    form = await repair_manager.async_init(DOMAIN, context={"issue_id": issue_id})
    repeated = await repair_manager.async_configure(form["flow_id"], {})
    assert repeated["next_flow"] == (FlowType.CONFIG_FLOW, config_flow_id)
    hass.config_entries.flow.async_abort(config_flow_id)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    # Reconfiguration cannot start once Nord Pool itself is disabled.
    form = await repair_manager.async_init(DOMAIN, context={"issue_id": issue_id})
    await hass.config_entries.async_set_disabled_by(
        nordpool.entry_id, ConfigEntryDisabler.USER
    )
    missing = await repair_manager.async_configure(form["flow_id"], {})
    assert missing["reason"] == "nordpool_missing"
    assert "next_flow" not in missing

    form = await repair_manager.async_init(DOMAIN, context={"issue_id": issue_id})
    await hass.config_entries.async_set_disabled_by(
        entry.entry_id, ConfigEntryDisabler.USER
    )
    interrupted = await repair_manager.async_configure(form["flow_id"], {})
    assert interrupted["reason"] == "entry_unavailable"
    assert "next_flow" not in interrupted
