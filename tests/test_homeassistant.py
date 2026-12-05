"""Integration tests for Metis Planner on Home Assistant 2026.12 Core."""

import asyncio
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from math import copysign
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio
from homeassistant import bootstrap, loader
from homeassistant.components.config.config_entries import (
    ConfigManagerFlowIndexView,
    OptionManagerFlowIndexView,
)
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntries,
    ConfigEntry,
    ConfigEntryChange,
    ConfigEntryState,
)
from homeassistant.const import (
    EVENT_CORE_CONFIG_UPDATE,
    EVENT_HOMEASSISTANT_STOP,
    PERCENTAGE,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
)
from homeassistant.core import CoreState, HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity_component import async_update_entity
from homeassistant.helpers.icon import async_get_icons
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

import custom_components.metis_planner as metis_planner
from custom_components.metis_planner import coordinator
from custom_components.metis_planner.accuracy import ForecastAccuracy
from custom_components.metis_planner.const import DOMAIN
from custom_components.metis_planner.optimizer import NoPlanError
from custom_components.metis_planner.storage import entry_store
from tests.common import TITLE, async_add_entry, config_entry

AREA = "FI"
FIRST = datetime(2026, 12, 7, 6, tzinfo=UTC)
# Entity IDs start with the entry title.
PREFIX = slugify(TITLE)
STRATEGY = f"sensor.{PREFIX}_planned_battery_mode"
DISPATCH_PLAN = f"sensor.{PREFIX}_battery_dispatch_plan"
PLANNED_IMPORTS = f"sensor.{PREFIX}_planned_imports"
PLANNED_EXPORTS = f"sensor.{PREFIX}_planned_exports"
PRICES = f"sensor.{PREFIX}_price_feed_updated"
IMPORT_PRICE = f"sensor.{PREFIX}_import_price"
EXPORT_COMPENSATION = f"sensor.{PREFIX}_export_compensation"
EXPORT_LOSS = f"binary_sensor.{PREFIX}_export_loses_money"
EFFECTIVE_CAPACITY = f"sensor.{PREFIX}_effective_battery_capacity"
BACKUP_RUNTIME = f"sensor.{PREFIX}_battery_backup_runtime"
TIME_TO_FULL = f"sensor.{PREFIX}_battery_time_to_full"
BATTERY_COST = f"sensor.{PREFIX}_battery_output_cost"
MINIMUM_SOC = f"sensor.{PREFIX}_battery_discharge_floor"
CELL_VOLTAGE = "sensor.minimum_cell_voltage"
LAST_FULL = f"sensor.{PREFIX}_last_full_battery_charge"
BATTERY_HEALTH = "sensor.battery_health"
BATTERY_POWER = "sensor.measured_battery_power"
DAILY_SAVINGS = f"sensor.{PREFIX}_daily_savings"
MONTHLY_SAVINGS = f"sensor.{PREFIX}_monthly_savings"
GRID_IMPORT_METER = "sensor.site_import_energy"
GRID_EXPORT_METER = "sensor.site_export_energy"
LOAD_SOURCE = "sensor.house_load"
LOAD_FORECAST = f"sensor.{PREFIX}_household_load_forecast"
LOAD_DEVIATION = f"sensor.{PREFIX}_load_forecast_deviation"
LOAD_ERROR = f"sensor.{PREFIX}_load_forecast_error"
LOAD_BIAS = f"sensor.{PREFIX}_load_forecast_bias"
LOAD_SKILL = f"sensor.{PREFIX}_load_forecast_skill"
HEATING = "sensor.heat_pump_power"
PV_POWER = "sensor.pv_power"
INVERT_OPTIONAL_POWER = {
    f"invert_{source}": True for source in ("battery_power", "pv_power")
}

BASE_REQUIRED: dict[str, Any] = {
    "area": AREA,
    "soc": "sensor.battery",
    "load": LOAD_SOURCE,
}
BASE_LIMITS: dict[str, Any] = {
    "capacity": 10,
    "inverter_kw": 5,
    "charge_kw": 5,
    "absorption_kw": 5,
    "import_kw": 6,
    "export_kw": 4,
    "low_cell_voltage": 2.95,
    "charge_efficiency": 96,
    "discharge_efficiency": 95,
    "wear": 0.01,
}
BASE_OPTIONS: dict[str, Any] = {
    "minimum_soc": 0,
    "terminal_soc": 0,
    "full_charge_interval_days": 0,
    "backup_solar": True,
    "buy_fee": 0,
    "tax": 0.01,
    "day_transfer": 0.04,
    "night_transfer": 0.02,
    "vat_percent": 24,
    "sell_fee": 0.03,
}


def heating_rows(
    watts: float, end: datetime = FIRST + timedelta(days=7)
) -> list[dict[str, object]]:
    """Hourly rows like Boreas Forecast's, from a day before the test starts."""
    start = FIRST - timedelta(days=1)
    return [
        {"datetime": (start + timedelta(hours=hour)).isoformat(), "watts": watts}
        for hour in range((end - start) // timedelta(hours=1))
    ]


def current_dispatch(hass: HomeAssistant) -> dict[str, Any]:
    state = hass.states.get(DISPATCH_PLAN)
    assert state is not None
    return state.attributes["plan"][0]


def before_vat(hass: HomeAssistant) -> float:
    state = hass.states.get(IMPORT_PRICE)
    assert state is not None
    return state.attributes["before_vat"]


@dataclass
class PlannerHarness:
    """Reusable HA test harness with controllable Nord Pool, calendar, and forecasts."""

    hass: HomeAssistant
    tmp_path: Path
    nordpool: ConfigEntry
    boreas: ConfigEntry
    helios: ConfigEntry
    schedule: Mock
    scheduled_cancellations: list[Mock]
    now: datetime = FIRST + timedelta(minutes=10)
    delivery_start: datetime = FIRST
    prices_called: list[str] = field(default_factory=list)
    calendar_called: list[ServiceCall] = field(default_factory=list)
    workday_events: list[dict[str, str]] = field(
        default_factory=lambda: [{"start": "2026-12-07", "end": "2026-12-08"}]
    )
    heating_forecast: object = field(default_factory=lambda: heating_rows(0))
    solar_forecast: object = field(default_factory=list)
    heating_failed: bool = False
    solar_failed: bool = False
    calendar_failed: bool = False
    prices_failed: bool = False
    full_market: bool = False
    calendar_hook: Any = None
    custom_prices: tuple[float, ...] | None = None

    def set_loaded(self, provider: ConfigEntry, loaded: bool = True) -> None:
        state = ConfigEntryState.LOADED if loaded else ConfigEntryState.NOT_LOADED
        provider._async_set_state(self.hass, state, None)

    def publish_pv(self, value: int | float, unit: str = "W") -> None:
        self.hass.states.async_set(
            PV_POWER,
            str(value),
            {"unit_of_measurement": unit},
            timestamp=self.now.timestamp(),
        )

    def publish_heating(
        self,
        value: str = "0",
        unit: str = "W",
        forecast: list[dict[str, object]] | None = None,
    ) -> None:
        self.heating_forecast = heating_rows(0) if forecast is None else forecast
        self.hass.states.async_set(
            HEATING,
            value,
            {"unit_of_measurement": unit, "device_class": "power"},
            timestamp=self.now.timestamp(),
        )

    def publish_grid(self, imported: str, exported: str) -> None:
        for entity, value in (
            (GRID_IMPORT_METER, imported),
            (GRID_EXPORT_METER, exported),
        ):
            self.hass.states.async_set(
                entity,
                value,
                {"unit_of_measurement": "kWh"},
                timestamp=self.now.timestamp(),
            )

    def seed_inputs(self, *, soc: str = "10") -> None:
        ts = self.now.timestamp()
        self.hass.states.async_set(
            "sensor.battery", soc, {"unit_of_measurement": "%"}, timestamp=ts
        )
        self.hass.states.async_set(
            CELL_VOLTAGE, "3.2", {"unit_of_measurement": "V"}, timestamp=ts
        )
        self.hass.states.async_set(
            BATTERY_POWER, "0", {"unit_of_measurement": "W"}, timestamp=ts
        )
        self.hass.states.async_set(
            LOAD_SOURCE, "1000", {"unit_of_measurement": "W"}, timestamp=ts
        )
        self.hass.states.async_set("calendar.workdays", "on", timestamp=ts)
        self.publish_pv(0)
        self.publish_heating()
        self.publish_grid("100", "200")

    def full_optional_data(self) -> dict[str, Any]:
        return {
            "min_cell_voltage": CELL_VOLTAGE,
            "battery_power": BATTERY_POWER,
            "grid_import_energy": GRID_IMPORT_METER,
            "grid_export_energy": GRID_EXPORT_METER,
            "heating_power": HEATING,
            "heating_forecast": self.boreas.entry_id,
            "workday_calendar": "calendar.workdays",
            "pv_forecast": self.helios.entry_id,
            "pv_power": PV_POWER,
        }

    async def setup_entry(
        self,
        *,
        data: Mapping[str, Any] | None = None,
        options: Mapping[str, Any] | None = None,
        soc: str = "10",
        full_optional: bool = True,
    ) -> ConfigEntry:
        self.seed_inputs(soc=soc)
        entry_data: dict[str, Any] = {
            **BASE_REQUIRED,
            **(self.full_optional_data() if full_optional else {}),
            **BASE_LIMITS,
            **(data or {}),
        }
        entry_options = {**BASE_OPTIONS, **(options or {})}
        entry = config_entry(entry_data, entry_options)
        await self.hass.config_entries.async_add(entry)
        await self.hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        return entry

    async def tick(self, at: datetime | None = None) -> None:
        if at is not None:
            self.now = at
        self.schedule.call_args.args[1](self.now)
        await self.hass.async_block_till_done(wait_background_tasks=True)


@pytest_asyncio.fixture
async def harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> AsyncIterator[PlannerHarness]:
    """Set up a full HA Core instance with mocked external providers."""
    default_tz = dt_util.get_default_time_zone()
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    hass.config.skip_pip = True
    await hass.config.async_set_time_zone("Europe/Tallinn")
    hass.config_entries = ConfigEntries(hass, {})
    assert await bootstrap.async_load_base_functionality(hass)
    await hass.async_start()
    caplog.set_level("INFO", logger=coordinator.__name__)
    scheduled_cancellations: list[Mock] = []

    def track_refresh(*_args: Any, **_kwargs: Any) -> Mock:
        cancel = Mock(return_value=None)
        scheduled_cancellations.append(cancel)
        return cancel

    schedule = Mock(side_effect=track_refresh)
    monkeypatch.setattr(coordinator, "async_track_utc_time_change", schedule)

    nordpool = await async_add_entry(
        hass, config_entry({"areas": [AREA]}, domain="nordpool", title="Nord Pool")
    )
    hass.config.components.update({"nordpool", "calendar"})
    boreas = await async_add_entry(
        hass, config_entry({}, domain="boreas_forecast", title="Boreas")
    )
    helios = await async_add_entry(
        hass, config_entry({}, domain="helios_forecast", title="Helios")
    )

    h = PlannerHarness(
        hass=hass,
        tmp_path=tmp_path,
        nordpool=nordpool,
        boreas=boreas,
        helios=helios,
        schedule=schedule,
        scheduled_cancellations=scheduled_cancellations,
    )
    h.set_loaded(boreas)
    h.set_loaded(helios)
    monkeypatch.setattr(dt_util, "utcnow", lambda: h.now)
    orig_async_set = hass.states.__class__.async_set

    def stamped_async_set(
        self: Any,
        entity_id: str,
        new_state: str,
        attributes: Mapping[str, Any] | None = None,
        force_update: bool = False,
        context: Any = None,
        state_info: Any = None,
        timestamp: float | None = None,
    ) -> None:
        orig_async_set(
            self,
            entity_id,
            new_state,
            attributes,
            force_update,
            context,
            state_info,
            h.now.timestamp()
            if timestamp is None and self is hass.states
            else timestamp,
        )

    monkeypatch.setattr(hass.states.__class__, "async_set", stamped_async_set)

    async def prices(call: ServiceCall) -> dict[str, Any]:
        assert call.data["config_entry"] == nordpool.entry_id
        assert call.data["areas"] == [AREA]
        assert call.data["currency"] == "EUR"
        h.prices_called.append(call.data["date"])
        if h.prices_failed:
            raise HomeAssistantError("Nord Pool offline")
        if h.full_market:
            midnight = datetime.fromisoformat(call.data["date"]).replace(tzinfo=UTC)
            start = midnight - timedelta(hours=1)  # Oslo midnight in December.
            points = enumerate((40, 300) * 12)
        else:
            if call.data["date"] != h.delivery_start.date().isoformat():
                return {AREA: []}
            start = h.delivery_start
            raw = (40, 20, 300, 20) if h.custom_prices is None else h.custom_prices
            points = enumerate(raw, start=-1)
        return {
            AREA: [
                {
                    "start": (start + timedelta(hours=i)).isoformat(),
                    "end": (start + timedelta(hours=i + 1)).isoformat(),
                    "price": price,
                }
                for i, price in points
            ]
        }

    async def calendar(call: ServiceCall) -> dict[str, Any]:
        h.calendar_called.append(call)
        if h.calendar_hook is not None:
            await h.calendar_hook()
        if h.calendar_failed:
            raise RuntimeError("Calendar offline")
        return {"calendar.workdays": {"events": h.workday_events}}

    async def boreas_action(call: ServiceCall) -> dict[str, Any]:
        assert call.data == {"config_entry_id": boreas.entry_id}
        if h.heating_failed:
            raise HomeAssistantError("Boreas offline")
        return {"forecast": h.heating_forecast}

    async def helios_action(call: ServiceCall) -> dict[str, Any]:
        assert call.data == {"config_entry_id": helios.entry_id}
        if h.solar_failed:
            raise HomeAssistantError("Helios offline")
        return {"forecast": h.solar_forecast}

    hass.services.async_register(
        "nordpool",
        "get_prices_for_date",
        prices,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        "calendar", "get_events", calendar, supports_response=SupportsResponse.ONLY
    )
    for domain, action in (
        ("boreas_forecast", boreas_action),
        ("helios_forecast", helios_action),
    ):
        hass.services.async_register(
            domain, "get_forecast", action, supports_response=SupportsResponse.ONLY
        )
    try:
        yield h
    finally:
        await hass.async_stop(force=True)
        dt_util.set_default_time_zone(default_tz)


@pytest.mark.asyncio
async def test_full_config_flow_entities_icons_and_initial_plan(
    harness: PlannerHarness, caplog: pytest.LogCaptureFixture
) -> None:
    """Exercise the four-step UI flow, registries, icons, accuracy signals, and unrecorded attrs."""
    hass = harness.hass
    harness.seed_inputs(soc="0")
    optional_inputs = {
        **harness.full_optional_data(),
        "pv_forecast": [harness.helios.entry_id],
    }
    limits = {
        "capacity": 10,
        "inverter_kw": 5,
        "charge_kw": 5,
        "absorption_kw": 5,
        "import_kw": 6,
        "export_kw": 4,
    }
    settings = {
        "minimum_soc": 0,
        "terminal_soc": 0,
        "tax": 0.01,
        "day_transfer": 0.04,
        "night_transfer": 0.02,
        "vat_percent": 24,
        "sell_fee": 0.03,
    }

    flow = hass.config_entries.flow
    user = await flow.async_init(DOMAIN, context={"source": "user"})
    view = ConfigManagerFlowIndexView(flow)
    required_fields = {
        field["name"]: field for field in view._prepare_result_json(user)["data_schema"]
    }
    assert required_fields.keys() == {*BASE_REQUIRED, "invert_load"}
    assert all(required_fields[key]["required"] for key in BASE_REQUIRED)
    assert not required_fields["invert_load"]["required"]
    assert required_fields["invert_load"]["selector"] == {"boolean": {}}
    assert "visible" in required_fields["invert_load"]
    assert user["last_step"] is False
    flow_id = user["flow_id"]

    optional_form = await flow.async_configure(flow_id, BASE_REQUIRED)
    assert optional_form["step_id"] == "optional_sources"
    assert optional_form["last_step"] is False
    optional_sections = view._prepare_result_json(optional_form)["data_schema"]
    assert [section["name"] for section in optional_sections] == [
        "battery",
        "grid",
        "solar",
        "household",
    ]
    assert all(
        section["type"] == "expandable" and section["expanded"] is False
        for section in optional_sections
    )
    optional_fields = {
        field["name"]: field
        for section in optional_sections
        for field in section["schema"]
    }
    section_by_field = {
        field["name"]: section["name"]
        for section in optional_sections
        for field in section["schema"]
    }

    def group_optional(flat: dict[str, object]) -> dict[str, dict[str, object]]:
        grouped: dict[str, dict[str, object]] = {}
        for key, value in flat.items():
            grouped.setdefault(section_by_field[key], {})[key] = value
        return grouped

    assert optional_fields.keys() == {
        *optional_inputs,
        "battery_health",
        "battery_voltage",
        "max_cell_voltage",
        *INVERT_OPTIONAL_POWER,
    }
    assert "visible" in optional_fields["max_cell_voltage"]
    assert not any(field.get("required") for field in optional_fields.values())
    assert all(
        optional_fields[key]["selector"] == {"boolean": {}}
        and "visible" in optional_fields[key]
        for key in INVERT_OPTIONAL_POWER
    )
    assert optional_fields["battery_health"]["selector"] == {
        "entity": {
            "filter": [{"domain": ["sensor"], "unit_of_measurement": ["%"]}],
            "multiple": False,
            "reorder": False,
        }
    }
    assert optional_fields["heating_forecast"]["selector"] == {
        "config_entry": {"integration": "boreas_forecast"}
    }
    assert optional_fields["pv_forecast"]["selector"] == {
        "select": {
            "options": [{"value": harness.helios.entry_id, "label": "Helios"}],
            "multiple": True,
            "mode": "dropdown",
            "custom_value": False,
            "sort": False,
        }
    }
    assert required_fields["area"]["selector"]["select"]["options"] == [AREA]

    one_meter = {k: v for k, v in optional_inputs.items() if k != "grid_export_energy"}
    assert (await flow.async_configure(flow_id, group_optional(one_meter)))[
        "errors"
    ] == {"base": "grid_meter_pair"}
    assert (
        await flow.async_configure(
            flow_id,
            group_optional(
                {**optional_inputs, "grid_export_energy": GRID_IMPORT_METER}
            ),
        )
    )["errors"] == {"base": "same_grid_meter"}

    battery_form = await flow.async_configure(flow_id, group_optional(optional_inputs))
    assert battery_form["step_id"] == "battery"
    assert battery_form["last_step"] is False
    assert harness.prices_called == ["2026-12-07"]
    battery_fields = {
        field["name"]: field
        for field in view._prepare_result_json(battery_form)["data_schema"]
    }
    assert battery_fields.keys().isdisjoint({"minimum_soc", "terminal_soc"})
    assert battery_fields["low_cell_voltage"]["default"] == 2.95
    assert (await flow.async_configure(flow_id, {**limits, "absorption_kw": 6}))[
        "errors"
    ] == {"absorption_kw": "absorption_above_charge"}

    settings_form = await flow.async_configure(flow_id, limits)
    assert settings_form["step_id"] == "settings"
    assert settings_form["last_step"] is True
    fields = {
        field["name"]: field
        for field in view._prepare_result_json(settings_form)["data_schema"]
    }
    assert fields["minimum_soc"]["default"] == 10
    assert fields["terminal_soc"]["default"] == 50
    assert fields["full_charge_interval_days"]["default"] == 0
    assert fields["full_charge_interval_days"]["selector"]["number"]["step"] == 1
    assert fields["backup_solar"]["default"] is True
    assert not fields["backup_minimum_soc"].get("required", False)
    assert (await flow.async_configure(flow_id, {**settings, "minimum_soc": 10}))[
        "errors"
    ] == {"terminal_soc": "terminal_below_minimum"}

    result = await flow.async_configure(flow_id, settings)
    entry = result["result"]
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.title == TITLE
    assert entry.options.keys().isdisjoint(entry.data)

    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    (service,) = dr.async_entries_for_config_entry(devices, entry.entry_id)
    assert service.entry_type is dr.DeviceEntryType.SERVICE
    assert service.name == entry.title
    sensors = er.async_entries_for_config_entry(entities, entry.entry_id)
    assert len(sensors) == 21
    assert {sensor.device_id for sensor in sensors} == {service.id}
    for sensor in sensors:
        assert sensor.entity_id.startswith(f"{sensor.domain}.{PREFIX}_")
        assert sensor.unique_id == f"{entry.entry_id}_{sensor.translation_key}"

    icons = await async_get_icons(hass, "entity", {DOMAIN})
    for domain, mappings in icons[DOMAIN].items():
        assert set(mappings) == {
            sensor.translation_key for sensor in sensors if sensor.domain == domain
        }
        assert all(icon["default"].startswith("mdi:") for icon in mappings.values())
    assert icons[DOMAIN]["binary_sensor"]["export_loses_money"]["state"] == {
        "on": "mdi:cash-minus"
    }
    assert icons[DOMAIN]["sensor"]["planned_battery_mode"]["state"] == {
        "import": "mdi:transmission-tower-import",
        "export": "mdi:transmission-tower-export",
        "forbid": "mdi:home-battery",
        "passthrough": "mdi:solar-power-variant-outline",
    }
    assert (
        icons[DOMAIN]["sensor"]["planned_imports"]["default"]
        == "mdi:transmission-tower-import"
    )
    assert (
        icons[DOMAIN]["sensor"]["planned_exports"]["default"]
        == "mdi:transmission-tower-export"
    )
    assert icons[DOMAIN]["sensor"]["load_forecast_deviation"]["default"] == "mdi:delta"

    # Accuracy signals update and clear cleanly.
    tracker = entry.runtime_data.forecast_accuracy
    tracker.accuracy = ForecastAccuracy(
        24, 28.8, 24.0, 4.8, 1, 28.8, 2.4, 24, 28.8, 4.8, 7.2
    )
    async_dispatcher_send(hass, tracker.signal)
    await hass.async_block_till_done()
    error, bias, skill = (
        hass.states.get(entity) for entity in (LOAD_ERROR, LOAD_BIAS, LOAD_SKILL)
    )
    assert float(error.state) == pytest.approx(16.7)
    assert error.attributes["daily_error"] == pytest.approx(8.3)
    assert error.attributes["scored_days"] == 1
    assert error.attributes["hours"] == 24
    assert error.attributes["mean_absolute_error_w"] == 200.0
    assert float(bias.state) == pytest.approx(16.7)
    assert bias.attributes["hours"] == 24
    assert bias.attributes["daily_bias_kwh"] == 4.8
    assert float(skill.state) == pytest.approx(33.3)
    assert skill.attributes["hours"] == 24
    assert skill.attributes["baseline_mean_absolute_error_w"] == 300.0
    tracker.accuracy = ForecastAccuracy()
    async_dispatcher_send(hass, tracker.signal)
    await hass.async_block_till_done()
    for entity in (LOAD_ERROR, LOAD_BIAS, LOAD_SKILL):
        assert hass.states.get(entity).state == STATE_UNKNOWN
        assert "hours" not in hass.states.get(entity).attributes

    diagnostics = {
        sensor.entity_id
        for sensor in sensors
        if sensor.entity_category == EntityCategory.DIAGNOSTIC
    }
    assert {
        PRICES,
        LAST_FULL,
        MINIMUM_SOC,
        LOAD_DEVIATION,
        LOAD_ERROR,
        LOAD_BIAS,
        LOAD_SKILL,
    } <= diagnostics

    # 0% SOC at startup is treated as unready without logging dispatch warnings.
    for entity in (
        STRATEGY,
        DISPATCH_PLAN,
        PLANNED_IMPORTS,
        PLANNED_EXPORTS,
        BACKUP_RUNTIME,
        TIME_TO_FULL,
        LAST_FULL,
        BATTERY_COST,
    ):
        assert hass.states.get(entity).state == STATE_UNKNOWN
    assert "Dispatch unavailable" not in caplog.text

    hass.states.async_set("sensor.battery", "10", {"unit_of_measurement": "%"})
    await hass.async_block_till_done()
    assert float(hass.states.get(BACKUP_RUNTIME).state) == pytest.approx(0.95)
    assert float(hass.states.get(TIME_TO_FULL).state) == pytest.approx(8.9 / 4.8 + 2)
    assert hass.states.get(STRATEGY).state == "import"
    assert hass.states.get(STRATEGY).attributes["end_soc"] == 50
    report = hass.states.get(DISPATCH_PLAN).attributes
    current = report["plan"][0]
    assert current["grid_charge_kw"] == pytest.approx(5)
    assert current["buy_eur_per_kwh"] == pytest.approx(0.0868)
    assert float(hass.states.get(IMPORT_PRICE).state) == pytest.approx(0.0868)
    assert float(hass.states.get(EXPORT_COMPENSATION).state) == pytest.approx(-0.01)
    assert hass.states.get(EXPORT_LOSS).state == STATE_ON
    assert before_vat(hass) == pytest.approx(0.07)

    planned_imports = hass.states.get(PLANNED_IMPORTS)
    assert float(planned_imports.state) == round((5 / 6) * 5 * 0.0868, 2)
    assert planned_imports.attributes["slot_count"] == 1
    assert planned_imports.attributes["slots"] == [
        {
            "start": "2026-12-07T08:10:00+02:00",
            "end": "2026-12-07T09:00:00+02:00",
        }
    ]
    assert "slots" in planned_imports.state_info["unrecorded_attributes"]
    assert "prices" in hass.states.get(PRICES).state_info["unrecorded_attributes"]
    assert (
        "prices"
        not in hass.states.get(IMPORT_PRICE).state_info["unrecorded_attributes"]
    )
    assert hass.states.get(PRICES).attributes["prices"][0] == {
        "t": "2026-12-07T07:00:00+02:00",
        "p": 0.09,
        "r": 0.04,
        "b": 0.1116,
        "s": 0.01,
    }


@pytest.mark.asyncio
async def test_minimal_setup_without_optional_sources_and_update_entity(
    harness: PlannerHarness,
) -> None:
    """Verify minimal setup without heating/solar/grid meters and update_entity on market entities."""
    hass = harness.hass
    await harness.setup_entry(full_optional=False)
    assert hass.states.get(STRATEGY).state == "import"
    assert hass.states.get(BATTERY_COST) is None
    assert hass.states.get(DAILY_SAVINGS) is None
    assert float(hass.states.get(LOAD_FORECAST).state) == 1000

    # Explicit update_entity calls on market entities and coordinator-backed signal
    # sensors invoke coordinator refresh; standalone signal sensors do not.
    coord = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    with patch.object(
        coord, "async_request_refresh", wraps=coord.async_request_refresh
    ) as request_refresh:
        for entity_id in (
            IMPORT_PRICE,
            EXPORT_COMPENSATION,
            PRICES,
            EXPORT_LOSS,
            MINIMUM_SOC,
        ):
            await async_update_entity(hass, entity_id)
            assert hass.states.get(entity_id).state not in (
                STATE_UNAVAILABLE,
                STATE_UNKNOWN,
            )
        assert request_refresh.await_count == 5
        await async_update_entity(hass, LAST_FULL)
        assert request_refresh.await_count == 5

        # Disabled market and signal entities ignore explicit async_update calls.
        sensor_component = hass.data["entity_components"]["sensor"]
        for entity_id in (IMPORT_PRICE, MINIMUM_SOC):
            entity = sensor_component.get_entity(entity_id)
            assert entity is not None
            with patch.object(type(entity), "enabled", property(lambda _self: False)):
                await entity.async_update()
        assert request_refresh.await_count == 5

    # Minimal setup skips unused battery-cost LiveAverage trackers.
    assert coord._live_load is None
    assert coord._live_pv is None
    assert coord._live_battery is None
    assert coord._live_solar is None

    # Learning a quarter without a workday calendar uses Mon-Fri.
    harness.now = FIRST + timedelta(minutes=15)
    hass.states.async_set(LOAD_SOURCE, "1500", {"unit_of_measurement": "W"})
    harness.now = FIRST + timedelta(minutes=30)
    hass.states.async_set(LOAD_SOURCE, "1500", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    assert coord.load.profile.samples[-1] == (
        (FIRST + timedelta(minutes=15)).timestamp(),
        pytest.approx(1.5),
        True,
        None,
    )


@pytest.mark.asyncio
async def test_refresh_boundaries_live_prices_and_mid_solve_rollover(
    harness: PlannerHarness,
) -> None:
    """Test 5-min ticks, 15-min live price boundaries, and discarding stale mid-solve plans."""
    hass = harness.hass
    entry = await harness.setup_entry()
    feed_timestamp = hass.states.get(PRICES).state
    assert datetime.fromisoformat(feed_timestamp) == FIRST + timedelta(minutes=10)

    await harness.tick(FIRST + timedelta(minutes=15))
    assert hass.states.get(STRATEGY).attributes["end_soc"] == 46
    await harness.tick(FIRST + timedelta(minutes=20))
    assert harness.prices_called == ["2026-12-07"]
    assert len(harness.calendar_called) == 1

    # At the hour boundary, live prices update even before a dispatch solve finishes.
    harness.now = FIRST + timedelta(hours=1)
    hass.states.async_set("sensor.battery", "60", {"unit_of_measurement": "%"})
    await hass.async_block_till_done()
    previous_plan = entry.runtime_data.data
    with patch.object(entry.runtime_data, "async_refresh", new_callable=AsyncMock):
        await harness.tick()
    assert hass.states.get(EXPORT_LOSS).state == STATE_OFF
    assert before_vat(hass) == pytest.approx(0.35)
    assert float(hass.states.get(IMPORT_PRICE).state) == pytest.approx(0.434)
    assert entry.runtime_data.data is previous_plan

    await harness.tick()
    assert current_dispatch(hass)["start"] == harness.now.isoformat()
    assert hass.states.get(PRICES).state == feed_timestamp

    # Passing past the last known price clears live price sensors to unknown.
    harness.now = FIRST + timedelta(hours=3)
    with patch.object(entry.runtime_data, "async_refresh", new_callable=AsyncMock):
        await harness.tick()
    for entity in (IMPORT_PRICE, EXPORT_COMPENSATION, EXPORT_LOSS):
        assert hass.states.get(entity).state == STATE_UNKNOWN

    # Crossing the first slot's end while the solver runs discards the stale plan.
    harness.now = FIRST + timedelta(hours=1, minutes=5)
    run_in_executor = hass.async_add_executor_job

    async def cross_boundary_during_solve(job: Any, *args: Any) -> Any:
        result = await run_in_executor(job, *args)
        if getattr(job, "__name__", None) == "optimize":
            harness.now = result.steps[0].slot.end
        return result

    with patch.object(hass, "async_add_executor_job", cross_boundary_during_solve):
        await entry.runtime_data.async_refresh()
    assert entry.runtime_data.data.plan is None
    assert hass.states.get(STRATEGY).state == STATE_UNKNOWN
    assert hass.states.get(LOAD_FORECAST).state != STATE_UNKNOWN


@pytest.mark.asyncio
async def test_calendar_outage_recovery_and_stale_now_protection(
    harness: PlannerHarness, caplog: pytest.LogCaptureFixture
) -> None:
    """Calendar outages keep cached workday labels for load learning and never drop a quarter on await."""
    hass = harness.hass
    entry = await harness.setup_entry()
    harness.now = FIRST + timedelta(hours=1, minutes=30)

    # Calendar failure marks tariff-dependent outputs unknown once while keeping export price.
    harness.calendar_failed = True
    caplog.clear()
    for _ in range(2):
        await entry.runtime_data.async_refresh()
        for entity in (
            IMPORT_PRICE,
            PRICES,
            LOAD_FORECAST,
            STRATEGY,
            DISPATCH_PLAN,
            PLANNED_IMPORTS,
            PLANNED_EXPORTS,
            BACKUP_RUNTIME,
            TIME_TO_FULL,
        ):
            assert hass.states.get(entity).state == STATE_UNKNOWN
        assert float(hass.states.get(EXPORT_COMPENSATION).state) == pytest.approx(0.27)
    assert caplog.text.count("Workday calendar calendar.workdays failed:") == 1

    # During calendar outage, a quarter inside the cached 5-day range still learns with calendar workdays.
    assert entry.runtime_data._observe_workday(FIRST + timedelta(hours=2)) is True
    assert entry.runtime_data._observe_workday(FIRST + timedelta(days=2)) is False

    # Recovering switches to non-workday transfer rates when events are empty.
    harness.calendar_failed = False
    harness.workday_events = []
    harness.now += timedelta(minutes=5)
    await entry.runtime_data.async_refresh()
    assert before_vat(hass) == pytest.approx(0.33)
    assert float(hass.states.get(IMPORT_PRICE).state) == pytest.approx(0.4092)
    assert caplog.text.count("Workday calendar calendar.workdays recovered") == 1

    # Calendar becoming unavailable mid-run logs a failure and hides tariff-dependent outputs.
    hass.states.async_set("calendar.workdays", STATE_UNAVAILABLE)
    await entry.runtime_data.async_refresh()
    assert hass.states.get(IMPORT_PRICE).state == STATE_UNKNOWN
    assert caplog.text.count("Workday calendar calendar.workdays failed:") == 2
    hass.states.async_set("calendar.workdays", "on")
    await hass.async_block_till_done()
    assert before_vat(hass) == pytest.approx(0.33)

    # A silent load sensor across refreshes must never fabricate quarters.
    samples_before = len(entry.runtime_data.load.profile.samples)
    harness.now = FIRST + timedelta(hours=1, minutes=40)
    hass.states.async_set(LOAD_SOURCE, "5000", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    for step in range(1, 7):
        harness.now = FIRST + timedelta(hours=1, minutes=40 + 5 * step)
        await entry.runtime_data.async_refresh()
    assert len(entry.runtime_data.load.profile.samples) == samples_before

    # A load sensor update arriving while calendar.get_events is awaited must not wipe the quarter.
    harness.now = FIRST + timedelta(hours=2, minutes=15)
    hass.states.async_set(LOAD_SOURCE, "1000", {"unit_of_measurement": "W"})
    harness.now += timedelta(minutes=14)
    hass.states.async_set(LOAD_SOURCE, "1000", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    entry.runtime_data._workdays = None  # Force a calendar call on next refresh.

    async def load_updates_during_calendar() -> None:
        harness.now += timedelta(seconds=2)
        hass.states.async_set(LOAD_SOURCE, "1200", {"unit_of_measurement": "W"})
        await hass.async_block_till_done()

    harness.calendar_hook = load_updates_during_calendar
    await entry.runtime_data.async_refresh()
    harness.calendar_hook = None
    assert entry.runtime_data.load.profile._quarter.covered >= timedelta(minutes=14)

    # Reloading while calendar is unavailable logs no warnings and recovers when calendar returns.
    hass.states.async_set("calendar.workdays", STATE_UNAVAILABLE)
    caplog.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert "Workday calendar calendar.workdays failed:" not in caplog.text
    assert "Dispatch unavailable" not in caplog.text
    # Before calendar ever succeeds, learning skips rather than assuming Mon-Fri.
    assert entry.runtime_data._observe_workday(harness.now) is None
    hass.states.async_set("calendar.workdays", "on")
    await hass.async_block_till_done()
    assert before_vat(hass) == pytest.approx(0.05)


@pytest.mark.asyncio
async def test_options_live_solar_gap_and_discharge_floor_behavior(
    harness: PlannerHarness,
) -> None:
    """Test Options flow repricing, live PV averaging, 2-min PV gap rejection, and mid-slot floor."""
    hass = harness.hass
    entry = await harness.setup_entry()
    options = hass.config_entries.options
    options_view = OptionManagerFlowIndexView(options)
    form = await options.async_init(entry.entry_id)
    fields = {
        field["name"]: field.get("description", {}).get("suggested_value")
        for field in options_view._prepare_result_json(form)["data_schema"]
    }
    assert fields["backup_minimum_soc"] is None

    changed_settings = {
        **BASE_OPTIONS,
        "minimum_soc": 1.5,
        "backup_minimum_soc": 35,
        "backup_solar": False,
        "terminal_soc": 2.5,
        "tax": 0.02,
        "day_transfer": 0.06,
        "vat_percent": 25,
        "sell_fee": 0.04,
    }
    assert (
        await options.async_configure(
            form["flow_id"], {**changed_settings, "terminal_soc": 1}
        )
    )["errors"] == {"terminal_soc": "terminal_below_minimum"}
    assert (
        await options.async_configure(
            form["flow_id"], {**changed_settings, "full_charge_interval_days": 1.5}
        )
    )["errors"] == {"full_charge_interval_days": "full_charge_interval_not_whole"}

    await options.async_configure(form["flow_id"], changed_settings)
    await hass.async_block_till_done()
    assert float(hass.states.get(MINIMUM_SOC).state) == 1.5
    assert before_vat(hass) == pytest.approx(0.10)
    assert float(hass.states.get(IMPORT_PRICE).state) == pytest.approx(0.125)
    assert float(hass.states.get(EXPORT_COMPENSATION).state) == pytest.approx(-0.02)

    # Frequent telemetry does not trigger mid-slot replans.
    active_data = entry.runtime_data.data
    harness.publish_pv(1000)
    hass.states.async_set("sensor.battery", "1", {"unit_of_measurement": "%"})
    await hass.async_block_till_done()
    assert entry.runtime_data.data is active_data

    # Live PV averages over 1 minute for the current quarter, while backup_solar=False ignores it.
    harness.now = FIRST + timedelta(minutes=14)
    harness.publish_pv(1000)
    harness.now += timedelta(seconds=30)
    harness.publish_pv(3, "kW")
    harness.now = FIRST + timedelta(minutes=15)
    harness.publish_pv(3, "kW")
    await harness.tick()
    plan = hass.states.get(DISPATCH_PLAN).attributes["plan"]
    assert plan[0]["pv_kw"] == pytest.approx(2 / 3, abs=0.0001)
    assert float(hass.states.get(BACKUP_RUNTIME).state) == 0

    # A 3-minute PV dropout before a fresh report exceeds PV_MAX_AGE (2 min) and falls back to forecast.
    harness.now += timedelta(minutes=3)
    harness.publish_pv(4, "kW")
    harness.now += timedelta(seconds=30)
    assert entry.runtime_data._live_solar_kw(harness.now) is None

    # Reaching the discharge floor mid-slot leaves the active plan until refresh.
    hass.states.async_set("sensor.battery", "40", {"unit_of_measurement": "%"})
    harness.now = FIRST + timedelta(hours=1)
    await entry.runtime_data.async_refresh()
    assert current_dispatch(hass)["battery_discharge_kw"] > 0
    active_plan = entry.runtime_data.data.plan
    hass.states.async_set("sensor.battery", "1.5", {"unit_of_measurement": "%"})
    await hass.async_block_till_done()
    assert entry.runtime_data.data.plan is active_plan
    await entry.runtime_data.async_refresh()
    assert hass.states.get(STRATEGY).state == "passthrough"


@pytest.mark.asyncio
async def test_heating_forecast_fallback_deviation_and_load_persistence(
    harness: PlannerHarness, caplog: pytest.LogCaptureFixture
) -> None:
    """Test Boreas fallback/recovery, short horizon error, heating power learning, and reload."""
    hass = harness.hass
    entry = await harness.setup_entry()

    # Missing heating power still uses Boreas forecast without warnings.
    caplog.clear()
    hass.states.async_set(HEATING, STATE_UNAVAILABLE)
    await entry.runtime_data.async_refresh()
    assert float(hass.states.get(LOAD_FORECAST).state) == 1000
    assert "Heating forecast" not in caplog.text

    # Failing or malformed Boreas action logs once and falls back to scaled routine.
    harness.heating_failed = True
    await entry.runtime_data.async_refresh()
    assert hass.states.get(STRATEGY).state != STATE_UNKNOWN
    harness.heating_failed = False
    harness.heating_forecast = {"rows": []}
    await entry.runtime_data.async_refresh()
    assert (
        caplog.text.count(
            "Forecast from Boreas with boreas_forecast.get_forecast failed"
        )
        == 1
    )
    assert (
        caplog.text.count("Heating forecast from Boreas is unavailable or invalid") == 1
    )

    harness.publish_heating("0")
    await entry.runtime_data.async_refresh()
    assert "Forecast from Boreas recovered" in caplog.text
    assert "Heating forecast from Boreas recovered" in caplog.text

    # Learn two quarters with time-weighted heating power, then check deviation across reload.
    harness.now = FIRST + timedelta(minutes=15)
    hass.states.async_set(LOAD_SOURCE, "1", {"unit_of_measurement": "kW"})
    harness.now = FIRST + timedelta(minutes=20)
    harness.publish_heating("600")
    harness.now = FIRST + timedelta(minutes=25)
    hass.states.async_set(LOAD_SOURCE, "4", {"unit_of_measurement": "kW"})
    harness.now = FIRST + timedelta(minutes=30)
    hass.states.async_set(LOAD_SOURCE, "3000", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    assert entry.runtime_data.load.profile.samples[-1] == (
        (FIRST + timedelta(minutes=15)).timestamp(),
        2.0,
        True,
        0.4,
    )
    harness.now = FIRST + timedelta(minutes=45)
    hass.states.async_set(LOAD_SOURCE, "3000", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    deviation = hass.states.get(LOAD_DEVIATION)
    assert float(deviation.state) == pytest.approx(1000)
    assert deviation.attributes["window_start"] == "2026-12-07T08:30:00+02:00"
    assert deviation.attributes["window_end"] == "2026-12-07T08:45:00+02:00"

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert float(hass.states.get(LOAD_DEVIATION).state) == pytest.approx(1000)

    # Invalid heating power units and Boreas model-estimated fallbacks (measured: False)
    # are ignored; valid metered readings (including measured: True) work.
    for value, unit in (("6", "kWh"), ("-15", "W")):
        harness.publish_heating(value, unit)
        await entry.runtime_data.async_refresh()
        assert entry.runtime_data._heating_kw() is None
    hass.states.async_set(
        HEATING,
        "600",
        {"unit_of_measurement": "W", "device_class": "power", "measured": False},
    )
    await hass.async_block_till_done()
    assert entry.runtime_data._heating_kw() is None
    assert entry.runtime_data.load.profile._heating_kw is None
    hass.states.async_set(
        HEATING,
        "600",
        {"unit_of_measurement": "W", "device_class": "power", "measured": True},
    )
    await hass.async_block_till_done()
    assert entry.runtime_data._heating_kw() == 0.6
    assert entry.runtime_data.load.profile._heating_kw == 0.6
    harness.publish_heating("0.6", "kW")
    assert entry.runtime_data._heating_kw() == 0.6

    # Learned net-of-heating slots add Boreas forecast and stop cleanly when Boreas ends early.
    next_hour = FIRST + timedelta(hours=1)
    for weeks in range(1, 8):
        at = next_hour - timedelta(weeks=weeks)
        for quarter in range(4):
            sample = at + timedelta(minutes=15 * quarter)
            entry.runtime_data.load.profile.samples.append(
                (sample.timestamp(), 4.0, True, 1.5)
            )
    entry.runtime_data.load.profile.samples.sort(key=lambda row: row[0])
    harness.publish_heating("600", forecast=heating_rows(1000))
    await entry.runtime_data.async_refresh()
    assert hass.states.get(DISPATCH_PLAN).attributes["plan"][1][
        "load_kw"
    ] == pytest.approx(3.5)

    caplog.clear()
    harness.publish_heating("600", forecast=heating_rows(1000, next_hour))
    await entry.runtime_data.async_refresh()
    assert hass.states.get(STRATEGY).state == STATE_UNKNOWN
    assert (
        "Dispatch unavailable: Heating forecast from Boreas has no value for"
        " 2026-12-07T09:00:00+02:00, before the last price slot" in caplog.text
    )

    # Boreas outage mid-quarter switches back to whole-house routine (4 kW) and recovers cleanly.
    harness.heating_failed = True
    await entry.runtime_data.async_refresh()
    assert hass.states.get(DISPATCH_PLAN).attributes["plan"][1][
        "load_kw"
    ] == pytest.approx(4.0)


@pytest.mark.asyncio
async def test_reconfigure_health_boot_activation_and_error_logging(
    harness: PlannerHarness, caplog: pytest.LogCaptureFixture
) -> None:
    """Test reconfigure, battery health validation, device recreation, and boot activation."""
    hass = harness.hass
    hass.states.async_set(BATTERY_HEALTH, "80", {"unit_of_measurement": PERCENTAGE})
    entry = await harness.setup_entry(data={"battery_health": BATTERY_HEALTH})
    assert float(hass.states.get(EFFECTIVE_CAPACITY).state) == pytest.approx(8.0)

    # With backup_solar enabled, missing solar forecast marks backup runtime unknown until Helios loads.
    harness.set_loaded(harness.helios, False)
    await entry.runtime_data.async_refresh()
    for entity in (STRATEGY, BACKUP_RUNTIME, TIME_TO_FULL):
        assert hass.states.get(entity).state == STATE_UNKNOWN
    harness.set_loaded(harness.helios)
    await hass.async_block_till_done()
    assert float(hass.states.get(BACKUP_RUNTIME).state) > 0

    # Non-zero planned exports and export strategy publish spans and discharge floor.
    hass.states.async_set("sensor.battery", "80", {"unit_of_measurement": "%"})
    harness.now = FIRST + timedelta(hours=1)
    await entry.runtime_data.async_refresh()
    assert hass.states.get(STRATEGY).state == "export"
    assert hass.states.get(STRATEGY).attributes["discharge_floor"] == 0
    planned_exports = hass.states.get(PLANNED_EXPORTS)
    assert float(planned_exports.state) > 0
    assert planned_exports.attributes["slot_count"] >= 1
    assert planned_exports.attributes["slots"]

    # Reload via the UI reconfigure flow: sections open expanded, changing load polarity resets history,
    # and dropping grid meters removes savings while dropping pv_power keeps grid-only battery cost.
    flow = hass.config_entries.flow
    view = ConfigManagerFlowIndexView(flow)
    reconfig = await flow.async_init(
        DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
    )
    assert reconfig["step_id"] == "reconfigure"
    opt_form = await flow.async_configure(
        reconfig["flow_id"], {**BASE_REQUIRED, "invert_load": True}
    )
    reconfig_sections = view._prepare_result_json(opt_form)["data_schema"]
    assert all(section["expanded"] is True for section in reconfig_sections)
    kept_optional = {
        "battery": {
            "battery_health": BATTERY_HEALTH,
            "min_cell_voltage": CELL_VOLTAGE,
            "battery_power": BATTERY_POWER,
        },
        "solar": {"pv_forecast": [harness.helios.entry_id]},
        "household": {
            "heating_power": HEATING,
            "heating_forecast": harness.boreas.entry_id,
            "workday_calendar": "calendar.workdays",
        },
    }
    hass.states.async_set(LOAD_SOURCE, "-1000", {"unit_of_measurement": "W"})
    await flow.async_configure(opt_form["flow_id"], kept_optional)
    done = await flow.async_configure(
        opt_form["flow_id"], {**BASE_LIMITS, "export_kw": 0}
    )
    assert done["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert not entry.runtime_data.load.profile.samples
    assert entry.runtime_data.savings is None
    assert er.async_get(hass).async_get(DAILY_SAVINGS) is None
    assert er.async_get(hass).async_get(MONTHLY_SAVINGS) is None
    assert entry.runtime_data._live_load is None
    assert entry.runtime_data._live_pv is None
    assert entry.runtime_data.battery_cost is not None
    assert float(hass.states.get(LOAD_FORECAST).state) == 1000
    hass.states.async_set(LOAD_SOURCE, "1000", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.battery", "10", {"unit_of_measurement": "%"})
    harness.now = FIRST + timedelta(minutes=10)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "invert_load": False}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)

    # Unexpected solver bugs (including RuntimeError) log a traceback while keeping prices alive.
    caplog.clear()
    with patch.object(coordinator, "optimize", side_effect=RuntimeError("unexpected")):
        await entry.runtime_data.async_refresh()
    assert hass.states.get(STRATEGY).state == STATE_UNKNOWN
    assert hass.states.get(IMPORT_PRICE).state != STATE_UNAVAILABLE
    assert "Dispatch unavailable: unexpected" in caplog.text
    assert "Traceback" in caplog.text

    # Invalid battery health marks dependent outputs unknown; >100% clamps cleanly.
    for invalid, unit in (
        (STATE_UNAVAILABLE, PERCENTAGE),
        ("0", PERCENTAGE),
        ("125", PERCENTAGE),
        ("nan", PERCENTAGE),
        ("80", "kWh"),
    ):
        hass.states.async_set(BATTERY_HEALTH, invalid, {"unit_of_measurement": unit})
        await entry.runtime_data.async_refresh()
        assert hass.states.get(EFFECTIVE_CAPACITY).state == STATE_UNKNOWN
        assert hass.states.get(STRATEGY).state == STATE_UNKNOWN
    for valid_soh in ("102", "100"):
        hass.states.async_set(
            BATTERY_HEALTH, valid_soh, {"unit_of_measurement": PERCENTAGE}
        )
        await entry.runtime_data.async_refresh()
        assert float(hass.states.get(EFFECTIVE_CAPACITY).state) == 10.0

    # Recreate missing service device on reload and activate late inputs without warnings.
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    (service,) = dr.async_entries_for_config_entry(devices, entry.entry_id)
    assert await hass.config_entries.async_unload(entry.entry_id)
    for sensor in er.async_entries_for_config_entry(entities, entry.entry_id):
        entities.async_update_entity(sensor.entity_id, device_id=None)
    devices.async_remove_device(service.id)

    hass.states.async_set(BATTERY_HEALTH, "0", {"unit_of_measurement": PERCENTAGE})
    hass.states.async_set(LOAD_SOURCE, "invalid", {"unit_of_measurement": "W"})
    harness.set_loaded(harness.boreas, False)
    harness.set_loaded(harness.helios, False)
    caplog.clear()
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert "Dispatch unavailable" not in caplog.text
    assert "Heating forecast" not in caplog.text
    (recreated,) = dr.async_entries_for_config_entry(devices, entry.entry_id)
    assert entities.async_get(STRATEGY).device_id == recreated.id

    hass.states.async_set(BATTERY_HEALTH, "80", {"unit_of_measurement": PERCENTAGE})
    hass.states.async_set(LOAD_SOURCE, "1000", {"unit_of_measurement": "W"})
    harness.set_loaded(harness.boreas)
    harness.set_loaded(harness.helios)
    await hass.async_block_till_done()
    assert hass.states.get(STRATEGY).state == "import"
    assert "Dispatch unavailable" not in caplog.text

    # Inputs recovering between first_refresh and async_start_listeners activate immediately.
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.states.async_set(BATTERY_HEALTH, STATE_UNAVAILABLE)
    forward_setups = hass.config_entries.async_forward_entry_setups

    async def recover_during_forward(cfg: ConfigEntry, platforms: Any) -> None:
        assert cfg.runtime_data.data.effective_capacity is None
        hass.states.async_set(BATTERY_HEALTH, "100", {"unit_of_measurement": "%"})
        await forward_setups(cfg, platforms)

    with patch.object(
        hass.config_entries, "async_forward_entry_setups", recover_during_forward
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert float(hass.states.get(EFFECTIVE_CAPACITY).state) == 10.0
    assert hass.states.get(STRATEGY).state != STATE_UNKNOWN


@pytest.mark.asyncio
async def test_nordpool_repairs_immediate_recovery_and_savings(
    harness: PlannerHarness,
) -> None:
    """Test Nord Pool repairs, immediate recovery on entry change, market errors, and savings."""
    hass = harness.hass
    entry = await harness.setup_entry()
    issues = ir.async_get(hass)
    issue_id = f"nordpool_source_{entry.entry_id}"

    # Invalid Nord Pool area raises a repair and makes outputs unavailable.
    hass.config_entries.async_update_entry(harness.nordpool, data={"areas": ["EE"]})
    fetches = harness.prices_called.copy()
    await entry.runtime_data.async_refresh()
    assert harness.prices_called == fetches
    assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
    assert hass.states.get(EXPORT_LOSS).state == STATE_UNAVAILABLE
    assert (
        issues.async_get_issue(DOMAIN, issue_id).translation_key
        == "nordpool_area_invalid"
    )

    # Restoring the area in Nord Pool triggers immediate recovery without waiting 5 minutes.
    hass.config_entries.async_update_entry(harness.nordpool, data={"areas": [AREA]})
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, issue_id) is None
    assert hass.states.get(STRATEGY).state != STATE_UNAVAILABLE

    # Market fetch failure and empty prices report distinct translation keys without raising repairs.
    harness.now = FIRST + timedelta(days=3, hours=6, minutes=10)
    harness.prices_failed = True
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_exception.translation_key == "market_update_failed"
    assert hass.states.get(PRICES).state == STATE_UNAVAILABLE
    assert issues.async_get_issue(DOMAIN, issue_id) is None

    harness.prices_failed = False
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_exception.translation_key == "market_prices_missing"
    assert issues.async_get_issue(DOMAIN, issue_id) is None

    # Forecast exception fails planner coordinator while keeping live prices available.
    harness.full_market = True
    harness.now += timedelta(minutes=30)
    with patch.object(
        entry.runtime_data, "_async_forecast", side_effect=ValueError("Forecast failed")
    ):
        await entry.runtime_data.async_refresh()
    assert hass.states.get(STRATEGY).state == STATE_UNAVAILABLE
    assert len(hass.states.get(PRICES).attributes["prices"]) == 48
    assert hass.states.get(IMPORT_PRICE).state != STATE_UNAVAILABLE

    # Savings settle completed quarters and reset daily at local midnight while keeping monthly.
    await entry.runtime_data.async_refresh()
    harness.now = harness.now.replace(minute=45)
    hass.states.async_set(LOAD_SOURCE, "2500", {"unit_of_measurement": "W"})
    await entry.runtime_data.async_refresh()
    price = entry.runtime_data.market.current_price
    assert price is not None
    harness.publish_grid("100", "200")
    harness.now += timedelta(minutes=15)
    hass.states.async_set(LOAD_SOURCE, "2500", {"unit_of_measurement": "W"})
    harness.publish_grid("100.25", "200")
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    daily = hass.states.get(DAILY_SAVINGS)
    assert float(daily.state) == round((2.5 - 1) * 0.25 * price.buy, 2)
    assert daily.attributes["covered_hours"] == 0.25

    hass.states.async_set(GRID_IMPORT_METER, STATE_UNAVAILABLE)
    await hass.async_block_till_done()
    assert hass.states.get(DAILY_SAVINGS).state == STATE_UNKNOWN
    assert "covered_hours" not in hass.states.get(DAILY_SAVINGS).attributes
    harness.publish_grid("100.25", "200")
    await hass.async_block_till_done()

    harness.now = datetime(2026, 12, 10, 22, 0, tzinfo=UTC)
    await entry.runtime_data.async_refresh()
    assert float(hass.states.get(DAILY_SAVINGS).state) == 0.0
    assert hass.states.get(MONTHLY_SAVINGS).state == daily.state


@pytest.mark.asyncio
async def test_battery_cost_sign_inversion_night_pv_and_grid_only(
    harness: PlannerHarness,
) -> None:
    """Test inverted power sensors, PV/grid cost blending, night solar sleep, and grid-only mode."""
    hass = harness.hass
    harness.full_market = True
    harness.now = datetime(2026, 12, 11, 8, 0, tzinfo=UTC)
    harness.solar_forecast = [
        {"datetime": "invalid", "watts": -1000},
        None,
        {"datetime": (harness.now + timedelta(hours=1)).isoformat(), "watts": 500},
    ]
    entry = await harness.setup_entry(
        data={
            "capacity": 12,
            "invert_load": True,
            **INVERT_OPTIONAL_POWER,
        },
        options={"backup_solar": False},
        soc="50",
    )
    hass.states.async_set(
        LOAD_SOURCE,
        "-2500",
        {"unit_of_measurement": "W"},
        timestamp=harness.now.timestamp(),
    )
    hass.states.async_set(
        BATTERY_POWER,
        "-2000",
        {"unit_of_measurement": "W"},
        timestamp=harness.now.timestamp(),
    )
    harness.publish_pv(-1000)
    await hass.async_block_till_done()
    reader = entry.runtime_data
    await reader.async_refresh()
    assert hass.states.get(BATTERY_COST).state == STATE_UNKNOWN
    assert hass.states.get(DISPATCH_PLAN).attributes["plan"][1]["pv_kw"] == 0.5

    # Charge 1% from grid (PV 1 kW < 2.5 kW load), then 1% mixed (PV 3.5 kW => 1 kW surplus).
    harness.now += timedelta(minutes=5)
    for entity, value in ((LOAD_SOURCE, "-2500"), (BATTERY_POWER, "-2000")):
        hass.states.async_set(
            entity,
            value,
            {"unit_of_measurement": "W"},
            timestamp=harness.now.timestamp(),
        )
    harness.publish_pv(-3500)
    hass.states.async_set("sensor.battery", "51", {"unit_of_measurement": "%"})
    await reader.async_refresh()
    buy = float(hass.states.get(IMPORT_PRICE).state)
    assert float(hass.states.get(BATTERY_COST).state) == pytest.approx(
        (buy / 0.96 + 0.01) / 0.95
    )

    harness.now += timedelta(minutes=5)
    for entity, value in ((LOAD_SOURCE, "-2500"), (BATTERY_POWER, "-2000")):
        hass.states.async_set(
            entity,
            value,
            {"unit_of_measurement": "W"},
            timestamp=harness.now.timestamp(),
        )
    harness.publish_pv(-3500)
    hass.states.async_set("sensor.battery", "52", {"unit_of_measurement": "%"})
    await reader.async_refresh()
    expected_cost = (0.76 * buy / 0.96 + 0.01) / 0.95
    assert float(hass.states.get(BATTERY_COST).state) == pytest.approx(expected_cost)
    assert hass.states.get(BATTERY_COST).attributes["priced_energy_percent"] == round(
        200 / 52, 1
    )

    # 0% SOC blip and missing daytime PV or battery power hide cost without wiping inventory.
    hass.states.async_set("sensor.battery", "0", {"unit_of_measurement": "%"})
    await reader.async_refresh()
    assert hass.states.get(BATTERY_COST).state == STATE_UNKNOWN
    hass.states.async_set("sensor.battery", "52", {"unit_of_measurement": "%"})
    await hass.async_block_till_done()
    assert float(hass.states.get(BATTERY_COST).state) == pytest.approx(expected_cost)

    hass.states.async_set(PV_POWER, STATE_UNAVAILABLE)
    await reader.async_refresh()
    assert hass.states.get(BATTERY_COST).state == STATE_UNKNOWN
    assert hass.states.get(BACKUP_RUNTIME).state != STATE_UNKNOWN
    harness.publish_pv(-3500)
    await hass.async_block_till_done()
    assert float(hass.states.get(BATTERY_COST).state) == pytest.approx(expected_cost)

    # Sleeping solar inverter at night still prices grid charge across consecutive failed refreshes.
    harness.now = harness.now.replace(hour=20, minute=0)
    hass.states.async_set(PV_POWER, STATE_UNAVAILABLE)
    await reader.async_refresh()
    harness.now += timedelta(minutes=5)
    hass.states.async_set(
        BATTERY_POWER,
        "-2000",
        {"unit_of_measurement": "W"},
        timestamp=harness.now.timestamp(),
    )
    hass.states.async_set("sensor.battery", "53", {"unit_of_measurement": "%"})
    harness.prices_failed = True
    await reader.async_refresh()
    # A second consecutive failed refresh still falls back to cached market prices.
    harness.now += timedelta(minutes=5)
    hass.states.async_set(
        BATTERY_POWER,
        "-2000",
        {"unit_of_measurement": "W"},
        timestamp=harness.now.timestamp(),
    )
    hass.states.async_set("sensor.battery", "54", {"unit_of_measurement": "%"})
    await reader.async_refresh()
    harness.prices_failed = False
    await reader.async_refresh()
    assert hass.states.get(BATTERY_COST).attributes["priced_energy_percent"] == round(
        400 / 54, 1
    )

    # Missing battery_power keeps strategy available until a full charge is due.
    hass.states.async_set(BATTERY_POWER, STATE_UNAVAILABLE)
    reader.settings["full_charge_interval_days"] = 0
    await reader.async_refresh()
    assert hass.states.get(STRATEGY).state != STATE_UNKNOWN
    reader.settings["full_charge_interval_days"] = 14
    reader.full_charge.last_full = None
    await reader.async_refresh()
    assert hass.states.get(STRATEGY).state == STATE_UNKNOWN
    # Recovering battery_power immediately reactivates dispatch and cost tracking.
    hass.states.async_set(
        BATTERY_POWER,
        "-2000",
        {"unit_of_measurement": "W"},
        timestamp=harness.now.timestamp(),
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(STRATEGY).state != STATE_UNKNOWN

    # Grid-only setup without pv_power still tracks battery output cost.
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.config_entries.async_update_entry(
        entry, data={k: v for k, v in entry.data.items() if k != "pv_power"}
    )
    hass.states.async_set(
        BATTERY_POWER,
        "-2000",
        {"unit_of_measurement": "W"},
        timestamp=harness.now.timestamp(),
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    harness.now += timedelta(minutes=5)
    hass.states.async_set(
        BATTERY_POWER,
        "-2000",
        {"unit_of_measurement": "W"},
        timestamp=harness.now.timestamp(),
    )
    hass.states.async_set("sensor.battery", "55", {"unit_of_measurement": "%"})
    await entry.runtime_data.async_refresh()
    assert hass.states.get(BATTERY_COST).state != STATE_UNKNOWN


@pytest.mark.asyncio
async def test_maintenance_low_cell_top_off_and_entry_removal(
    harness: PlannerHarness,
) -> None:
    """Test full-charge deadline/cost learning, low-cell latch, top-off scaling, and deletion."""
    hass = harness.hass
    harness.full_market = True
    entry = await harness.setup_entry(
        data={"capacity": 12, "battery_health": BATTERY_HEALTH},
        options={
            "minimum_soc": 1.5,
            "terminal_soc": 2.5,
            "full_charge_interval_days": 14,
            "backup_minimum_soc": 35,
            "backup_solar": False,
        },
        soc="24",
    )
    hass.states.async_set(BATTERY_HEALTH, "100", {"unit_of_measurement": "%"})
    await entry.runtime_data.async_refresh()

    # Low cell voltage latches reported empty without withdrawing the active plan.
    before = entry.runtime_data.data
    hass.states.async_set(CELL_VOLTAGE, "2.95", {"unit_of_measurement": "V"})
    await hass.async_block_till_done()
    minimum_soc = hass.states.get(MINIMUM_SOC)
    assert float(minimum_soc.state) == pytest.approx(25.14)
    assert minimum_soc.attributes["low_cell_discharge_floor"] == 24
    assert entry.runtime_data.data is before
    await entry.runtime_data.async_refresh()
    assert current_dispatch(hass)["battery_discharge_kw"] == 0

    # Explicit backup floor stays on the reported scale.
    hass.states.async_set("sensor.battery", "45", {"unit_of_measurement": "%"})
    await entry.runtime_data.async_refresh()
    assert float(hass.states.get(BACKUP_RUNTIME).state) > 0

    # Unreadable cell voltage marks floor unknown immediately and blocks dispatch on refresh.
    hass.states.async_set(CELL_VOLTAGE, STATE_UNAVAILABLE)
    await hass.async_block_till_done()
    assert hass.states.get(MINIMUM_SOC).state == STATE_UNKNOWN
    await entry.runtime_data.async_refresh()
    assert hass.states.get(STRATEGY).state == STATE_UNKNOWN
    hass.states.async_set(CELL_VOLTAGE, "3.2", {"unit_of_measurement": "V"})
    await hass.async_block_till_done()

    # Confirmed 100% clears low-cell latch and resets the maintenance interval.
    hass.states.async_set(
        "sensor.battery",
        "100",
        {"unit_of_measurement": "%"},
        timestamp=harness.now.timestamp(),
    )
    await hass.async_block_till_done()
    assert hass.states.get(MINIMUM_SOC).attributes["low_cell_discharge_floor"] == 0
    assert datetime.fromisoformat(hass.states.get(LAST_FULL).state) == harness.now

    # Corrupt load storage logs warning; learned top-off scales SOC and saves cost on unload.
    assert await hass.config_entries.async_unload(entry.entry_id)
    await entry_store(hass, entry.entry_id, "load").async_save({"broken": True})
    last_full = harness.now - timedelta(days=7)
    await entry_store(hass, entry.entry_id, "full_charge").async_save(
        {
            "source": "sensor.battery",
            "last_full": last_full.isoformat(),
            "at_full": False,
            "deadline": None,
            "low_cell_floor": 0,
            "cell_trip_captured": False,
            "top_off_scope": [BATTERY_POWER, False, 12],
            "partial_top_off_kwh": 0,
            "top_off_sessions": [
                ((harness.now - timedelta(days=14)).isoformat(), 14, 3, 7.2),
                (last_full.isoformat(), 7, 2, 3.6),
            ],
            "full_charge_costs": [],
        }
    )
    hass.states.async_set("sensor.battery", "90", {"unit_of_measurement": "%"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coord = entry.runtime_data
    await coord.async_refresh()
    assert hass.states.get(DISPATCH_PLAN).attributes[
        "terminal_target_soc"
    ] == pytest.approx(round(2.5 * 99 / 70, 3))
    floor = float(hass.states.get(MINIMUM_SOC).state)
    assert floor == pytest.approx(1.5 * 99 / 70)

    # Market entities return None cleanly if read directly while market snapshot is None.
    saved_market = coord.market
    coord.market = None
    try:
        from custom_components.metis_planner.binary_sensor import ExportLossSensor
        from custom_components.metis_planner.sensor import (
            _LIVE_PRICE_SENSORS,
            PlannerMarketSensor,
        )

        price_sensor = PlannerMarketSensor(entry, _LIVE_PRICE_SENSORS[0])
        assert price_sensor.native_value is None
        assert price_sensor.extra_state_attributes is None
        assert ExportLossSensor(entry).is_on is None
    finally:
        coord.market = saved_market

    # Unreadable battery_health marks kWh-calibrated discharge floor unknown.
    hass.states.async_set(BATTERY_HEALTH, STATE_UNAVAILABLE)
    await coord.async_refresh()
    assert hass.states.get(MINIMUM_SOC).state == STATE_UNKNOWN
    hass.states.async_set(BATTERY_HEALTH, "100", {"unit_of_measurement": "%"})
    await hass.async_block_till_done()

    # Charging across 98.5%->99.1% publishes whole-percent target 100%, and charging
    # while clamped at 99% updates BatteryCostTracker via stored SOC.
    hass.states.async_set(
        BATTERY_POWER,
        "3600",
        {"unit_of_measurement": "W"},
        timestamp=harness.now.timestamp(),
    )
    hass.states.async_set(
        "sensor.battery",
        "98.5",
        {"unit_of_measurement": "%"},
        timestamp=harness.now.timestamp(),
    )
    await hass.async_block_till_done()
    coord.settings["full_charge_interval_days"] = 1
    coord.full_charge._deadline = harness.now
    await coord.async_refresh()
    assert hass.states.get(STRATEGY).state == "import"
    assert hass.states.get(STRATEGY).attributes["end_soc"] == 100

    hass.states.async_set(
        "sensor.battery",
        "99",
        {"unit_of_measurement": "%"},
        timestamp=harness.now.timestamp(),
    )
    await hass.async_block_till_done()
    await coord.async_refresh()
    before_pct = hass.states.get(BATTERY_COST).attributes["priced_energy_percent"]
    harness.now += timedelta(minutes=5)
    hass.states.async_set(
        BATTERY_POWER,
        "3600",
        {"unit_of_measurement": "W"},
        timestamp=harness.now.timestamp(),
    )
    await hass.async_block_till_done()
    await coord.async_refresh()
    assert (
        hass.states.get(BATTERY_COST).attributes["priced_energy_percent"] > before_pct
    )
    coord.full_charge._deadline = None

    # Due full charge records its deadline and cost and persists both on unload.
    coord.settings["full_charge_interval_days"] = 1
    with patch.object(coordinator, "optimize", side_effect=NoPlanError("No plan")):
        await coord.async_refresh()
    assert coord.full_charge._deadline is None
    await coord.async_refresh()
    deadline = harness.now + timedelta(days=1)
    assert coord.full_charge._deadline == deadline
    [(learned_for, learned_eur)] = coord.full_charge._full_charge_costs
    assert learned_for == deadline and learned_eur >= 0

    assert await hass.config_entries.async_unload(entry.entry_id)
    saved = await entry_store(hass, entry.entry_id, "full_charge").async_load()
    assert saved["deadline"] == deadline.isoformat()
    assert saved["full_charge_costs"] == [[deadline.isoformat(), learned_eur]]
    assert hass.states.get(EXPORT_LOSS).state == STATE_UNAVAILABLE
    for cancel in harness.scheduled_cancellations:
        cancel.assert_called_once_with()

    saved_files = list(
        (harness.tmp_path / ".storage").glob(f"{DOMAIN}.*.{entry.entry_id}")
    )
    assert len(saved_files) >= 5
    await hass.config_entries.async_remove(entry.entry_id)
    assert all(not path.exists() for path in saved_files)
    assert not er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert not dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)


CARD_FILE = Path(metis_planner.__file__).parent / "frontend" / "metis-price-card.js"


def test_price_card_ships_with_the_integration() -> None:
    source = CARD_FILE.read_text(encoding="utf-8")
    assert "customElements.define(CARD, MetisPriceCard)" in source
    assert "window.customCards.push" in source
    assert "static getConfigForm()" in source
    assert "static getStubConfig()" in source


@pytest.mark.asyncio
async def test_unload_cancels_scheduled_refresh_pv_during_await_and_forecast_error(
    harness: PlannerHarness, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify unload/shutdown cancellation, live PV after awaits, stale entity removal, and provider errors."""
    hass = harness.hass
    entry = await harness.setup_entry()

    # PV power reported while forecast rows are awaited is still used for live PV with live_now.
    harness.now = FIRST + timedelta(minutes=12)
    harness.publish_pv(2500)
    await hass.async_block_till_done()
    harness.now += timedelta(minutes=1)
    harness.publish_pv(2500)
    await hass.async_block_till_done()
    real_rows = entry.runtime_data._async_forecast_rows

    async def pv_arrives_during_forecast(key: str) -> Any:
        if key == "pv_forecast":
            harness.now += timedelta(seconds=2)
            harness.publish_pv(2500)
        return await real_rows(key)

    with patch.object(
        entry.runtime_data,
        "_async_forecast_rows",
        side_effect=pv_arrives_during_forecast,
    ):
        await entry.runtime_data.async_refresh()
    # FIRST is 06:00–07:00; live_now = 06:13:02 leaves 118 s of the quarter over 2818 s remaining.
    assert current_dispatch(hass)["pv_kw"] == pytest.approx(
        (118 / 2818) * 2.5, abs=0.0001
    )

    # Unexpected runtime error from a forecast provider degrades cleanly without crashing.
    caplog.clear()

    async def crashing_forecast(_call: ServiceCall) -> Any:
        raise RuntimeError("provider crash")

    hass.services.async_register(
        "helios_forecast",
        "get_forecast",
        crashing_forecast,
        supports_response=SupportsResponse.ONLY,
    )
    assert await entry.runtime_data._async_forecast_rows("pv_forecast") is None
    assert "provider crash" in caplog.text
    assert "Traceback" in caplog.text

    # Removing battery_power on reload removes orphaned battery_output_cost from the entity registry.
    assert er.async_get(hass).async_get(BATTERY_COST) is not None
    hass.config_entries.async_update_entry(
        entry, data={k: v for k, v in entry.data.items() if k != "battery_power"}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert er.async_get(hass).async_get(BATTERY_COST) is None

    # Home Assistant stopping cancels the UTC timer and blocks new refreshes or activations.
    with patch.object(
        entry.runtime_data, "async_refresh", new_callable=AsyncMock
    ) as ref:
        hass.set_state(CoreState.stopping)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
        harness.scheduled_cancellations[-1].assert_called_once_with()
        harness.schedule.call_args.args[1](harness.now + timedelta(minutes=5))
        entry.runtime_data._schedule_activation()
        await hass.async_block_till_done()
        ref.assert_not_awaited()
    hass.set_state(CoreState.running)

    # Reload to re-attach listeners, then verify unloading cancels an in-flight scheduled refresh.
    assert await hass.config_entries.async_reload(entry.entry_id)
    started = asyncio.Event()
    cancelled = False

    async def blocked_refresh() -> None:
        nonlocal cancelled
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled = True
            raise

    with patch.object(entry.runtime_data, "async_refresh", side_effect=blocked_refresh):
        harness.schedule.call_args.args[1](harness.now + timedelta(minutes=5))
        await started.wait()
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert cancelled


@pytest.mark.asyncio
async def test_price_card_is_served_and_loaded_with_the_frontend() -> None:
    hass = Mock()
    hass.http.async_register_static_paths = AsyncMock()
    hass.config.components = {"http", "frontend"}
    hass.async_add_executor_job = AsyncMock(side_effect=lambda job: job())
    card_hash = sha256(CARD_FILE.read_bytes()).hexdigest()[:12]
    with patch.object(metis_planner, "add_extra_js_url") as add_js:
        assert await metis_planner.async_setup(hass, {})
        [[[static]], _] = hass.http.async_register_static_paths.call_args
        assert static.url_path == "/metis_planner/metis-price-card.js"
        assert static.path == str(CARD_FILE)
        # The URL changes with the card's content, so browsers drop stale copies.
        add_js.assert_called_once_with(
            hass, f"/metis_planner/metis-price-card.js?v={card_hash}"
        )

        # Without the frontend (as in a headless core), nothing is registered.
        hass.config.components = {"http"}
        hass.http.async_register_static_paths.reset_mock()
        add_js.reset_mock()
        assert await metis_planner.async_setup(hass, {})
        hass.http.async_register_static_paths.assert_not_called()
        add_js.assert_not_called()


@pytest.mark.asyncio
async def test_load_during_await_recovery_failure_unready_and_negative_zero(
    harness: PlannerHarness,
) -> None:
    """Verify post-await load refresh, recovery during forecast, clean backoff, and -0.0."""
    hass = harness.hass
    # Startup failures on available providers must not mark them unready or duplicate refresh.
    harness.calendar_failed = True
    harness.solar_failed = True
    harness.custom_prices = (-0.0, -0.0, -0.0, -0.0)
    entry = await harness.setup_entry(
        options={
            "buy_fee": 0,
            "tax": 0,
            "day_transfer": 0,
            "night_transfer": 0,
            "vat_percent": 0,
            "sell_fee": 0,
        }
    )
    coord = entry.runtime_data
    assert len(harness.calendar_called) == 1
    assert "workday_calendar" not in coord._unready
    assert "pv_forecast" not in coord._unready
    assert ("pv_forecast", harness.helios.entry_id) in coord._failing_forecasts

    # Calendar state flip during backoff does not trigger a wasted refresh.
    hass.states.async_set("calendar.workdays", STATE_OFF)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(harness.calendar_called) == 1

    # Reloading/updating a failing forecast provider triggers an immediate retry.
    harness.solar_failed = False
    harness.calendar_failed = False
    async_dispatcher_send(
        hass, SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryChange.UPDATED, harness.helios
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ("pv_forecast", harness.helios.entry_id) not in coord._failing_forecasts

    # Restore working calendar and verify -0.0 normalization + load arriving during forecast rows.
    harness.now += timedelta(minutes=6)
    await coord.async_refresh()
    price_rows = hass.states.get(PRICES).attributes["prices"]
    assert price_rows
    for row in price_rows:
        assert copysign(1.0, row["b"]) == 1.0
        assert copysign(1.0, row["s"]) == 1.0
    harness.now = FIRST + timedelta(minutes=16)
    hass.states.async_set(LOAD_SOURCE, "1000", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    harness.now = FIRST + timedelta(minutes=20)
    real_rows = coord._async_forecast_rows

    async def load_arrives_during_forecast(key: str) -> Any:
        if key == "pv_forecast":
            hass.states.async_set(LOAD_SOURCE, "5000", {"unit_of_measurement": "W"})
            harness.now += timedelta(minutes=2)
            hass.states.async_set(LOAD_SOURCE, "5000", {"unit_of_measurement": "W"})
        return await real_rows(key)

    with patch.object(
        coord, "_async_forecast_rows", side_effect=load_arrives_during_forecast
    ):
        await coord.async_refresh()
    # 4 min at 1 kW + 2 min at 5 kW over 6 covered minutes => 7/3 kW (> 1 kW).
    assert current_dispatch(hass)["load_kw"] > 1.5

    # Load recovering from unavailable while _async_forecast runs triggers immediate follow-up.
    hass.states.async_set(LOAD_SOURCE, STATE_UNAVAILABLE)
    await hass.async_block_till_done()
    real_forecast = coord._async_forecast

    async def load_recovers_during_forecast(*args: Any, **kwargs: Any) -> Any:
        result = await real_forecast(*args, **kwargs)
        hass.states.async_set(LOAD_SOURCE, "1000", {"unit_of_measurement": "W"})
        return result

    with patch.object(
        coord, "_async_forecast", side_effect=load_recovers_during_forecast
    ):
        await coord.async_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(STRATEGY).state != STATE_UNKNOWN

    # Core config updates reload the entry only when the time zone changes (and not on shutdown).
    with patch.object(
        hass.config_entries,
        "async_schedule_reload",
        wraps=hass.config_entries.async_schedule_reload,
    ) as schedule_reload:
        hass.bus.async_fire(EVENT_CORE_CONFIG_UPDATE)
        await hass.async_block_till_done()
        schedule_reload.assert_not_called()

        hass.set_state(CoreState.stopping)
        await hass.config.async_set_time_zone("UTC")
        hass.bus.async_fire(EVENT_CORE_CONFIG_UPDATE)
        await hass.async_block_till_done()
        schedule_reload.assert_not_called()

        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_CORE_CONFIG_UPDATE)
        await hass.async_block_till_done(wait_background_tasks=True)
        schedule_reload.assert_called_once_with(entry.entry_id)
        assert str(entry.runtime_data.load.profile.zone) == "UTC"


@pytest.mark.asyncio
async def test_multi_helios_summing_and_limit_unclipping_with_repair(
    harness: PlannerHarness,
) -> None:
    """Sum multiple Helios entries and auto-detect/unclip Helios grid limits with a repair warning."""
    hass = harness.hass
    helios_west = await async_add_entry(
        hass, config_entry({}, domain="helios_forecast", title="West Roof")
    )
    next_hour = FIRST + timedelta(hours=1)
    by_entry = {
        harness.helios.entry_id: [
            {"datetime": next_hour.isoformat(), "watts": 500.0},
        ],
        helios_west.entry_id: [
            {
                "datetime": next_hour.isoformat(),
                "watts": 400.0,
                "pv_potential_w": 1500.0,
            },
        ],
    }

    async def multi_helios_action(call: ServiceCall) -> dict[str, Any]:
        return {"forecast": by_entry[call.data["config_entry_id"]]}

    hass.services.async_register(
        "helios_forecast",
        "get_forecast",
        multi_helios_action,
        supports_response=SupportsResponse.ONLY,
    )
    # Configure forward export_limit_kw on both Helios entries, and expose in-memory
    # pv_potential_w on the first entry (as Helios 2026.12.0 does).
    hass.config_entries.async_update_entry(
        harness.helios, options={"export_limit_kw": 0.0}
    )
    hass.config_entries.async_update_entry(helios_west, options={"ac_limit_kw": 3.0})
    hass.data["helios_forecast"] = {
        harness.helios.entry_id: Mock(
            data=Mock(
                points=[
                    Mock(t=FIRST - timedelta(hours=1), pv_potential_w=None),
                    Mock(t=FIRST - timedelta(hours=1), pv_potential_w=9999.0),
                    Mock(t=next_hour, pv_potential_w=2000.0),
                ]
            )
        )
    }

    # Start while helios_west is not loaded yet -> waits for both entries before planning.
    entry = await harness.setup_entry(
        data={
            "pv_forecast": [harness.helios.entry_id, helios_west.entry_id],
            "pv_power": None,
        }
    )
    hass.config_entries.async_update_entry(
        entry, data={k: v for k, v in entry.data.items() if v is not None}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert hass.states.get(STRATEGY).state == STATE_UNKNOWN
    issue_id = f"helios_limits_{entry.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders == {"entries": "Helios, West Roof"}

    # Once helios_west loads, Metis activates automatically and sums unclipped potentials
    # (2.0 kW from Helios in-memory points + 1.5 kW from West Roof row = 3.5 kW).
    harness.set_loaded(helios_west)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(STRATEGY).state != STATE_UNKNOWN
    assert hass.states.get(DISPATCH_PLAN).attributes["plan"][1][
        "pv_kw"
    ] == pytest.approx(3.5)

    # Clearing the forward limits in Helios immediately clears the repair issue.
    hass.config_entries.async_update_entry(harness.helios, options={})
    hass.config_entries.async_update_entry(helios_west, options={})
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
