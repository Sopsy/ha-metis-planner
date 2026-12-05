"""Check daily and monthly savings against known meter and price records."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util

from custom_components.metis_planner.const import QUARTER
from custom_components.metis_planner.forecast import PricedInterval
from custom_components.metis_planner.savings import SavingsTracker
from custom_components.metis_planner.storage import entry_store
from tests.common import ENTRY_ID, async_write_stores, config_entry

START = datetime(2026, 12, 1, 12, 30, tzinfo=UTC)
IMPORT = "sensor.grid_import"
EXPORT = "sensor.grid_export"


def make_entry(import_meter: str = IMPORT, *, invert_load: bool = False) -> ConfigEntry:
    return config_entry(
        {
            "grid_import_energy": import_meter,
            "grid_export_energy": EXPORT,
            "load": "sensor.house_power",
            "invert_load": invert_load,
            "area": "EE",
        },
        entry_id=ENTRY_ID,
    )


@pytest.mark.asyncio
async def test_savings_settle_quarters_and_reset_at_local_day_and_month_boundaries(
    make_hass: Callable[[], HomeAssistant],
) -> None:
    hass = make_hass()
    await hass.config.async_set_time_zone("Europe/Tallinn")
    zone = dt_util.get_default_time_zone()
    # A stale cumulative reading from hours before startup must use its own last_reported
    # timestamp rather than bridging a multi-hour offline gap into the first quarter.
    stale_at = START - timedelta(hours=2)
    for entity, value in ((IMPORT, 50), (EXPORT, 150)):
        hass.states.async_set(
            entity,
            str(value),
            {"unit_of_measurement": "kWh"},
            timestamp=stale_at.timestamp(),
        )
    entry = make_entry()
    tracker = SavingsTracker(hass, entry)
    await tracker.async_load()

    def record(at, imported, exported):
        for entity, value in ((IMPORT, imported), (EXPORT, exported)):
            hass.states.async_set(
                entity,
                str(value),
                {"unit_of_measurement": "kWh"},
                timestamp=at.timestamp(),
            )

    end = START + QUARTER
    prices = (
        PricedInterval(START, end, 0.2, 0.3, 0.4, 0.1),
        PricedInterval(end, end + QUARTER, -0.2, -0.1, -0.1, -0.3),
    )
    record(START, 100, 200)
    samples = [(at.timestamp(), 2.0, True, None) for at in (START, end)]
    # The first update in this quarter can run before its final meter report.
    await hass.async_block_till_done()
    tracker.async_update(end, samples, prices)
    assert tracker.daily.total == 0.0
    assert tracker.daily.covered_hours == 0.0
    assert tracker.monthly.total == 0.0
    assert tracker.monthly.covered_hours == 0.0

    record(end, 100.25, 200.5)
    record(end + QUARTER, 100.25, 201)
    await hass.async_block_till_done()
    # Late reports must settle without advancing the clock or counting future data.
    tracker.async_update(end, samples, prices)
    assert tracker.daily.total == pytest.approx(0.15)
    assert tracker.daily.covered_hours == 0.25
    assert tracker.daily.period_start == datetime(2026, 12, 1, tzinfo=zone)
    daily = tracker.daily
    tracker.async_update(end, samples, prices)
    assert tracker.daily is daily

    # Missing meter readings immediately mark savings unknown until the meter recovers.
    hass.states.async_set(IMPORT, STATE_UNAVAILABLE)
    await hass.async_block_till_done()
    assert tracker.daily.total is None
    assert tracker.monthly.total is None
    hass.states.async_set(
        IMPORT,
        "100.25",
        {"unit_of_measurement": "kWh"},
        timestamp=(end + QUARTER).timestamp(),
    )
    await hass.async_block_till_done()
    assert tracker.daily.total == pytest.approx(0.15)

    # Previously known prices can settle quarters if refresh fails.
    tracker.async_update(end + QUARTER, samples, ())
    assert tracker.daily.total == pytest.approx(-0.05)
    assert tracker.daily.covered_hours == 0.5
    assert tracker.monthly == tracker.daily
    # Neither unpriced readings nor the same readings twice count.
    record(end + 2 * QUARTER, 101, 201)
    await hass.async_block_till_done()
    assert (end + QUARTER).timestamp() in tracker._pending["grid_import_energy"]
    assert (end + QUARTER).timestamp() in tracker._pending["grid_export_energy"]
    samples.append(((end + QUARTER).timestamp(), 2.0, True, None))
    tracker.async_update(end + 2 * QUARTER, samples, ())
    assert tracker.daily.total == pytest.approx(-0.05)
    assert tracker.daily.covered_hours == 0.5

    # Local midnight in Tallinn is 22:00 UTC, not 00:00 UTC.
    before_midnight = datetime(2026, 12, 1, 21, 45, tzinfo=UTC)
    local_midnight = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)
    record(before_midnight, 101, 201)
    await hass.async_block_till_done()
    tracker.async_update(
        before_midnight,
        samples,
        (PricedInterval(before_midnight, local_midnight, 0.2, 0.3, 0.4, 0.1),),
    )
    assert tracker.daily.total == pytest.approx(-0.05)

    # At local midnight, daily resets to 0 EUR while monthly keeps December's total.
    samples.append((before_midnight.timestamp(), 2.0, True, None))
    tracker.async_update(local_midnight, samples, ())
    assert tracker.daily.total == 0.0
    assert tracker.daily.covered_hours == 0.0
    assert tracker.daily.period_start == datetime(2026, 12, 2, tzinfo=zone)
    assert tracker.monthly.total == pytest.approx(-0.05)
    assert tracker.monthly.covered_hours == 0.5

    # A late 00:00 report for 23:45–00:00 settles into monthly without affecting today's daily.
    record(local_midnight, 101.25, 201)
    await hass.async_block_till_done()
    tracker.async_update(local_midnight, samples, ())
    assert tracker.daily.total == 0.0
    assert tracker.daily.covered_hours == 0.0
    assert tracker.monthly.total == pytest.approx(0.05)
    assert tracker.monthly.covered_hours == 0.75

    # Day 31 of a 31-day month still retains the first day's quarters.
    dec_31_evening = datetime(2026, 12, 31, 21, 45, tzinfo=UTC)
    tracker.async_update(dec_31_evening, samples, ())
    assert tracker.daily.total == 0.0
    assert tracker.monthly.total == pytest.approx(0.05)
    assert tracker.monthly.covered_hours == 0.75

    # Midnight on the 1st of the new month resets both daily and monthly to 0 EUR.
    jan_1_midnight = datetime(2026, 12, 31, 22, 0, tzinfo=UTC)
    tracker.async_update(jan_1_midnight, samples, ())
    assert tracker.daily.total == 0.0
    assert tracker.daily.covered_hours == 0.0
    assert tracker.daily.period_start == datetime(2027, 1, 1, tzinfo=zone)
    assert tracker.monthly.total == 0.0
    assert tracker.monthly.covered_hours == 0.0
    assert tracker.monthly.period_start == datetime(2027, 1, 1, tzinfo=zone)


@pytest.mark.asyncio
async def test_savings_store_running_totals_and_only_recent_quarters(
    make_hass: Callable[[], HomeAssistant],
) -> None:
    hass = make_hass()
    await hass.config.async_set_time_zone("UTC")
    entry = make_entry()
    end = START + QUARTER
    prices = (PricedInterval(START, end, 0.2, 0.3, 0.4, 0.1),)
    samples = [(START.timestamp(), 2.0, True, None)]

    async def settle(tracker: SavingsTracker) -> None:
        for at, imported, exported in ((START, 100, 200), (end, 100.25, 200.5)):
            for entity, value in ((IMPORT, imported), (EXPORT, exported)):
                hass.states.async_set(
                    entity,
                    str(value),
                    {"unit_of_measurement": "kWh"},
                    timestamp=at.timestamp(),
                )
        await hass.async_block_till_done()
        tracker.async_update(end, samples, prices)

    tracker = SavingsTracker(hass, entry)
    await tracker.async_load()
    await settle(tracker)
    assert tracker.daily.total == pytest.approx(0.15)
    await async_write_stores(hass)
    stored = await entry_store(hass, ENTRY_ID, "savings").async_load()
    assert stored is not None
    day = datetime(2026, 12, 1, tzinfo=UTC).timestamp()
    costs = [pytest.approx(0.2), pytest.approx(0.1), pytest.approx(0.05)]
    assert stored["quarters"] == [START.timestamp()]
    assert stored["totals"] == [[day, 1, costs], [day, 1, costs]]

    # After a restart, the same meter quarter must not count twice.
    restarted = SavingsTracker(hass, entry)
    await restarted.async_load()
    await settle(restarted)
    assert restarted.daily == tracker.daily
    assert restarted.monthly == tracker.monthly

    # Only the recent quarters that may still be reported are kept.
    next_day = datetime(2026, 12, 2, 0, 15, tzinfo=UTC)
    restarted.async_update(next_day, samples, ())
    assert restarted.daily.total == 0.0
    assert restarted.monthly.total == pytest.approx(0.15)
    assert restarted.monthly.covered_hours == 0.25
    await async_write_stores(hass)
    stored = await entry_store(hass, ENTRY_ID, "savings").async_load()
    assert stored is not None
    assert stored["quarters"] == []
    today = datetime(2026, 12, 2, tzinfo=UTC).timestamp()
    assert stored["totals"] == [[today, 0, [0, 0, 0]], [day, 1, costs]]


@pytest.mark.asyncio
async def test_changed_sources_or_corrupt_history_do_not_produce_savings(
    make_hass: Callable[[], HomeAssistant], caplog
):
    hass = make_hass()
    await hass.config.async_set_time_zone("UTC")
    for entity in (IMPORT, EXPORT, "sensor.replacement"):
        hass.states.async_set(entity, "10", {"unit_of_measurement": "kWh"})
    store = entry_store(hass, ENTRY_ID, "savings")
    entry = make_entry()
    keys = ("grid_import_energy", "grid_export_energy", "load", "area")
    sources = [*(entry.data[key] for key in keys), False]
    day = datetime(2026, 12, 1, tzinfo=UTC).timestamp()
    totals = [(day, 1, (1, 0, 0)), (day, 1, (1, 0, 0))]
    await store.async_save(
        {
            "sources": sources,
            "quarters": [START.timestamp()],
            "totals": totals,
        }
    )
    restored = SavingsTracker(hass, entry)
    await restored.async_load()
    restored.async_update(START + QUARTER, [], [])
    assert restored.daily.total == 1
    changed = SavingsTracker(hass, make_entry("sensor.replacement"))
    await changed.async_load()
    changed.async_update(START + QUARTER, [], [])
    assert changed.daily.total == 0.0
    assert changed.daily.covered_hours == 0.0
    assert changed.monthly.total == 0.0
    assert changed.monthly.covered_hours == 0.0

    inverted = SavingsTracker(hass, make_entry(invert_load=True))
    await inverted.async_load()
    inverted.async_update(START + QUARTER, [], [])
    assert inverted.daily.total == 0.0
    assert inverted.daily.covered_hours == 0.0

    for bad_payload in (
        {"sources": sources, "quarters": ["bad"], "totals": totals},
        {"sources": sources, "quarters": [], "totals": [(day, True, (1, 0, 0))]},
        {"sources": sources, "quarters": [], "totals": [(day, -1, (1, 0, 0))]},
    ):
        caplog.clear()
        await store.async_save(bad_payload)
        broken = SavingsTracker(hass, entry)
        await broken.async_load()
        broken.async_update(START + QUARTER, [], [])
        assert broken.daily.total == 0.0
        assert broken.daily.covered_hours == 0.0
        assert "Could not restore grid savings history" in caplog.text

    hass.states.async_remove(IMPORT)
    unready = SavingsTracker(hass, entry)
    await unready.async_load()
    unready.async_update(START + QUARTER, [], [])
    assert unready.daily.total is None
    assert unready.monthly.total is None


@pytest.mark.asyncio
async def test_savings_hourly_price_dst_rollover_and_signal_dispatch(
    make_hass: Callable[[], HomeAssistant],
) -> None:
    hass = make_hass()
    await hass.config.async_set_time_zone("Europe/Tallinn")
    zone = dt_util.get_default_time_zone()
    tracker = SavingsTracker(hass, make_entry())
    await tracker.async_load()
    signals: list[None] = []
    async_dispatcher_connect(
        hass, tracker.signal, callback(lambda: signals.append(None))
    )

    # 60-minute PricedInterval covers all four 15-minute quarters inside it.
    hour_start = datetime(2026, 3, 28, 21, 0, tzinfo=UTC)  # 23:00 EET (DST eve)
    hour_end = hour_start + timedelta(hours=1)  # 00:00 EET (2026-03-29 start)
    hourly_price = (PricedInterval(hour_start, hour_end, 0.2, 0.3, 0.4, 0.1),)
    for i in range(5):
        at = hour_start + i * QUARTER
        for entity, value in ((IMPORT, 10 + 0.25 * i), (EXPORT, 20)):
            hass.states.async_set(
                entity,
                str(value),
                {"unit_of_measurement": "kWh"},
                timestamp=at.timestamp(),
            )
    await hass.async_block_till_done()
    samples = [
        ((hour_start + i * QUARTER).timestamp(), 2.0, True, None) for i in range(4)
    ]
    tracker.async_update(hour_start + 3 * QUARTER, samples[:3], hourly_price)
    assert tracker.daily.covered_hours == pytest.approx(0.75)
    assert tracker.daily.total == pytest.approx(3 * 0.1)
    assert signals

    # Local midnight on DST spring-forward day (2026-03-29 00:00+02:00 = 22:00 UTC) resets daily.
    before = len(signals)
    tracker.async_update(hour_end, samples, hourly_price)
    assert tracker.daily.period_start == datetime(2026, 3, 29, tzinfo=zone)
    assert tracker.daily.total == 0.0
    assert tracker.monthly.covered_hours == pytest.approx(1.0)
    assert tracker.monthly.total == pytest.approx(0.4)
    assert len(signals) == before + 1

    # Meter going unavailable dispatches a signal immediately.
    before = len(signals)
    hass.states.async_set(IMPORT, STATE_UNAVAILABLE)
    await hass.async_block_till_done()
    assert tracker.daily.total is None
    assert len(signals) == before + 1
