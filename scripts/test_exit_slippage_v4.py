"""Executed paper costs are evidence, never an extra deduction from net P&L."""
from unittest.mock import patch

import pytest

from collectors.orderbook import BoundedOrderbook
from core.clock import now_utc_ms
from paper.paper_engine import PaperEngine, PaperPosition
from storage.sqlite_store import SQLiteStore


def quotes(bids, asks, seq):
    book = BoundedOrderbook("BTCUSDT")
    ts = now_utc_ms() - 10 + seq
    assert book.apply_snapshot(bids, asks, seq, event_time_ms=ts, received_at_ms=ts)
    return {"BTCUSDT": book}


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
async def test_stop_costs_across_restart_and_changed_mid(tmp_path, direction):
    sign = 1 if direction == "LONG" else -1
    store = SQLiteStore(tmp_path / "paper.db")
    with patch("paper.paper_engine.sqlite_store", store):
        store.init_paper_tables()
        pos = PaperPosition("p", "BTCUSDT", direction, 1000, entry_price=100, entry_fee_usdt=.4,
                            stop_loss_price=100 - sign, mark_price=100 - 2 * sign)
        store.upsert_paper_position(pos.to_dict())
        engine = PaperEngine()
        pending = await engine.close_position("p", "STOP_LOSS")
        assert pending["exit_slippage_bps"] is None and pending["exit_gap_usdt"] is None
        # First mid 98/102. Fill one unit at one point and three at two points away.
        first = (quotes([[97, 1], [96, 3]], [[99, 50]], 1) if sign == 1
                 else quotes([[101, 50]], [[103, 1], [104, 3]], 1))
        partial = await engine.close_position("p", "STOP_LOSS", first)
        assert partial["exit_slippage_usdt"] == pytest.approx(7)
        assert partial["exit_gap_usdt"] == pytest.approx(4)
        engine = PaperEngine()
        assert engine.get_positions()[0]["exit_slippage_usdt"] == pytest.approx(7)
        same = await engine.close_position("p", "MANUAL", first)
        assert same["last_fill_qty"] == 0
        # Second mid 95/105. The additional gap is separate from book impact.
        second = (quotes([[94, 20]], [[96, 20]], 2) if sign == 1
                  else quotes([[104, 20]], [[106, 20]], 2))
        closed = await engine.close_position("p", "MANUAL", second)
        reference = 4 * (100 - 2 * sign) + 6 * (100 - 5 * sign)
        assert closed["exit_reason"] == "STOP_LOSS"
        assert closed["realised_pnl"] == pytest.approx(-51 - .4 - (1000 - sign * 51) * .0004)
        for row in (closed, store.get_paper_positions()[0], PaperEngine().get_positions(status="CLOSED")[0]):
            assert row["exit_slippage_bps"] == pytest.approx(13 / reference * 10000)
            assert row["exit_slippage_usdt"] == pytest.approx(13)
            assert row["exit_gap_usdt"] == pytest.approx(28)
            assert row["exit_overshoot_bps"] == pytest.approx(410)


@pytest.mark.asyncio
async def test_legacy_partial_stays_unverified(tmp_path):
    store = SQLiteStore(tmp_path / "paper.db")
    with patch("paper.paper_engine.sqlite_store", store):
        store.init_paper_tables()
        pos = PaperPosition("legacy", "BTCUSDT", "LONG", 1000, entry_price=100)
        store.upsert_paper_position(pos.to_dict())
        with store._get_connection() as conn:
            conn.execute("INSERT INTO crypto_paper_exit_receipts VALUES (?,?,?,?,?,?,?,?)",
                         ("legacy", 1, 1, 1, 4, 396, .1584, "[[99,4]]"))
        final = await PaperEngine().close_position("legacy", "MANUAL", quotes([[100, 20]], [[101, 20]], 2))
        assert final["status"] == "CLOSED"
        assert final["exit_slippage_bps"] is None
        assert final["exit_slippage_usdt"] is None
        assert final["exit_gap_usdt"] is None
        assert final["realised_pnl"] == pytest.approx(-4.3984)


@pytest.mark.asyncio
async def test_non_stop_has_no_gap_and_never_uses_mark_as_mid(tmp_path):
    store = SQLiteStore(tmp_path / "paper.db")
    with patch("paper.paper_engine.sqlite_store", store):
        store.init_paper_tables()
        pos = PaperPosition("tp", "BTCUSDT", "LONG", 1000, entry_price=100,
                            take_profit_price=110, stop_loss_price=99, mark_price=140)
        store.upsert_paper_position(pos.to_dict())
        closed = await PaperEngine().close_position("tp", "TAKE_PROFIT", quotes([[110, 10]], [[112, 5]], 1))
        assert closed["exit_slippage_usdt"] == pytest.approx(10)
        assert closed["exit_slippage_bps"] == pytest.approx(10000 / 111)
        assert closed["exit_gap_usdt"] is None and closed["exit_overshoot_bps"] is None


@pytest.mark.asyncio
async def test_partial_profit_then_stop_uses_only_remaining_size_for_stop_gap(tmp_path):
    store = SQLiteStore(tmp_path / "paper.db")
    with patch("paper.paper_engine.sqlite_store", store):
        store.init_paper_tables()
        pos = PaperPosition("mixed", "BTCUSDT", "LONG", 1000, entry_price=100,
                            take_profit_price=110, stop_loss_price=99, mark_price=110)
        store.upsert_paper_position(pos.to_dict())
        engine = PaperEngine()
        partial = await engine.close_position("mixed", "TAKE_PROFIT", quotes([[110, 4]], [[112, 5]], 1))
        assert partial["remaining_qty_base"] == 6
        await engine.close_position("mixed", "STOP_LOSS")
        # The outstanding stop order must retain the original trigger across retries.
        with store._get_connection() as conn:
            conn.execute("UPDATE crypto_paper_positions SET stop_loss_price=101 WHERE position_id='mixed'")
        closed = await PaperEngine().close_position("mixed", "MANUAL", quotes([[96, 10]], [[98, 5]], 2))
        assert closed["exit_slippage_usdt"] == pytest.approx(10)
        assert closed["exit_gap_usdt"] == pytest.approx(12)
        assert closed["exit_overshoot_bps"] == pytest.approx(300)
