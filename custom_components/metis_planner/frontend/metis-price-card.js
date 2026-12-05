// Metis Planner price card: buy and sell prices with the planned and recorded battery mode.
const DOMAIN = "metis_planner";
const CARD = "metis-price-card";
const MINUTE = 60000;
const HOUR = 60 * MINUTE;
const INTERVAL = 15 * MINUTE;
const MAX_PAST_HOURS = 168;
const HISTORY_MAX_AGE = 30 * MINUTE;
const MODES = {
  import: "Grid charge",
  export: "Battery export",
  forbid: "Battery to house",
  passthrough: "Hold",
};
const SENSORS = {
  price: "price_feed_updated",
  plan: "battery_dispatch_plan",
  mode: "planned_battery_mode",
  buy: "import_price",
  sell: "export_compensation",
};
const SENSOR_ENTRIES = Object.entries(SENSORS).map(([key, translationKey]) => [
  key,
  translationKey,
  `${key}_entity`,
  `sensor.${DOMAIN}_${translationKey}`,
]);
const HISTORY = ["mode", "buy", "sell"];
const COLORS = ["buy", "sell", ...Object.keys(MODES)];
const SIZE = { height: 220, left: 46, right: 10, top: 10, bottom: 34, strip: 8 };
const LABELS = {
  title: "Title",
  hours_past: "Past hours",
  hours_future: "Future hours",
  price_entity: "Price list sensor",
  plan_entity: "Dispatch plan sensor",
  mode_entity: "Battery mode sensor",
  buy_entity: "Import price sensor",
  sell_entity: "Export compensation sensor",
};
const HELPERS = {
  hours_past: `Elapsed hours to show, up to ${MAX_PAST_HOURS}. Default 1.`,
  hours_future: "Leave empty to show every known price.",
};

const ms = (value) => (typeof value === "string" ? Date.parse(value) : NaN);

const escape = (value) =>
  String(value).replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
  );

const isMode = (mode) => Object.hasOwn(MODES, mode);

function parseValue(key, state) {
  if (key === "mode") {
    return isMode(state) ? state : undefined;
  }
  const value =
    typeof state === "number" || (typeof state === "string" && state.trim() !== "")
      ? Number(state)
      : NaN;
  return Number.isFinite(value) ? value || 0 : undefined;
}

function hoursOption(config, key, fallback, max) {
  const value = config[key];
  if (value === undefined || value === null || value === "") {
    return fallback;
  }
  if (value === "all") {
    return max;
  }
  const validType = typeof value === "number" || (typeof value === "string" && value.trim() !== "");
  const hours = validType ? Number(value) : NaN;
  if (!Number.isFinite(hours) || hours < 0 || hours > max) {
    const range = max === Infinity ? "0 or more" : `0 to ${max}`;
    throw new Error(`${key} must be a number of hours (${range}) or "all"`);
  }
  return hours;
}

function indexEntities(entities) {
  const index = {};
  for (const [id, entry] of Object.entries(entities || {})) {
    if (entry.platform === DOMAIN && entry.translation_key) {
      (index[entry.translation_key] ||= []).push(id);
    }
  }
  return index;
}

// Index of the last item whose `key` is at or before `t`, or -1.
function lastAtOrBefore(list, t, key) {
  let lo = 0;
  let hi = list.length - 1;
  let found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (list[mid][key] <= t) {
      found = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return found;
}

function valueAt(series, t) {
  const i = lastAtOrBefore(series, t, "t");
  return i < 0 ? undefined : series[i].v;
}

// The recorded mode that was active longest between start and end.
function dominantMode(series, start, end) {
  const totals = {};
  let best;
  for (let i = Math.max(lastAtOrBefore(series, start, "t"), 0); i < series.length && series[i].t < end; i++) {
    const mode = series[i].v;
    const span = Math.min(series[i + 1]?.t ?? end, end) - Math.max(series[i].t, start);
    if (mode === undefined || span <= 0) {
      continue;
    }
    totals[mode] = (totals[mode] || 0) + span;
    if (best === undefined || totals[mode] > totals[best]) {
      best = mode;
    }
  }
  return best;
}

function pushPoint(series, t, value) {
  const last = series[series.length - 1];
  if (!Number.isFinite(t) || (last && t < last.t)) {
    return;
  }
  if (last && t === last.t) {
    last.v = value;
  } else if (!last || last.v !== value) {
    series.push({ t, v: value });
  }
}

function niceStep(range, count) {
  const raw = range / count;
  const magnitude = 10 ** Math.floor(Math.log10(raw));
  const norm = raw / magnitude;
  return (norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 5 ? 5 : 10) * magnitude;
}

function mergeModes(slots) {
  const spans = [];
  for (const slot of slots) {
    const last = spans[spans.length - 1];
    if (last && last.mode === slot.mode && last.end === slot.start) {
      last.end = slot.end;
    } else {
      spans.push({ start: slot.start, end: slot.end, mode: slot.mode });
    }
  }
  return spans.filter((span) => span.mode);
}

const STYLE = `
  :host {
    --metis-buy-color: var(--primary-text-color);
    --metis-sell-color: var(--primary-color);
    --metis-import-color: #b04fd1;
    --metis-export-color: #2fb344;
    --metis-forbid-color: #ff9100;
    --metis-passthrough-color: #9e9e9e;
    --metis-band-opacity: 0.3;
    display: block;
  }
  [hidden] { display: none !important; }
  ha-card { padding: 12px 16px 12px; box-sizing: border-box; height: 100%; }
  .header { display: flex; justify-content: space-between; align-items: baseline; gap: 8px; flex-wrap: wrap; }
  .title { font-size: 1.15em; font-weight: 500; }
  .now { color: var(--secondary-text-color); font-size: 0.9em; }
  .now b { color: var(--primary-text-color); font-weight: 500; }
  .chart {
    position: relative; margin-top: 8px; touch-action: pan-y;
    user-select: none; -webkit-user-select: none; -webkit-touch-callout: none; -webkit-tap-highlight-color: transparent;
  }
  svg { display: block; width: 100%; height: auto; overflow: visible; }
  text { fill: var(--secondary-text-color); font-size: 11px; font-family: inherit; }
  .grid { stroke: var(--divider-color); stroke-width: 1; }
  .zero { stroke: var(--secondary-text-color); stroke-width: 1; opacity: 0.6; }
  .day { stroke: var(--secondary-text-color); stroke-width: 1; stroke-dasharray: 2 3; opacity: 0.6; }
  .nowline { stroke: var(--error-color, #db4437); stroke-width: 1.5; }
  .buy { fill: none; stroke: var(--metis-buy-color); stroke-width: 2; }
  .sell { fill: none; stroke: var(--metis-sell-color); stroke-width: 2; }
  .band { opacity: var(--metis-band-opacity); }
  .past { fill: var(--ha-card-background, var(--card-background-color, #fff)); opacity: 0.4; }
  .m-import { fill: var(--metis-import-color); background: var(--metis-import-color); }
  .m-export { fill: var(--metis-export-color); background: var(--metis-export-color); }
  .m-forbid { fill: var(--metis-forbid-color); background: var(--metis-forbid-color); }
  .m-passthrough { fill: var(--metis-passthrough-color); background: var(--metis-passthrough-color); }
  .hover {
    position: absolute; left: 0;
    background: var(--primary-text-color); opacity: 0.08; pointer-events: none; display: none; will-change: transform;
  }
  .tooltip {
    position: absolute; left: 0; top: 0; pointer-events: none; display: none; z-index: 1; will-change: transform;
    background: var(--card-background-color, #fff); color: var(--primary-text-color);
    border: 1px solid var(--divider-color); border-radius: 6px; padding: 6px 8px;
    font-size: 0.85em; line-height: 1.5; white-space: nowrap; box-shadow: var(--ha-card-box-shadow, 0 2px 6px rgba(0,0,0,.2));
  }
  .legend { display: flex; flex-wrap: wrap; gap: 4px 14px; margin-top: 6px; font-size: 0.85em; color: var(--secondary-text-color); }
  .legend span { display: inline-flex; align-items: center; gap: 5px; }
  .swatch { width: 10px; height: 10px; border-radius: 2px; display: inline-block; }
  .line { width: 14px; height: 0; border-top: 2px solid; display: inline-block; }
  .empty { color: var(--secondary-text-color); padding: 16px 0; }
`;

class MetisPriceCard extends HTMLElement {
  constructor() {
    super();
    this._index = {};
    this._ids = {};
    this._states = {};
    this._seen = {};
    this._html = {};
    this._tipIndex = -1;
    this._tick = this._tick.bind(this);
    this._onPointer = this._onPointer.bind(this);
    this._onLeave = this._onLeave.bind(this);
    this._onOutside = this._onOutside.bind(this);
  }

  setConfig(config) {
    if (!config || typeof config !== "object") {
      throw new Error("Invalid configuration");
    }
    const colors = config.colors ?? {};
    if (typeof colors !== "object" || colors === null || Array.isArray(colors)) {
      throw new Error("colors must be a map such as {import: '#b04fd1'}");
    }
    this._hours = {
      past: hoursOption(config, "hours_past", 1, MAX_PAST_HOURS),
      future: hoursOption(config, "hours_future", Infinity, Infinity),
    };
    this._config = { ...config };
    this._ensureDom();
    const card = this._dom.card;
    card.removeAttribute("style");
    for (const key of COLORS.filter((name) => colors[name])) {
      card.style.setProperty(`--metis-${key}-color`, String(colors[key]));
    }
    this._dom.title.textContent = config.title ?? "Electricity prices";
    this._ids = {};
    this._states = {};
    this._seen = {};
    if (this._hass) {
      this._sync(this._hass);
    }
    this._schedule();
  }

  set hass(hass) {
    this._hass = hass;
    if (this._config) {
      this._sync(hass);
    }
  }

  static getStubConfig() {
    return {};
  }

  static getConfigForm() {
    const hours = (max) => ({ number: { min: 0, max, step: 1, mode: "box", unit_of_measurement: "h" } });
    const sensor = { entity: { filter: { domain: "sensor" } } };
    return {
      schema: [
        { name: "title", selector: { text: {} } },
        {
          type: "grid",
          name: "",
          schema: [
            { name: "hours_past", selector: hours(MAX_PAST_HOURS) },
            { name: "hours_future", selector: hours(48) },
          ],
        },
        {
          type: "expandable",
          name: "",
          title: "Sensors",
          flatten: true,
          schema: Object.keys(SENSORS).map((key) => ({ name: `${key}_entity`, selector: sensor })),
        },
      ],
      assertConfig: (config) => {
        if (
          config.colors !== undefined &&
          (typeof config.colors !== "object" ||
            config.colors === null ||
            Array.isArray(config.colors) ||
            Object.keys(config.colors).length)
        ) {
          throw new Error("colors must be edited in YAML");
        }
        for (const [key, max] of [
          ["hours_past", MAX_PAST_HOURS],
          ["hours_future", 48],
        ]) {
          const value = config[key];
          if (value === undefined || value === null || value === "") {
            continue;
          }
          if (typeof value !== "number" || !Number.isInteger(value) || value < 0 || value > max) {
            throw new Error(`${key} must be a whole number (0 to ${max}) in the visual editor`);
          }
        }
      },
      computeLabel: (schema) => LABELS[schema.name] ?? schema.title,
      computeHelper: (schema) =>
        HELPERS[schema.name] ?? (schema.name?.endsWith("_entity") ? "Leave empty to find it automatically." : undefined),
    };
  }

  getCardSize() {
    return 5;
  }

  getGridOptions() {
    return { columns: 12, rows: 6, min_columns: 6, min_rows: 5 };
  }

  connectedCallback() {
    this._ensureDom();
    clearInterval(this._timer);
    this._resize?.disconnect();
    this._timer = setInterval(this._tick, MINUTE);
    this._resize = new ResizeObserver((entries) => {
      const width = Math.round(entries[entries.length - 1].contentRect.width);
      if (width && width !== this._width) {
        this._width = width;
        this._schedule();
      }
    });
    this._resize.observe(this._dom.chart);
    document.addEventListener("pointerdown", this._onOutside, { passive: true });
    document.addEventListener("visibilitychange", this._tick);
    // State changes may have been missed while the card was off screen.
    if (this._fetch && (!this._history || Date.now() - this._fetch.at > 5 * MINUTE)) {
      this._fetch.at = 0;
    }
    this._maybeFetch();
    this._schedule();
  }

  disconnectedCallback() {
    this._hide();
    clearInterval(this._timer);
    this._resize?.disconnect();
    document.removeEventListener("pointerdown", this._onOutside);
    document.removeEventListener("visibilitychange", this._tick);
    cancelAnimationFrame(this._renderFrame);
    cancelAnimationFrame(this._pointerFrame);
    this._renderFrame = this._pointerFrame = 0;
  }

  _ensureDom() {
    if (this._dom) {
      return;
    }
    const root = this.shadowRoot || this.attachShadow({ mode: "open" });
    root.innerHTML = `<style>${STYLE}</style><ha-card>
      <div class="header"><div class="title"></div><div class="now"></div></div>
      <div class="empty" hidden></div>
      <div class="chart" hidden><svg></svg><div class="hover"></div><div class="tooltip"></div></div>
      <div class="legend" hidden></div>
    </ha-card>`;
    const get = (selector) => root.querySelector(selector);
    this._dom = {
      card: get("ha-card"),
      title: get(".title"),
      now: get(".now"),
      empty: get(".empty"),
      chart: get(".chart"),
      svg: get("svg"),
      hover: get(".hover"),
      tooltip: get(".tooltip"),
      legend: get(".legend"),
    };
    const chart = this._dom.chart;
    chart.addEventListener("pointerdown", this._onPointer);
    chart.addEventListener("pointermove", this._onPointer);
    chart.addEventListener("pointerleave", this._onLeave);
    chart.addEventListener("pointercancel", this._onLeave);
  }

  _sync(hass) {
    if (hass.entities !== this._entitiesRef) {
      this._entitiesRef = hass.entities;
      this._index = indexEntities(hass.entities);
    }
    const tz = hass.config?.time_zone;
    let changed = false;
    let formatChanged = false;
    if (hass.locale !== this._localeRef || tz !== this._tzRef) {
      this._localeRef = hass.locale;
      this._tzRef = tz;
      formatChanged = true;
    }
    for (const [key, translationKey, configKey, fallback] of SENSOR_ENTRIES) {
      const id = this._config[configKey] || this._find(hass, translationKey, fallback);
      const state = id ? hass.states[id] : undefined;
      if (state !== this._states[key] || id !== this._ids[key]) {
        this._ids[key] = id;
        this._states[key] = state;
        changed = true;
      }
    }
    if (changed) {
      const historyKey = this._historyKey();
      if (!historyKey || (this._fetch && this._fetch.key !== historyKey)) {
        this._history = this._fetch = undefined;
      }
      this._appendLive();
      this._maybeFetch();
      this._schedule();
    } else if (formatChanged) {
      this._schedule();
    }
  }

  _historyKey() {
    if (!this._hours?.past || !this._ids) {
      return undefined;
    }
    const ids = HISTORY.map((key) => this._ids[key]);
    return ids.some(Boolean) ? `${ids.join("|")}|${this._hours.past}` : undefined;
  }

  _find(hass, translationKey, fallback) {
    const id = (this._index[translationKey] || []).find((candidate) => hass.states[candidate]);
    if (id) {
      return id;
    }
    return hass.states[fallback] ? fallback : undefined;
  }

  // Keep the loaded history current from live state changes instead of loading it again.
  _appendLive() {
    if (!this._history) {
      return;
    }
    for (const key of HISTORY) {
      const state = this._states[key];
      if (state && state !== this._seen[key]) {
        this._seen[key] = state;
        pushPoint(this._history[key], ms(state.last_changed), parseValue(key, state.state));
      }
    }
  }

  _maybeFetch() {
    const hass = this._hass;
    if (!hass?.callWS || !this.isConnected || !this._ids || !this._hours) {
      return;
    }
    const key = this._historyKey();
    if (!key) {
      this._history = this._fetch = undefined;
      return;
    }
    const ids = HISTORY.map((name) => this._ids[name]);
    const now = Date.now();
    if (this._fetch?.key === key && now - this._fetch.at < HISTORY_MAX_AGE) {
      return;
    }
    if (this._fetch?.key !== key) {
      this._history = undefined;
    }
    const fetch = { key, at: now };
    this._fetch = fetch;
    const loaded = (result) => {
      if (this._fetch !== fetch) {
        return;
      }
      if (!this.isConnected) {
        this._fetch = undefined;
        return;
      }
      const history = {};
      HISTORY.forEach((name, i) => {
        history[name] = [];
        for (const row of (ids[i] && result?.[ids[i]]) || []) {
          pushPoint(history[name], (row.lc ?? row.lu) * 1000, parseValue(name, row.s));
        }
      });
      this._history = history;
      this._seen = {};
      this._appendLive();
      this._schedule();
    };
    hass
      .callWS({
        type: "history/history_during_period",
        start_time: new Date(now - (this._hours.past + 1) * HOUR).toISOString(),
        entity_ids: ids.filter(Boolean),
        minimal_response: true,
        no_attributes: true,
      })
      // Without history (no recorder or no access) the card still works; retry sooner on error.
      .then(loaded, () => {
        if (this._fetch === fetch) {
          this._fetch.at = now - HISTORY_MAX_AGE + 5 * MINUTE;
        }
        if (!this._history) {
          loaded({});
        }
      });
  }

  _tick() {
    if (!document.hidden) {
      this._maybeFetch();
      this._schedule();
    }
  }

  _schedule() {
    if (!this._renderFrame) {
      this._renderFrame = requestAnimationFrame(() => {
        this._renderFrame = 0;
        this._render();
      });
    }
  }

  _slots(now) {
    const from = now - this._hours.past * HOUR;
    const to = now + this._hours.future * HOUR;
    const raw = this._states.price?.attributes?.prices;
    const rows = [];
    for (const row of Array.isArray(raw) ? raw : []) {
      if (row && typeof row === "object" && Number.isFinite(row.b) && Number.isFinite(row.s)) {
        const start = ms(row.t);
        if (Number.isFinite(start)) {
          rows.push({ start, buy: row.b || 0, sell: row.s || 0 });
        }
      }
    }
    const slots = [];
    const history = this._history;
    const feedStart = rows.length ? rows[0].start : Infinity;
    let interval = Infinity;
    for (let i = 1; i < rows.length; i++) {
      const diff = rows[i].start - rows[i - 1].start;
      if (diff > 0 && diff < interval) {
        interval = diff;
      }
    }
    interval = interval <= HOUR ? interval : INTERVAL;
    if (history && from < feedStart) {
      // Before the price list starts, prices come from the recorded price sensors.
      const until = Math.min(feedStart, now);
      for (let start = Math.floor(from / interval) * interval; start < until; start += interval) {
        const end = Math.min(start + interval, until);
        const middle = (start + end) / 2;
        const buy = valueAt(history.buy, middle);
        const sell = valueAt(history.sell, middle);
        if (buy !== undefined && sell !== undefined) {
          slots.push({ start, end, buy, sell });
        }
      }
    }
    for (let i = 0; i < rows.length; i++) {
      const { start, buy, sell } = rows[i];
      if (start >= to && start > now) {
        break;
      }
      const next = rows[i + 1]?.start;
      const previous = i ? start - rows[i - 1].start : interval;
      const step = previous > 0 && previous <= HOUR ? previous : interval;
      const end = next !== undefined && next > start && next - start <= HOUR ? next : start + step;
      if (end > start && end > from) {
        slots.push({ start, end, buy, sell });
      }
    }
    const plan = [];
    const rawPlan = this._states.plan?.attributes?.plan;
    for (const step of Array.isArray(rawPlan) ? rawPlan : []) {
      if (step && typeof step === "object") {
        const start = ms(step.start);
        const end = ms(step.end);
        if (Number.isFinite(start) && Number.isFinite(end)) {
          plan.push({ start, end, mode: step.strategy });
        }
      }
    }
    let p = 0;
    for (const slot of slots) {
      let mode;
      if (slot.end > now) {
        while (p < plan.length && plan[p].end <= slot.start) {
          p++;
        }
        mode = plan[p] && plan[p].start < slot.end ? plan[p].mode : undefined;
      } else if (history) {
        mode = dominantMode(history.mode, slot.start, slot.end);
      }
      slot.mode = isMode(mode) ? mode : undefined;
    }
    return slots;
  }

  _formatters() {
    const hass = this._hass;
    const language = hass?.locale?.language || hass?.language || undefined;
    const timeZone =
      hass?.locale?.time_zone === "local" ? undefined : hass?.config?.time_zone || undefined;
    const hour12 = hass?.locale?.time_format === "12" ? true : hass?.locale?.time_format === "24" ? false : undefined;
    const key = `${language}|${timeZone}|${hour12}`;
    if (this._fmtKey !== key) {
      this._fmtKey = key;
      this._fmt = {
        time: new Intl.DateTimeFormat(language, { hour: "2-digit", minute: "2-digit", hour12, timeZone }),
        day: new Intl.DateTimeFormat(language, { weekday: "short", timeZone }),
        hour: new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone }),
        price: new Intl.NumberFormat(language, { minimumFractionDigits: 3, maximumFractionDigits: 3 }),
        axis: new Map(),
        language,
      };
    }
    return this._fmt;
  }

  _setHtml(name, element, html) {
    if (this._html[name] !== html) {
      this._html[name] = html;
      element.innerHTML = html;
    }
  }

  _render() {
    if (!this._config || !this._dom) {
      return;
    }
    const dom = this._dom;
    const now = Date.now();
    const slots = this._hass ? this._slots(now) : [];
    if (!slots.length || slots[slots.length - 1].end <= slots[0].start) {
      this._view = undefined;
      this._hide();
      dom.chart.hidden = dom.legend.hidden = true;
      dom.empty.hidden = false;
      dom.empty.textContent = this._states?.price ? "Waiting for prices." : "Metis Planner price sensor not found.";
      this._setHtml("now", dom.now, "");
      return;
    }
    dom.empty.hidden = true;
    dom.chart.hidden = dom.legend.hidden = false;
    const fmt = this._formatters();
    const width = Math.max(this._width || dom.chart.clientWidth || 468, 228);
    const { height, left, right, top, bottom, strip } = SIZE;
    const plotW = width - left - right;
    const plotBottom = height - bottom;
    const t0 = slots[0].start;
    const t1 = slots[slots.length - 1].end;
    const x = (t) => left + ((t - t0) / (t1 - t0)) * plotW;

    let minValue = 0;
    let maxValue = 0;
    for (const slot of slots) {
      minValue = Math.min(minValue, slot.buy, slot.sell);
      maxValue = Math.max(maxValue, slot.buy, slot.sell);
    }
    const step = niceStep(maxValue - minValue || 0.1, 4);
    const lo = Math.floor(minValue / step) * step;
    let hi = Math.ceil(maxValue / step) * step;
    if (hi === lo) {
      hi += step;
    }
    const y = (v) => top + ((hi - v) / (hi - lo)) * (plotBottom - strip - 2 - top);
    const decimals = Math.max(0, -Math.floor(Math.log10(step)));
    let axisFmt = fmt.axis.get(decimals);
    if (!axisFmt) {
      axisFmt = new Intl.NumberFormat(fmt.language, {
        minimumFractionDigits: decimals,
        maximumFractionDigits: decimals,
      });
      fmt.axis.set(decimals, axisFmt);
    }

    const parts = [];
    for (const span of mergeModes(slots)) {
      const x0 = x(span.start).toFixed(1);
      const w = (x(span.end) - x(span.start)).toFixed(1);
      if (span.mode !== "passthrough") {
        parts.push(`<rect class="band m-${span.mode}" x="${x0}" y="${top}" width="${w}" height="${plotBottom - strip - top}"/>`);
      }
      parts.push(`<rect class="m-${span.mode}" x="${x0}" y="${plotBottom - strip}" width="${w}" height="${strip}"/>`);
    }
    for (let v = lo; v <= hi + step / 2; v += step) {
      const yy = y(v).toFixed(1);
      const zero = Math.abs(v) < step / 1000;
      parts.push(`<line class="${zero ? "zero" : "grid"}" x1="${left}" x2="${width - right}" y1="${yy}" y2="${yy}"/>`);
      parts.push(`<text x="${left - 6}" y="${yy}" text-anchor="end" dominant-baseline="middle">${zero ? "0" : escape(axisFmt.format(v))}</text>`);
    }
    const spanHours = (t1 - t0) / HOUR;
    const every = [1, 2, 3, 4, 6, 12, 24].find((h) => spanHours / h <= plotW / 55) || 24;
    const firstTick = Math.ceil(t0 / INTERVAL) * INTERVAL;
    const [, firstMinute] = fmt.hour.format(firstTick).split(":").map(Number);
    const firstHour = firstTick + ((60 - firstMinute) % 60) * MINUTE;
    let firstLabel = true;
    let lastKey;
    let lastTickX = -Infinity;
    let lastDayX = -Infinity;
    for (let t = firstHour; t <= t1; ) {
      const [hour, minute] = fmt.hour.format(t).split(":").map(Number);
      if (minute !== 0) {
        t += ((60 - minute) % 60) * MINUTE;
        continue;
      }
      if (hour % every !== 0) {
        t += HOUR;
        continue;
      }
      const day = fmt.day.format(t);
      const key = `${day}|${hour}`;
      if (key === lastKey) {
        t += HOUR;
        continue;
      }
      lastKey = key;
      const pos = x(t);
      const xx = pos.toFixed(1);
      if (hour === 0) {
        parts.push(`<line class="day" x1="${xx}" x2="${xx}" y1="${top}" y2="${plotBottom}"/>`);
      }
      if (pos - lastTickX < 36) {
        t += HOUR;
        continue;
      }
      lastTickX = pos;
      parts.push(`<text x="${xx}" y="${plotBottom + 13}" text-anchor="middle">${String(hour).padStart(2, "0")}</text>`);
      if ((hour === 0 || firstLabel) && pos - lastDayX >= 42) {
        parts.push(`<text x="${xx}" y="${plotBottom + 27}" text-anchor="middle">${escape(day)}</text>`);
        lastDayX = pos;
        firstLabel = false;
      }
      t += HOUR;
    }
    const path = (key) => {
      let d = "";
      let previousEnd;
      for (const slot of slots) {
        const yy = y(slot[key]).toFixed(1);
        d += slot.start === previousEnd ? `V${yy}` : `M${x(slot.start).toFixed(1)} ${yy}`;
        d += `H${x(slot.end).toFixed(1)}`;
        previousEnd = slot.end;
      }
      return d;
    };
    parts.push(`<path class="sell" d="${path("sell")}"/>`);
    parts.push(`<path class="buy" d="${path("buy")}"/>`);
    if (now > t0) {
      parts.push(`<rect class="past" x="${left}" y="${top}" width="${(x(Math.min(now, t1)) - left).toFixed(1)}" height="${plotBottom - top}"/>`);
    }
    if (now >= t0 && now <= t1) {
      const xx = x(now).toFixed(1);
      parts.push(`<line class="nowline" x1="${xx}" x2="${xx}" y1="${top}" y2="${plotBottom}"/>`);
    }
    const svg = parts.join("");
    if (this._html.svg !== svg || this._svgWidth !== width) {
      this._html.svg = svg;
      this._svgWidth = width;
      dom.svg.setAttribute("width", width);
      dom.svg.setAttribute("height", height);
      dom.svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
      dom.svg.innerHTML = svg;
    }

    const index = lastAtOrBefore(slots, now, "start");
    const current = index >= 0 && now < slots[index].end ? slots[index] : undefined;
    const unit = "EUR/kWh";
    this._setHtml(
      "now",
      dom.now,
      current
        ? `Buy <b>${fmt.price.format(current.buy)}</b> &middot; Sell <b>${fmt.price.format(current.sell)}</b> ${unit}${
            current.mode ? ` &middot; ${MODES[current.mode]}` : ""
          }`
        : "",
    );
    const modes = new Set(slots.map((slot) => slot.mode));
    this._setHtml(
      "legend",
      dom.legend,
      [
        `<span><i class="line" style="border-color: var(--metis-buy-color)"></i>Buy</span>`,
        `<span><i class="line" style="border-color: var(--metis-sell-color)"></i>Sell</span>`,
        ...Object.keys(MODES)
          .filter((mode) => modes.has(mode))
          .map((mode) => `<span><i class="swatch m-${mode}"></i>${MODES[mode]}</span>`),
      ].join(""),
    );

    this._view = { slots, t0, t1, left, plotW, width, now, x, fmt, unit };
    this._tipIndex = -1;
    if (this._tipVisible) {
      this._showAt(this._pointerX);
    }
  }

  _onPointer(event) {
    if (event.type === "pointerdown" && event.pointerType !== "mouse") {
      // Keep following a finger that slides past the chart edge.
      try {
        event.currentTarget.setPointerCapture(event.pointerId);
      } catch {
        // The pointer was already released.
      }
    }
    this._pointerX = event.clientX;
    this._tipVisible = true;
    if (!this._pointerFrame) {
      this._pointerFrame = requestAnimationFrame(() => {
        this._pointerFrame = 0;
        if (this._tipVisible) {
          this._showAt(this._pointerX);
        }
      });
    }
  }

  // A touch tooltip stays after lifting the finger; a vertical swipe (cancel) or a tap elsewhere hides it.
  _onLeave(event) {
    if (event.type === "pointercancel" || event.pointerType === "mouse") {
      this._hide();
    }
  }

  _onOutside(event) {
    if (this._tipVisible && !event.composedPath().includes(this._dom?.chart)) {
      this._hide();
    }
  }

  _hide() {
    this._tipVisible = false;
    this._tipIndex = -1;
    if (this._dom) {
      this._dom.tooltip.style.display = "none";
      this._dom.hover.style.display = "none";
    }
  }

  _showAt(clientX) {
    const view = this._view;
    const dom = this._dom;
    if (!view || clientX === undefined) {
      return;
    }
    const box = dom.svg.getBoundingClientRect();
    if (!box.width) {
      return;
    }
    const scale = box.width / view.width;
    const px = Math.min(Math.max((clientX - box.left) / scale, view.left), view.left + view.plotW);
    const t = view.t0 + ((px - view.left) / view.plotW) * (view.t1 - view.t0);
    const index = Math.max(0, lastAtOrBefore(view.slots, t, "start"));
    const slot = view.slots[index];
    if (t > slot.end || (t === slot.end && index < view.slots.length - 1)) {
      this._tipIndex = -1;
      dom.tooltip.style.display = "none";
      dom.hover.style.display = "none";
      return;
    }
    if (index !== this._tipIndex) {
      this._tipIndex = index;
      const { fmt, unit } = view;
      const mode = slot.mode
        ? `<i class="swatch m-${slot.mode}"></i> ${MODES[slot.mode]}`
        : slot.end <= view.now
          ? "No mode recorded"
          : "No plan";
      dom.tooltip.innerHTML = `<b>${escape(fmt.day.format(slot.start))} ${escape(fmt.time.format(slot.start))}&ndash;${escape(fmt.time.format(slot.end))}</b><br>
        Buy ${fmt.price.format(slot.buy)} ${unit}<br>
        Sell ${fmt.price.format(slot.sell)} ${unit}<br>
        ${mode}`;
      const x0 = view.x(slot.start);
      dom.hover.style.top = `${(SIZE.top * scale).toFixed(1)}px`;
      dom.hover.style.height = `${((SIZE.height - SIZE.bottom - SIZE.top) * scale).toFixed(1)}px`;
      dom.hover.style.width = `${Math.max(1, (view.x(slot.end) - x0) * scale).toFixed(1)}px`;
      dom.hover.style.transform = `translateX(${(x0 * scale).toFixed(1)}px)`;
      dom.hover.style.display = "block";
      dom.tooltip.style.display = "block";
      this._tipWidth = dom.tooltip.offsetWidth;
    }
    const cx = px * scale;
    let tipX = cx + 12;
    if (tipX + this._tipWidth > box.width) {
      tipX = Math.max(cx - this._tipWidth - 12, 0);
    }
    dom.tooltip.style.transform = `translateX(${tipX.toFixed(1)}px)`;
  }
}

if (!customElements.get(CARD)) {
  customElements.define(CARD, MetisPriceCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: CARD,
    name: "Metis Planner prices",
    description: "Buy and sell prices, colored by the planned and recorded battery mode.",
    preview: true,
    documentationURL: "https://github.com/Sopsy/ha-metis-planner#price-card",
  });
}
