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
