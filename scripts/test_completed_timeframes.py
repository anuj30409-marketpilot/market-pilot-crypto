"""No fabricated complete periods, including after an outage."""
from collectors.derivatives import HOUR_MS, MINUTE_MS, SymbolDerivativesTracker
from core.contracts import Candle1m


def final_minute(hour: int, minute: int, *, final: bool = True, volume: int = 1):
    start = hour + minute * MINUTE_MS
    return Candle1m(symbol="BTCUSDT", market_type="FUTURES", open_time_ms=start,
                    close_time_ms=start + 59_999, open=100, high=102, low=98,
                    close=100, volume=volume, quote_volume=100 * volume, trades_count=1,
                    taker_buy_base_volume=0, taker_buy_quote_volume=0,
                    event_time_ms=start + 59_999, received_at_ms=start + 60_000, is_closed=final)


def test_gap_provisional_and_duplicate_do_not_create_false_hour():
    tracker = SymbolDerivativesTracker("BTCUSDT")
    hour = 12 * HOUR_MS
    for minute in range(60):
        tracker._update_1h_bar_from_1m(final_minute(hour, minute, final=(minute != 12)))
    tracker._update_1h_bar_from_1m(final_minute(hour, 1, volume=99))
    tracker._update_1h_bar_from_1m(final_minute(hour + HOUR_MS, 0))
    assert tracker.recent_1h_bars == []
    tracker._update_1h_bar_from_1m(final_minute(hour, 12))
    assert tracker.recent_1h_bars[0]["volume"] == 60
    assert tracker.recent_1h_bars[0]["source"] == "FINAL_1M_ROLLUP"


def test_authoritative_hours_cannot_supply_an_open_or_misaligned_bar():
    tracker = SymbolDerivativesTracker("BTCUSDT")
    hour = 12 * HOUR_MS

    def payload(start):
        return [start, "100", "102", "98", "100", "33", start + HOUR_MS - 1]

    assert tracker.add_authoritative_1h([payload(hour), payload(hour + HOUR_MS), payload(hour - 1)],
                                         requested_ms=hour + HOUR_MS + 4) == 1
    assert len(tracker.recent_1h_bars) == 1
    assert tracker.recent_1h_bars[0]["source"] == "BINANCE_REST_1H"
    assert tracker.add_authoritative_1h([payload(hour + HOUR_MS)], requested_ms=hour + 2 * HOUR_MS) == 1
    assert [b["open_time_ms"] for b in tracker.recent_1h_bars] == [hour, hour + HOUR_MS]


def test_15m_uses_latest_contiguous_final_buckets_and_ignores_future_receipts():
    from strategies.swing_momentum import resample_finalized_15m

    tracker = SymbolDerivativesTracker("BTCUSDT")
    hour = 12 * HOUR_MS
    decision = hour + 45 * MINUTE_MS
    for minute in range(45):
        if minute != 20:
            candle = final_minute(hour, minute)
            tracker._update_1h_bar_from_1m(candle)
    assert resample_finalized_15m(tracker, decision)[0] == [100]
    tracker._update_1h_bar_from_1m(final_minute(hour, 20, final=False))
    assert resample_finalized_15m(tracker, decision)[0] == [100]
    tracker.record_final_minute(hour + 20 * MINUTE_MS, hour + 21 * MINUTE_MS - 1, 100, 102, 98, 1, decision + 1)
    assert resample_finalized_15m(tracker, decision)[0] == [100]
    assert resample_finalized_15m(tracker, decision + 1)[0] == [100, 100, 100]
    assert resample_finalized_15m(tracker, hour + HOUR_MS)[0] == []


def test_rest_backfill_widens_only_when_recent_durable_finals_have_holes(monkeypatch, tmp_path):
    from collectors import kline_rest_fallback as rest
    from storage.sqlite_store import SQLiteStore

    store = SQLiteStore(tmp_path / "audit.db")
    poller = rest.KlineRestFallback()
    hour = 12 * HOUR_MS
    now = hour + 30 * MINUTE_MS + 1
    monkeypatch.setattr(rest, "sqlite_store", store)
    monkeypatch.setattr(rest, "now_utc_ms", lambda: now)
    assert poller._recent_kline_limit("BTCUSDT", "FUTURES") == 31
    for minute in range(29):
        assert store.upsert_candle(final_minute(hour, minute), source="BINANCE_WS")
    assert poller._recent_kline_limit("BTCUSDT", "FUTURES") == 3
    assert poller._recent_kline_limit("BTCUSDT", "SPOT") == 31


async def test_hour_repair_is_throttled_and_skipped_after_contiguous_coverage(monkeypatch):
    from types import SimpleNamespace
    from collectors import kline_rest_fallback as rest

    poller = rest.KlineRestFallback()
    poller.symbols = ["BTCUSDT"]
    tracker = SymbolDerivativesTracker("BTCUSDT")
    now = [40 * HOUR_MS + 5_000]
    refreshes = []

    async def refresh(symbol):
        refreshes.append(symbol)

    monkeypatch.setattr(rest, "derivatives_engine", SimpleNamespace(
        trackers={"BTCUSDT": tracker}, refresh_authoritative_closed_hours=refresh,
    ))
    monkeypatch.setattr(rest, "now_utc_ms", lambda: now[0])
    await poller._repair_hour_gaps()
    await poller._repair_hour_gaps()
    assert refreshes == ["BTCUSDT"]
    latest_closed = 39 * HOUR_MS
    tracker.recent_1h_bars = [{"open_time_ms": latest_closed - index * HOUR_MS} for index in range(26)]
    now[0] += MINUTE_MS + 1
    await poller._repair_hour_gaps()
    assert refreshes == ["BTCUSDT"]
