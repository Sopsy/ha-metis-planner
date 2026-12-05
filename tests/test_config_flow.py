"""Test the config flows with Home Assistant's flow manager."""

import json
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import probatio
import pytest
import pytest_asyncio
from aiohttp import ClientError
from homeassistant import data_entry_flow, loader
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntries,
    ConfigEntry,
    ConfigEntryDisabler,
    ConfigFlowResult,
)
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.metis_planner.const import DOMAIN
from tests.common import TITLE, config_entry

pytestmark = pytest.mark.asyncio

_INTEGRATION_DIR = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN
_OPTIONAL_SECTIONS_TRANSLATIONS = json.loads(
    (_INTEGRATION_DIR / "translations" / "en.json").read_text(encoding="utf-8")
)["config"]["step"]["optional_sources"]["sections"]
_OPTIONAL_SECTIONS_ICONS = json.loads(
    (_INTEGRATION_DIR / "icons.json").read_text(encoding="utf-8")
)["config"]["step"]["optional_sources"]["sections"]

_REQUIRED_SOURCES = {
    "area": "FI",
    "soc": "sensor.battery",
    "load": "sensor.house_load",
}
_OPTIONAL_INPUT = {
    "battery": {"battery_power": "sensor.late_battery_power"},
    "household": {
        "heating_power": "sensor.heat_pump_power",
        "heating_forecast": "boreas_entry",
        "workday_calendar": "calendar.late",
    },
}
_OPTIONAL_SOURCES = {
    key: source
    for section in _OPTIONAL_INPUT.values()
    for key, source in section.items()
}
_LIMITS = {
    "capacity": 10,
    "inverter_kw": 5,
    "charge_kw": 4,
    "absorption_kw": 3,
    "import_kw": 6,
    "export_kw": 4,
}
_LIMIT_DEFAULTS = {
    "charge_efficiency": 96,
    "discharge_efficiency": 95,
    "wear": 0.01,
}
_OPTIONS = {
    "minimum_soc": 10,
    "terminal_soc": 20,
    "full_charge_interval_days": 0,
    "backup_solar": True,
    "buy_fee": 0,
    "tax": 0,
    "day_transfer": 0,
    "night_transfer": 0,
    "vat_percent": 0,
    "sell_fee": 0,
}
_ROWS = [
    {
        "start": "2026-12-07T00:00:00+01:00",
        "end": "2026-12-07T00:15:00+01:00",
        "price": 40,
    }
]


@pytest_asyncio.fixture
async def hass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[HomeAssistant]:
    """Set up the HA flow infrastructure without starting integration platforms."""
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    hass.config.skip_pip = True
    hass.config_entries = ConfigEntries(hass, {})
    monkeypatch.setattr(
        hass.config_entries, "async_setup", AsyncMock(return_value=True)
    )
    hass.config.components.update({"nordpool", "calendar"})
    monkeypatch.setattr(
        dt_util, "utcnow", lambda: datetime(2026, 12, 6, 23, 5, tzinfo=UTC)
    )
    try:
        yield hass
    finally:
        await hass.async_stop(force=True)


async def _add_entry(
    hass: HomeAssistant,
    domain: str,
    data: Mapping[str, object],
    *,
    options: Mapping[str, object] | None = None,
    disabled_by: ConfigEntryDisabler | None = None,
) -> ConfigEntry:
    entry = config_entry(data, options, domain=domain, disabled_by=disabled_by)
    await hass.config_entries.async_add(entry)
    return entry


@pytest_asyncio.fixture
async def nordpool(hass: HomeAssistant) -> ConfigEntry:
    """Add a Nord Pool source with two areas and a non-EUR currency."""
    return await _add_entry(
        hass, "nordpool", {"areas": ["SE3", "FI"], "currency": "SEK"}
    )


@pytest.fixture
def reload_entry(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> Mock:
    reload_entry = Mock()
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", reload_entry)
    return reload_entry


def _register_prices(hass: HomeAssistant, prices: AsyncMock) -> None:
    async def get_prices(call: ServiceCall) -> ServiceResponse:
        result: ServiceResponse = await prices(dict(call.data))
        return result

    hass.services.async_register(
        "nordpool",
        "get_prices_for_date",
        get_prices,
        supports_response=SupportsResponse.ONLY,
    )


def _assert_form(
    result: ConfigFlowResult, step: str, errors: dict[str, str] | None = None
) -> str:
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step
    assert result["errors"] == (errors or {})
    return result["flow_id"]


def _suggested(result: ConfigFlowResult, field: str) -> object:
    schema = result["data_schema"]
    assert schema is not None
    for key, val in schema.schema.items():
        if key == field:
            return key.description.get("suggested_value") if key.description else None
        if isinstance(val, data_entry_flow.section):
            for inner in val.schema.schema:
                if inner == field:
                    return (
                        inner.description.get("suggested_value")
                        if inner.description
                        else None
                    )
    raise KeyError(field)


def _collapsed(result: ConfigFlowResult) -> dict[str, bool]:
    schema = result["data_schema"]
    assert schema is not None
    return {
        str(key): val.options["collapsed"]
        for key, val in schema.schema.items()
        if isinstance(val, data_entry_flow.section)
    }


async def test_flows_need_an_enabled_nord_pool_entry(hass: HomeAssistant) -> None:
    """Abort setup and reconfiguration while Nord Pool is missing or disabled."""
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "nordpool_missing"

    await _add_entry(
        hass, "nordpool", {"areas": ["FI"]}, disabled_by=ConfigEntryDisabler.USER
    )
    entry = await _add_entry(hass, DOMAIN, _REQUIRED_SOURCES, options=_OPTIONS)
    result = await manager.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "nordpool_missing"


async def test_user_flow_validation_and_duplicate(
    hass: HomeAssistant, nordpool: ConfigEntry
) -> None:
    """Recover from metadata and numeric errors and prevent a second instance."""
    manager = hass.config_entries.flow
    initial = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    flow_id = _assert_form(initial, "user")
    prices = AsyncMock(return_value={"FI": _ROWS})
    _register_prices(hass, prices)

    # Only the areas configured in Nord Pool can be selected.
    assert initial["data_schema"].schema["area"].config["options"] == ["FI", "SE3"]
    with pytest.raises(probatio.Invalid):
        await manager.async_configure(flow_id, {**_REQUIRED_SOURCES, "area": "NO1"})
    prices.assert_not_awaited()

    result = await manager.async_configure(flow_id, _REQUIRED_SOURCES)
    _assert_form(result, "optional_sources")
    assert _collapsed(result) == {
        "battery": True,
        "grid": True,
        "solar": True,
        "household": True,
    }
    # Forecasts are read from the provider's entry, not from one of its sensors.
    heating = result["data_schema"].schema["household"].schema.schema
    assert heating["heating_forecast"].config == {"integration": "boreas_forecast"}
    assert heating["heating_power"].config["filter"] == [
        {"domain": ["sensor"], "unit_of_measurement": ["W", "kW"]}
    ]
    solar = result["data_schema"].schema["solar"].schema.schema
    assert solar["pv_forecast"].config == {
        "options": [],
        "multiple": True,
        "mode": "dropdown",
        "custom_value": False,
        "sort": False,
    }
    prices.assert_awaited_once_with(
        {
            "config_entry": nordpool.entry_id,
            "date": "2026-12-07",
            "areas": ["FI"],
            "currency": "EUR",
        }
    )

    meters = {
        "grid_import_energy": "sensor.import",
        "grid_export_energy": "sensor.export",
    }
    for key, meter in meters.items():
        result = await manager.async_configure(
            flow_id, {**_OPTIONAL_INPUT, "grid": {key: meter}}
        )
        _assert_form(result, "optional_sources", {"base": "grid_meter_pair"})
        assert _suggested(result, key) == meter
        assert _collapsed(result) == {
            "battery": False,
            "grid": False,
            "solar": True,
            "household": False,
        }
    duplicate = dict.fromkeys(meters, "sensor.import")
    result = await manager.async_configure(
        flow_id, {**_OPTIONAL_INPUT, "grid": duplicate}
    )
    _assert_form(result, "optional_sources", {"base": "same_grid_meter"})
    assert (
        _suggested(result, "heating_forecast") == _OPTIONAL_SOURCES["heating_forecast"]
    )
    # The forecast heating replaces the measured heating, so one needs the other.
    for key in ("heating_power", "heating_forecast"):
        result = await manager.async_configure(
            flow_id, {**_OPTIONAL_INPUT, "household": {key: _OPTIONAL_SOURCES[key]}}
        )
        _assert_form(result, "optional_sources", {"base": "heating_pair"})
        assert _suggested(result, key) == _OPTIONAL_SOURCES[key]
    optional_input = {
        **_OPTIONAL_INPUT,
        "battery": {
            **_OPTIONAL_INPUT["battery"],
            "invert_battery_power": True,
        },
        "grid": meters,
    }
    optional_sources = {
        **_OPTIONAL_SOURCES,
        **meters,
        "invert_battery_power": True,
    }
    battery_form = await manager.async_configure(flow_id, optional_input)
    _assert_form(battery_form, "battery")
    # Without min_cell_voltage, low_cell_voltage is omitted from the battery step.
    assert "low_cell_voltage" not in battery_form["data_schema"].schema

    for zero_field in ("charge_kw", "absorption_kw"):
        with pytest.raises(probatio.Invalid):
            await manager.async_configure(flow_id, {**_LIMITS, zero_field: 0})
    result = await manager.async_configure(
        flow_id, {**_LIMITS, "inverter_kw": 2, "absorption_kw": 5}
    )
    _assert_form(
        result,
        "battery",
        {
            "charge_kw": "charge_above_inverter",
            "absorption_kw": "absorption_above_charge",
        },
    )
    _assert_form(await manager.async_configure(flow_id, _LIMITS), "settings")

    result = await manager.async_configure(
        flow_id, {**_OPTIONS, "terminal_soc": 5, "full_charge_interval_days": 1.5}
    )
    _assert_form(
        result,
        "settings",
        {
            "terminal_soc": "terminal_below_minimum",
            "full_charge_interval_days": "full_charge_interval_not_whole",
        },
    )
    with pytest.raises(probatio.Invalid):
        await manager.async_configure(
            flow_id, {**_OPTIONS, "full_charge_interval_days": 366}
        )
    result = await manager.async_configure(
        flow_id, {**_OPTIONS, "full_charge_interval_days": 1.0}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.unique_id is None  # Singleton, enforced by the integration manifest.
    assert entry.title == TITLE
    assert entry.data == {
        **_REQUIRED_SOURCES,
        **optional_sources,
        **_LIMITS,
        **_LIMIT_DEFAULTS,
    }
    assert entry.options == {**_OPTIONS, "full_charge_interval_days": 1}
    assert isinstance(entry.options["full_charge_interval_days"], int)
    assert prices.await_count == 1

    result = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


@pytest.mark.usefixtures("nordpool")
@pytest.mark.parametrize("with_power", [False, True])
async def test_low_cell_voltage_is_shown_only_with_min_cell_voltage(
    hass: HomeAssistant, with_power: bool
) -> None:
    """Show low_cell_voltage with min_cell_voltage and max_cell_voltage with both cell and power."""
    _register_prices(hass, AsyncMock(return_value={"FI": _ROWS}))
    manager = hass.config_entries.flow

    first = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    flow_id = _assert_form(first, "user")
    _assert_form(
        await manager.async_configure(flow_id, _REQUIRED_SOURCES), "optional_sources"
    )
    battery_inputs: dict[str, object] = {
        "min_cell_voltage": "sensor.min_cell",
        "max_cell_voltage": "sensor.max_cell",
    }
    if with_power:
        battery_inputs["battery_power"] = "sensor.battery_power"
    battery_form = await manager.async_configure(flow_id, {"battery": battery_inputs})
    _assert_form(battery_form, "battery")
    assert "low_cell_voltage" in battery_form["data_schema"].schema
    _assert_form(await manager.async_configure(flow_id, _LIMITS), "settings")
    done = await manager.async_configure(flow_id, _OPTIONS)
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert done["result"].data["low_cell_voltage"] == 2.95
    if with_power:
        assert done["result"].data["max_cell_voltage"] == "sensor.max_cell"
    else:
        assert "max_cell_voltage" not in done["result"].data


@pytest.mark.usefixtures("nordpool")
async def test_optional_source_sections_match_translations_and_icons(
    hass: HomeAssistant,
) -> None:
    """Keep every section and field of the form translated and every section iconed."""
    _register_prices(hass, AsyncMock(return_value={"FI": _ROWS}))
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await manager.async_configure(result["flow_id"], _REQUIRED_SOURCES)
    _assert_form(result, "optional_sources")
    sections = probatio.to_field_list(
        result["data_schema"], custom_serializer=cv.custom_serializer
    )
    assert [section["name"] for section in sections] == list(
        _OPTIONAL_SECTIONS_TRANSLATIONS
    )
    assert list(_OPTIONAL_SECTIONS_ICONS) == list(_OPTIONAL_SECTIONS_TRANSLATIONS)
    assert all(icon.startswith("mdi:") for icon in _OPTIONAL_SECTIONS_ICONS.values())
    for section in sections:
        names = {field["name"] for field in section["schema"]}
        strings = _OPTIONAL_SECTIONS_TRANSLATIONS[section["name"]]
        assert set(strings["data"]) == names
        assert set(strings["data_description"]) == names


@pytest.mark.parametrize(
    ("failure", "zone_available"),
    [
        pytest.param(None, True, id="missing-service"),
        pytest.param(HomeAssistantError("unavailable"), True, id="service-error"),
        pytest.param(ClientError("offline"), True, id="network-error"),
        pytest.param(TimeoutError(), True, id="timeout"),
        pytest.param(KeyError("FI"), True, id="incomplete-service-data"),
        pytest.param({"FI": []}, True, id="empty-area"),
        pytest.param({"SE3": _ROWS}, True, id="missing-area"),
        pytest.param(None, False, id="missing-time-zone"),
    ],
)
@pytest.mark.usefixtures("nordpool")
async def test_nordpool_error_recovery(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception | ServiceResponse,
    zone_available: bool,
) -> None:
    """Reject unusable market sources and let the same flow succeed on retry."""
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    flow_id = _assert_form(result, "user")
    if isinstance(failure, Exception):
        _register_prices(hass, AsyncMock(side_effect=failure))
    elif failure is not None:
        _register_prices(hass, AsyncMock(return_value=failure))

    with monkeypatch.context() as check:
        if not zone_available:
            check.setattr(dt_util, "async_get_time_zone", AsyncMock(return_value=None))
        result = await manager.async_configure(flow_id, _REQUIRED_SOURCES)
    _assert_form(result, "user", {"base": "cannot_connect"})
    assert not hass.config_entries.async_entries(DOMAIN)

    _register_prices(hass, AsyncMock(return_value={"FI": _ROWS}))
    result = await manager.async_configure(flow_id, _REQUIRED_SOURCES)
    _assert_form(result, "optional_sources")
    _assert_form(await manager.async_configure(flow_id, {}), "battery")


@pytest.mark.usefixtures("nordpool")
@pytest.mark.parametrize("area", ["FI", "SE3"])
async def test_reconfigure_price_area(
    hass: HomeAssistant, reload_entry: Mock, area: str
) -> None:
    """Check a changed price area, but allow hardware edits during an outage."""
    entry = await _add_entry(
        hass,
        DOMAIN,
        {
            **_REQUIRED_SOURCES,
            **_OPTIONAL_SOURCES,
            **_LIMITS,
            **_LIMIT_DEFAULTS,
            "invert_load": True,
            "invert_battery_power": True,
        },
        options=_OPTIONS,
    )
    manager = hass.config_entries.flow
    result = await manager.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    flow_id = _assert_form(result, "reconfigure")
    assert _suggested(result, "area") == "FI"
    assert _suggested(result, "invert_load") is True
    updated_sources = {**_REQUIRED_SOURCES, "area": area, "invert_load": False}
    if area != "FI":
        result = await manager.async_configure(flow_id, updated_sources)
        _assert_form(result, "reconfigure", {"base": "cannot_connect"})
        assert entry.data["area"] == "FI"
        reload_entry.assert_not_called()
        _register_prices(hass, AsyncMock(return_value={area: _ROWS}))

    result = await manager.async_configure(flow_id, updated_sources)
    _assert_form(result, "optional_sources")
    assert _collapsed(result) == {
        "battery": False,
        "grid": True,
        "solar": True,
        "household": False,
    }
    assert (
        _suggested(result, "heating_forecast") == _OPTIONAL_SOURCES["heating_forecast"]
    )
    assert _suggested(result, "invert_battery_power") is True
    updated_optional = {"workday_calendar": _OPTIONAL_SOURCES["workday_calendar"]}
    updated_optional_input = {"household": updated_optional}
    # Hidden invert_battery_power is stripped automatically when battery_power is cleared.
    result = await manager.async_configure(
        flow_id,
        {
            **updated_optional_input,
            "battery": {"invert_battery_power": True},
        },
    )
    _assert_form(result, "battery")
    assert _suggested(result, "capacity") == _LIMITS["capacity"]
    result = await manager.async_configure(flow_id, {**_LIMITS, "capacity": 12})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {
        **updated_sources,
        **updated_optional,
        **_LIMITS,
        **_LIMIT_DEFAULTS,
        "capacity": 12,
    }
    assert entry.options == _OPTIONS
    reload_entry.assert_called_once_with(entry.entry_id)

    # Completing reconfigure without changing any values skips reloading the entry.
    reload_entry.reset_mock()
    noop = await manager.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    await manager.async_configure(noop["flow_id"], updated_sources)
    await manager.async_configure(noop["flow_id"], updated_optional_input)
    noop_done = await manager.async_configure(
        noop["flow_id"], {**_LIMITS, "capacity": 12}
    )
    assert noop_done["type"] is FlowResultType.ABORT
    assert noop_done["reason"] == "reconfigure_successful"
    reload_entry.assert_not_called()


async def test_options_error_recovery(hass: HomeAssistant, reload_entry: Mock) -> None:
    """Keep invalid options out of the entry and reload after a successful edit."""
    entry = await _add_entry(hass, DOMAIN, _REQUIRED_SOURCES, options=_OPTIONS)
    manager = hass.config_entries.options
    result = await manager.async_init(entry.entry_id)
    flow_id = _assert_form(result, "init")
    assert _suggested(result, "terminal_soc") == _OPTIONS["terminal_soc"]
    result = await manager.async_configure(
        flow_id, {**_OPTIONS, "full_charge_interval_days": 0.5}
    )
    _assert_form(
        result, "init", {"full_charge_interval_days": "full_charge_interval_not_whole"}
    )
    with pytest.raises(probatio.Invalid):
        await manager.async_configure(
            flow_id, {**_OPTIONS, "full_charge_interval_days": 366}
        )
    assert _suggested(result, "full_charge_interval_days") == 0.5
    assert entry.options == _OPTIONS
    reload_entry.assert_not_called()

    updated = {
        **_OPTIONS,
        "full_charge_interval_days": 1,
        "minimum_soc": 12,
        "backup_minimum_soc": 5,
        "backup_solar": False,
    }
    result = await manager.async_configure(flow_id, updated)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == updated
    assert entry.data == _REQUIRED_SOURCES
    reload_entry.assert_called_once_with(entry.entry_id)

    # Submitting unchanged options skips reload, and clearing backup_minimum_soc works.
    reload_entry.reset_mock()
    noop = await manager.async_init(entry.entry_id)
    noop_done = await manager.async_configure(noop["flow_id"], updated)
    assert noop_done["type"] is FlowResultType.CREATE_ENTRY
    reload_entry.assert_not_called()

    cleared = {k: v for k, v in updated.items() if k != "backup_minimum_soc"}
    clear_flow = await manager.async_init(entry.entry_id)
    clear_done = await manager.async_configure(clear_flow["flow_id"], cleared)
    assert clear_done["type"] is FlowResultType.CREATE_ENTRY
    assert "backup_minimum_soc" not in entry.options
    reload_entry.assert_called_once_with(entry.entry_id)


async def test_reconfigure_omits_removed_area_from_suggested_values(
    hass: HomeAssistant,
) -> None:
    """When Nord Pool drops the saved area, reconfigure does not preselect it."""
    await _add_entry(hass, "nordpool", {"areas": ["SE3"]})
    entry = await _add_entry(
        hass, DOMAIN, {**_REQUIRED_SOURCES, "area": "FI"}, options=_OPTIONS
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    _assert_form(result, "reconfigure")
    assert _suggested(result, "area") is None
    assert _suggested(result, "soc") == _REQUIRED_SOURCES["soc"]


@pytest.mark.usefixtures("nordpool")
async def test_optional_battery_voltage_visibility_empty_entry_and_min_cell_toggle(
    hass: HomeAssistant, reload_entry: Mock
) -> None:
    """Gate battery_voltage on battery_power, strip empty ConfigEntrySelector, and toggle min_cell_voltage."""
    _register_prices(hass, AsyncMock(return_value={"FI": _ROWS}))
    manager = hass.config_entries.flow
    entry = await _add_entry(
        hass,
        DOMAIN,
        {
            **_REQUIRED_SOURCES,
            "battery_power": "sensor.battery_power",
            "battery_voltage": "sensor.pack_voltage",
            **_LIMITS,
            **_LIMIT_DEFAULTS,
        },
        options=_OPTIONS,
    )
    init = await manager.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    opt_form = await manager.async_configure(init["flow_id"], _REQUIRED_SOURCES)
    _assert_form(opt_form, "optional_sources")
    # Removing battery_power strips dependent battery_voltage; empty string ConfigEntrySelector is stripped;
    # adding min_cell_voltage exposes low_cell_voltage in the battery step.
    bat_form = await manager.async_configure(
        opt_form["flow_id"],
        {
            "battery": {
                "battery_voltage": "sensor.pack_voltage",
                "min_cell_voltage": "sensor.min_cell",
            },
            "solar": {"pv_forecast": []},
            "household": {"heating_forecast": ""},
        },
    )
    _assert_form(bat_form, "battery")
    assert "low_cell_voltage" in bat_form["data_schema"].schema
    done = await manager.async_configure(
        bat_form["flow_id"], {**_LIMITS, "low_cell_voltage": 2.95}
    )
    assert done["reason"] == "reconfigure_successful"
    assert "battery_voltage" not in entry.data
    assert "pv_forecast" not in entry.data
    assert "heating_forecast" not in entry.data
    assert entry.data["min_cell_voltage"] == "sensor.min_cell"
    assert entry.data["low_cell_voltage"] == 2.95

    # Removing min_cell_voltage in reconfigure drops low_cell_voltage from entry.data.
    init2 = await manager.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    opt_form2 = await manager.async_configure(init2["flow_id"], _REQUIRED_SOURCES)
    bat_form2 = await manager.async_configure(opt_form2["flow_id"], {})
    _assert_form(bat_form2, "battery")
    assert "low_cell_voltage" not in bat_form2["data_schema"].schema
    done2 = await manager.async_configure(bat_form2["flow_id"], _LIMITS)
    assert done2["reason"] == "reconfigure_successful"
    assert "min_cell_voltage" not in entry.data
    assert "low_cell_voltage" not in entry.data
    assert reload_entry.call_count == 2


async def test_translations_and_icons_are_complete() -> None:
    """Verify translations and icons cover every flow step, error, issue, and entity."""
    translations = json.loads(
        (_INTEGRATION_DIR / "translations" / "en.json").read_text(encoding="utf-8")
    )
    icons = json.loads((_INTEGRATION_DIR / "icons.json").read_text(encoding="utf-8"))

    # Config and options steps, errors, aborts, exceptions, and repair issues.
    assert set(translations["config"]["step"]) == {
        "user",
        "reconfigure",
        "optional_sources",
        "battery",
        "settings",
    }
    for step in ("user", "reconfigure"):
        assert set(translations["config"]["step"][step]["data"]) == {
            "area",
            "soc",
            "load",
            "invert_load",
        }
        assert set(translations["config"]["step"][step]["data_description"]) == set(
            translations["config"]["step"][step]["data"]
        )
    assert set(translations["config"]["error"]) == {
        "grid_meter_pair",
        "same_grid_meter",
        "heating_pair",
        "cannot_connect",
        "terminal_below_minimum",
        "full_charge_interval_not_whole",
        "charge_above_inverter",
        "absorption_above_charge",
    }
    assert set(translations["config"]["abort"]) == {"nordpool_missing"}
    assert set(translations["options"]["step"]["init"]["data"]) == set(
        translations["config"]["step"]["settings"]["data"]
    )
    assert set(translations["options"]["error"]) == {
        "terminal_below_minimum",
        "full_charge_interval_not_whole",
    }
    assert set(translations["exceptions"]) == {
        "market_time_zone",
        "market_source_invalid",
        "market_update_failed",
        "market_prices_missing",
    }
    assert set(translations["issues"]) == {
        "helios_limits_configured",
        "nordpool_entry_missing",
        "nordpool_area_invalid",
    }
    fix_flow = translations["issues"]["nordpool_area_invalid"]["fix_flow"]
    assert set(fix_flow["step"]) == {"confirm"}
    assert set(fix_flow["abort"]) == {
        "reconfigure_started",
        "entry_unavailable",
        "nordpool_missing",
    }

    # Every translated entity has a matching icon definition and matches platform code.
    from custom_components.metis_planner import binary_sensor, sensor

    expected_entities = {
        "binary_sensor": {binary_sensor._DESCRIPTION.key},
        "sensor": {
            *(desc.key for desc in sensor._BASE_COORDINATOR_SENSORS),
            sensor._BATTERY_OUTPUT_COST.key,
            sensor._PRICE_FEED_DESCRIPTION.key,
            *(desc.key for desc in sensor._LIVE_PRICE_SENSORS),
            "last_full_battery_charge",
            "battery_discharge_floor",
            "load_forecast_error",
            "load_forecast_bias",
            "load_forecast_skill",
            "daily_savings",
            "monthly_savings",
        },
    }
    for platform, keys in expected_entities.items():
        assert set(translations["entity"][platform]) == keys
        assert set(icons["entity"][platform]) == keys
        for key, entry_icons in icons["entity"][platform].items():
            assert entry_icons["default"].startswith("mdi:"), key
            for state_icon in entry_icons.get("state", {}).values():
                assert state_icon.startswith("mdi:"), key


@pytest.mark.usefixtures("nordpool")
async def test_multi_helios_entries_and_forecast_sensor_exclusion(
    hass: HomeAssistant, reload_entry: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Support selecting multiple Helios entries and exclude forecast entities except Boreas Heating power."""
    _register_prices(hass, AsyncMock(return_value={"FI": _ROWS}))
    helios_a = await _add_entry(hass, "helios_forecast", {})
    helios_b = await _add_entry(hass, "helios_forecast", {})
    fake_entries = {
        "sensor.roof_pv": Mock(
            entity_id="sensor.roof_pv",
            domain="sensor",
            platform="helios_forecast",
            translation_key="power_now",
        ),
        "sensor.boreas_heating": Mock(
            entity_id="sensor.boreas_heating",
            domain="sensor",
            platform="boreas_forecast",
            translation_key="heating_power",
        ),
        "sensor.boreas_heat_demand": Mock(
            entity_id="sensor.boreas_heat_demand",
            domain="sensor",
            platform="boreas_forecast",
            translation_key="heat_demand",
        ),
    }
    monkeypatch.setattr(er, "async_get", lambda _hass: Mock(entities=fake_entries))
    hass.states.async_set(
        "sensor.helios_forecast_power_now", "500", {"unit_of_measurement": "W"}
    )
    hass.states.async_set(
        "sensor.boreas_forecast_heating_power", "1200", {"unit_of_measurement": "W"}
    )

    manager = hass.config_entries.flow
    first = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    flow_id = _assert_form(first, "user")
    # Required load/soc selectors reject Helios and Boreas sensors.
    for forbidden in ("sensor.roof_pv", "sensor.boreas_heating"):
        with pytest.raises(probatio.Invalid):
            await manager.async_configure(
                flow_id, {**_REQUIRED_SOURCES, "load": forbidden}
            )

    opt_form = await manager.async_configure(flow_id, _REQUIRED_SOURCES)
    _assert_form(opt_form, "optional_sources")
    opt_schema = opt_form["data_schema"].schema
    solar_schema = opt_schema["solar"].schema.schema
    household_schema = opt_schema["household"].schema.schema
    # Duplicate Helios entry titles are disambiguated with entry_id prefixes.
    labels = [opt["label"] for opt in solar_schema["pv_forecast"].config["options"]]
    assert len(set(labels)) == 2
    assert "sensor.roof_pv" in solar_schema["pv_power"].config["exclude_entities"]
    assert (
        "sensor.helios_forecast_power_now"
        in solar_schema["pv_power"].config["exclude_entities"]
    )
    # Boreas Heating power is allowed on heating_power, while Boreas Heat demand and Helios are excluded.
    heating_excluded = set(household_schema["heating_power"].config["exclude_entities"])
    assert "sensor.boreas_heating" not in heating_excluded
    assert "sensor.boreas_forecast_heating_power" not in heating_excluded
    assert "sensor.boreas_heat_demand" in heating_excluded
    assert "sensor.roof_pv" in heating_excluded

    with pytest.raises(probatio.Invalid):
        await manager.async_configure(
            flow_id, {"solar": {"pv_power": "sensor.helios_forecast_power_now"}}
        )

    bat_form = await manager.async_configure(
        flow_id,
        {
            "solar": {"pv_forecast": [helios_a.entry_id, helios_b.entry_id]},
            "household": {
                "heating_power": "sensor.boreas_heating",
                "heating_forecast": "boreas_entry",
            },
        },
    )
    _assert_form(bat_form, "battery")
    _assert_form(await manager.async_configure(flow_id, _LIMITS), "settings")
    created = await manager.async_configure(flow_id, _OPTIONS)
    entry = created["result"]
    assert entry.data["pv_forecast"] == [helios_a.entry_id, helios_b.entry_id]

    # Legacy single-string pv_forecast normalizes cleanly on reconfigure, and disabled/removed
    # Helios entries are omitted from suggested values.
    helios_b.disabled_by = ConfigEntryDisabler.USER
    reconf = await manager.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    opt_reconf = await manager.async_configure(reconf["flow_id"], _REQUIRED_SOURCES)
    assert _suggested(opt_reconf, "pv_forecast") == [helios_a.entry_id]
    helios_a.disabled_by = ConfigEntryDisabler.USER
    reconf2 = await manager.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    opt_reconf2 = await manager.async_configure(reconf2["flow_id"], _REQUIRED_SOURCES)
    assert _suggested(opt_reconf2, "pv_forecast") is None
    assert reload_entry.call_count == 0
