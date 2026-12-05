from unittest.mock import patch

import pytest

from collectors.orderbook import BoundedOrderbook
from core.clock import now_utc_ms
from execution.paper_broker import PaperBroker
from paper.paper_engine import PaperEngine, PaperPosition
from storage.sqlite_store import SQLiteStore


def book(bid, depth, ask, update_id, epoch):
    item = BoundedOrderbook("BTCUSDT")
    assert item.apply_snapshot([[bid, depth]], [[ask, 50]], update_id,
                               event_time_ms=epoch, received_at_ms=epoch)
    return {"BTCUSDT": item}


@pytest.mark.asyncio
@pytest.mark.parametrize("desk", ["QUANT", "OVERMIND"])
async def test_no_book_partial_fresh_book_and_restart(desk, tmp_path):
    store = SQLiteStore(db_path=tmp_path / "crypto.db")
    with patch("paper.paper_engine.sqlite_store", store):
        engine = PaperEngine()
        position = PaperPosition("example", "BTCUSDT", "LONG", 1000, entry_price=100,
                                 entry_fee_usdt=1, margin_usdt=200, mark_price=80, desk=desk)
        store.upsert_paper_position(position.to_dict())
        engine.hydrate_from_db()
        broker = PaperBroker(engine)
        result = await broker.close_position("example", "STOP_LOSS", exit_price=87)
        assert result.status.value == "NEW"
        assert result.executed_qty_base == 0
        assert result.raw_response["remaining_qty_base"] == 10
        assert result.raw_response["realised_pnl"] is None

        epoch = now_utc_ms() - 10
        first = book(80, 4, 81, 1, epoch)
        result = await broker.close_position("example", "STOP_LOSS", orderbooks=first)
        assert result.status.value == "PARTIALLY_FILLED"
        assert result.executed_qty_base == 4
        assert result.fee_usdt == pytest.approx(0.128)
        assert result.raw_response["remaining_qty_base"] == 6
        assert result.raw_response["partial_realised_pnl"] == pytest.approx(-80.128)
        assert store.get_paper_positions(execution_mode="ALL")[0]["status"] == "OPEN"

        restarted = PaperEngine()
        broker = PaperBroker(restarted)
        same = await broker.close_position("example", "STOP_LOSS", orderbooks=first)
        assert same.executed_qty_base == 0
        assert same.raw_response["remaining_qty_base"] == 6
        final = await broker.close_position("example", "STOP_LOSS",
                                            orderbooks=book(75, 12, 76, 2, epoch + 1))
        assert final.status.value == "FILLED"
        assert final.executed_qty_base == 6
        assert final.raw_response["exit_price"] == pytest.approx(77)
        assert final.raw_response["exit_fee_usdt"] == pytest.approx(0.308)
        assert final.raw_response["realised_pnl"] == pytest.approx(-231.308)
        assert final.raw_response["remaining_qty_base"] == 0


@pytest.mark.asyncio
async def test_mark_target_without_qualified_book_cannot_close(tmp_path):
    store = SQLiteStore(db_path=tmp_path / "crypto.db")
    with patch("paper.paper_engine.sqlite_store", store):
        engine = PaperEngine()
        p = PaperPosition("take-profit", "BTCUSDT", "LONG", 1000, entry_price=100,
                          mark_price=120, take_profit_price=110)
        store.upsert_paper_position(p.to_dict())
        engine.hydrate_from_db()
        epoch = now_utc_ms() - 10
        result = await engine.close_position(p.position_id, "TAKE_PROFIT",
                                             book(109, 100, 110, 1, epoch))
        assert result["status"] == "OPEN"
        assert result["last_fill_qty"] == 0
        result = await engine.close_position(p.position_id, "TAKE_PROFIT",
                                             book(111, 100, 112, 2, epoch + 1))
        assert result["status"] == "CLOSED"
        assert result["exit_price"] == 111
