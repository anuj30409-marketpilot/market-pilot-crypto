from unittest.mock import patch
import pytest

from core.clock import now_utc_ms
from collectors.orderbook import BoundedOrderbook
from execution.paper_broker import PaperBroker
from paper.paper_engine import PaperEngine, PaperPosition
from reconciliation.engine import ReconciliationEngine
from storage.sqlite_store import SQLiteStore


@pytest.mark.asyncio
async def test_partial_residual_reconciles_and_balance_is_not_default(tmp_path):
    store = SQLiteStore(db_path=tmp_path / "ledger.db")
    with patch("paper.paper_engine.sqlite_store", store):
        engine = PaperEngine()
        p = PaperPosition("partial", "BTCUSDT", "LONG", 1000, entry_price=100, entry_fee_usdt=1,
                          margin_usdt=200, mark_price=80)
        store.upsert_paper_position(p.to_dict())
        engine.hydrate_from_db()
        book = BoundedOrderbook(p.symbol)
        epoch = now_utc_ms()
        assert book.apply_snapshot([[80, 4]], [[81, 6]], 1, epoch, received_at_ms=epoch)
        await engine.close_position(p.position_id, "STOP_LOSS", {p.symbol: book})
        broker = PaperBroker(engine)
        e = engine.get_summary(desk="QUANT")
        b = await broker.get_balance("QUANT")
        assert b.total_equity_usdt == pytest.approx(9798.872)
        assert b.available_balance_usdt == e["margin_free_usdt"]
        assert b.used_margin_usdt == 200
        assert e["total_fees_paid_usdt"] == pytest.approx(1.128)
        stored = store.get_paper_positions(status="OPEN")
        active = [p.to_dict() for p in await broker.get_positions()]
        assert stored[0]["remaining_qty_base"] == active[0]["qty_base"] == 6
        assert ReconciliationEngine().reconcile_positions(stored, active) == []
