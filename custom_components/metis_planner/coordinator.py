"""Read Home Assistant inputs and run the solver off the event loop."""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, tzinfo
from functools import partial
from typing import Any, cast, override

from astral.sun import elevation  # type: ignore[import-untyped]
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
    ConfigEntryState,
)
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    EVENT_CORE_CONFIG_UPDATE,
    EVENT_HOMEASSISTANT_STOP,
    PERCENTAGE,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_utc_time_change,
)
from homeassistant.helpers.sun import get_astral_observer
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)
from homeassistant.util import dt as dt_util
from homeassistant.util.signal_type import SignalType

from .accuracy import ForecastAccuracyTracker
from .battery_cost import BatteryCostTracker, CostEstimate
from .battery_estimates import BatteryEstimates, backup_runtime, time_to_full
from .const import (
    DOMAIN,
    FORECAST_PROVIDERS,
    GRID_METERS,
    QUARTER,
    entry_settings,
    forecast_entry_ids,
    number,
    quarter_start,
)
from .forecast import (
    PV_MAX_AGE,
    PV_WINDOW,
    LiveAverage,
    Price,
    PricedInterval,
    SolarForecast,
    Tariff,
    Workdays,
    build_slots,
    is_workday,
    price_intervals,
    timestamp,
)
from .full_charge import FullChargeInputs, FullChargeTracker
from .load import (
    LoadProfile,
    LoadTracker,
    PowerForecast,
    PowerForecasts,
)
from .market import PRICE_ERRORS, MarketPrices, MarketSnapshot
from .meter import async_track_meter, available, power_kw, sensor_number
from .optimizer import (
    Battery,
    NoPlanError,
    Plan,
    PlannedFlow,
    SocScale,
    optimize,
    planned_flow,
)
from .repairs import (
    NordPoolSourceStatus,
    async_sync_helios_limits_issue,
    async_sync_nordpool_issue,
    helios_has_grid_limits,
)
from .savings import SavingsTracker

_LOGGER = logging.getLogger(__name__)
_CALENDAR_TTL = timedelta(minutes=30)
_CALENDAR_SLACK = timedelta(seconds=30)
_COST_POWER_MAX_AGE = timedelta(minutes=5)
_COST_RETENTION = timedelta(minutes=10)
_FORECAST_TIMEOUT = 5

type PlannerConfigEntry = ConfigEntry[PlannerCoordinator]


@dataclass(frozen=True, slots=True)
class PlannerData:
    """Published forecasts and the plan, when dispatch is possible."""

    plan: Plan | None
    effective_capacity: float | None
    forecasts: PowerForecasts
    rated_capacity: float
    battery_estimates: BatteryEstimates
    battery_cost: CostEstimate
    planned_imports: PlannedFlow | None = None
    planned_exports: PlannedFlow | None = None


class PlannerCoordinator(DataUpdateCoordinator[PlannerData]):
    """Build a rolling plan from published prices and live inputs."""

    config_entry: PlannerConfigEntry

    def __init__(self, hass: HomeAssistant, entry: PlannerConfigEntry) -> None:
        """Initialize the load store and market caches for this entry."""
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=entry.title, always_update=False
        )
        self.settings = entry_settings(entry)
        self._capacity = number(self.settings["capacity"])
        self.device_info = DeviceInfo(
            entry_type=DeviceEntryType.SERVICE,
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
        )
        self.market: MarketSnapshot | None = None
        self.market_signal: SignalType[()] = SignalType(
            f"{DOMAIN}.market.{entry.entry_id}"
        )
        self._battery_power_id: str | None = self.settings.get("battery_power")
        self._pv_power_id: str | None = self.settings.get("pv_power")
        self._live_battery = (
            LiveAverage(_COST_RETENTION, _COST_POWER_MAX_AGE)
            if self._battery_power_id
            else None
        )
        self.full_charge = FullChargeTracker(
            hass,
            entry,
            on_power=self._live_battery.observe if self._live_battery else None,
            on_input=self._async_input_reported,
        )
        self._heating_id: str | None = self.settings.get("heating_power")
        self.forecast_accuracy = ForecastAccuracyTracker(hass, entry)
        self.savings = (
            SavingsTracker(hass, entry)
            if all(self.settings.get(key) for key in GRID_METERS)
            else None
        )
        self.battery_cost = (
            BatteryCostTracker(hass, entry) if self._battery_power_id else None
        )
        track_cost_solar = bool(self._battery_power_id and self._pv_power_id)
        self._live_load = (
            LiveAverage(_COST_RETENTION, _COST_POWER_MAX_AGE)
            if track_cost_solar
            else None
        )
        self._read_load = partial(
            power_kw, invert=self.settings.get("invert_load", False)
        )
        self._read_pv = partial(
            power_kw, invert=self.settings.get("invert_pv_power", False)
        )
        self._live_pv = (
            LiveAverage(_COST_RETENTION, _COST_POWER_MAX_AGE)
            if track_cost_solar
            else None
        )
        self._live_solar = (
            LiveAverage(PV_WINDOW, PV_MAX_AGE) if self._pv_power_id else None
        )
        self.load = LoadTracker(hass, entry)
        self._workdays: tuple[datetime, Workdays] | None = None
        # Last valid calendar window so a transient failure never poisons load history.
        self._workdays_range: tuple[datetime, datetime, Workdays] | None = None
        self._market_cache: (
            tuple[tuple[list[Price], datetime, Workdays, bool, tzinfo], MarketSnapshot]
            | None
        ) = None
        self._unready: set[str] = set()
        self._failing_forecasts: set[tuple[str, str]] = set()
        self._refresh_task: asyncio.Task[None] | None = None
        self._refresh_again = False
        self._activating = False
        self._listeners_started = False
        self._boot_dispatch_pending = True
        self._dispatch_logged_unavailable = False
        self._heating_logged_fallback = False

    @override
    async def _async_setup(self) -> None:
        oslo = await dt_util.async_get_time_zone("Europe/Oslo")
        if oslo is None:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="market_time_zone"
            )
        self._market = MarketPrices(
            self.hass, self.config_entry.entry_id, self.settings["area"], oslo
        )
        now = dt_util.utcnow()
        setup_tasks = [
            self.full_charge.async_setup(),
            self.forecast_accuracy.async_load(now),
            self._market.async_load(now),
            self.load.async_load(),
        ]
        if self.savings is not None:
            setup_tasks.append(self.savings.async_load())
        if self.battery_cost is not None:
            setup_tasks.append(self.battery_cost.async_load())
        await asyncio.gather(*setup_tasks)
        async_track_meter(
            self.hass,
            self.config_entry,
            self.settings["load"],
            self._read_load,
            self._observe_load_meter,
        )
        if self._pv_power_id:
            async_track_meter(
                self.hass,
                self.config_entry,
                self._pv_power_id,
                self._read_pv,
                self._observe_pv_meter,
            )

    @callback
    def _observe_load_meter(
        self, at: datetime, kw: float | None, previous: datetime | None
    ) -> None:
        if self._live_load is not None:
            self._live_load.observe(at, kw, previous)
        self._observe_load(at, kw)
        self._async_input_reported(self.settings["load"])

    @callback
    def _observe_pv_meter(
        self, at: datetime, kw: float | None, previous: datetime | None
    ) -> None:
        if self._live_pv is not None:
            self._live_pv.observe(at, kw, previous)
        if self._live_solar is not None:
            self._live_solar.observe(at, kw, previous)
        if self._listeners_started and self._pv_power_id is not None:
            self._async_input_reported(self._pv_power_id)

    @callback
    def _async_input_reported(self, entity_id: str) -> None:
        if (
            self._listeners_started
            and self._unready
            and (ready := self._ready_inputs(entity_id))
        ):
            self._activate_inputs(ready)

    @callback
    def async_start_listeners(self) -> None:
        """Start observing inputs and refreshing on five-minute UTC boundaries."""
        hass = self.hass
        entry = self.config_entry
        self._listeners_started = True
        # Meter inputs (load, battery_power, pv_power, min_cell_voltage) and soc
        # already notify _async_input_reported through their dedicated trackers.
        watched = {
            entity
            for entity in (
                self._heating_id,
                self.settings.get("battery_health"),
                self.settings.get("workday_calendar"),
            )
            if entity
        }

        @callback
        def refresh(now: datetime) -> None:
            if hass.is_stopping:
                return
            if now.minute % 15 == 0:
                self._publish_market(dt_util.utcnow(), self.market)
            entry.async_create_background_task(
                hass,
                self.async_refresh(),
                f"{self.name} scheduled refresh",
                eager_start=True,
            )

        @callback
        def input_changed(event: Event[EventStateChangedData]) -> None:
            entity_id = event.data["entity_id"]
            if entity_id == self._heating_id:
                state = event.data["new_state"]
                self.load.observe_heating(
                    state.last_updated if state else event.time_fired,
                    _heating_power_kw(state),
                )
            self._async_input_reported(entity_id)

        @callback
        def provider_changed(_change: ConfigEntryChange, changed: ConfigEntry) -> None:
            # Forecast providers are ready once their entry has loaded; also retry
            # immediately if a failing forecast provider or Nord Pool changed.
            if changed.entry_id in self._provider_ids("pv_forecast"):
                async_sync_helios_limits_issue(hass, entry)
            if ready := self._ready_inputs(changed.entry_id):
                self._activate_inputs(ready)
            elif (not self.last_update_success and changed.domain == "nordpool") or any(
                (key, changed.entry_id) in self._failing_forecasts
                and self._forecast_entry(key, changed.entry_id) is not None
                for key in FORECAST_PROVIDERS
            ):
                self._schedule_activation()

        unsub_timer: CALLBACK_TYPE | None = async_track_utc_time_change(
            hass, refresh, minute=range(0, 60, 5), second=0
        )

        @callback
        def stop_timer() -> None:
            nonlocal unsub_timer
            if unsub_timer is not None:
                unsub_timer()
                unsub_timer = None

        @callback
        def stop_on_shutdown(_event: Event) -> None:
            stop_timer()
            self._cancel_activation()

        @callback
        def core_config_updated(_event: Event) -> None:
            if (
                not hass.is_stopping
                and dt_util.get_default_time_zone() != self.load.profile.zone
            ):
                hass.config_entries.async_schedule_reload(entry.entry_id)

        entry.async_on_unload(self._cancel_activation)
        if watched:
            entry.async_on_unload(
                async_track_state_change_event(hass, watched, input_changed)
            )
        entry.async_on_unload(
            async_dispatcher_connect(
                hass, SIGNAL_CONFIG_ENTRY_CHANGED, provider_changed
            )
        )
        entry.async_on_unload(
            hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, core_config_updated)
        )
        entry.async_on_unload(
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop_on_shutdown)
        )
        entry.async_on_unload(stop_timer)
        # Activate any inputs that came online between first_refresh and platform setup.
        if ready := [key for key in self._unready if self._input_ready(key)]:
            self._activate_inputs(ready)

    def _provider_ids(self, key: str) -> tuple[str, ...]:
        return forecast_entry_ids(self.settings.get(key))

    def _ready_inputs(self, source: str) -> list[str]:
        """Unready inputs read from an entity or provider entry that are now ready."""
        return [
            key
            for key in self._unready
            if (
                source in self._provider_ids(key)
                if key in FORECAST_PROVIDERS
                else self.settings.get(key) == source
            )
            and self._input_ready(key)
        ]

    @callback
    def _cancel_activation(self) -> None:
        self._listeners_started = False
        self._refresh_again = False
        if self._refresh_task is not None:
            self._refresh_task.cancel()

    @callback
    def _activate_inputs(self, ready: list[str]) -> None:
        self._unready.difference_update(ready)
        self._schedule_activation()

    @callback
    def _schedule_activation(self) -> None:
        if self.hass.is_stopping:
            return
        self._refresh_again = True
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = self.config_entry.async_create_task(
                self.hass,
                self._async_run_refresh(),
                f"{self.name} input activation",
                eager_start=False,
            )

    async def _async_run_refresh(self) -> None:
        self._activating = True
        try:
            while self._refresh_again:
                self._refresh_again = False
                await self.async_refresh()
        finally:
            self._activating = False

    def _pv_asleep(self, state: State | None, now: datetime) -> bool:
        """Return whether the solar inverter is offline because the sun is down."""
        return (
            not available(state)
            and cast("float", elevation(get_astral_observer(self.hass), now)) <= 0
        )

    def _pv_power_ready(self, now: datetime) -> bool:
        if self._pv_power_id is None:
            return True
        state = self.hass.states.get(self._pv_power_id)
        return self._read_pv(state) is not None or self._pv_asleep(state, now)

    def _battery_power_ready(self) -> bool:
        return (
            self._battery_power_id is None
            or self.full_charge.read_power(self.hass.states.get(self._battery_power_id))
            is not None
        )

    def _input_ready(self, key: str) -> bool:
        if key in FORECAST_PROVIDERS:
            return all(
                self._forecast_entry(key, entry_id) is not None
                for entry_id in self._provider_ids(key)
            )
        if key == "soc":
            return self.full_charge.soc is not None
        if key == "battery_health":
            return self._effective_capacity() is not None
        if key == "min_cell_voltage":
            return self.full_charge.cell_low is not None
        if key == "pv_power":
            return self._pv_power_ready(dt_util.utcnow())
        if key == "battery_power":
            return self._battery_power_ready()
        state = self.hass.states.get(self.settings[key])
        if key == "load":
            return self._read_load(state) is not None
        return available(state)

    @callback
    def _publish_market(self, now: datetime, market: MarketSnapshot | None) -> None:
        previous = self.market
        if market is not None:
            price = next((p for p in market.prices if p.start <= now < p.end), None)
            market = replace(market, current_price=price)
        if market != previous:
            self.market = market
            async_dispatcher_send(self.hass, self.market_signal)

    def _observe_workday(self, start: datetime) -> bool | None:
        """Resolve workday status for learning without poisoning on calendar outages."""
        zone = self.load.profile.zone
        if self.settings.get("workday_calendar") is None:
            return start.astimezone(zone).weekday() < 5
        if (
            self._workdays_range is not None
            and self._workdays_range[0] <= start < self._workdays_range[1]
        ):
            return is_workday(start, zone, self._workdays_range[2])
        return None

    @callback
    def _observe_load(self, now: datetime, kw: float | None) -> None:
        self.load.observe(now, kw, self._observe_workday, self._heating_kw())

    def _heating_kw(self) -> float | None:
        if self._heating_id is None:
            return None
        return _heating_power_kw(self.hass.states.get(self._heating_id))

    def _last_report(self, entity_id: str | None) -> datetime | None:
        state = self.hass.states.get(entity_id) if entity_id else None
        return state.last_reported if state else None

    def _live_solar_kw(self, now: datetime) -> float | None:
        if self._pv_power_id is None or self._live_solar is None:
            return None
        state = self.hass.states.get(self._pv_power_id)
        if state is None or self._read_pv(state) is None:
            return None
        reported = state.last_reported
        return self._live_solar.average(now, reported) if reported <= now else None

    def _recent_state(self, entity_id: str, now: datetime) -> State | None:
        state = self.hass.states.get(entity_id)
        if state and timedelta(0) <= now - state.last_reported <= _COST_POWER_MAX_AGE:
            return state
        return None

    def _cost_solar_surplus_kw(
        self, now: datetime, window: timedelta | None
    ) -> float | None:
        if self._pv_power_id is None:
            return 0.0
        pv = (
            self._live_pv.average(now, self._last_report(self._pv_power_id), window)
            if window is not None and self._live_pv is not None
            else None
        )
        if pv is None:
            state = self.hass.states.get(self._pv_power_id)
            pv = self._read_pv(state)
            if pv is None and self._pv_asleep(state, now):
                pv = 0.0
            elif pv and self._recent_state(self._pv_power_id, now) is None:
                pv = None  # A stale reading may no longer match the output.
        if not pv:
            return pv
        load_id = self.settings["load"]
        load = (
            self._live_load.average(now, self._last_report(load_id), window)
            if window is not None and self._live_load is not None
            else None
        )
        if load is None:
            load = self._read_load(self._recent_state(load_id, now))
        return max(0.0, pv - load) if load is not None else None

    def _record_battery_unready(
        self,
        soc: float | None,
        capacity: float | None,
        battery_power_ready: bool,
        pv_power_ready: bool,
    ) -> None:
        if soc is None:
            self._unready.add("soc")
        if capacity is None:
            self._unready.add("battery_health")
        if not self.full_charge.floor_ready:
            self._unready.add(
                "min_cell_voltage" if self.full_charge.cell_low is None else "soc"
            )
        if not battery_power_ready:
            self._unready.add("battery_power")
        if not pv_power_ready:
            self._unready.add("pv_power")

    @callback
    def _update_battery_cost(
        self,
        now: datetime,
        prices: tuple[PricedInterval, ...],
        previous_market: MarketSnapshot | None,
    ) -> CostEstimate:
        tracker = self.battery_cost
        assert tracker is not None
        start = tracker.last_at
        window = (
            now - start
            if start is not None and timedelta(0) < now - start <= _COST_RETENTION
            else None
        )
        battery_kw = (
            self._live_battery.average(
                now, self._last_report(self._battery_power_id), window
            )
            if window is not None and self._live_battery is not None
            else None
        )
        if battery_kw is None and self._battery_power_id is not None:
            battery_kw = self.full_charge.read_power(
                self._recent_state(self._battery_power_id, now)
            )
        if previous_market is not None and previous_market.tariff_ready:
            # Reuse cached prices on failed refreshes or across midnight rollovers.
            prices = (
                tuple(
                    p
                    for p in previous_market.prices
                    if not prices or p.end <= prices[0].start
                )
                + prices
            )
        soc = self.full_charge.soc
        capacity = self._effective_capacity()
        soc_scale = self._soc_scale(now, capacity)
        estimate = tracker.update(
            now,
            soc_scale.to_stored(soc)
            if soc is not None and soc_scale is not None
            else None,
            battery_kw,
            self._cost_solar_surplus_kw(now, window),
            prices,
        )
        battery_power_ready = self._battery_power_ready()
        pv_power_ready = self._pv_power_ready(now)
        self._record_battery_unready(soc, capacity, battery_power_ready, pv_power_ready)
        return estimate if battery_power_ready and pv_power_ready else CostEstimate()

    async def _async_workdays(
        self, now: datetime, zone: tzinfo
    ) -> tuple[Workdays, bool]:
        if (entity_id := self.settings.get("workday_calendar")) is None:
            return None, True
        retry_at = now
        try:
            state = self.hass.states.get(entity_id)
            if not available(state):
                self._unready.add("workday_calendar")
                if self.data_or_none is None or (
                    self._boot_dispatch_pending and self._activating
                ):
                    return None, False
                raise ValueError(f"Input {entity_id} is unavailable")
            if self._workdays is not None and now < self._workdays[0]:
                return self._workdays[1], self._workdays[1] is not None
            retry_at = now + timedelta(minutes=5) - _CALENDAR_SLACK
            # Cover yesterday through +4 days so midnight rollovers never exceed the range.
            yesterday = now.astimezone(zone).date() - timedelta(days=1)
            start = datetime.combine(yesterday, time.min, zone)
            end = start + timedelta(days=5)
            async with asyncio.timeout(15):
                response = await self.hass.services.async_call(
                    "calendar",
                    "get_events",
                    {
                        "start_date_time": start.isoformat(),
                        "end_date_time": end.isoformat(),
                    },
                    target={"entity_id": entity_id},
                    blocking=True,
                    return_response=True,
                )
            # A malformed response raises here and is reported like any other failure.
            events = cast("Any", response)[entity_id]["events"]
            workdays = tuple(
                (timestamp(event["start"], zone), timestamp(event["end"], zone))
                for event in events
            )
        except Exception as err:  # Calendar providers raise their own errors.
            if self._workdays is None or self._workdays[1] is not None:
                _LOGGER.warning(
                    "Workday calendar %s failed: %s",
                    entity_id,
                    str(err) or type(err).__name__,
                )
            self._workdays = (retry_at, None)
            return None, False
        if self._workdays is not None and self._workdays[1] is None:
            _LOGGER.info("Workday calendar %s recovered", entity_id)
        self._workdays = (now + _CALENDAR_TTL - _CALENDAR_SLACK, workdays)
        self._workdays_range = (
            start.astimezone(dt_util.UTC),
            end.astimezone(dt_util.UTC),
            workdays,
        )
        return workdays, True

    @callback
    def _settle_market(
        self,
        now: datetime,
        market: MarketSnapshot | None,
        previous_market: MarketSnapshot | None,
    ) -> CostEstimate:
        prices = market.prices if market is not None and market.tariff_ready else ()
        cached_market = (
            previous_market if market is None or market.tariff_ready else None
        )
        self._publish_market(now, market)
        battery_cost = (
            self._update_battery_cost(now, prices, cached_market)
            if self.battery_cost is not None
            else CostEstimate()
        )
        if self.savings is not None:
            self.savings.async_update(now, self.load.profile.samples, prices)
        return battery_cost

    @override
    async def _async_update_data(self) -> PlannerData:
        self._refresh_again = False
        now = dt_util.utcnow()
        zone = dt_util.get_default_time_zone()
        unready: set[str] = set()
        self._unready = unready
        workdays, workdays_ready = await self._async_workdays(now, zone)
        now = dt_util.utcnow()
        previous_market = (
            self.market
            if self.market is not None
            else self._market_cache[1]
            if self._market_cache is not None
            else None
        )
        try:
            market = await self._async_market_snapshot(
                now, zone, workdays, workdays_ready
            )
        except UpdateFailed:
            self._settle_market(dt_util.utcnow(), None, previous_market)
            raise
        prices = market.prices
        now = dt_util.utcnow()
        battery_cost = self._settle_market(now, market, previous_market)
        async_sync_helios_limits_issue(self.hass, self.config_entry)

        heating, pv_series = await asyncio.gather(
            self._async_forecast_rows("heating_forecast"),
            self._async_pv_forecast_series(now),
        )
        self._log_heating_fallback(heating is not None)
        now = dt_util.utcnow()
        profile = self.load.profile.snapshot()
        load_available = profile.latest_kw is not None
        if not load_available:
            unready.add("load")
        forecasts = await self._async_forecast(
            profile,
            now,
            max(now + timedelta(days=2), prices[-1].end),
            zone,
            workdays,
            # Without a heating forecast, or while it is unavailable, the routine
            # is scaled to the last day.
            heating if self.settings.get("heating_forecast") else None,
            load_forecast_ready=workdays_ready,
        )
        self.forecast_accuracy.async_update(now, profile.samples, forecasts.load, zone)
        live_now = dt_util.utcnow()
        effective_capacity = self._effective_capacity()
        solar = (
            None
            if pv_series is None
            else SolarForecast.from_series(pv_series, self.settings["inverter_kw"])
        )
        pv_power_ready = self._pv_power_ready(live_now)
        live_pv = self._live_solar_kw(live_now) if pv_power_ready else None
        soc = self.full_charge.soc
        soc_scale = self._soc_scale(live_now, effective_capacity)
        battery_power_ready = self._battery_power_ready()
        self._record_battery_unready(
            soc, effective_capacity, battery_power_ready, pv_power_ready
        )
        plan = await self._async_dispatch(
            market,
            live_now,
            effective_capacity,
            soc,
            soc_scale,
            forecasts.load,
            load_available,
            solar,
            live_pv,
            pv_power_ready,
            battery_power_ready,
        )
        return PlannerData(
            plan,
            effective_capacity,
            forecasts,
            self._capacity,
            self._battery_estimates(
                live_now,
                forecasts.load,
                load_available,
                effective_capacity,
                soc,
                soc_scale,
                solar,
                live_pv,
                pv_power_ready,
                battery_power_ready,
            ),
            battery_cost,
            planned_flow(plan, "import") if plan is not None else None,
            planned_flow(plan, "export") if plan is not None else None,
        )

    def _battery_estimates(
        self,
        now: datetime,
        load: PowerForecast,
        load_available: bool,
        capacity: float | None,
        soc: float | None,
        soc_scale: SocScale | None,
        solar: SolarForecast | None,
        live_pv: float | None,
        pv_power_ready: bool,
        battery_power_ready: bool,
    ) -> BatteryEstimates:
        if (
            not load_available
            or soc is None
            or capacity is None
            or soc_scale is None
            or (load_kw := load.get(quarter_start(now))) is None
        ):
            return BatteryEstimates()
        battery = self._battery(now, capacity, soc, soc_scale)
        backup = battery
        if (backup_floor := self.settings.get("backup_minimum_soc")) is not None:
            backup = replace(battery, minimum_soc=soc_scale.to_stored(backup_floor))
        use_solar = bool(self.settings.get("backup_solar", True))
        solar_ready = solar is not None and pv_power_ready
        runtime = (
            backup_runtime(
                backup,
                now,
                load,
                solar if use_solar else None,
                live_pv if use_solar else None,
            )
            if not use_solar or solar_ready
            else None
        )
        full = None
        if solar_ready and battery_power_ready:
            assert solar is not None
            pv, clipping = solar.power(now, quarter_start(now) + QUARTER, live_pv)
            full = time_to_full(battery, load_kw, pv - clipping)
        return BatteryEstimates(runtime, full)

    async def _async_forecast(
        self,
        profile: LoadProfile,
        now: datetime,
        end: datetime,
        zone: tzinfo,
        workdays: Workdays,
        heating: list[tuple[datetime, float]] | None,
        *,
        load_forecast_ready: bool,
    ) -> PowerForecasts:
        if not load_forecast_ready:
            return PowerForecasts({})
        return await self.hass.async_add_executor_job(
            profile.forecast,
            now,
            end,
            partial(is_workday, zone=zone, workdays=workdays),
            heating,
        )

    async def _async_dispatch(
        self,
        market: MarketSnapshot,
        now: datetime,
        capacity: float | None,
        soc: float | None,
        soc_scale: SocScale | None,
        load: PowerForecast,
        load_available: bool,
        solar: SolarForecast | None,
        live_pv: float | None,
        pv_power_ready: bool,
        battery_power_ready: bool,
    ) -> Plan | None:
        try:
            if not market.tariff_ready:
                raise NoPlanError("Workday calendar is unavailable or invalid")
            if soc is None:
                raise NoPlanError(
                    f"Invalid or unavailable SOC from {self.settings['soc']}; expected >0–100%"
                )
            if not load_available:
                raise NoPlanError("Household power is unavailable or invalid")
            covered = next(reversed(load)) + QUARTER if load else quarter_start(now)
            if covered < market.prices[-1].end:
                raise NoPlanError(
                    f"Heating forecast from {self._forecast_name('heating_forecast')}"
                    f" has no value for {dt_util.as_local(covered).isoformat()},"
                    " before the last price slot"
                )
            if capacity is None:
                raise NoPlanError("Battery health is unavailable or invalid")
            if soc_scale is None:
                raise NoPlanError("Minimum cell voltage is unavailable or invalid")
            if solar is None or not pv_power_ready:
                raise NoPlanError("Solar input is unavailable or invalid")
            interval_days: int = self.settings["full_charge_interval_days"]
            goals = self.full_charge.plan_inputs(now, interval_days)
            if not battery_power_ready and goals.deadline is not None:
                raise NoPlanError("Battery power is unavailable or invalid")
            plan = await self._async_plan(
                market.prices,
                now,
                goals,
                capacity,
                soc,
                soc_scale,
                load,
                solar,
                live_pv,
            )
            if dt_util.utcnow() >= plan.steps[0].slot.end:
                raise NoPlanError("Plan's first price slot ended while planning")
        except Exception as err:
            # Other errors are bugs, so keep prices running but log the traceback.
            expected = isinstance(err, NoPlanError)
            if (
                expected
                and self._boot_dispatch_pending
                and (self.data_or_none is None or self._activating)
            ):
                _LOGGER.debug("Dispatch waiting for inputs: %s", err)
            else:
                self._boot_dispatch_pending = False
                if not self._dispatch_logged_unavailable:
                    self._dispatch_logged_unavailable = True
                    _LOGGER.warning(
                        "Dispatch unavailable: %s", err, exc_info=not expected
                    )
            return None
        self._boot_dispatch_pending = False
        if self._dispatch_logged_unavailable:
            self._dispatch_logged_unavailable = False
            _LOGGER.info("Dispatch recovered")
        # Only a plan that is used starts the maintenance window.
        self.full_charge.async_commit_plan(now, interval_days, plan)
        return plan

    @callback
    def _log_heating_fallback(self, heating_ready: bool) -> None:
        """Log once when the load forecast falls back to the scaled routine."""
        if not self.settings.get("heating_forecast"):
            return
        name = self._forecast_name("heating_forecast")
        if heating_ready:
            if self._heating_logged_fallback:
                self._heating_logged_fallback = False
                _LOGGER.info("Heating forecast from %s recovered", name)
        elif self._boot_dispatch_pending and (
            self.data_or_none is None or self._activating
        ):
            _LOGGER.debug("Heating forecast from %s is not ready yet", name)
        elif not self._heating_logged_fallback:
            self._heating_logged_fallback = True
            _LOGGER.warning(
                "Heating forecast from %s is unavailable or invalid; scaling the"
                " household routine to the last day until it recovers",
                name,
            )

    async def _async_market_snapshot(
        self,
        now: datetime,
        zone: tzinfo,
        workdays: Workdays,
        workdays_ready: bool,
    ) -> MarketSnapshot:
        if (
            async_sync_nordpool_issue(self.hass, self.config_entry)
            is not NordPoolSourceStatus.VALID
        ):
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="market_source_invalid"
            )
        try:
            market, updated_at = await self._market.async_prices(now)
        except PRICE_ERRORS as err:
            _LOGGER.debug("Could not update Nord Pool prices", exc_info=True)
            raise UpdateFailedUnreachable(
                translation_domain=DOMAIN, translation_key="market_update_failed"
            ) from err
        if not market or updated_at is None:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="market_prices_missing"
            )
        cache_key = (market, updated_at, workdays, workdays_ready, zone)
        if self._market_cache is not None and self._market_cache[0] == cache_key:
            return self._market_cache[1]
        settings = self.settings
        tariff = Tariff(
            settings["buy_fee"],
            settings["tax"],
            settings["day_transfer"],
            settings["night_transfer"],
            settings["vat_percent"],
            settings["sell_fee"],
        )
        intervals = price_intervals(market, zone, tariff, workdays)
        rows: list[dict[str, object]] = (
            [
                {
                    "t": price.start.astimezone(zone).isoformat(),
                    "p": round(price.before_vat, 5) + 0.0,
                    "r": round(price.spot, 5) + 0.0,
                    "b": round(price.buy, 5) + 0.0,
                    "s": round(price.sell, 5) + 0.0,
                }
                for price in intervals
            ]
            if workdays_ready
            else []
        )
        snapshot = MarketSnapshot(
            intervals, updated_at, rows, tariff_ready=workdays_ready
        )
        self._market_cache = (cache_key, snapshot)
        return snapshot

    @property
    def effective_minimum_soc(self) -> float | None:
        """Return the normal discharge floor in reported battery percent."""
        scale = self._soc_scale(dt_util.utcnow(), self._effective_capacity())
        if scale is None:
            return None
        return scale.discharge_floor(self.settings["minimum_soc"])

    def _soc_scale(self, now: datetime, capacity: float | None) -> SocScale | None:
        return self.full_charge.soc_scale(now, capacity, self.settings["minimum_soc"])

    def _effective_capacity(self) -> float | None:
        if (entity_id := self.settings.get("battery_health")) is None:
            return self._capacity
        state = self.hass.states.get(entity_id)
        health = sensor_number(state)
        if (
            state is None
            or state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) != PERCENTAGE
            or health is None
            or not 0 < health <= 120
        ):
            return None
        return self._capacity * min(health, 100.0) / 100

    def _forecast_entry(self, key: str, entry_id: str) -> ConfigEntry | None:
        """A configured provider entry of a forecast input, once loaded with its action."""
        domain = FORECAST_PROVIDERS[key]
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if (
            entry is None
            or entry.domain != domain
            or entry.state is not ConfigEntryState.LOADED
            or not self.hass.services.has_service(domain, "get_forecast")
        ):
            return None
        return entry

    def _forecast_name(self, key: str) -> str:
        """The provider entry's title for logs, or its ID once it is gone."""
        entry_id: str = self.settings[key]
        entry = self.hass.config_entries.async_get_entry(entry_id)
        return entry_id if entry is None else entry.title

    async def _async_entry_forecast_rows(
        self,
        key: str,
        entry_id: str,
        *,
        unclip_since: datetime | None = None,
    ) -> list[tuple[datetime, float]] | None:
        """Read one forecast entry's action as kW rows, or None while not ready."""
        if (provider := self._forecast_entry(key, entry_id)) is None:
            self._unready.add(key)
            return None
        domain = FORECAST_PROVIDERS[key]
        name = provider.title
        failure_key = (key, entry_id)
        try:
            async with asyncio.timeout(_FORECAST_TIMEOUT):
                response = await self.hass.services.async_call(
                    domain,
                    "get_forecast",
                    {"config_entry_id": entry_id},
                    blocking=True,
                    return_response=True,
                )
            rows = cast("Any", response)["forecast"]
            if not isinstance(rows, list):
                raise TypeError("forecast is not a list")
        except Exception as err:  # Forecast providers raise their own errors.
            if failure_key not in self._failing_forecasts:
                self._failing_forecasts.add(failure_key)
                _LOGGER.warning(
                    "Forecast from %s with %s.get_forecast failed: %s",
                    name,
                    domain,
                    str(err) or type(err).__name__,
                    exc_info=not isinstance(err, HomeAssistantError | TimeoutError),
                )
            return None
        if failure_key in self._failing_forecasts:
            self._failing_forecasts.discard(failure_key)
            _LOGGER.info("Forecast from %s recovered", name)
        unclip = unclip_since is not None and helios_has_grid_limits(provider)
        samples = _rows(rows, unclip=unclip)
        if unclip and unclip_since is not None:
            potentials = _helios_potential_kw(self.hass, entry_id, unclip_since)
            if potentials:
                samples = [
                    (at, max(kw, potentials[at]) if at in potentials else kw)
                    for at, kw in samples
                ]
        return samples

    async def _async_forecast_rows(
        self, key: str
    ) -> list[tuple[datetime, float]] | None:
        """Read a single-provider forecast input's action as kW rows."""
        ids = self._provider_ids(key)
        if not ids:
            return []
        since = quarter_start(dt_util.utcnow()) if key == "pv_forecast" else None
        return await self._async_entry_forecast_rows(key, ids[0], unclip_since=since)

    async def _async_pv_forecast_series(
        self, now: datetime
    ) -> list[list[tuple[datetime, float]]] | None:
        """Read all configured solar forecast entries in parallel."""
        ids = self._provider_ids("pv_forecast")
        if len(ids) <= 1:
            rows = await self._async_forecast_rows("pv_forecast")
            return None if rows is None else [rows]
        since = quarter_start(now)
        results = await asyncio.gather(
            *(
                self._async_entry_forecast_rows(
                    "pv_forecast", entry_id, unclip_since=since
                )
                for entry_id in ids
            )
        )
        if any(rows is None for rows in results):
            return None
        return [rows for rows in results if rows is not None]

    def _battery(
        self, now: datetime, capacity: float, soc: float, soc_scale: SocScale
    ) -> Battery:
        settings = self.settings
        return Battery(
            capacity=capacity,
            initial_soc=soc,
            minimum_soc=settings["minimum_soc"],
            terminal_soc=settings["terminal_soc"],
            inverter_kw=settings["inverter_kw"],
            charge_kw=settings["charge_kw"],
            absorption_kw=settings["absorption_kw"],
            import_kw=settings["import_kw"],
            export_kw=settings["export_kw"],
            charge_efficiency=settings["charge_efficiency"] / 100,
            discharge_efficiency=settings["discharge_efficiency"] / 100,
            wear=settings["wear"],
            top_off_hours=self.full_charge.top_off_hours(now),
            restart_top_off_hours=self.full_charge.top_off_hours(now, remaining=False),
            soc_scale=soc_scale,
        )

    async def _async_plan(
        self,
        prices: tuple[PricedInterval, ...],
        now: datetime,
        goals: FullChargeInputs,
        capacity: float,
        soc: float,
        soc_scale: SocScale,
        load: PowerForecast,
        solar: SolarForecast,
        live_pv: float | None,
    ) -> Plan:
        battery = replace(
            self._battery(now, capacity, soc, soc_scale),
            maintenance_deadline=goals.deadline,
            full_charge_credit=goals.credit,
            measure_full_charge_cost=goals.measure_cost,
        )
        slots = build_slots(prices, now, load, solar, live_pv_kw=live_pv)
        return await self.hass.async_add_executor_job(optimize, slots, battery)


def _heating_power_kw(state: State | None) -> float | None:
    """Read measured heating power in kW, ignoring model-estimated fallbacks."""
    if state is not None and state.attributes.get("measured") is False:
        return None
    return power_kw(state)


def _helios_potential_kw(
    hass: HomeAssistant, entry_id: str, since: datetime
) -> dict[datetime, float]:
    """Recover unclipped kW from Helios Forecast's live points when held back."""
    coordinators = hass.data.get("helios_forecast")
    data = (
        getattr(coordinators.get(entry_id), "data", None)
        if isinstance(coordinators, dict)
        else None
    )
    potentials: dict[datetime, float] = {}
    for point in getattr(data, "points", None) or ():
        if (potential_w := getattr(point, "pv_potential_w", None)) is None:
            continue
        at = timestamp(point.t)
        if at >= since:
            potentials[at] = max(0.0, number(potential_w) / 1000)
    return potentials


def _rows(rows: Sequence[Any], *, unclip: bool = False) -> list[tuple[datetime, float]]:
    """Read datetime and watts rows as kW, preferring unclipped potential when asked."""
    samples: list[tuple[datetime, float]] = []
    for row in rows:
        try:
            at = timestamp(row["datetime"])
            watts = number(row["watts"])
            if unclip and (potential := row.get("pv_potential_w")) is not None:
                watts = max(watts, number(potential))
            kw = max(0.0, watts / 1000)
        except KeyError, TypeError, ValueError:
            continue  # Skip a malformed row and keep the rest.
        samples.append((at, kw))
    return samples
