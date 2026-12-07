from collectors.binance_ws import BinanceStreamCollector
from collectors.derivatives import DerivativesEngine, SymbolDerivativesTracker


def test_mark_receipt_must_have_exchange_clock_and_cannot_rewind():
    d = DerivativesEngine()
    t = SymbolDerivativesTracker("BTCUSDT")
    d.trackers["BTCUSDT"] = t
    msg = {"E": 10000, "p": "82", "i": "81", "r": "0", "T": 20000}
    assert d.handle_mark_price_message("BTCUSDT", msg, received_ms=10100)
    assert (t.mark_price, t.mark_event_ms, t.mark_received_ms) == (82, 10000, 10100)
    assert not d.handle_mark_price_message("BTCUSDT", dict(msg, E=9999, p="1"), received_ms=10200)
    assert not d.handle_mark_price_message("BTCUSDT", dict(msg, E=11000, p="nan"), received_ms=11100)
    assert t.mark_price == 82


def test_depth_does_not_make_mark_or_candle_fresh():
    collector = BinanceStreamCollector()
    collector._channel_observed[("BTCUSDT", "depth")] = 9000
    rows = {r["channel"]: r["status"] for r in collector.get_channel_evidence(10000) if r["symbol"] == "BTCUSDT"}
    assert rows == {"depth": "FRESH", "mark": "MISSING", "futures_candle": "MISSING"}


import asyncio
import pytest


@pytest.mark.asyncio
async def test_rest_premium_index_updates_mark_event_and_received_when_ws_silent(monkeypatch):
    from collectors import derivatives as deriv_mod

    d = DerivativesEngine()
    t = SymbolDerivativesTracker("BTCUSDT")
    d.trackers["BTCUSDT"] = t

    now = 1_796_650_888_150
    monkeypatch.setattr(deriv_mod, "now_utc_ms", lambda: now)

    class FakeResp:
        status_code = 200

        def json(self):
            return {
                "symbol": "BTCUSDT",
                "markPrice": "46683.80",
                "indexPrice": "46695.70",
                "lastFundingRate": "-0.000032",
                "nextFundingTime": 1_796_659_200_000,
                "time": now - 120,
            }

    class FakeClient:
        async def get(self, url, timeout=5.0):
            return FakeResp()

    monkeypatch.setattr(d, "_get_http_client", lambda timeout=5.0: FakeClient())

    polled = await d.poll_stale_mark_prices(stale_after_ms=3_500)
    assert polled == 2
    assert t.mark_price == pytest.approx(46683.80)
    assert t.mark_event_ms == now - 120
    assert t.mark_received_ms == now

    # Subsequent tick within stale_after_ms must NOT poll REST unnecessarily
    now_fresh = now + 2_000
    monkeypatch.setattr(deriv_mod, "now_utc_ms", lambda: now_fresh)
    polled_again = await d.poll_stale_mark_prices(stale_after_ms=3_500)
    assert polled_again == 0

    # Stale REST response (>5s old) must be rejected without corrupting mark_event_ms
    now_later = now + 10_000
    monkeypatch.setattr(deriv_mod, "now_utc_ms", lambda: now_later)

    class StaleResp:
        status_code = 200

        def json(self):
            return {
                "symbol": "BTCUSDT",
                "markPrice": "1.0",
                "indexPrice": "1.0",
                "lastFundingRate": "0.0",
                "nextFundingTime": 1_796_659_200_000,
                "time": now_later - 6_000,
            }

    class StaleClient:
        async def get(self, url, timeout=5.0):
            return StaleResp()

    monkeypatch.setattr(d, "_get_http_client", lambda timeout=5.0: StaleClient())
    await d.poll_stale_mark_prices(stale_after_ms=3_500)
    assert t.mark_price == pytest.approx(46683.80)
    assert t.mark_event_ms == now - 120
