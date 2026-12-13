"""Fault injection for entry freshness and deterministic minute recovery."""
from unittest.mock import AsyncMock

import orjson
import pytest

from collectors import binance_ws, kline_rest_fallback
from collectors.derivatives import DerivativesEngine, SymbolDerivativesTracker, derivatives_engine
from core.contracts import Candle1m
from paper.dispatcher import paper_dispatcher
from scripts._strategy_test_fixtures import authorized_runtime_fixture
from scripts.test_strategy_runtime_authority import candidate

SYMBOL = "BTCUSDT"
M = 60_000
NOW = 30_000_000 * M + 10_000


def candle(i, market="FUTURES", final=True):
    start = NOW - 10_000 + i * M
    t = start + (M if final else 500)
    return Candle1m(
        symbol=SYMBOL, market_type=market, open_time_ms=start, close_time_ms=start + M - 1,
        open=100, high=110, low=90, close=100 + i % 7, volume=10, quote_volume=1000,
        trades_count=9, taker_buy_base_volume=i % 9 if final else 1, taker_buy_quote_volume=100,
        event_time_ms=t, received_at_ms=t + 50, is_closed=final,
    )


def row(c):
    return [c.open_time_ms, c.open, c.high, c.low, c.close, c.volume, c.close_time_ms,
            c.quote_volume, c.trades_count, c.taker_buy_base_volume, c.taker_buy_quote_volume]


@pytest.mark.parametrize("fault", ["FUTURES", "SPOT", "MARK", "MISSING"])
async def test_dispatch_checks_each_input_at_execution_time(monkeypatch, fault):
    monkeypatch.setattr("paper.dispatcher.now_utc_ms", lambda: NOW)
    monkeypatch.setattr("core.macro_calendar.is_macro_volatility_window", lambda _: (False, ""))
    broker = AsyncMock()
    with authorized_runtime_fixture():
        tracker = derivatives_engine.trackers[SYMBOL]
        tracker.mark_event_ms = tracker.mark_received_ms = NOW - (5_001 if fault == "MARK" else 10)
        tracker.final_observations.clear()
        for market in ("SPOT", "FUTURES"):
            update = tracker.update_from_candle if market == "FUTURES" else tracker.update_from_spot_candle
            update(candle(-4 if market == fault else -1, market))
            update(candle(0, market, False))  # provisional cannot mask a frozen final
        if fault == "MISSING":
            del derivatives_engine.trackers[SYMBOL]
        signal = candidate(direction="LONG")
        signal.timestamp_ms = NOW - 1000
        result = await paper_dispatcher.dispatch_candidate(signal, {}, broker=broker)
    reason = "REJECT_MISSING_DERIVATIVES" if fault == "MISSING" else f"REJECT_{fault}_TELEMETRY_STALE"
    assert result == {"status": "REJECTED", "reason": reason}
    broker.open_order.assert_not_awaited()


def test_late_finals_recover_bounded_features_without_rewinding_or_repricing():
    engine = DerivativesEngine()
    recovered = engine.trackers[SYMBOL]
    expected = SymbolDerivativesTracker(SYMBOL)
    expected.mark_price, recovered.mark_price = 117.0, 121.0
    for market in ("FUTURES", "SPOT"):
        for i in range(-510, 0):
            c = candle(i, market)
            expected._merge_flow(c)
            if i == -10:
                recovered._merge_flow(candle(i, market, False))
            elif i not in (-6, -3):
                recovered._merge_flow(c)
        for i in (-3, -10, -6, -6, -510):
            engine.handle_late_candle_final(candle(i, market))
    for key in ("recent_open_times", "recent_closes", "recent_highs", "recent_lows",
                "recent_volumes", "recent_taker_buy_volumes", "recent_cvd_notionals",
                "recent_spot_open_times", "recent_spot_cvds", "last_candle_time_ms",
                "last_spot_candle_time_ms", "final_observations", "cvd_notional_usd_1m",
                "spot_cvd_notional_usd_1m"):
        assert getattr(recovered, key) == getattr(expected, key), key
    assert len(recovered.recent_closes) == 500
    assert len(recovered.recent_spot_cvds) == len(recovered.recent_cvd_notionals) == 60
    assert recovered.mark_price == 121.0


async def test_ws_provisional_rest_repair_then_duplicate_ws_is_idempotent(monkeypatch):
    engine = DerivativesEngine()
    tracker = engine.trackers[SYMBOL]
    tracker.mark_price = 99
    tracker.mark_event_ms = tracker.mark_received_ms = NOW
    for module in (binance_ws, kline_rest_fallback):
        monkeypatch.setattr(module, "now_utc_ms", lambda: NOW)
        monkeypatch.setattr(module, "derivatives_engine", engine)
    collector = binance_ws.BinanceStreamCollector()
    poller = kline_rest_fallback.KlineRestFallback()
    poller.symbols = poller.spot_symbols = [SYMBOL]

    async def send(c):
        k = dict(t=c.open_time_ms, T=c.close_time_ms, o=c.open, h=c.high, l=c.low,
                 c=c.close, v=c.volume, q=c.quote_volume, n=c.trades_count,
                 V=c.taker_buy_base_volume, Q=c.taker_buy_quote_volume, x=c.is_closed)
        await collector._handle_message(orjson.dumps({
            "stream": "btcusdt@kline_1m", "data": {"k": k, "s": SYMBOL, "E": c.event_time_ms}
        }), is_spot=c.market_type == "SPOT")

    for market in ("SPOT", "FUTURES"):
        await send(candle(-1, market, False))
        await send(candle(0, market, False))
    assert tracker.entry_feed_rejection(NOW) == "REJECT_FUTURES_TELEMETRY_STALE"
    for method in ("_fetch", "_fetch_spot"):
        monkeypatch.setattr(poller, method, AsyncMock(return_value=[row(candle(-1))]))
    await poller._poll_once()
    await poller._poll_once()
    for market in ("SPOT", "FUTURES"):
        await send(candle(-1, market))
    assert tracker.entry_feed_rejection(NOW) is None
    assert tracker.recent_cvd_notionals == tracker.recent_spot_cvds == [6 * 106, -8 * 99]
    assert tracker.last_candle_time_ms == tracker.last_spot_candle_time_ms == NOW - 10_000


def test_concurrent_warmup_excludes_current_bar_and_preserves_ws_mark():
    t = SymbolDerivativesTracker(SYMBOL)
    t.mark_price = 101
    t.update_from_candle(candle(0, final=False))
    t.update_from_spot_candle(candle(0, "SPOT", False))
    for market in ("SPOT", "FUTURES"):
        for _ in range(2):
            DerivativesEngine._seed_finals(t, market, [row(candle(i)) for i in (-2, -1, 0)], NOW, NOW)
    assert t.recent_open_times == t.recent_spot_open_times == [candle(i).open_time_ms for i in (-2, -1, 0)]
    assert t.recent_cvd_notionals == t.recent_spot_cvds == [4 * 105, 6 * 106, -8 * 101]
    assert t.mark_price == 101
    assert t.entry_feed_rejection(NOW) == "REJECT_MARK_TELEMETRY_STALE"


@pytest.mark.parametrize("market", ["SPOT", "FUTURES"])
def test_final_wins_over_delayed_provisional_and_repeated_warmup(market):
    tracker = SymbolDerivativesTracker(SYMBOL)
    update = tracker.update_from_spot_candle if market == "SPOT" else tracker.update_from_candle
    final = candle(-1, market)
    update(final)
    update(candle(-1, market, False))
    update(final)
    conflicting = row(final)
    conflicting[9] = 0
    DerivativesEngine._seed_finals(tracker, market, [conflicting], NOW, NOW)
    values = tracker.recent_spot_cvds if market == "SPOT" else tracker.recent_cvd_notionals
    assert values == [6 * 106]
    assert tracker.final_observations[market] == (final.close_time_ms, final.received_at_ms)
