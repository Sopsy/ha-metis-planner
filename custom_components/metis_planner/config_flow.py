"""Configure the planner and its inputs through the UI."""

from collections import Counter
from collections.abc import Mapping
from typing import Any, Literal, override

import probatio
from homeassistant import data_entry_flow
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import (
    PERCENTAGE,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector
from homeassistant.helpers.field_visibility import ConditionOperator
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_LOW_CELL_VOLTAGE,
    DOMAIN,
    FORECAST_INTEGRATIONS,
    FORECAST_PROVIDERS,
    GRID_METERS,
    forecast_entry_ids,
)
from .coordinator import PlannerConfigEntry
from .market import PRICE_ERRORS, async_fetch_rows, async_nordpool_areas

_INVERT = selector.BooleanSelector()
_IMPORT_METER, _EXPORT_METER = GRID_METERS
_POWER_UNITS: list[str] = [UnitOfPower.WATT, UnitOfPower.KILO_WATT]
_ENERGY_UNITS: list[str] = [UnitOfEnergy.WATT_HOUR, UnitOfEnergy.KILO_WATT_HOUR]
_VOLTAGE_UNITS: list[str] = [
    UnitOfElectricPotential.VOLT,
    UnitOfElectricPotential.MILLIVOLT,
]
_HEATING_FORECAST_ENTRY = selector.ConfigEntrySelector(
    {"integration": FORECAST_PROVIDERS["heating_forecast"]}
)
_WORKDAY_CALENDAR = selector.EntitySelector({"filter": {"domain": "calendar"}})
_EXCLUDED_PREFIXES = tuple(
    f"sensor.{domain}_" for domain in sorted(FORECAST_INTEGRATIONS)
)
_BOREAS_HEATING_POWER = "sensor.boreas_forecast_heating_power"
_OPTIONAL_SECTION_KEYS: dict[str, tuple[str, ...]] = {
    "battery": (
        "battery_health",
        "battery_power",
        "invert_battery_power",
        "battery_voltage",
        "min_cell_voltage",
        "max_cell_voltage",
    ),
    "grid": (_IMPORT_METER, _EXPORT_METER),
    "solar": ("pv_forecast", "pv_power", "invert_pv_power"),
    "household": ("heating_power", "heating_forecast", "workday_calendar"),
}


def _excluded_entities(
    hass: HomeAssistant, *, allow_boreas_heating: bool = False
) -> list[str]:
    """Forecast and planner sensors to hide and reject as measured inputs."""
    entities = getattr(er.async_get(hass), "entities", None) or {}
    excluded = {
        entry.entity_id
        for entry in entities.values()
        if entry.domain == "sensor"
        and entry.platform in FORECAST_INTEGRATIONS
        and not (
            allow_boreas_heating
            and entry.platform == "boreas_forecast"
            and entry.translation_key == "heating_power"
        )
    }
    excluded.update(
        entity_id
        for entity_id in hass.states.async_entity_ids("sensor")
        if entity_id not in entities
        and entity_id.startswith(_EXCLUDED_PREFIXES)
        and not (allow_boreas_heating and entity_id == _BOREAS_HEATING_POWER)
    )
    return sorted(excluded)


def _sensor(
    unit: str | list[str], exclude: list[str] | None = None
) -> selector.EntitySelector:
    config = selector.EntitySelectorConfig(
        filter={"domain": "sensor", "unit_of_measurement": unit}
    )
    if exclude:
        config["exclude_entities"] = exclude
    return selector.EntitySelector(config)


def _helios_options(hass: HomeAssistant) -> list[selector.SelectOptionDict]:
    entries = [
        entry
        for entry in hass.config_entries.async_entries(
            FORECAST_PROVIDERS["pv_forecast"]
        )
        if entry.disabled_by is None
    ]
    counts = Counter(entry.title for entry in entries)
    return [
        selector.SelectOptionDict(
            value=entry.entry_id,
            label=(
                f"{entry.title} ({entry.entry_id[-6:]})"
                if counts[entry.title] > 1
                else entry.title
            ),
        )
        for entry in entries
    ]


def _invert_option(field: str) -> data_entry_flow.Optional:
    return data_entry_flow.Optional(
        f"invert_{field}",
        visible={"field": field, "operator": ConditionOperator.EXISTS},
    )


def _required_sources_schema(hass: HomeAssistant, areas: list[str]) -> probatio.Schema:
    excluded = _excluded_entities(hass)
    return probatio.Schema(
        {
            probatio.Required("area"): selector.SelectSelector(
                {"options": areas, "mode": selector.SelectSelectorMode.DROPDOWN}
            ),
            probatio.Required("soc"): _sensor(PERCENTAGE, excluded),
            probatio.Required("load"): _sensor(_POWER_UNITS, excluded),
            _invert_option("load"): _INVERT,
        }
    )


def _optional_sections(
    hass: HomeAssistant, helios_options: list[selector.SelectOptionDict]
) -> dict[str, dict[Any, Any]]:
    excluded = _excluded_entities(hass)
    heating_excluded = _excluded_entities(hass, allow_boreas_heating=True)
    power_sensor = _sensor(_POWER_UNITS, excluded)
    energy_sensor = _sensor(_ENERGY_UNITS, excluded)
    voltage_sensor = _sensor(_VOLTAGE_UNITS, excluded)
    return {
        "battery": {
            probatio.Optional("battery_health"): _sensor(PERCENTAGE, excluded),
            probatio.Optional("battery_power"): power_sensor,
            _invert_option("battery_power"): _INVERT,
            data_entry_flow.Optional(
                "battery_voltage",
                visible={
                    "field": "battery_power",
                    "operator": ConditionOperator.EXISTS,
                },
            ): voltage_sensor,
            probatio.Optional("min_cell_voltage"): voltage_sensor,
            data_entry_flow.Optional(
                "max_cell_voltage",
                visible=[
                    {
                        "field": "min_cell_voltage",
                        "operator": ConditionOperator.EXISTS,
                    },
                    {
                        "field": "battery_power",
                        "operator": ConditionOperator.EXISTS,
                    },
                ],
            ): voltage_sensor,
        },
        "grid": {
            probatio.Optional(_IMPORT_METER): energy_sensor,
            probatio.Optional(_EXPORT_METER): energy_sensor,
        },
        "solar": {
            probatio.Optional("pv_forecast"): selector.SelectSelector(
                {
                    "options": helios_options,
                    "multiple": True,
                    "mode": selector.SelectSelectorMode.DROPDOWN,
                }
            ),
            probatio.Optional("pv_power"): power_sensor,
            _invert_option("pv_power"): _INVERT,
        },
        "household": {
            probatio.Optional("heating_power"): _sensor(_POWER_UNITS, heating_excluded),
            probatio.Optional("heating_forecast"): _HEATING_FORECAST_ENTRY,
            probatio.Optional("workday_calendar"): _WORKDAY_CALENDAR,
        },
    }


def _numeric_field(
    unit: str,
    minimum: float = 0,
    maximum: float | None = None,
    *,
    step: Literal["any"] | float = "any",
) -> selector.NumberSelector:
    """Create a numeric box with units, allowing decimals by default."""
    config: selector.NumberSelectorConfig = {
        "min": minimum,
        "step": step,
        "mode": selector.NumberSelectorMode.BOX,
        "unit_of_measurement": unit,
    }
    if maximum is not None:
        config["max"] = maximum
    return selector.NumberSelector(config)


_POWER = _numeric_field("kW")
_POSITIVE_POWER = _numeric_field("kW", 0.01)
_EFFICIENCY = _numeric_field("%", 1, 100)
_PERCENT = _numeric_field("%", maximum=100)
_PRICE = _numeric_field("EUR/kWh")


def _battery_schema(*, has_cell_voltage: bool) -> probatio.Schema:
    fields: dict[Any, Any] = {
        probatio.Required("capacity"): _numeric_field("kWh", 0.01),
        probatio.Required("inverter_kw"): _POSITIVE_POWER,
        probatio.Required("charge_kw"): _POSITIVE_POWER,
        probatio.Required("absorption_kw"): _POSITIVE_POWER,
        probatio.Required("import_kw"): _POWER,
        probatio.Required("export_kw"): _POWER,
    }
    if has_cell_voltage:
        fields[
            probatio.Required("low_cell_voltage", default=DEFAULT_LOW_CELL_VOLTAGE)
        ] = _numeric_field("V", 0.01)
    fields.update(
        {
            probatio.Required("charge_efficiency", default=96): _EFFICIENCY,
            probatio.Required("discharge_efficiency", default=95): _EFFICIENCY,
            probatio.Required("wear", default=0.01): _PRICE,
        }
    )
    return probatio.Schema(fields)


_BATTERY_BASE = _battery_schema(has_cell_voltage=False)
_BATTERY_WITH_CELL = _battery_schema(has_cell_voltage=True)
_OPTIONS = probatio.Schema(
    {
        probatio.Required("minimum_soc", default=10): _PERCENT,
        probatio.Required("terminal_soc", default=50): _PERCENT,
        probatio.Required("full_charge_interval_days", default=0): _numeric_field(
            UnitOfTime.DAYS, maximum=365, step=1
        ),
        probatio.Optional("backup_minimum_soc"): _PERCENT,
        probatio.Required("backup_solar", default=True): selector.BooleanSelector(),
        probatio.Required("buy_fee", default=0): _PRICE,
        probatio.Required("tax", default=0): _PRICE,
        probatio.Required("day_transfer", default=0): _PRICE,
        probatio.Required("night_transfer", default=0): _PRICE,
        probatio.Required("vat_percent", default=0): _PERCENT,
        probatio.Required("sell_fee", default=0): _PRICE,
    }
)


class PlannerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Collect input entities, hardware limits, and tariff details."""

    _data: dict[str, Any]

    @staticmethod
    @callback
    @override
    def async_get_options_flow(
        config_entry: PlannerConfigEntry,
    ) -> PlannerOptionsFlow:
        """Open the battery level and tariff options."""
        return PlannerOptionsFlow()

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect required sources for a new entry."""
        return await self._async_required_sources(SOURCE_USER, user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect required sources for an existing entry."""
        return await self._async_required_sources(SOURCE_RECONFIGURE, user_input)

    async def _async_required_sources(
        self, step: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        areas = sorted(async_nordpool_areas(self.hass))
        if not areas:
            return self.async_abort(reason="nordpool_missing")
        schema = _required_sources_schema(self.hass, areas)
        saved = self._saved_data
        if user_input is None:
            suggested = {
                key: value
                for key, value in saved.items()
                if key != "area" or value in areas
            }
            return _show_form(self, step, schema, suggested)
        area = user_input["area"]
        # An unchanged area is not checked, so hardware can be edited in an outage.
        if area != saved.get("area") and not await _async_has_prices(self.hass, area):
            return _show_form(
                self, step, schema, user_input, {"base": "cannot_connect"}
            )
        self._data = user_input
        return await self.async_step_optional_sources()

    async def async_step_optional_sources(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect optional sources and validate the grid meter and heating pairs."""
        if user_input is None:
            return _show_optional_sources(self, self._saved_data)
        cleaned: dict[str, Any] = {
            key: value
            for group in user_input.values()
            for key, value in group.items()
            if value not in ("", [])
        }
        if "pv_forecast" in cleaned:
            cleaned["pv_forecast"] = list(forecast_entry_ids(cleaned["pv_forecast"]))
        import_meter = cleaned.get(_IMPORT_METER)
        export_meter = cleaned.get(_EXPORT_METER)
        if bool(import_meter) != bool(export_meter):
            return _show_optional_sources(self, cleaned, {"base": "grid_meter_pair"})
        if import_meter and import_meter == export_meter:
            return _show_optional_sources(self, cleaned, {"base": "same_grid_meter"})
        # The forecast heating replaces the measured heating in the routine.
        if bool(cleaned.get("heating_power")) != bool(cleaned.get("heating_forecast")):
            return _show_optional_sources(self, cleaned, {"base": "heating_pair"})

        self._data.update(cleaned)
        return await self.async_step_battery()

    @property
    def _saved_data(self) -> Mapping[str, Any]:
        if self.source == SOURCE_RECONFIGURE:
            return self._get_reconfigure_entry().data
        return {}

    async def async_step_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate settings that depend on other numeric fields."""
        reconfigure = self.source == SOURCE_RECONFIGURE
        schema = (
            _BATTERY_WITH_CELL if "min_cell_voltage" in self._data else _BATTERY_BASE
        )
        if user_input is None:
            return _show_form(
                self, "battery", schema, self._saved_data, last_step=reconfigure
            )
        errors = {}
        if user_input["charge_kw"] > user_input["inverter_kw"]:
            errors["charge_kw"] = "charge_above_inverter"
        if user_input["absorption_kw"] > user_input["charge_kw"]:
            errors["absorption_kw"] = "absorption_above_charge"
        if errors:
            return _show_form(
                self, "battery", schema, user_input, errors, last_step=reconfigure
            )

        self._data.update(user_input)
        if reconfigure:
            return self.async_update_reload_and_abort(
                self._get_reconfigure_entry(),
                data=self._data,
                reload_even_if_entry_is_unchanged=False,
            )
        return await self.async_step_settings()

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect battery levels and tariffs during initial setup."""
        normalized, errors = _validate_options(user_input)
        if normalized is not None:
            # The entry, and so the device and entity IDs, take the manifest's name.
            integration = await async_get_integration(self.hass, DOMAIN)
            return self.async_create_entry(
                title=integration.name, data=self._data, options=normalized
            )
        return _show_form(
            self, "settings", _OPTIONS, user_input, errors, last_step=True
        )


class PlannerOptionsFlow(OptionsFlowWithReload):
    """Change battery levels and tariffs without reconfiguring hardware."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit the minimum battery level, reserve, and tariffs."""
        normalized, errors = _validate_options(user_input)
        if normalized is not None:
            return self.async_create_entry(data=normalized)
        values = self.config_entry.options if user_input is None else user_input
        return _show_form(self, "init", _OPTIONS, values, errors, last_step=True)


def _show_optional_sources(
    flow: ConfigFlow,
    values: Mapping[str, Any],
    errors: dict[str, str] | None = None,
) -> ConfigFlowResult:
    helios_options = _helios_options(flow.hass)
    valid_helios = {option["value"] for option in helios_options}
    normalized = dict(values)
    if "pv_forecast" in normalized:
        kept = [
            entry_id
            for entry_id in forecast_entry_ids(normalized["pv_forecast"])
            if entry_id in valid_helios
        ]
        if kept:
            normalized["pv_forecast"] = kept
        else:
            del normalized["pv_forecast"]
    sections = _optional_sections(flow.hass, helios_options)
    grouped = {
        name: {key: normalized[key] for key in keys if key in normalized}
        for name, keys in _OPTIONAL_SECTION_KEYS.items()
    }
    schema = probatio.Schema(
        {
            probatio.Optional(name): data_entry_flow.section(
                probatio.Schema(fields),
                {"collapsed": not grouped[name]},
            )
            for name, fields in sections.items()
        }
    )
    return _show_form(flow, "optional_sources", schema, grouped, errors)


def _show_form(
    flow: ConfigFlow | OptionsFlowWithReload,
    step: str,
    schema: probatio.Schema,
    values: Mapping[str, Any] | None,
    errors: dict[str, str] | None = None,
    *,
    last_step: bool = False,
) -> ConfigFlowResult:
    return flow.async_show_form(
        step_id=step,
        data_schema=flow.add_suggested_values_to_schema(schema, values),
        errors=errors or {},
        last_step=last_step,
    )


async def _async_has_prices(hass: HomeAssistant, area: str) -> bool:
    """Verify that Nord Pool can supply today's published EUR prices for the area."""
    zone = await dt_util.async_get_time_zone("Europe/Oslo")
    if zone is None:
        return False
    today = dt_util.utcnow().astimezone(zone).date().isoformat()
    try:
        rows = await async_fetch_rows(hass, area, today)
    except PRICE_ERRORS:
        return False
    return isinstance(rows, list) and bool(rows)


def _validate_options(
    values: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, str]]:
    if values is None:
        return None, {}
    errors: dict[str, str] = {}
    if values["terminal_soc"] < values["minimum_soc"]:
        errors["terminal_soc"] = "terminal_below_minimum"
    days = values["full_charge_interval_days"]
    if not float(days).is_integer():
        errors["full_charge_interval_days"] = "full_charge_interval_not_whole"
    if errors:
        return None, errors
    return {**values, "full_charge_interval_days": int(days)}, {}
