"""Canonical futures/spot candle provenance and immutable finality."""
from core.contracts import Candle1m
from storage.sqlite_store import SQLiteStore


def candle(*, event=122_000, close=100, is_final=False, received=None, market="FUTURES"):
    return Candle1m(symbol="BTCUSDT", market_type=market, open_time_ms=120_000,
                    close_time_ms=179_999, open=100, high=max(102, close), low=98,
                    close=close, volume=10, quote_volume=1_000, trades_count=7,
                    taker_buy_base_volume=5, taker_buy_quote_volume=close * 5,
                    event_time_ms=event, received_at_ms=received or event + 2, is_closed=is_final)


def test_newer_provisional_then_rest_final_is_immutable_across_restart(tmp_path):
    path = tmp_path / "audit.db"
    store = SQLiteStore(path)
    assert store.upsert_candle(candle(), source="BINANCE_WS")
    assert not store.upsert_candle(candle(event=121_000, close=99), source="BINANCE_WS")
    assert store.upsert_candle(candle(event=123_000, close=101), source="BINANCE_WS")
    assert store.upsert_candle(candle(event=179_999, close=102, is_final=True), source="BINANCE_REST")
    store = SQLiteStore(path)
    assert not store.upsert_candle(candle(event=180_002, close=99), source="BINANCE_WS")
    assert not store.upsert_candle(candle(event=180_004, close=99, is_final=True), source="BINANCE_WS")
    with store._get_connection() as conn:
        assert tuple(conn.execute(
            "SELECT close, taker_buy_quote_volume FROM crypto_candles_1m"
        ).fetchone()) == (102, 510)
        assert tuple(conn.execute(
            "SELECT source, is_closed, event_time_ms, received_at_ms FROM crypto_candle_provenance"
        ).fetchone()) == ("BINANCE_REST", 1, 179_999, 180_001)


def test_unfinished_rest_and_time_travel_are_rejected_and_markets_are_isolated(tmp_path):
    store = SQLiteStore(tmp_path / "audit.db")
    assert not store.upsert_candle(candle(), source="BINANCE_REST")
    assert not store.upsert_candle(candle(is_final=True), source="BINANCE_WS")
    assert not store.upsert_candle(candle(event=179_999, received=175_000, is_final=True), source="BINANCE_REST")
    assert store.upsert_candle(candle(event=180_000, is_final=True, market="SPOT"), source="BINANCE_WS")
    assert store.upsert_candle(candle(market="FUTURES"), source="BINANCE_WS")
    with store._get_connection() as conn:
        assert [tuple(row) for row in conn.execute(
            "SELECT market_type, is_closed FROM crypto_candle_provenance ORDER BY market_type"
        )] == [("FUTURES", 0), ("SPOT", 1)]
