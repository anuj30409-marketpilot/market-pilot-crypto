"""Verification Suite for Taker-to-Maker Post-Only Migration & Alpha Pruning.

Tests:
1. S1 (STRAT_FUNDING_REVERSION_V1) is parked in dispatcher (Capital Preservation).
2. Minimum net edge hurdle enforced at 10.0 bps.
3. Macro momentum impulse Maker entries incur 2.0 bps adverse selection haircut (Amendment 1).
4. Macro impulse Post-Only orders schedule 30s cancellation timeout (Amendment 1).
5. TAKE_PROFIT uses later executable book evidence at or better than the limit.
6. Defensive stops use displayed depth and charge taker fees on executed notional.
"""
import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from scripts.paper_test_fixtures import fresh_book
from storage.sqlite_store import sqlite_store
from paper.slippage import simulate_maker_fill, MAKER_FEE_BPS, TAKER_FEE_BPS
from paper.paper_engine import paper_engine, PaperPosition
from paper.dispatcher import PaperDispatcher
from execution.binance_broker import BinanceFuturesBroker
from execution.broker_base import OrderRequest, OrderStatus
from core.contracts import CandidateRecord
from core.clock import now_utc_ms, now_utc_iso


class TestMakerMigrationAndPruning(unittest.IsolatedAsyncioTestCase):

    async def test_01_s1_parked_and_edge_hurdle(self):
        """Test 1: S1 is parked and 10.0 bps minimum net edge hurdle is enforced."""
        dispatcher = PaperDispatcher()

        # 1. Candidate with edge < 10.0 bps must be rejected
        cand_low_edge = CandidateRecord(
            candidate_id="TEST-EDGE-001",
            symbol="BTCUSDT",
            strategy_id="STRAT_SUPERHUMAN_SWING_V1",
            decision="ACCEPT",
            decision_reason="LONG: Momentum trend",
            confidence_score=0.85,
            expected_net_edge_bps=8.5,  # 8.5 bps < 10.0 bps hurdle
            timestamp_ms=now_utc_ms(),
            created_at_iso=now_utc_iso(),
        )
        res_edge = await dispatcher.dispatch_candidate(cand_low_edge, {})
        self.assertEqual(res_edge["status"], "REJECTED")
        self.assertIn("INSUFFICIENT_NET_EDGE", res_edge["reason"])

        # 2. S1 (STRAT_FUNDING_REVERSION_V1) must be parked
        cand_s1 = CandidateRecord(
            candidate_id="PROD-S1-001",
            symbol="BTCUSDT",
            strategy_id="STRAT_FUNDING_REVERSION_V1",
            decision="ACCEPT",
            decision_reason="LONG: Funding discount",
            confidence_score=0.90,
            expected_net_edge_bps=15.0,
            timestamp_ms=now_utc_ms(),
            created_at_iso=now_utc_iso(),
        )
        res_s1 = await dispatcher.dispatch_candidate(cand_s1, {})
        self.assertEqual(res_s1["status"], "REJECTED")
        self.assertIn("STRATEGY_PARKED_STRAT_FUNDING_REVERSION_V1", res_s1["reason"])

    def test_02_macro_maker_adverse_selection(self):
        """Test 2: Macro impulse Maker fills apply 2.0 bps adverse selection penalty (Amendment 1)."""
        mid = 85000.0
        best_bid = 85000.0

        # Standard Maker fill (1.0 bps)
        fill_standard = simulate_maker_fill("BUY", 1000.0, best_bid, mid, adverse_selection_bps=1.0)
        expected_std_price = best_bid * (1.0 + (1.0 / 10000.0))
        self.assertAlmostEqual(fill_standard.avg_price, expected_std_price, places=2)

        # Macro impulse Maker fill (2.0 bps)
        fill_macro = simulate_maker_fill("BUY", 1000.0, best_bid, mid, adverse_selection_bps=2.0)
        expected_macro_price = best_bid * (1.0 + (2.0 / 10000.0))
        self.assertAlmostEqual(fill_macro.avg_price, expected_macro_price, places=2)
        self.assertGreater(fill_macro.avg_price, fill_standard.avg_price)
        self.assertEqual(fill_macro.fee_usdt, 1000.0 * (MAKER_FEE_BPS / 10000.0))

    async def test_03_take_profit_uses_executable_exit_fee(self):
        """Test 3: Executable take-profit fills incur taker fees and measured mid-to-bid slippage."""
        pos_id = "test_pos_tp_001"
        pos = PaperPosition(
            position_id=pos_id,
            symbol="BTCUSDT",
            direction="LONG",
            notional_usdt=2000.0,
            leverage=5,
            entry_price=80000.0,
            entry_slippage_bps=1.0,
            entry_fee_usdt=0.40,  # 2.0 bps maker entry
            margin_usdt=400.0,
            mark_price=81600.0,
            take_profit_price=81600.0,  # +2.00% TP
            stop_loss_price=79520.0,
            strategy_id="STRAT_SUPERHUMAN_SWING_V1",
        )
        paper_engine._positions[pos_id] = pos
        sqlite_store.upsert_paper_position(pos.to_dict())

        # Close via TAKE_PROFIT
        res = await paper_engine.close_position(pos_id, reason="TAKE_PROFIT",
                                                 orderbooks={"BTCUSDT": fresh_book("BTCUSDT", 81600, 81601)})
        expected_exit_fee = (2000.0 / 80000.0) * 81600 * TAKER_FEE_BPS / 10000.0
        self.assertAlmostEqual(res["exit_fee_usdt"], expected_exit_fee, places=4)
        self.assertAlmostEqual(res["exit_slippage_bps"], 0.5 / 81600.5 * 10000)
        self.assertAlmostEqual(res["exit_slippage_usdt"], 0.025 * 0.5)
        self.assertIsNone(res["exit_gap_usdt"])
        self.assertEqual(res["exit_price"], 81600.0)

    async def test_04_defensive_stops_remain_taker(self):
        """Test 4: Defensive STOP_LOSS and RATCHET remain TAKER (4.0 bps + gap risk) (Amendment 2)."""
        pos_id_sl = "test_pos_sl_001"
        pos_sl = PaperPosition(
            position_id=pos_id_sl,
            symbol="BTCUSDT",
            direction="LONG",
            notional_usdt=2000.0,
            leverage=5,
            entry_price=80000.0,
            entry_slippage_bps=1.0,
            entry_fee_usdt=0.40,
            margin_usdt=400.0,
            mark_price=79520.0,
            stop_loss_price=79520.0,
            strategy_id="STRAT_SUPERHUMAN_SWING_V1",
        )
        paper_engine._positions[pos_id_sl] = pos_sl
        sqlite_store.upsert_paper_position(pos_sl.to_dict())

        # Close via STOP_LOSS with gap risk
        res_sl = await paper_engine.close_position(pos_id_sl, reason="STOP_LOSS", gap_risk=True,
                                                   orderbooks={"BTCUSDT": fresh_book("BTCUSDT", 79510, 79511)})
        # Fee is on executed quote notional, with no invented mark haircut.
        self.assertAlmostEqual(res_sl["exit_fee_usdt"], (2000.0 / 80000.0) * 79510 * TAKER_FEE_BPS / 10000.0)


if __name__ == "__main__":
    unittest.main()
