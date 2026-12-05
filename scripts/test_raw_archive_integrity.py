"""Raw archive buffering, retry safety and immutable part publication."""
from datetime import datetime, timezone
from pathlib import Path

import pytest

from collectors import binance_ws
from core.contracts import AggTrade
from storage import parquet_store as raw
from storage.parquet_store import ParquetStore


def trade(trade_id, *, market="FUTURES", received_offset=1):
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    return AggTrade(trade_id=trade_id, symbol="BTCUSDT", market_type=market, price=100, quantity=2,
                    is_buyer_maker=False, event_time_ms=now_ms, received_at_ms=now_ms + received_offset)


@pytest.mark.skipif(not raw.HAS_PYARROW, reason="requires pyarrow")
def test_batches_dedup_in_session_and_exact_retries_after_restart(tmp_path):
    store = ParquetStore(tmp_path)
    one, two, three = (trade(i) for i in (1, 2, 3))
    spot = trade(1, market="SPOT")
    store.write_agg_trades_batch([two, one, one, spot])
    store.write_agg_trades_batch([two, three])
    restarted = ParquetStore(tmp_path)
    restarted.write_agg_trades_batch([one.copy(update={"received_at_ms": one.received_at_ms + 3}), two, spot])
    files = list(tmp_path.rglob("*.parquet"))
    assert len(files) == 3
    actual = {tuple(v.values()) for file in files for v in raw.pq.ParquetFile(file).read(
        columns=["market_type", "trade_id"]
    ).to_pylist()}
    assert actual == {("FUTURES", 1), ("FUTURES", 2), ("FUTURES", 3), ("SPOT", 1)}
    assert not list(tmp_path.rglob("*.tmp"))


@pytest.mark.skipif(not raw.HAS_PYARROW, reason="requires pyarrow")
def test_failed_write_leaves_no_visible_partial_or_success_marker(tmp_path, monkeypatch):
    store = ParquetStore(tmp_path)
    first = trade(1)
    real_write = raw.pq.write_table

    def fail(_table, path, **_kwargs):
        Path(path).write_bytes(b"truncated")
        assert not list(tmp_path.rglob("*.parquet"))
        raise OSError("injected archive write failure")

    monkeypatch.setattr(raw.pq, "write_table", fail)
    with pytest.raises(OSError):
        store.write_agg_trades_batch([first])
    assert not list(tmp_path.rglob("*.parquet"))
    assert not list(tmp_path.rglob("*.tmp"))
    monkeypatch.setattr(raw.pq, "write_table", real_write)
    store.write_agg_trades_batch([first])
    assert len(list(tmp_path.rglob("*.parquet"))) == 1


async def test_failed_flush_keeps_fifo_and_shutdown_drains(monkeypatch):
    collector = binance_ws.BinanceStreamCollector()
    one, two = trade(1), trade(2)
    collector._queue_raw_trade(one)
    collector._queue_raw_trade(two)
    batches = []

    def writer(batch):
        batches.append([t.trade_id for t in batch])
        if len(batches) == 1:
            raise OSError("injected disk failure")

    monkeypatch.setattr(binance_ws.parquet_store, "write_agg_trades_batch", writer)
    await collector._run_raw_archive()
    assert batches == [[1, 2], [1, 2]]
    assert collector.get_raw_archive_status()["buffered"] == 0
    assert collector.get_raw_archive_status()["failed_flushes"] == 1
    assert collector.get_raw_archive_status()["last_success_ms"] > 0


def test_queue_caps_raw_research_memory_without_eviction(monkeypatch):
    collector = binance_ws.BinanceStreamCollector()
    monkeypatch.setattr(binance_ws, "RAW_QUEUE_LIMIT", 2)
    for trade_id in (1, 2, 3):
        collector._queue_raw_trade(trade(trade_id))
    collector._queue_raw_trade(trade(4).copy(update={"price": float("nan")}))
    assert [t.trade_id for t in collector.trade_batch] == [1, 2]
    assert collector.get_raw_archive_status()["dropped"] == 1
    assert collector.get_raw_archive_status()["invalid"] == 1


@pytest.mark.skipif(not raw.HAS_PYARROW, reason="requires pyarrow")
def test_batched_overlaps_after_restart_do_not_duplicate_trade_ids(tmp_path):
    from collections import Counter

    one, two, three, four = (trade(i) for i in (1, 2, 3, 4))
    ParquetStore(tmp_path).write_agg_trades_batch([one, two])
    restarted = ParquetStore(tmp_path)
    restarted.write_agg_trades_batch([two, three])
    # Two independent stores held across publication, plus a different market with same ID.
    other = ParquetStore(tmp_path)
    other.write_agg_trades_batch([three, four, trade(2, market="SPOT")])
    restarted.write_agg_trades_batch([one, four])
    counts = Counter(tuple(v.values()) for file in tmp_path.rglob("*.parquet") for v in
                     raw.pq.ParquetFile(file).read(columns=["market_type", "trade_id"]).to_pylist())
    assert counts == {("FUTURES", i): 1 for i in (1, 2, 3, 4)} | {("SPOT", 2): 1}


@pytest.mark.skipif(not raw.HAS_PYARROW, reason="requires pyarrow")
def test_disk_pressure_pauses_new_raw_parts_without_deleting_existing(tmp_path, monkeypatch):
    from types import SimpleNamespace

    store = ParquetStore(tmp_path, min_free_bytes=100)
    monkeypatch.setattr(raw.shutil, "disk_usage", lambda _: SimpleNamespace(free=1000))
    store.write_agg_trades_batch([trade(1)])
    earlier = {p: p.read_bytes() for p in tmp_path.rglob("*.parquet")}
    monkeypatch.setattr(raw.shutil, "disk_usage", lambda _: SimpleNamespace(free=20))
    with pytest.raises(OSError, match="preserve disk reserve"):
        store.write_agg_trades_batch([trade(2)])
    assert {p: p.read_bytes() for p in tmp_path.rglob("*.parquet")} == earlier
