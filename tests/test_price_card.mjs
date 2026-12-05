import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const CARD_PATH = fileURLToPath(
  new URL(
    "../custom_components/metis_planner/frontend/metis-price-card.js",
    import.meta.url,
  ),
);
const SOURCE = readFileSync(CARD_PATH, "utf8");

function makeElement() {
  const styleProps = new Map();
  return {
    hidden: false,
    textContent: "",
    innerHTML: "",
    clientWidth: 468,
    offsetWidth: 120,
    attributes: new Map(),
    listeners: new Map(),
    style: {
      display: "",
      top: "",
      height: "",
      width: "",
      transform: "",
      setProperty(name, value) {
        styleProps.set(name, value);
      },
      getPropertyValue(name) {
        return styleProps.get(name) ?? "";
      },
      _props: styleProps,
    },
    setAttribute(name, value) {
      this.attributes.set(name, String(value));
    },
    removeAttribute(name) {
      this.attributes.delete(name);
      if (name === "style") {
        styleProps.clear();
      }
    },
    addEventListener(type, fn) {
      this.listeners.set(type, fn);
    },
    removeEventListener(type) {
      this.listeners.delete(type);
    },
    getBoundingClientRect() {
      return { left: 0, width: 468 };
    },
  };
}

function loadCard(initialNow = Date.parse("2026-12-07T10:00:00Z")) {
  let now = initialNow;
  let nextTimerId = 1;
  let nextFrameId = 1;
  const activeTimers = new Set();
  const activeObservers = new Set();
  const pendingFrames = new Map();
  const registered = new Map();

  class FakeHTMLElement {
    constructor() {
      this.isConnected = false;
      this.shadowRoot = null;
    }

    attachShadow() {
      const elements = {
        "ha-card": makeElement(),
        ".title": makeElement(),
        ".now": makeElement(),
        ".empty": makeElement(),
        ".chart": makeElement(),
        svg: makeElement(),
        ".hover": makeElement(),
        ".tooltip": makeElement(),
        ".legend": makeElement(),
      };
      this.shadowRoot = {
        innerHTML: "",
        querySelector(selector) {
          return elements[selector] ?? null;
        },
        _elements: elements,
      };
      return this.shadowRoot;
    }
  }

  class FakeResizeObserver {
    constructor(cb) {
      this.cb = cb;
    }

    observe() {
      activeObservers.add(this);
    }

    disconnect() {
      activeObservers.delete(this);
    }
  }

  const sandbox = {
    HTMLElement: FakeHTMLElement,
    ResizeObserver: FakeResizeObserver,
    window: {},
    document: {
      hidden: false,
      addEventListener() {},
      removeEventListener() {},
    },
    customElements: {
      get(name) {
        return registered.get(name);
      },
      define(name, cls) {
        registered.set(name, cls);
      },
    },
    setInterval() {
      const id = nextTimerId++;
      activeTimers.add(id);
      return id;
    },
    clearInterval(id) {
      activeTimers.delete(id);
    },
    requestAnimationFrame(cb) {
      const id = nextFrameId++;
      pendingFrames.set(id, cb);
      return id;
    },
    cancelAnimationFrame(id) {
      pendingFrames.delete(id);
    },
    __now: () => now,
  };

  const context = vm.createContext(sandbox);
  vm.runInContext("Date.now = () => globalThis.__now();", context);
  const exports = vm.runInContext(
    `${SOURCE}\n;({ MetisPriceCard, parseValue, hoursOption, dominantMode, lastAtOrBefore, pushPoint, mergeModes, niceStep, indexEntities })`,
    context,
    { filename: CARD_PATH },
  );

  return {
    ...exports,
    registered,
    window: sandbox.window,
    activeTimers,
    activeObservers,
    setNow(ms) {
      now = ms;
    },
    flushFrames() {
      const frames = [...pendingFrames.entries()];
      pendingFrames.clear();
      for (const [, cb] of frames) {
        cb();
      }
    },
  };
}

test("pure helpers parse values, validate hours, and pick dominant modes", () => {
  const { parseValue, hoursOption, dominantMode, lastAtOrBefore, pushPoint, mergeModes } =
    loadCard();

  assert.equal(parseValue("mode", "import"), "import");
  assert.equal(parseValue("mode", "toString"), undefined);
  assert.equal(parseValue("buy", "-0.0"), 0);
  assert.equal(parseValue("buy", "0.25"), 0.25);
  assert.equal(parseValue("buy", " "), undefined);
  assert.equal(parseValue("buy", "unavailable"), undefined);

  assert.equal(hoursOption({}, "hours_past", 1, 168), 1);
  assert.equal(hoursOption({ hours_past: "all" }, "hours_past", 1, 168), 168);
  assert.equal(hoursOption({ hours_past: "6" }, "hours_past", 1, 168), 6);
  assert.throws(() => hoursOption({ hours_past: -1 }, "hours_past", 1, 168));
  assert.throws(() => hoursOption({ hours_past: 200 }, "hours_past", 1, 168));
  assert.throws(() => hoursOption({ hours_past: " " }, "hours_past", 1, 168));

  const series = [];
  pushPoint(series, 0, "import");
  pushPoint(series, 5, "export");
  pushPoint(series, 5, "forbid"); // Same timestamp overwrites.
  pushPoint(series, 2, "import"); // Out-of-order ignored.
  assert.deepEqual(structuredClone(series), [
    { t: 0, v: "import" },
    { t: 5, v: "forbid" },
  ]);
  assert.equal(lastAtOrBefore(series, 4, "t"), 0);
  assert.equal(lastAtOrBefore(series, 5, "t"), 1);
  assert.equal(dominantMode(series, 0, 15), "forbid");
  assert.equal(dominantMode(series, 0, 8), "import");

  assert.deepEqual(
    structuredClone(
      mergeModes([
        { start: 0, end: 1, mode: "import" },
        { start: 1, end: 2, mode: "import" },
        { start: 2, end: 3, mode: undefined },
        { start: 3, end: 4, mode: "export" },
      ]),
    ),
    [
      { start: 0, end: 2, mode: "import" },
      { start: 3, end: 4, mode: "export" },
    ],
  );
});

test("registration, config form validation, and idempotent connectedCallback", () => {
  const { MetisPriceCard, registered, window, activeTimers, activeObservers } = loadCard();

  assert.equal(registered.get("metis-price-card"), MetisPriceCard);
  assert.equal(window.customCards.length, 1);
  assert.equal(window.customCards[0].type, "metis-price-card");

  const form = MetisPriceCard.getConfigForm();
  assert.doesNotThrow(() => form.assertConfig({ hours_past: 4, hours_future: 24 }));
  assert.throws(() => form.assertConfig({ colors: { import: "#fff" } }));
  assert.throws(() => form.assertConfig({ hours_past: 1.5 }));
  assert.throws(() => form.assertConfig({ hours_future: 49 }));

  const card = new MetisPriceCard();
  card.setConfig({ colors: { import: "#123456" } });
  card.isConnected = true;
  card.connectedCallback();
  card.connectedCallback();
  assert.equal(activeTimers.size, 1);
  assert.equal(activeObservers.size, 1);
  card.disconnectedCallback();
  assert.equal(activeTimers.size, 0);
  assert.equal(activeObservers.size, 0);
});

test("_slots caps empty-feed history at now with recorded modes and infers gapped intervals", () => {
  const now = Date.parse("2026-12-07T10:07:00Z");
  const { MetisPriceCard } = loadCard(now);
  const card = new MetisPriceCard();
  card.setConfig({ hours_past: 1 });
  card._history = {
    buy: [{ t: now - 2 * 3600000, v: 0.15 }],
    sell: [{ t: now - 2 * 3600000, v: 0.05 }],
    mode: [{ t: now - 2 * 3600000, v: "import" }],
  };

  // Empty price feed: historical slots stop at `now`, never extend past it, and keep mode.
  card._states = { price: { attributes: { prices: [] } } };
  const emptyFeedSlots = card._slots(now);
  assert.ok(emptyFeedSlots.length > 0);
  assert.equal(emptyFeedSlots[emptyFeedSlots.length - 1].end, now);
  for (const slot of emptyFeedSlots) {
    assert.ok(slot.end <= now);
    assert.equal(slot.mode, "import");
  }

  // Gapped first two price rows (2 hours apart) followed by 15-min rows still infer 15 min.
  const base = Date.parse("2026-12-07T10:00:00Z");
  card._states = {
    price: {
      attributes: {
        prices: [
          { t: new Date(base).toISOString(), b: 0.1, s: 0.05 },
          { t: new Date(base + 2 * 3600000).toISOString(), b: 0.2, s: 0.1 },
          { t: new Date(base + 2 * 3600000 + 15 * 60000).toISOString(), b: 0.3, s: 0.15 },
        ],
      },
    },
  };
  const gappedSlots = card._slots(now);
  const feedSlots = gappedSlots.filter((s) => s.start >= base);
  assert.equal(feedSlots[0].end - feedSlots[0].start, 15 * 60000);
  assert.equal(feedSlots[1].end - feedSlots[1].start, 15 * 60000);
  assert.equal(feedSlots[2].end - feedSlots[2].start, 15 * 60000);
});

test("_render realigns x-axis ticks across 30-minute DST transitions", () => {
  // Australia/Lord_Howe springs forward +30 min at 02:00 local (2026-10-03T15:30:00Z).
  const start = Date.parse("2026-10-03T13:30:00Z"); // 00:00 local Oct 4
  const now = start;
  const { MetisPriceCard, flushFrames } = loadCard(now);
  const card = new MetisPriceCard();
  card.setConfig({ hours_past: 0 });
  const prices = [];
  for (let i = 0; i < 22; i++) {
    prices.push({
      t: new Date(start + i * 15 * 60000).toISOString(),
      b: 0.2,
      s: 0.1,
    });
  }
  card.hass = {
    config: { time_zone: "Australia/Lord_Howe" },
    locale: { language: "en" },
    entities: {},
    states: {
      "sensor.metis_planner_price_feed_updated": {
        state: new Date(now).toISOString(),
        attributes: { prices },
      },
    },
  };
  flushFrames();
  const svg = card.shadowRoot._elements.svg.innerHTML;
  const labels = [...svg.matchAll(/<text[^>]*>(\d\d)<\/text>/g)].map((m) => m[1]);
  assert.deepEqual(labels, ["00", "01", "03", "04", "05", "06"]);
});

test("setConfig clears stale history and in-flight fetch when entities change while disconnected", async () => {
  const now = Date.parse("2026-12-07T10:00:00Z");
  const { MetisPriceCard } = loadCard(now);
  const card = new MetisPriceCard();
  card.setConfig({ hours_past: 1, mode_entity: "sensor.mode_a" });
  card.isConnected = true;
  card.connectedCallback();

  let resolveFirst;
  const calls = [];
  const makeHass = (states) => ({
    config: { time_zone: "UTC" },
    locale: { language: "en" },
    entities: {},
    states,
    callWS(msg) {
      calls.push(msg);
      return new Promise((resolve) => {
        resolveFirst = resolve;
      });
    },
  });

  const statesA = {
    "sensor.mode_a": { state: "forbid", last_changed: "2026-12-07T09:30:00Z" },
    "sensor.mode_b": { state: "export", last_changed: "2026-12-07T09:45:00Z" },
  };
  card.hass = makeHass(statesA);
  assert.equal(calls.length, 1);
  resolveFirst({
    "sensor.mode_a": [{ lc: Date.parse("2026-12-07T09:00:00Z") / 1000, s: "import" }],
  });
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(card._history?.mode?.length, 2);

  // Disconnect and switch mode_entity: old history must be dropped before _appendLive runs.
  card.isConnected = false;
  card.disconnectedCallback();
  card.setConfig({ hours_past: 1, mode_entity: "sensor.mode_b" });
  assert.equal(card._history, undefined);
  assert.equal(card._fetch, undefined);

  // Reconnecting fetches the new entity cleanly, and switching again drops an in-flight response.
  card.isConnected = true;
  card.connectedCallback();
  assert.equal(calls.length, 2);
  assert.deepEqual(structuredClone(calls[1].entity_ids), ["sensor.mode_b"]);
  const resolveStale = resolveFirst;
  card.isConnected = false;
  card.disconnectedCallback();
  card.setConfig({ hours_past: 1, mode_entity: "sensor.mode_a" });
  resolveStale({
    "sensor.mode_b": [{ lc: Date.parse("2026-12-07T09:00:00Z") / 1000, s: "export" }],
  });
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(card._history, undefined);
});
