# Metis Planner for Home Assistant

Metis Planner uses Nord Pool prices, household demand, and battery state of charge to plan when to charge, run the house from the battery, or export. Check the price after fees, see when the next charge is planned, or get notified when the plan recommends grid charging. **It does not control your inverter.**

<!-- ha-marketplace:exclude-start -->
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="custom_components/metis_planner/brand/dark_icon.png">
  <img alt="Metis Planner icon" src="custom_components/metis_planner/brand/icon.png" width="128">
</picture>
<!-- ha-marketplace:exclude-end -->

## Install

You need Home Assistant **2026.12 or later**, the built-in [Nord Pool integration](https://www.home-assistant.io/integrations/nordpool/) with day-ahead prices for your area, and sensors for battery state of charge and whole-house power.

<!-- ha-marketplace:exclude-start -->
[![Open in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Sopsy&repository=ha-metis-planner&category=integration)

Open the badge above, or go to **Settings → Marketplace → Add from link** and enter `https://github.com/Sopsy/ha-metis-planner`. Connect GitHub if prompted and install Metis Planner.
<!-- ha-marketplace:exclude-end -->

1. After installing in Marketplace, open **Settings → Devices & services → Add integration** and choose **Metis Planner**.
2. Fill in the four setup screens below. You can leave **Optional data sources** blank. Check the published plan before using it in an automation.

Metis Planner works with any inverter or meter brand that supplies the inputs below through Home Assistant. It does not discover hardware. It plans for one battery bank or a system controlled as a unit, not independent batteries. Markets other than Nord Pool are not supported. A fixed-rate inverter may not be able to follow partial-power targets.

## Configuration

Use **Reconfigure** on the integration entry to change sources or hardware limits. Use **Options** (gear icon) for battery levels, full-charge and backup settings, and tariffs.

### Required data sources

| Field | What to select |
| --- | --- |
| Price area | A bidding area configured in the Nord Pool integration, e.g. `FI`. To use another area, add it to Nord Pool first. |
| Battery level (%) | The battery's state of charge (SOC) sensor, above 0 up to 100% (`0%` is treated as missing). |
| Household power | Measured total household demand in `W` or `kW`, including electric heating. Do not use net grid power. |

### Optional data sources

Grouped in setup and **Reconfigure** into four collapsible sections (**Battery**, **Grid**, **Solar**, and **Heating and workdays**); sections with configured inputs open expanded automatically during **Reconfigure**.

| Field | What to select |
| --- | --- |
| Battery health (%) | BMS state of health, not SOC. Values from 100% to 120% are capped at rated capacity, and values above 120% are treated as invalid. A 10 kWh battery at 80% health is planned as 8 kWh; enter the full 10 kWh as rated capacity. Leave blank to use rated capacity. |
| Battery voltage | Total pack voltage in `V` or `mV` (any nominal battery voltage, e.g. 48 V or 600–700 V), not a single cell. Shown once **Battery power** is selected; learns the upper and lower voltage knees within two days of a confirmed full charge to refine SOC drift estimates. Report at least every five minutes, even when unchanged. |
| Minimum cell voltage | Weakest-cell reading in `V` or `mV`, not pack voltage. Latches a temporary discharge floor if a cell drops to the low-cell threshold before SOC reaches the configured minimum and, with **Battery power**, refines lower-knee calibration (and upper-knee calibration when **Battery voltage** is unset) from readings reported within the last five minutes. |
| Maximum cell voltage | Highest-cell reading in `V` or `mV`, not pack voltage. Shown once both **Minimum cell voltage** and **Battery power** are selected; helps separate single-cell imbalance from a genuinely full pack near 100%. |
| Battery power | Measured DC battery power in `W` or `kW`, positive when charging and negative when discharging. Report at least every five minutes, even when unchanged. Needed for top-off learning, voltage calibration (to remove the load from the measured voltage), and battery output cost (with optional Live solar power). |
| Grid import energy / Grid export energy | Two distinct cumulative site meters in `kWh` or `Wh`. Set both or neither. Report at least every 20 minutes, including unchanged totals when idle. |
| Solar forecast | One or more [Helios Forecast](https://github.com/ReikanYsora/Helios-Forecast) entries. Metis Planner reads each entry with `helios_forecast.get_forecast` and sums them before applying the inverter limit. Samples cover up to one hour, stopping at the next sample if earlier; uncovered periods use zero generation unless live solar is usable for the current quarter. Leave Helios's **Grid export limit** and **Inverter AC output limit** unset so Metis Planner manages battery and export limits itself (a repair warning appears if either is set, while Metis recovers unclipped solar potential where available). |
| Live solar power | Measured solar-only generation in `W` or `kW` (forecast sensors such as Helios's **Power now** are excluded). Refines the current quarter of the plan and separates free solar when estimating battery output cost. If curtailment often makes measured output lower than what is available, or if your inverter only reports cumulative `kWh`, leave this unset. |
| Heating power | The electricity the heating system draws in `W` or `kW`, such as a heat pump's or boiler's own power meter — or Boreas Forecast's **Heating power** sensor when heating is only metered in `kWh` or shares its meter with hot water — not its heat output. Set it together with Heating forecast. See [Heating forecast](#heating-forecast). |
| Heating forecast | Your [Boreas Forecast](https://github.com/Sopsy/ha-boreas-forecast) entry. Set it together with Heating power. See [Heating forecast](#heating-forecast). |
| Workday calendar | Events mark **workdays**, not holidays. Without a calendar, Monday–Friday count as workdays for tariffs and load. |

Household, battery, and live solar power have an **Invert** switch in setup and **Reconfigure** (shown once the sensor is selected). Leave it off unless the sensor uses the opposite sign. For example, enable **Invert battery power** if Deye/Solarman reports positive power on discharge and negative power on charge. Battery power should be positive when charging, and household demand and solar should be non-negative after conversion. The switches do not change the source entities or cumulative energy meters. If you change the sign of a source used for learning, Metis Planner starts that part of its learned history fresh.

### Heating forecast

Metis Planner learns the household's routine; [Boreas Forecast](https://github.com/Sopsy/ha-boreas-forecast) learns heating from the weather. Select your heating system's own power meter as **Heating power** and your Boreas entry as **Heating forecast** to replace the heating in the routine with Boreas's forecast. If your heating system only has an energy meter, or if its electricity meter also covers hot water that Boreas separates with **Hot water heat output**, select Boreas's **Heating power** (`sensor.boreas_forecast_heating_power`) instead so hot water stays in the household routine. Keep heating included in Household power.

Metis Planner subtracts the measured Heating power from Household power to learn the household's use without heating, and reads the heating to come with Boreas's `boreas_forecast.get_forecast` action. While Heating power is unavailable, invalid, or reports `measured: false` (Boreas's model fallback before its meters give a rate), quarters are learned without the split. Each forecast row holds until the next one, and the last for the spacing before it. A quarter uses the time-weighted average of the rows and has no heating forecast unless the rows cover all of it. Boreas forecasts 15-minute rows as far as the hourly weather forecast reaches, usually two days or more.

Each learned quarter stores the average heating power with household power. A local quarter-hour slot with at least three quarters of known heating (per day type, in the last eight weeks) is learned without heating, and its forecast is that routine plus the forecast heating. Other slots use the whole-house routine, which includes heating as it was in recent weeks.

Without a Heating forecast, the whole-house routine is scaled so that its last 24 hours match the measured use, and Load forecast deviation compares with that. It follows seasons and cold snaps, but about a day late. For electrically heated homes, Boreas Forecast is recommended.

While the Boreas entry isn't loaded or its action fails, the load forecast falls back to the scaled whole-house routine, as without a Heating forecast, so the plan keeps running. It switches back as soon as the heating forecast recovers. The fallback is logged once, and again when it recovers; a failing action also logs its error. With a valid heating forecast, the load forecast stops at the first quarter that needs heating the forecast doesn't cover. If it then ends before the last known price, there is no plan, and the log names the Boreas entry and the first missing time. Changing Heating power clears the learned heating, not the household routine.

### Battery and grid limits

| Field | What to enter |
| --- | --- |
| Rated battery capacity | Nameplate capacity in `kWh` at 100% health. |
| Inverter output limit | AC output limit in `kW`. |
| Max charge power | AC bulk charge limit in `kW`, no higher than the inverter output limit. |
| Charge power at 100% | AC charge limit in `kW` at full charge. Power tapers above 90%; set this to Max charge power to disable tapering. |
| Grid import limit | Total site import in `kW`, including household load and charging. Leave headroom for spikes. |
| Grid export limit | Total site export in `kW`, including solar. `0` forbids planned export. |
| Low-cell voltage threshold | Weakest-cell threshold in `V`, default `2.95`. Shown when **Minimum cell voltage** is configured; use the battery manufacturer's guidance. |
| Charging efficiency | Share of charging energy stored, default 96%. |
| Discharging efficiency | Share of stored energy delivered as AC output, default 95%. |
| Battery wear cost | `EUR` per stored `kWh` discharged, default `0.01`. |

At or below the cell threshold, Metis Planner saves the reported SOC as a temporary estimate of where the battery is empty. It maps the range from that reading to 100% onto the full health-adjusted capacity, rather than treating the reading as lost capacity. For example, if the low-cell cutoff trips at a reported 50%, a configured 10% minimum gives a reported discharge floor of 55%. The configured minimum still reserves 10% of capacity. The end-of-plan reserve uses the same corrected scale; published SOC targets use the battery's reported scale.

The correction survives voltage recovery and restarts and can increase on a new trip. It clears at a confirmed 100% with healthy cell voltage and does not trigger a maintenance charge. A trip at a reported 100% blocks discharge because there is no range to calibrate. This is a planning estimate, not a measurement of capacity or a replacement for BMS protections.

### Battery levels and electricity tariff

| Field | What to enter |
| --- | --- |
| Minimum battery level | Percent of capacity to leave above empty, default 10%. |
| Target battery level | Percent of capacity the plan prefers to keep, default 50%. It must be at least the minimum; it is not a cap. |
| Full charge interval | Whole days between confirmed full charges. `0` (default) tracks full charges without scheduling them. |
| Backup discharge floor | The reported SOC at which the inverter stops during an outage. Leave blank to use the corrected normal minimum. The low-cell cutoff still applies. Only affects backup runtime. |
| Use solar for backup runtime | On by default. Turn off if your inverter cannot use solar during an outage. |
| Supplier import fee | Supplier markup per imported `kWh`, before VAT. |
| Import taxes | Taxes and levies per imported `kWh`, before VAT. |
| Daytime transfer rate | Network charge per imported `kWh` from 07:00 to 22:00 on workdays, in Home Assistant's time zone. |
| Off-peak transfer rate | Network charge per imported `kWh` at all other times. |
| Import VAT | VAT percentage on import fees and taxes, and on spot plus the supplier fee while that is positive. |
| Export fee | Amount deducted from spot per exported `kWh`. |

The target battery level does two jobs. During the plan, each stored `kWh` below it costs `0.0005 EUR` per hour, so the plan buys this buffer in the cheapest slots and only dips below it when that saves more. At the end of the plan, it is a firm target: the plan only ends lower if the target can't be reached. Since your savings depend on how deeply the battery cycles, not where that cycle sits, a higher target usually costs little. Staying at or below about 70% is gentler on most battery cells.

Use the variable rates from your supplier and network tariffs in `EUR/kWh`, and enter VAT as a percentage. All tariff fields default to zero. The buy price is `(spot + supplier fee + import taxes + transfer rate) × (1 + VAT / 100)`. When spot plus the supplier fee is negative, that part gets no VAT, so the buy price is `spot + supplier fee + (import taxes + transfer rate) × (1 + VAT / 100)` and never falls below the sell price. The sell price is `spot − export fee` and can be negative.

The planner uses the actual buy and sell prices, including zero and negative prices. It can pay to export if that lowers the total cost of the plan, for example by freeing battery capacity before a slot that pays you to charge. It never plans simultaneous import and export.

## Read the plan

Open **Settings → Devices & services → Metis Planner** and select its service. **Planned battery mode** describes the current recommendation:

| State | Meaning |
| --- | --- |
| `import` | Charge from the grid. |
| `export` | Discharge the battery to sell power. Solar-only export doesn't count. |
| `forbid` | Discharge to serve household demand without planned battery export. |
| `passthrough` | No grid charging or discharge. Solar can still charge the battery, and the house may still import. |
| `unknown` | Waiting for readings or a replan; no current recommendation. This is not a planned hold. |
| `unavailable` | Price feed or integration update failed. This is not a planned hold. |

On `sensor.metis_planner_battery_dispatch_plan`, the `plan` attribute lists the remaining intervals. The first row is the current recommendation; the last row's `end` and `end_soc` show when the plan ends and the projected battery level then. In each row, `grid_charge_kw` is the grid charging target, `grid_export_kw` is total site export, and `battery_charge_kw` and `battery_discharge_kw` are battery setpoints. `battery_export_kw` is just the battery's share of export. `load_kw` and `pv_kw` are forecasts; `curtailed_pv_kw` includes inverter clipping and any additional planned curtailment. Targets are **averages over the remaining interval**, not live meter readings.

If full charging is enabled, it becomes due once the interval elapses, or on the first valid plan if no full charge is recorded. `maintenance_deadline` gives the end of a fixed 24-hour window that starts with the first valid plan once it is due; new prices and restarts do not move it. The plan finishes the full charge in whichever slot is cheapest before the deadline and then uses the battery normally again. If the available prices don't extend far enough to plan a full charge, the target is the highest reachable SOC by the last known slot. Once overdue, the plan prioritizes charging in the current slot and finishes as early as possible. A confirmed 100% reading from grid or solar charging restarts the interval. `maintenance_top_off_minutes` is the estimated **active charging time left in the top-off**, not the time until the whole battery is full. It counts from the slot that reaches a reported 99%. The plan doesn't discharge during it, since a discharge restarts the top-off, and spreads the remaining energy evenly over it, so top-off rows show a small `battery_charge_kw`.

Before a full charge is due, the plan can finish one early, for example after a sunny day has nearly filled the battery. Once a quarter of the interval has passed since the last full charge, every plan is compared with the same plan finishing a full charge within the known prices, whatever the battery level. The full charge is taken if it costs no more than it's worth. Its worth is the planned extra cost of recent scheduled full charges (the median of the last five), scaled by the share of the interval that has passed, since finishing early postpones the next one by that much. Until a scheduled full charge has been planned, only full charges that cost nothing extra are taken. A started early top-off continues from the current slot or not at all. `early_full_charge` on the dispatch plan is `true` while one is planned.

With **Battery power** configured, an uninterrupted charge from a reported 99% to confirmed full teaches Metis Planner how much energy the battery was missing. For example, two hours at a measured 15 kW DC adds 30 kWh. A 100 kWh battery with that learned deficit has about 70 kWh stored when it first reports 99%, and still holds 100 kWh when full. In between, the stored energy follows the measured charge, not the reported percentage. Normal plans, maintenance plans, and battery duration estimates use this correction even if scheduled full charges are disabled. The configured minimum still reserves the same share of capacity; only the reported SOC corresponding to it changes.

### Price card

Metis Planner includes a dashboard card; there's nothing extra to install. Edit a dashboard, choose **Add card**, and search for **Metis Planner prices**. To add it in YAML instead:

```yaml
type: custom:metis-price-card
```

The card plots the buy and sell prices for the last hour and every known interval ahead, through tomorrow once Nord Pool publishes it. Elapsed time is dimmed. The background of each interval and the strip along the bottom show the battery mode: purple for `import`, green for `export`, and orange for `forbid` (battery to house). `passthrough` (hold) is grey on the strip only, so the background stays clear. Ahead of now the mode comes from the dispatch plan; for elapsed intervals it's the Planned battery mode that was published then, read from Home Assistant's history. Elapsed prices before today's price list starts (00:00 Oslo time) come from the history of Import price and Export compensation. Hover over or tap an interval to see its time, prices, and mode; on a touch screen, drag sideways to move between intervals, and tap outside the chart to close the tooltip. Prices are still shown while there's no plan, but without mode colors.

The card finds the Metis Planner sensors on its own. All settings are optional; the visual card editor accepts whole hours (up to 48 ahead), while `colors`, `"all"`, fractional hours, and larger `hours_future` values are configured in YAML:

```yaml
type: custom:metis-price-card
title: Electricity prices
hours_past: 1 # elapsed hours to show, up to 168; "all" shows 168
hours_future: 12 # hours ahead to show; leave out to show every known price
colors:
  import: "#b04fd1"
  export: "#2fb344"
  forbid: "#ff9100"
  passthrough: "#9e9e9e"
```

`colors` also accepts `buy` and `sell` for the two price lines.

Set `price_entity`, `plan_entity`, `mode_entity`, `buy_entity`, and `sell_entity` only if the card should read different sensors. The card loads the history once and then follows live state changes, refreshing it every 30 minutes. Elapsed intervals stay uncolored, and prices before today's price list starts (00:00 Oslo time) are missing, if Recorder excludes those sensors, has already purged that time, or your user can't read history. Themes can set the colors too, with `--metis-buy-color`, `--metis-sell-color`, `--metis-import-color`, `--metis-export-color`, `--metis-forbid-color`, and `--metis-passthrough-color`; `--metis-band-opacity` (default `0.3`) sets how strong the background is. If the card picker doesn't show the card after an update, reload the browser page.

### Automations

There are no Metis Planner actions, conditions, or triggers. For inverter control, use a Home Assistant state trigger on `sensor.metis_planner_planned_battery_mode` without `from` or `to` so changes to the rounded SOC targets also trigger it. If your automation follows precise power setpoints, watch `sensor.metis_planner_battery_dispatch_plan` instead and read the first row of its `plan` attribute. Handle `unknown` and `unavailable` in the same automation, for example by stopping grid charging and selling. Published recommendations stay active until the next 5-minute refresh replaces them; the inverter and BMS enforce target SOC and hardware limits directly between solves. If Home Assistant stops updating entirely, a state trigger cannot undo the last inverter command. Use an independent inverter fallback if you need protection against that.

Keep BMS, inverter, and grid protections enabled. Use `sensor.metis_planner_battery_discharge_floor` as the discharge floor in automations, including the local fallback. It already combines the configured minimum and the low-cell floor. Use the BMS reading directly to stop discharge on low cell voltage; do not wait for a new plan.

`binary_sensor.metis_planner_export_loses_money` reports the cost of exporting in the current slot, not whether export is worthwhile across the plan. If you use it to block export, that automation can override a cost-saving dispatch. The sensor is `off` at zero; use `sensor.metis_planner_export_compensation` if you also want to block free export. Use the inverter's solar export control for solar surplus, not the battery-selling switch. Metis Planner does not change either setting itself.

If an automation compares `sensor.metis_planner_battery_output_cost` with `sensor.metis_planner_import_price`, require both sensors to be numeric and check that `priced_energy_percent` is high enough before comparing them.

This example goes in the automation YAML editor. It notifies you when the mode changes to grid charging; it sends no inverter commands.

```yaml
alias: Notify when Metis Planner recommends charging
triggers:
  - trigger: state
    entity_id: sensor.metis_planner_planned_battery_mode
    to: "import"
actions:
  - action: persistent_notification.create
    data:
      title: Grid charging recommended
      message: >-
        Charge target: {{ state_attr('sensor.metis_planner_planned_battery_mode', 'end_soc') }}%.
      notification_id: metis_planner_charge
```

## Sensors

These are the default entity IDs. If you rename one or its ID is already in use, check the actual ID in Home Assistant before copying it into an automation.

| Sensor | Default entity ID | What it shows |
| --- | --- | --- |
| Planned battery mode | `sensor.metis_planner_planned_battery_mode` | Current inverter recommendation. `end_soc` is the whole-percent charge target during `import`; `discharge_floor` is the rounded-up minimum during `forbid` or `export`. |
| Battery dispatch plan | `sensor.metis_planner_battery_dispatch_plan` | Plan start timestamp. The `plan` rows include per-slot prices, power, and SOC targets; the target battery level (`terminal_target_soc`) and full-charge details are separate attributes. |
| Planned imports | `sensor.metis_planner_planned_imports` | Planned battery grid-charging cost in `EUR` across the current plan (`0` when none is scheduled, `unknown` without a plan). `slot_count` shows the number of `import` slots, and `slots` lists merged local `{start, end}` windows. |
| Planned exports | `sensor.metis_planner_planned_exports` | Planned battery export compensation in `EUR` across the current plan, excluding solar-only surplus (`0` when none is scheduled, `unknown` without a plan). `slot_count` shows the number of `export` slots, and `slots` lists merged local `{start, end}` windows. |
| Daily savings | `sensor.metis_planner_daily_savings` | Measured bill savings in `EUR` since local midnight, resetting to `0` at `00:00` local time. Requires both grid energy meters. |
| Monthly savings | `sensor.metis_planner_monthly_savings` | Measured bill savings in `EUR` since `00:00` local time on the first day of the month, resetting to `0` on the first of each month. Requires both grid energy meters. |
| Household load forecast | `sensor.metis_planner_household_load_forecast` | Current quarter's demand in `W`. `forecast` lists about 48 hours of 15-minute estimates as `datetime` (local time with offset) and `watts`. |
| Load forecast deviation | `sensor.metis_planner_load_forecast_deviation` | Measured minus model-predicted household demand in `W` for the last completed 15-minute quarter (`unknown` until an earlier quarter has been learned and the last quarter was fully observed). Positive means higher demand than predicted. `measured_load_w`, `forecast_load_w`, `window_start`, and `window_end` show the completed local quarter. |
| Load forecast error | `sensor.metis_planner_load_forecast_error` | Day-ahead hourly forecast error over the last 7 days: the sum of absolute per-hour errors as `%` of measured household energy. Lower is better. `daily_error` and `scored_days` show the same for whole local days, and `hours`, `measured_kwh`, `forecast_kwh`, and `mean_absolute_error_w` show what was scored. |
| Load forecast bias | `sensor.metis_planner_load_forecast_bias` | Measured minus day-ahead forecast energy over the last 7 days, as `%` of measured energy. Positive means the house used more than forecast; near `0` is best. `hours` and `daily_bias_kwh` show the scored hours and bias per day. |
| Load forecast skill | `sensor.metis_planner_load_forecast_skill` | How much smaller the day-ahead hourly error is than simply repeating the same hour from a week earlier, in `%` over the last 7 days. Above `0` beats that baseline; higher is better. `hours` and `baseline_mean_absolute_error_w` show the paired hours and the baseline's hourly error. |
| Price feed updated | `sensor.metis_planner_price_feed_updated` | Time the published Nord Pool prices last changed. In `prices`, `t` is the local delivery start, `p` is pre-VAT import, `r` is raw spot, `b` is the all-in buy price including VAT, and `s` is the net sell price. Prices are in `EUR/kWh`. |
| Import price | `sensor.metis_planner_import_price` | Current all-in buy price in `EUR/kWh`, including VAT. The `before_vat` attribute excludes VAT. |
| Export compensation | `sensor.metis_planner_export_compensation` | Current net sell price in `EUR/kWh`, without VAT. |
| Export loses money | `binary_sensor.metis_planner_export_loses_money` | `on` when the current spot price minus the export fee is negative, `off` when it is zero or positive, `unknown` without a current price, and `unavailable` if the price feed failed. Applies to any grid export and updates at price boundaries even without a dispatch plan. |
| Effective battery capacity | `sensor.metis_planner_effective_battery_capacity` | Capacity the planner uses in `kWh`. The `rated_capacity_kwh` attribute shows the configured value before applying battery health. `unknown` if configured health is missing or invalid. |
| Battery backup runtime | `sensor.metis_planner_battery_backup_runtime` | Estimated hours the battery and optional solar could power the house in an outage starting now. Assumes the same loads and inverter limit; not a guarantee through power spikes. |
| Battery time to full | `sensor.metis_planner_battery_time_to_full` | Hours to reach 100% if charging now without interruption. Not the scheduled charging time. `unknown` if charging cannot finish under current conditions. |
| Battery output cost | `sensor.metis_planner_battery_output_cost` | Estimated average cost per **AC kWh delivered** from stored energy, including conversion losses and wear, or `unknown` until stored energy has a known cost. `priced_energy_percent` shows how much of the stored energy has a known cost. Requires **Battery power** (and uses **Live solar power** when configured to separate free solar); never changes the plan. |
| Battery discharge floor | `sensor.metis_planner_battery_discharge_floor` | Discharge limit on the battery's reported `%` scale. Available without a plan (`unknown` if the minimum cell voltage, or the battery health that a learned top-off needs, is unreadable). `configured_minimum_soc` is the percent of capacity reserved; `low_cell_discharge_floor` is the reported SOC treated as empty after a low-cell trip or a lower-knee voltage reading (`0` when inactive). |
| Last full battery charge | `sensor.metis_planner_last_full_battery_charge` | Last confirmed full charge, or `unknown` until one is observed. |

### Forecast accuracy

Load forecast error, bias, and skill score the forecast the planner had about **24 hours ahead** of each quarter, including any Heating forecast error, aggregated into **complete hours** against the measured demand. Scoring by hour cancels short appliance timing jitter while still measuring whether load fell in the right price period; `daily_error` on Load forecast error shows whole-day volume error alongside it. They cover a rolling 7 days, so weekdays and weekends count equally and a holiday fades out after a week. They stay `unknown` until a full day of complete hours (24 hours and at least `0.5 kWh` measured) has been scored, so expect values about two days after installing; skill also needs a week of load history. Hours missing a quarter or with a gap in household power are skipped. All three keep long-term statistics; plot them with a **Statistics graph** card (`period: week`, `stat_types: mean`) to see whether the forecast improves. Compare skill rather than error across seasons: the error grows with winter's larger, weather-driven loads, while skill compares against a baseline that faces the same conditions. Captured forecasts and scores survive restarts; changing the Household power source starts over.

### Historical savings

Daily and monthly savings compare the cost of buying **measured household demand** entirely from the grid with metered import cost minus net export revenue since local midnight (daily) and since `00:00` local time on the first day of the month (monthly). They include solar and battery effects, but exclude fixed charges, equipment costs, wear, and changes in stored energy. A negative value means the system cost more than the grid-only baseline for the measured hours. Check `covered_hours`: gaps and meter resets are not extrapolated, and there is no Recorder backfill. Totals report `unknown` when a grid energy meter is missing, start at and reset to `0` at local midnight, survive restarts, and are not repriced after tariff changes. Changing the household meter, either grid energy meter, or the price area starts a new savings history.

## Updates and troubleshooting

- **Refreshes:** The plan, forecasts, and duration estimates refresh every five minutes, including quarter-hour boundaries; Load forecast deviation updates after each completed 15-minute quarter. Meter learning continues between refreshes. Setup does not wait for input sensors; outputs report `unknown` until their inputs are ready, and configured inputs that were unavailable at startup or during a refresh trigger a background update as soon as they become available, or for Solar and Heating forecast, as soon as their entry has loaded.
- **Live prices:** Import price, Export compensation, and Export loses money use the same quarter-hour price. They update at the boundary without waiting for the battery solve and become `unknown` together if there is no price for the current quarter (or `unavailable` if the price feed fails).
- **Missing solar data:** Invalid forecast rows are ignored. The planner and battery estimates use the same valid rows, with no forecast solar where data is missing. The current slot can still use live solar power if it is configured and fresh.
- **No prices or setup retries:** Check that Nord Pool is enabled, has today's prices, and still includes your area. If Nord Pool is missing or disabled, or no longer includes your area, a repair appears under **Settings → System → Repairs**. Prices resume on their own once Nord Pool supplies the area again, even if you removed and re-added it. The plan stops at the first gap in prices. Tomorrow's prices are checked starting at 12:55 Oslo time (13:55 Finnish time) every 5 minutes for 30 minutes, and every 30 minutes after that.
- **Prices but no plan:** Look for `Dispatch unavailable` under **Settings → System → Logs**. Check SOC, household power, and any configured optional inputs; if a required or depended-on input is missing at refresh time, dependent outputs report `unknown` until it recovers. The learned routine load forecast stays available when only live household power is missing. `Heating forecast from ... has no value for ...` means the heating forecast ends before the prices do. `Time limit reached` means the solver couldn't find a plan within `1 EUR` of the best possible one in 10 seconds, which points to slow hardware. A traceback after the message points to a bug; please report it with the log.
- **No load forecast deviation:** Check that Household power has valid units and sign and reports at least every 20 minutes without gaps. The sensor needs at least one earlier learned quarter and a fully observed previous 15-minute quarter.
- **Flat load forecast:** Check that Household power measures demand, not grid exchange. The profile starts with live demand, persists without Recorder, and starts over if you change the source. Allow at least a week to see both day types. Without a Heating forecast, weather changes show up only about a day later.
- **Reporting a problem:** Choose **Download diagnostics** from the integration menu and attach it to a [GitHub issue](https://github.com/Sopsy/ha-metis-planner/issues). Metis Planner includes statuses, not input IDs, readings, forecasts, plans, or load history. Review Home Assistant's system and Repairs metadata before sharing.

## Remove

1. Disable automations using the sensors and restore safe local inverter settings.
2. Delete the Metis Planner entry under **Settings → Devices & services**. This removes its entities and saved prices, load history, full-charge, low-cell, and voltage tracking, savings, battery cost, and forecast accuracy history. Nord Pool and the input entities stay installed.
3. Uninstall Metis Planner in Marketplace and restart Home Assistant.

<!-- ha-marketplace:exclude-start -->
## Development

### How a plan is built

1. [Market cache](custom_components/metis_planner/market.py) reads Nord Pool through Home Assistant, converts prices to `EUR/kWh`, and keeps today's and tomorrow's raw prices for the configured area. It looks up the enabled Nord Pool entry on every fetch, so no entry is stored. A day is complete only if its intervals run without gaps or overlaps from Oslo midnight to the next Oslo midnight, including daylight-saving changes. Tomorrow's prices are polled from 12:55 Oslo time (every 5 minutes for 30 minutes, then every 30 minutes); retry backoff stays in memory so reloads retry immediately, while cached prices survive restarts so tariff changes can reprice them without fetching again. Calendar failures are logged and retried while tariff-dependent outputs stay `unknown`.
2. [Meter handling](custom_components/metis_planner/meter.py) normalizes units and captures both changes and repeated reports, seeding from each sensor's actual `last_reported` timestamp. The [coordinator](custom_components/metis_planner/coordinator.py) builds 15-minute demand estimates, aligns them and solar generation with contiguous price slots, and cuts the first slot to start now. For live solar it uses a time-weighted one-minute average only for the remainder of the current quarter within that first slot. During warm-up or when the live reading is invalid or over two minutes old, it uses the solar forecast instead.
3. The coordinator passes a battery snapshot to the [HiGHS solver](custom_components/metis_planner/optimizer.py), through `highspy`, in a Home Assistant executor. Target SOC, current limits, and cell protections are enforced in hardware by the inverter and BMS between 5-minute solves rather than by mid-slot plan withdrawals.
4. The mixed-integer model balances grid, load, solar, and battery energy in each slot. Binary flags prevent simultaneous import/export and charge/discharge, even at negative prices. It minimizes import cost minus export revenue plus battery wear, subject to hardware limits and prioritized SOC goals (maintenance SOC, then the target level at the end) via slack variables. A per-slot shortfall variable adds `0.0005 EUR` per stored kWh-hour below the target level. When a full charge is due, each slot that could end it bounds the estimated top-off before it: no discharge, and stored energy rising linearly from the reported 99% to full. LP relaxations rank these candidates, and the MILP is solved only while a candidate's bound could still beat the best plan by more than `0.05 EUR`. HiGHS loads the model once per plan and candidates only change variable bounds, so each solve starts from the previous basis. Every MILP solve tries the LP relaxation first and keeps it when it has no forbidden simultaneous flows or below-reserve discharge, since it is then also the MILP optimum; charging-direction flags are added lazily only when violated. Otherwise HiGHS stops once no schedule could cost more than `0.05 EUR` less over the plan; proving a closer optimum can take minutes when many schedules are worth almost the same, such as cycling the battery to absorb paid imports at negative prices. All solves for one plan share a 10-second limit. When it runs out, the best whole schedule found so far is used only if HiGHS's bound, together with the relaxation bounds of candidates not yet solved, shows that no plan could cost more than `1 EUR` less; otherwise there is no plan. Cut-off solves never record a full charge's cost or take an early full charge, and a cut-off search never falls back to a late finish. If none fits by the deadline, the earliest feasible finish is used. The first plan for each deadline that finishes in time also solves without the full charge and saves the difference as that full charge's cost; later plans for the same deadline skip that solve. An early full charge reuses the same search over all known slots, but keeps the ordinary plan unless the extra cost is within the credit. Each stored kWh left at the horizon earns what it would cost to charge again, `max(0, 0.98 × cheapest all-in buy rate ÷ charge efficiency)`, so the plan neither sells nor uses energy it would have to buy back at a loss. The credit uses neither past charge costs nor a prediction of future prices, and isn't counted as savings.

### Forecasting and battery estimates

- [Load profile](custom_components/metis_planner/load.py): time-weighted 15-minute readings of household and heating power build separate workday and non-workday routines over eight weeks (three-week half-life). Slots with at least three quarters of known heating learn the routine without heating and add the time-weighted heating forecast; others use the whole-house routine, and slots never seen use the median routine. Without a Heating forecast, every slot uses the whole-house routine times the ratio of measured to routine use over the last 24 hours, if at least 72 of those quarters were learned. Recent meter readings can refine the current quarter without changing the rest, while Load forecast deviation compares each completed quarter against the model trained on earlier quarters, adding that quarter's measured heating where the routine excludes it, or scaled like the forecast without a Heating forecast.
- [Full-charge tracker](custom_components/metis_planner/full_charge.py) and [voltage calibration](custom_components/metis_planner/voltage.py): keeps up to two years of completed, uninterrupted top-offs. It learns the active charging time and measured DC kWh when the battery crosses 99% while charging through confirmed full, interpolates between typical observations for similar ages since the last full charge, and retains measured progress across partial top-offs. Until a top-off is learned, it assumes two hours of active charging per 14 days since the last full charge, up to four hours. The learned time still sets the maintenance schedule and time to full when BMS balancing limits power at 99%. With **Battery power** and **Battery voltage** or **Minimum cell voltage** configured, rest voltages (measured voltage minus the load sag learned from power steps) are learned per reported SOC only within two days of a confirmed full charge, before SOC drifts. Each voltage report counts once, and only if battery power was reported with it and held steady for five seconds before it; all plateau and knee thresholds scale to the battery's own voltage. Outside that window, the learned lower and upper knees raise the discharge floor before a low-cell cutoff, detect a BMS that reads low, and refine remaining energy at 99% (using **Maximum cell voltage** when configured to ignore single-cell imbalance) until the next confirmed full charge. An upper-knee reading keeps an earlier lower-knee floor, since that floor protects the battery. Power and voltage readings older than five minutes are ignored. Knee readings, including those at a reported 99%, must persist for ten minutes before they shift the SOC scale, and then only as far as the weakest of them implies. The upper knee is read only after half an hour without charging, once the surface voltage has faded.
- [Duration estimates](custom_components/metis_planner/battery_estimates.py) need no extra solve. Backup serves load first with solar, then charges with any surplus; beyond the forecast it uses average forecast demand and no further solar. Time to full charges the corrected energy deficit using current grid headroom, load, solar, efficiency, and taper, while respecting longer learned top-off durations when BMS balancing limits power at 99%.
- [Forecast accuracy](custom_components/metis_planner/accuracy.py) keeps, for each quarter, the last forecast made at least 24 hours before it starts (captured during the following hour, so a missed refresh loses nothing) and scores it once the load profile learns that quarter. Scores are aggregated into complete hours for error, bias, and skill (and complete local days for `daily_error`), with at least 24 complete hours and `0.5 kWh` measured before reporting percentages. The baseline is the learned hour at the same local time a week earlier. Unscored forecasts expire after a day, and scores after 7 days.
- [Savings](custom_components/metis_planner/savings.py) are settled separately from dispatch. Cumulative meter deltas crossing quarter boundaries are allocated by elapsed time. Only completed quarters with matching demand, grid readings, and prices contribute. Only the running daily and monthly totals and the last hour of settled quarters are stored.
- [Battery output cost](custom_components/metis_planner/battery_cost.py) weights calibrated stored-SOC increases by estimated charging cost, using the all-in import price (including VAT) and treating surplus solar as free to acquire. It includes both conversion losses and configured wear. It estimates the cost of the tracked portion of what's stored, not the value of keeping it for a later slot. History survives restarts; it isn't backfilled. Without Live solar power (or at night when solar is zero or the solar inverter is asleep), charging is priced as grid energy; during daytime solar generation, time-weighted battery, solar, and household power separate solar surplus from grid imports. SOC changes while measured battery power is idle (BMS jitter or a corrected SOC scale) keep the priced share; a rise while charging power or its price is unknown adds energy of unknown cost.

The brand images are drawn by [scripts/render_brand.py](scripts/render_brand.py), in the same style as Boreas Forecast's and Helios Forecast's.

### Tests and releases

Use Python 3.14. Run the local checks from the repository root:

```text
python -m pip install -r requirements-test.txt
ruff check custom_components tests scripts
ruff format --check custom_components tests scripts
node --check custom_components/metis_planner/frontend/metis-price-card.js
node --test tests/test_price_card.mjs
python -m mypy
python -m coverage run -m pytest
python scripts/check_coverage.py
```

CI uses strict `mypy`, with the type hints that `highspy` ships, and requires 100% config-flow line coverage and more than 95% in each integration module. It also runs weekly to catch new hassfest and HACS rules, and Dependabot updates the pinned actions.

After CI passes, publish a GitHub release matching the [manifest version](custom_components/metis_planner/manifest.json). Adding by link does not require a catalog listing. For a default listing, keep the repository public with a description, topics, and issues enabled, and follow the [Marketplace catalog guide](https://contributors.home-assistant.io/marketplace/guides/catalog/).
<!-- ha-marketplace:exclude-end -->