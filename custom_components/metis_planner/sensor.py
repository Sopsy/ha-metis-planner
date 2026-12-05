"""Read-only dispatch, forecast, price, and battery sensors."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from math import ceil
from typing import override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    Platform,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util
from homeassistant.util.signal_type import SignalType

from .accuracy import ForecastAccuracy, ForecastAccuracyTracker
from .const import DOMAIN, QUARTER, quarter_start
from .coordinator import PlannerConfigEntry, PlannerCoordinator, PlannerData
from .entity import PlannerCoordinatorEntity, PlannerEntity, PlannerMarketEntity
from .load import PowerForecast
from .market import MarketSnapshot
from .optimizer import Dispatch, PlannedFlow
from .savings import Savings, SavingsTracker

PARALLEL_UPDATES = 0

_PRICE_UNIT = "EUR/kWh"


@dataclass(frozen=True, kw_only=True)
class PlannerSensorDescription[DataT](SensorEntityDescription):
    """Describe a snapshot-backed sensor."""

    value_fn: Callable[[DataT], str | float | datetime | None]
    attr_fn: Callable[[DataT], dict[str, object] | None] | None = None


def _dispatch_attributes(step: Dispatch) -> dict[str, str | float]:
    return {
        "start": step.slot.start.isoformat(),
        "end": step.slot.end.isoformat(),
        "strategy": step.strategy,
        "buy_eur_per_kwh": round(step.slot.buy, 6),
        "sell_eur_per_kwh": round(step.slot.sell, 6),
        "load_kw": round(step.slot.load_kw, 4),
        "pv_kw": round(step.slot.pv_kw, 4),
        "grid_import_kw": round(step.grid_import_kw, 4),
        "grid_export_kw": round(step.grid_export_kw, 4),
        "battery_charge_kw": round(step.charge_kw, 4),
        "grid_charge_kw": round(step.grid_charge_kw, 4),
        "battery_discharge_kw": round(step.discharge_kw, 4),
        "battery_export_kw": round(step.battery_export_kw, 4),
        "curtailed_pv_kw": round(step.curtailed_pv_kw, 4),
        "end_soc": round(step.end_soc, 3),
    }


def _eur(value: float) -> float:
    return round(value, 2) + 0.0


def _savings_attributes(savings: Savings) -> dict[str, object] | None:
    if not savings.ready:
        return None
    return {
        "covered_hours": round(savings.covered_hours, 4),
        "grid_only_cost": round(savings.grid_only_cost, 4),
        "import_cost": round(savings.import_cost, 4),
        "export_revenue": round(savings.export_revenue, 4),
    }


def _rounded(value: float | None, digits: int) -> float | None:
    return None if value is None else round(value, digits) + 0.0


def _optional_watts(kw: float | None) -> float | None:
    return None if kw is None else _watts(kw)


def _error_attributes(accuracy: ForecastAccuracy) -> dict[str, object] | None:
    if not accuracy.hours:
        return None
    return {
        "daily_error": _rounded(accuracy.daily_error_percent, 1),
        "scored_days": accuracy.days,
        "hours": accuracy.hours,
        "measured_kwh": round(accuracy.measured_kwh, 2),
        "forecast_kwh": round(accuracy.forecast_kwh, 2),
        "mean_absolute_error_w": _optional_watts(accuracy.mean_absolute_error_kw),
    }


def _bias_attributes(accuracy: ForecastAccuracy) -> dict[str, object] | None:
    if not accuracy.hours:
        return None
    return {
        "hours": accuracy.hours,
        "daily_bias_kwh": _rounded(accuracy.daily_bias_kwh, 2),
    }


def _skill_attributes(accuracy: ForecastAccuracy) -> dict[str, object] | None:
    if not accuracy.baseline_hours:
        return None
    return {
        "hours": accuracy.baseline_hours,
        "baseline_mean_absolute_error_w": _optional_watts(
            accuracy.baseline_mean_absolute_error_kw
        ),
    }


def _mode_attributes(data: PlannerData) -> dict[str, object] | None:
    if (plan := data.plan) is None:
        return None
    step = plan.steps[0]
    if step.strategy == "import":
        target = (
            100
            if step.end_soc > 99
            else max(min(100, int(plan.initial_soc) + 1), round(step.end_soc))
        )
        return {"end_soc": target}
    if step.strategy in ("forbid", "export"):
        return {"discharge_floor": ceil(plan.minimum_soc)}
    return None


def _plan_attributes(data: PlannerData) -> dict[str, object] | None:
    if (plan := data.plan) is None:
        return None
    return {
        "maintenance_deadline": (
            plan.maintenance_deadline.isoformat() if plan.maintenance_deadline else None
        ),
        "maintenance_top_off_minutes": (
            round(plan.top_off_hours * 60) if plan.top_off_hours is not None else None
        ),
        "early_full_charge": plan.early_full_charge,
        "terminal_target_soc": round(plan.terminal_target_soc, 3) + 0.0,
        "plan": [_dispatch_attributes(step) for step in plan.steps],
    }


def _watts(kw: float) -> float:
    return round(kw * 1000, 1) + 0.0


def _forecast_value(forecast: PowerForecast) -> float | None:
    kw = forecast.get(quarter_start(dt_util.utcnow()))
    return _watts(kw) if kw is not None else None


def _forecast_attributes(forecast: PowerForecast) -> dict[str, object] | None:
    if not forecast:
        return None
    zone = dt_util.get_default_time_zone()
    return {
        "forecast": [
            {
                "datetime": start.astimezone(zone).isoformat(),
                "watts": _watts(kw),
            }
            for start, kw in forecast.items()
        ]
    }


def _load_deviation_attributes(data: PlannerData) -> dict[str, object] | None:
    if (deviation := data.forecasts.deviation) is None:
        return None
    zone = dt_util.get_default_time_zone()
    return {
        "measured_load_w": _watts(deviation.measured_kw),
        "forecast_load_w": _watts(deviation.forecast_kw),
        "window_start": deviation.start.astimezone(zone).isoformat(),
        "window_end": (deviation.start + QUARTER).astimezone(zone).isoformat(),
    }


def _flow_attributes(flow: PlannedFlow | None) -> dict[str, object] | None:
    if flow is None:
        return None
    zone = dt_util.get_default_time_zone()
    return {
        "slot_count": flow.slot_count,
        "slots": [
            {
                "start": start.astimezone(zone).isoformat(),
                "end": end.astimezone(zone).isoformat(),
            }
            for start, end in flow.spans
        ],
    }


def _planned_flow_description(
    key: str, select: Callable[[PlannerData], PlannedFlow | None]
) -> PlannerSensorDescription[PlannerData]:
    return PlannerSensorDescription(
        key=key,
        native_unit_of_measurement="EUR",
        suggested_display_precision=2,
        device_class=SensorDeviceClass.MONETARY,
        value_fn=lambda d: (
            _eur(flow.total_eur) if (flow := select(d)) is not None else None
        ),
        attr_fn=lambda d: _flow_attributes(select(d)),
    )


_BASE_COORDINATOR_SENSORS: tuple[PlannerSensorDescription[PlannerData], ...] = (
    PlannerSensorDescription(
        key="planned_battery_mode",
        device_class=SensorDeviceClass.ENUM,
        options=["import", "export", "forbid", "passthrough"],
        value_fn=lambda d: d.plan.steps[0].strategy if d.plan else None,
        attr_fn=_mode_attributes,
    ),
    PlannerSensorDescription(
        key="battery_dispatch_plan",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.plan.steps[0].slot.start if d.plan else None,
        attr_fn=_plan_attributes,
    ),
    _planned_flow_description("planned_imports", lambda d: d.planned_imports),
    _planned_flow_description("planned_exports", lambda d: d.planned_exports),
    PlannerSensorDescription(
        key="household_load_forecast",
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: _forecast_value(d.forecasts.load),
        attr_fn=lambda d: _forecast_attributes(d.forecasts.load),
    ),
    PlannerSensorDescription(
        key="load_forecast_deviation",
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: (
            _watts(deviation.measured_kw - deviation.forecast_kw)
            if (deviation := d.forecasts.deviation) is not None
            else None
        ),
        attr_fn=_load_deviation_attributes,
    ),
    PlannerSensorDescription(
        key="effective_battery_capacity",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.effective_capacity,
        attr_fn=lambda d: {"rated_capacity_kwh": d.rated_capacity},
    ),
    PlannerSensorDescription(
        key="battery_backup_runtime",
        native_unit_of_measurement=UnitOfTime.HOURS,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.battery_estimates.runtime,
    ),
    PlannerSensorDescription(
        key="battery_time_to_full",
        native_unit_of_measurement=UnitOfTime.HOURS,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.battery_estimates.time_to_full,
    ),
)


_BATTERY_OUTPUT_COST = PlannerSensorDescription[PlannerData](
    key="battery_output_cost",
    native_unit_of_measurement=_PRICE_UNIT,
    suggested_display_precision=3,
    state_class=SensorStateClass.MEASUREMENT,
    value_fn=lambda d: d.battery_cost.value,
    attr_fn=lambda d: (
        {"priced_energy_percent": round(f * 100, 1)}
        if (f := d.battery_cost.priced_fraction) is not None
        else None
    ),
)

_PRICE_FEED_DESCRIPTION = PlannerSensorDescription[MarketSnapshot](
    key="price_feed_updated",
    device_class=SensorDeviceClass.TIMESTAMP,
    entity_category=EntityCategory.DIAGNOSTIC,
    value_fn=lambda s: s.updated_at if s.tariff_ready else None,
    attr_fn=lambda s: {"prices": s.price_rows} if s.tariff_ready else None,
)

_LIVE_PRICE_SENSORS: tuple[PlannerSensorDescription[MarketSnapshot], ...] = (
    PlannerSensorDescription(
        key="import_price",
        native_unit_of_measurement=_PRICE_UNIT,
        suggested_display_precision=3,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: (
            s.current_price.buy if s.tariff_ready and s.current_price else None
        ),
        attr_fn=lambda s: (
            {"before_vat": round(s.current_price.before_vat, 5) + 0.0}
            if s.tariff_ready and s.current_price
            else None
        ),
    ),
    PlannerSensorDescription(
        key="export_compensation",
        native_unit_of_measurement=_PRICE_UNIT,
        suggested_display_precision=3,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s.current_price.sell if s.current_price else None,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PlannerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the entities for a configured optimizer."""
    coordinator = entry.runtime_data
    descriptions = list(_BASE_COORDINATOR_SENSORS)
    stale_keys: list[str] = []
    if coordinator.battery_cost is not None:
        descriptions.append(_BATTERY_OUTPUT_COST)
    else:
        stale_keys.append(_BATTERY_OUTPUT_COST.key)
    if coordinator.savings is None:
        stale_keys.extend(("daily_savings", "monthly_savings"))
    if stale_keys:
        registry = er.async_get(hass)
        for key in stale_keys:
            if entity_id := registry.async_get_entity_id(
                Platform.SENSOR, DOMAIN, f"{entry.entry_id}_{key}"
            ):
                registry.async_remove(entity_id)

    signal_sensors: list[SensorEntity] = [
        PlannerSignalSensor(
            entry,
            SensorEntityDescription(
                key="last_full_battery_charge",
                device_class=SensorDeviceClass.TIMESTAMP,
                entity_category=EntityCategory.DIAGNOSTIC,
            ),
            coordinator.full_charge.signal,
            lambda: coordinator.full_charge.last_full,
        ),
        PlannerSignalSensor(
            entry,
            SensorEntityDescription(
                key="battery_discharge_floor",
                native_unit_of_measurement=PERCENTAGE,
                suggested_display_precision=1,
                state_class=SensorStateClass.MEASUREMENT,
                entity_category=EntityCategory.DIAGNOSTIC,
            ),
            coordinator.full_charge.signal,
            lambda: coordinator.effective_minimum_soc,
            lambda: (
                {
                    "configured_minimum_soc": coordinator.settings["minimum_soc"],
                    "low_cell_discharge_floor": (
                        round(coordinator.full_charge.reported_empty, 1) + 0.0
                    ),
                }
                if coordinator.full_charge.floor_ready
                else None
            ),
            update_coordinator=coordinator,
        ),
    ]
    accuracy = coordinator.forecast_accuracy
    signal_sensors.extend(
        (
            _accuracy_sensor(
                entry,
                "load_forecast_error",
                accuracy,
                lambda a: a.error_percent,
                _error_attributes,
            ),
            _accuracy_sensor(
                entry,
                "load_forecast_bias",
                accuracy,
                lambda a: a.bias_percent,
                _bias_attributes,
            ),
            _accuracy_sensor(
                entry,
                "load_forecast_skill",
                accuracy,
                lambda a: a.skill_percent,
                _skill_attributes,
            ),
        )
    )
    if tracker := coordinator.savings:
        signal_sensors.extend(
            (
                _savings_sensor(entry, "daily_savings", tracker, lambda: tracker.daily),
                _savings_sensor(
                    entry, "monthly_savings", tracker, lambda: tracker.monthly
                ),
            )
        )

    async_add_entities(
        [
            *(PlannerSensor(entry, desc) for desc in descriptions),
            PlannerPriceFeedSensor(entry, _PRICE_FEED_DESCRIPTION),
            *(PlannerMarketSensor(entry, desc) for desc in _LIVE_PRICE_SENSORS),
            *signal_sensors,
        ]
    )


def _savings_sensor(
    entry: PlannerConfigEntry,
    key: str,
    tracker: SavingsTracker,
    select: Callable[[], Savings],
) -> PlannerSignalSensor:
    return PlannerSignalSensor(
        entry,
        SensorEntityDescription(
            key=key,
            native_unit_of_measurement="EUR",
            suggested_display_precision=2,
            device_class=SensorDeviceClass.MONETARY,
            state_class=SensorStateClass.TOTAL,
        ),
        tracker.signal,
        lambda: _eur(total) if (total := select().total) is not None else None,
        lambda: _savings_attributes(select()),
        lambda: s.period_start if (s := select()).ready else None,
    )


def _accuracy_sensor(
    entry: PlannerConfigEntry,
    key: str,
    tracker: ForecastAccuracyTracker,
    value_fn: Callable[[ForecastAccuracy], float | None],
    attr_fn: Callable[[ForecastAccuracy], dict[str, object] | None],
) -> PlannerSignalSensor:
    return PlannerSignalSensor(
        entry,
        SensorEntityDescription(
            key=key,
            native_unit_of_measurement=PERCENTAGE,
            suggested_display_precision=1,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        tracker.signal,
        lambda: _rounded(value_fn(tracker.accuracy), 1),
        lambda: attr_fn(tracker.accuracy),
    )


class PlannerSensor(PlannerCoordinatorEntity, SensorEntity):
    """Expose a coordinator-backed value and optional attributes."""

    _unrecorded_attributes = frozenset({"forecast", "plan", "slots"})
    entity_description: PlannerSensorDescription[PlannerData]

    def __init__(
        self,
        entry: PlannerConfigEntry,
        description: PlannerSensorDescription[PlannerData],
    ) -> None:
        """Bind a planner data description to the entry's coordinator."""
        super().__init__(entry, description)

    @property
    @override
    def native_value(self) -> str | float | datetime | None:
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        if (attr_fn := self.entity_description.attr_fn) is None:
            return None
        return attr_fn(self.coordinator.data)


class PlannerMarketSensor(PlannerMarketEntity, SensorEntity):
    """Expose a market-backed value and optional attributes."""

    entity_description: PlannerSensorDescription[MarketSnapshot]

    def __init__(
        self,
        entry: PlannerConfigEntry,
        description: PlannerSensorDescription[MarketSnapshot],
    ) -> None:
        """Bind a market snapshot description to the entry's market feed."""
        super().__init__(entry, description)

    @property
    @override
    def native_value(self) -> str | float | datetime | None:
        if (snapshot := self._coordinator.market) is None:
            return None
        return self.entity_description.value_fn(snapshot)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        if (attr_fn := self.entity_description.attr_fn) is None or (
            snapshot := self._coordinator.market
        ) is None:
            return None
        return attr_fn(snapshot)


class PlannerPriceFeedSensor(PlannerMarketSensor):
    """Exclude the full price schedule from Recorder state history."""

    _unrecorded_attributes = frozenset({"prices"})


class PlannerSignalSensor(PlannerEntity, SensorEntity):
    """Update on tracker changes and optionally on coordinator refreshes."""

    _attr_should_poll = False

    def __init__(
        self,
        entry: PlannerConfigEntry,
        description: SensorEntityDescription,
        signal: SignalType[()],
        value_fn: Callable[[], float | datetime | None],
        attr_fn: Callable[[], dict[str, object] | None] | None = None,
        last_reset_fn: Callable[[], datetime | None] | None = None,
        *,
        update_coordinator: PlannerCoordinator | None = None,
    ) -> None:
        self._set_identity(entry, description)
        self._signal = signal
        self._value_fn = value_fn
        self._attr_fn = attr_fn
        self._last_reset_fn = last_reset_fn
        self._update_coordinator = update_coordinator

    @override
    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(self.hass, self._signal, self.async_write_ha_state)
        )
        if self._update_coordinator is not None:
            self.async_on_remove(
                self._update_coordinator.async_add_listener(self.async_write_ha_state)
            )

    @property
    @override
    def native_value(self) -> float | datetime | None:
        return self._value_fn()

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        return self._attr_fn() if self._attr_fn is not None else None

    @property
    @override
    def last_reset(self) -> datetime | None:
        return self._last_reset_fn() if self._last_reset_fn is not None else None

    async def async_update(self) -> None:
        """Handle explicit homeassistant.update_entity calls when coordinator-backed."""
        if not self.enabled or self._update_coordinator is None:
            return
        await self._update_coordinator.async_request_refresh()
