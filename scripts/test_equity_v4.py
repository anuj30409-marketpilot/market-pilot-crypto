from unittest.mock import patch

import pytest

from core.clock import now_utc_ms
from paper.equity import desk_equity, drawdown_basis, open_net_pnl, remaining_notional
from paper.paper_engine import PaperEngine, PaperPosition
from storage.sqlite_store import SQLiteStore


@pytest.mark.parametrize("direction,mark,exit_price", [
    ("LONG", 80, 90), ("SHORT", 120, 110),
])
def test_receipts_match_summary_and_position_after_restart(tmp_path, direction, mark, exit_price):
    store = SQLiteStore(tmp_path / "partial.db")
    with patch("paper.paper_engine.sqlite_store", store):
        store.init_paper_tables()
        p = PaperPosition("partial", "BTCUSDT", direction, 1000, desk="OVERMIND_AI",
                          entry_price=100, mark_price=mark, margin_usdt=200,
                          entry_fee_usdt=1, funding_paid_usdt=-2, unrealised_pnl=-200)
        store.upsert_paper_position(p.to_dict())
        with store._get_connection() as conn:
            conn.execute("INSERT INTO crypto_paper_exit_receipts VALUES ('partial',1,1,1,4,?,0.2,'[]')",
                         (4 * exit_price,))
        row, = store.get_paper_positions(status="OPEN")
        engine = PaperEngine()
        summary = engine.get_summary("SUPERHUMAN")
        # -40.2 partial, -120 residual, -1 entry, +2 funding credit.
        assert open_net_pnl(row) == pytest.approx(-159.2)
        assert remaining_notional(row) == 600
        assert engine._positions["partial"].equity() == pytest.approx(40.8)
        assert summary["margin_used_usdt"] == 200
        assert summary["equity_usdt"] == pytest.approx(desk_equity(10000, [row], []))
        assert engine.get_summary("QUANT")["equity_usdt"] == 10000


def test_terminal_pnl_charged_once_and_epoch_keeps_prior_losses():
    closed = [
        dict(closed_at_ms=1, realised_pnl=-500, funding_paid_usdt=2, entry_fee_usdt=1),
        dict(closed_at_ms=3, realised_pnl=100, exit_fee_usdt=10),
        dict(closed_at_ms=4, realised_pnl=5000, execution_mode="TEST_SYNTHETIC"),
        dict(closed_at_ms=5, realised_pnl=-5000, exit_reason="ADMIN_PURGE"),
    ]
    assert drawdown_basis(10000, [], closed, 6, 2) == (9600, 9600, -400)


def test_verified_mark_trips_drawdown_without_new_signal_and_skips_pending_desk(tmp_path):
    store = SQLiteStore(tmp_path / "marks.db")
    with patch("paper.paper_engine.sqlite_store", store):
        engine = PaperEngine()
        now = now_utc_ms()
        engine._positions["loss"] = PaperPosition(
            "loss", "BTCUSDT", "LONG", 3000, status="CLOSED", closed_at_ms=now-1,
            realised_pnl=-300, desk="QUANT")
        engine._positions["pending"] = PaperPosition(
            "pending", "ETHUSDT", "SHORT", 200, status="EXIT_PENDING",
            entry_price=100, mark_price=100, desk="SUPERHUMAN")
        engine._record_verified_equity_marks(now)
        assert store.get_paper_equity_evidence("OVERMIND", now)["peak"] is None
        assert store.get_paper_equity_evidence("QUANT", now)["peak"] == 9700
        assert store.get_circuit_breakers()["QUANT"]["is_active"]
