"""Test the persistent Nord Pool price cache with the Home Assistant store."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from aiohttp import ClientError
from homeassistant.config_entries import ConfigEntries, ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.json import JsonValueType

from custom_components.metis_planner.market import MarketPrices, async_nordpool_areas
from custom_components.metis_planner.storage import entry_store
from tests.common import ENTRY_ID, async_add_entry, config_entry

NOW = datetime(2026, 12, 7, 22, tzinfo=UTC)
TODAY, TOMORROW, NEXT_DAY = "2026-12-07", "2026-12-08", "2026-12-09"
MIDNIGHT = NOW + timedelta(hours=1)
OSLO = ZoneInfo("Europe/Oslo")
SOURCE = "nordpool"
AREA = "FI"


async def _market(
    hass: HomeAssistant,
    prices: Callable[[ServiceCall], Awaitable[ServiceResponse]],
    area: str = AREA,
) -> MarketPrices:
    """Add a Nord Pool entry for the area with its price service."""
    hass.config_entries = ConfigEntries(hass, {})
    await async_add_entry(
        hass, config_entry({"areas": [area]}, domain="nordpool", entry_id=SOURCE)
    )
    hass.services.async_register(
        "nordpool",
        "get_prices_for_date",
        prices,
        supports_response=SupportsResponse.ONLY,
    )
    return MarketPrices(hass, ENTRY_ID, area, OSLO)


def _rows(day: str) -> list[JsonValueType]:
    start = datetime.fromisoformat(f"{day}T00:00:00+01:00")
    return [
        {
            "start": start.isoformat(),
            "end": (start + timedelta(days=1)).isoformat(),
            "price": -25,
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("day", "quarters"), [("2026-03-29", 92), ("2026-10-25", 100)])
async def test_gap_is_retried_after_delay_and_complete_dst_day_survives_restart(
    make_hass: Callable[[], HomeAssistant], day: str, quarters: int
) -> None:
    local_start = datetime.fromisoformat(day).replace(tzinfo=OSLO)
    start = local_start.astimezone(UTC)
    end = (local_start + timedelta(days=1)).astimezone(UTC)
    quarter = timedelta(minutes=15)
    assert (end - start) / quarter == quarters
    rows = [
        {
            "start": (start + i * quarter).isoformat(),
            "end": (start + (i + 1) * quarter).isoformat(),
            "price": 10,
        }
        for i in range(quarters)
    ]
    calls: list[str] = []
    complete = False

    async def prices(call: ServiceCall) -> ServiceResponse:
        date = call.data["date"]
        calls.append(date)
        if date != day:
            return {AREA: []}
        return {AREA: rows[::-1] + rows[:1] if complete else rows[:7] + rows[8:]}

    market = await _market(make_hass(), prices)
    partial, _ = await market.async_prices(start)
    assert len(partial) == quarters - 1
    assert (await market.async_prices(start + quarter))[0] == partial
    assert calls.count(day) == 1

    complete = True
    at = start + 2 * quarter
    restored, updated_at = await market.async_prices(at)
    assert len(restored) == quarters
    assert restored[7].start == start + 7 * quarter
    assert updated_at == at
    assert calls.count(day) == 2

    reloaded = await _market(make_hass(), prices)
    await reloaded.async_load(at + quarter)
    assert await reloaded.async_prices(at + quarter) == (restored, at)
    assert calls.count(day) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [HomeAssistantError("Nord Pool is offline"), ClientError("Offline")]
)
async def test_restart_rollover_and_retry_for_unpublished_day(
    make_hass: Callable[[], HomeAssistant], error: Exception
) -> None:
    calls: list[str] = []
    published = {TODAY}

    async def prices(call: ServiceCall) -> ServiceResponse:
        day = call.data["date"]
        calls.append(day)
        if day == NEXT_DAY:
            raise error
        return {AREA: _rows(day) if day in published else []}

    async def new_instance() -> MarketPrices:
        return await _market(make_hass(), prices)

    first = await new_instance()
    await first.async_load(NOW)
    original, updated_at = await first.async_prices(NOW)
    assert [p.spot for p in original] == [-0.025]
    assert updated_at == NOW
    assert calls == [TODAY, TOMORROW]
    assert await first.async_prices(NOW + timedelta(minutes=10)) == (original, NOW)
    assert calls == [TODAY, TOMORROW]

    # Reloading reads today's complete cache from disk and retries tomorrow immediately.
    published.add(TOMORROW)
    restarted = await new_instance()
    at = NOW + timedelta(minutes=10)
    await restarted.async_load(at)
    both, updated_at = await restarted.async_prices(at)
    assert calls == [TODAY, TOMORROW, TOMORROW]
    assert both[:1] == original and both[1].start == MIDNIGHT
    assert updated_at == at

    # Midnight Oslo is 00:00 (before 12:55 Oslo), so NEXT_DAY is not polled yet.
    assert await restarted.async_prices(MIDNIGHT) == (both[1:], at)
    assert calls == [TODAY, TOMORROW, TOMORROW]
    # Afternoon: NEXT_DAY is polled and fails, while TOMORROW (now today) stays cached.
    assert await restarted.async_prices(MIDNIGHT + timedelta(hours=13)) == (
        both[1:],
        at,
    )
    assert calls == [TODAY, TOMORROW, TOMORROW, NEXT_DAY]
    after_rollover = await new_instance()
    await after_rollover.async_load(MIDNIGHT)
    assert await after_rollover.async_prices(MIDNIGHT) == (both[1:], at)
    assert calls == [TODAY, TOMORROW, TOMORROW, NEXT_DAY]


@pytest.mark.asyncio
async def test_tomorrow_schedule_starts_at_1355_finnish_time_with_fast_retries(
    make_hass: Callable[[], HomeAssistant],
) -> None:
    calls: list[str] = []
    today, tomorrow = TOMORROW, NEXT_DAY
    publish_time = datetime(2026, 12, 8, 12, 10, tzinfo=UTC)  # 14:10 FI / 13:10 Oslo
    now = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)  # 08:00 FI / 07:00 Oslo

    async def prices(call: ServiceCall) -> ServiceResponse:
        day = call.data["date"]
        calls.append(day)
        if day == today:
            return {AREA: _rows(day)}
        return {AREA: _rows(day) if now >= publish_time else []}

    hass = make_hass()
    market = await _market(hass, prices)
    await market.async_load(now)

    # Morning through 13:50 FI (12:50 Oslo): tomorrow is not polled.
    today_only, _ = await market.async_prices(now)
    assert len(today_only) == 1
    now = datetime(2026, 12, 8, 11, 50, tzinfo=UTC)
    await market.async_prices(now)
    assert calls == [today]

    # 13:55 FI (12:55 Oslo) through 14:10 FI: retries every 5 minutes until published.
    for minutes in (5, 10, 15, 20):
        now = datetime(2026, 12, 8, 11, 50, tzinfo=UTC) + timedelta(minutes=minutes)
        await market.async_prices(now)
    assert calls == [today, tomorrow, tomorrow, tomorrow, tomorrow]

    # After 14:25 FI (13:25 Oslo), unpublished tomorrow falls back to 30-minute retries.
    publish_time = datetime(2026, 12, 8, 18, 0, tzinfo=UTC)
    late = MarketPrices(hass, "late", AREA, OSLO)
    now = datetime(2026, 12, 8, 12, 25, tzinfo=UTC)  # 14:25 FI / 13:25 Oslo
    calls.clear()
    await late.async_prices(now)
    assert calls == [today, tomorrow]
    now += timedelta(minutes=5)
    await late.async_prices(now)
    assert len(calls) == 2
    now += timedelta(minutes=25)
    await late.async_prices(now)
    assert calls == [today, tomorrow, tomorrow]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("area", "bad_cache"),
    [
        ("EE", None),
        (AREA, "invalid_timestamp"),
        (AREA, "empty_interval"),
        (AREA, "missing_update_time"),
    ],
)
async def test_unusable_cache_fetches_current_area(
    make_hass: Callable[[], HomeAssistant],
    area: str,
    bad_cache: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    hass = make_hass()
    store = entry_store(hass, ENTRY_ID, "prices")
    start = "bad" if bad_cache == "invalid_timestamp" else NOW.isoformat()
    end = start if bad_cache == "empty_interval" else MIDNIGHT.isoformat()
    await store.async_save(
        {
            "area": AREA,
            "days": {TODAY: [(start, end, 9)]},
            "updated_at": None
            if bad_cache == "missing_update_time"
            else NOW.isoformat(),
        }
    )
    calls: list[str] = []

    async def prices(call: ServiceCall) -> ServiceResponse:
        assert call.data["config_entry"] == SOURCE
        assert call.data["areas"] == [area]
        day = call.data["date"]
        calls.append(day)
        return {area: _rows(day) if day == TODAY else []}

    market = await _market(hass, prices, area)
    await market.async_load(NOW)
    rows, _ = await market.async_prices(NOW)
    assert [p.spot for p in rows] == [-0.025]
    assert calls == [TODAY, TOMORROW]
    assert ("Could not read cached Nord Pool prices" in caplog.text) == bool(bad_cache)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "error"),
    [
        (None, TypeError),
        ([0], TypeError),
        ([{"start": 0, "end": MIDNIGHT.isoformat(), "price": 10}], ValueError),
        (
            [{"start": MIDNIGHT.isoformat(), "end": NOW.isoformat(), "price": 10}],
            ValueError,
        ),
        (_rows(TOMORROW), ValueError),
    ],
)
async def test_invalid_current_day_is_not_cached(
    make_hass: Callable[[], HomeAssistant],
    payload: JsonValueType,
    error: type[Exception],
) -> None:
    hass = make_hass()
    calls: list[str] = []

    async def prices(call: ServiceCall) -> ServiceResponse:
        day = call.data["date"]
        calls.append(day)
        if len(calls) == 1:
            return {AREA: payload}
        return {AREA: _rows(day) if day == TODAY else []}

    market = await _market(hass, prices)

    with pytest.raises(error):
        await market.async_prices(NOW)
    assert calls == [TODAY]
    assert await entry_store(hass, ENTRY_ID, "prices").async_load() is None

    rows, updated_at = await market.async_prices(NOW)
    assert [p.spot for p in rows] == [-0.025]
    assert updated_at == NOW
    assert calls == [TODAY, TODAY, TOMORROW]


@pytest.mark.asyncio
async def test_nordpool_areas_prefers_loaded_eur_entry(
    make_hass: Callable[[], HomeAssistant],
) -> None:
    hass = make_hass()
    hass.config_entries = ConfigEntries(hass, {})
    loaded_eur = await async_add_entry(
        hass,
        config_entry(
            {"areas": ["FI"], "currency": "EUR"}, domain="nordpool", entry_id="eur"
        ),
    )
    loaded_eur._async_set_state(hass, ConfigEntryState.LOADED, None)
    await async_add_entry(
        hass,
        config_entry(
            {"areas": ["FI", "SE3"], "currency": "SEK"},
            domain="nordpool",
            entry_id="sek",
        ),
    )
    assert async_nordpool_areas(hass) == {"FI": "eur", "SE3": "sek"}

    # Loaded SEK beats unloaded EUR because a loaded entry takes priority over currency.
    hass2 = make_hass()
    hass2.config_entries = ConfigEntries(hass2, {})
    loaded_sek = await async_add_entry(
        hass2,
        config_entry(
            {"areas": ["FI"], "currency": "SEK"}, domain="nordpool", entry_id="sek_l"
        ),
    )
    loaded_sek._async_set_state(hass2, ConfigEntryState.LOADED, None)
    await async_add_entry(
        hass2,
        config_entry(
            {"areas": ["FI"], "currency": "EUR"}, domain="nordpool", entry_id="eur_u"
        ),
    )
    assert async_nordpool_areas(hass2) == {"FI": "sek_l"}


@pytest.mark.asyncio
async def test_evicting_all_cached_days_clears_updated_at_and_retry_slack(
    make_hass: Callable[[], HomeAssistant],
) -> None:
    calls: list[str] = []

    async def prices(call: ServiceCall) -> ServiceResponse:
        day = call.data["date"]
        calls.append(day)
        return {AREA: []}

    hass = make_hass()
    await entry_store(hass, ENTRY_ID, "prices").async_save(
        {
            "area": AREA,
            "days": {TODAY: [(NOW.isoformat(), MIDNIGHT.isoformat(), 0.05)]},
            "updated_at": NOW.isoformat(),
        }
    )
    market = await _market(hass, prices)
    # Load today's cached day, then roll two days forward so async_prices evicts all days.
    await market.async_load(NOW)
    later = NOW + timedelta(days=2)
    rows, updated_at = await market.async_prices(later)
    assert rows == []
    assert updated_at is None
    saved = await entry_store(hass, ENTRY_ID, "prices").async_load()
    assert saved is not None and saved["updated_at"] is None

    # Tomorrow's 5-minute retry window honors jitter slack (4m 40s after attempt retries).
    calls.clear()
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)  # 13:00 Oslo
    await market.async_prices(t0)
    assert calls == [TOMORROW, NEXT_DAY]
    await market.async_prices(t0 + timedelta(minutes=4, seconds=40))
    assert calls == [TOMORROW, NEXT_DAY, TOMORROW, NEXT_DAY]

    # Midnight rollover must not inherit yesterday's tomorrow retry backoff on an empty today.
    calls.clear()
    available = {TODAY}

    async def rollover_prices(call: ServiceCall) -> ServiceResponse:
        day = call.data["date"]
        calls.append(day)
        return {AREA: _rows(day) if day in available else []}

    rollover = await _market(make_hass(), rollover_prices)
    before_midnight = datetime(2026, 12, 7, 22, 55, tzinfo=UTC)  # 23:55 Oslo
    await rollover.async_prices(before_midnight)
    assert calls == [TODAY, TOMORROW]
    available.add(TOMORROW)
    at_midnight = datetime(
        2026, 12, 7, 23, 0, tzinfo=UTC
    )  # 00:00 Oslo (TOMORROW is now today)
    rows, updated_at = await rollover.async_prices(at_midnight)
    assert calls == [TODAY, TOMORROW, TOMORROW]
    assert len(rows) == 1 and updated_at == at_midnight
