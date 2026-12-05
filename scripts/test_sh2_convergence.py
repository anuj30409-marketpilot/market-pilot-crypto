#!/usr/bin/env python3
"""Unit & Integration Test Suite for Modernized Strategy SH2 (Phase 3).

Verifies:
1. Tradeable basis sweet spot: max(5.0, delta_spread + 2.0) <= |dislocation| <= 12.0 bps (Amendment 5).
2. Global CVD impulse veto: rejects if |CVD_z| > 1.0σ (asymmetric adverse selection defense).
3. Directional convergence: Delta premium -> SHORT, Delta discount -> LONG.
4. Payoff economics: Net edge hurdle >= 5.0 bps and > 1.30:1 net payoff ratio.
5. Dispatcher Shadow Evaluation Mode (Amendment 1: FM-5 sample preservation).
"""
import sys
import unittest
import asyncio
from pathlib import Path
from unittest.mock import MagicMock, patch

# Add project root to sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.contracts import DerivativesState, OrderbookSnapshot, CandidateRecord
from strategies.superhuman_evaluator import evaluate_superhuman_cross_venue, SH2_ID
from paper.dispatcher import paper_dispatcher


class TestSH2Convergence(unittest.TestCase):

    def _create_mock_state(self, cvd_z: float = 0.2):
        deriv = DerivativesState(
            symbol="BTCUSDT",
            mark_price=80000.0,
            index_price=80000.0,
            basis_bps=0.0,
            open_interest=5000.0,
            funding_rate=0.0001,
            funding_zscore_7d=0.2,
            cvd_1m=10.0,
            taker_buy_ratio_1m=0.52,
            quarantine_state="NORMAL",
            state_time_ms=1793099000000,
            created_at_iso="2026-10-27T10:00:00Z",
            cvd_notional_usd_zscore=cvd_z,
            regime="RANGE",
        )
        ob = OrderbookSnapshot(
            symbol="BTCUSDT",
            market_type="FUTURES",
            best_bid=79998.0,
            best_ask=80002.0,
            mid_price=80000.0,
            microprice=80000.0,
            spread=4.0,
            spread_bps=0.5,
            microprice_edge_bps=0.2,
            bid_depth_5=10.0,
            ask_depth_5=10.0,
            imbalance_5=0.1,
            update_id=12345,
            event_time_ms=1793099000000,
            received_at_ms=1793099000000,
        )
        return deriv, ob

    @patch("strategies.superhuman_evaluator.parity_engine.evaluate_parity")
    def test_sh2_delta_premium_convergence_short(self, mock_parity):
        """Verifies Delta premium (+8.0 bps) triggers SHORT signal within sweet spot."""
        mock_parity.return_value = (
            True,
            "PARITY_VERIFIED",
            {
                "binance_mark": 80000.0,
                "delta_mark": 80064.0,  # +8.0 bps premium
                "delta_spread_bps": 1.5,
                "dislocation_bps": 8.0,
            }
        )

        deriv, ob = self._create_mock_state(cvd_z=0.3)
        cand = evaluate_superhuman_cross_venue(deriv, ob)

        self.assertEqual(cand.decision, "ACCEPT")
        self.assertIn("SHORT", cand.decision_reason)
        self.assertIn("discovery only", cand.decision_reason)
        self.assertIn("no paired hedge", cand.decision_reason)
        self.assertIn("HeuristicNetEdge=", cand.decision_reason)
        self.assertIsNone(cand.hypothetical_entry)
        self.assertEqual(cand.strategy_id, SH2_ID)
        self.assertEqual(cand.engine_version, "v2.0-SH2-SHADOW")
        self.assertGreater(cand.expected_net_edge_bps, 5.0)

    @patch("strategies.superhuman_evaluator.parity_engine.evaluate_parity")
    def test_sh2_delta_discount_convergence_long(self, mock_parity):
        """Verifies Delta discount (-8.0 bps) triggers LONG signal within sweet spot."""
        mock_parity.return_value = (
            True,
            "PARITY_VERIFIED",
            {
                "binance_mark": 80000.0,
                "delta_mark": 79936.0,  # -8.0 bps discount
                "delta_spread_bps": 1.5,
                "dislocation_bps": 8.0,
            }
        )

        deriv, ob = self._create_mock_state(cvd_z=-0.4)
        cand = evaluate_superhuman_cross_venue(deriv, ob)

        self.assertEqual(cand.decision, "ACCEPT")
        self.assertIn("LONG", cand.decision_reason)
        self.assertEqual(cand.strategy_id, SH2_ID)

    @patch("strategies.superhuman_evaluator.parity_engine.evaluate_parity")
    def test_sh2_global_impulse_veto_amendment_5(self, mock_parity):
        """Verifies aggressive global CVD impulse (|z| > 1.0) vetoes trade to prevent toxic adverse selection."""
        mock_parity.return_value = (
            True,
            "PARITY_VERIFIED",
            {
                "binance_mark": 80000.0,
                "delta_mark": 80064.0,  # +8.0 bps premium
                "delta_spread_bps": 1.5,
                "dislocation_bps": 8.0,
            }
        )

        # Severe negative CVD dump on Binance (z = -1.85)
        deriv, ob = self._create_mock_state(cvd_z=-1.85)
        cand = evaluate_superhuman_cross_venue(deriv, ob)

        self.assertEqual(cand.decision, "REJECT")
        self.assertTrue(any("REJECT_GLOBAL_IMPULSE_TOXIC_FLOW" in r for r in cand.rejection_codes))

    @patch("strategies.superhuman_evaluator.parity_engine.evaluate_parity")
    def test_sh2_dislocation_boundary_sweet_spot(self, mock_parity):
        """Verifies rejection when dislocation is below min hurdle or exceeds max safety buffer."""
        # Case A: 2.0 bps dislocation (below 5.0 bps min hurdle)
        mock_parity.return_value = (
            True, "PARITY_VERIFIED",
            {"binance_mark": 80000.0, "delta_mark": 80016.0, "delta_spread_bps": 1.5, "dislocation_bps": 2.0}
        )
        deriv, ob = self._create_mock_state(cvd_z=0.1)
        cand_low = evaluate_superhuman_cross_venue(deriv, ob)
        self.assertEqual(cand_low.decision, "REJECT")
        self.assertTrue(any("BELOW_SWEET_SPOT" in r for r in cand_low.rejection_codes))

        # Case B: 14.0 bps dislocation (exceeds 12.0 bps max buffer)
        mock_parity.return_value = (
            True, "PARITY_VERIFIED",
            {"binance_mark": 80000.0, "delta_mark": 80112.0, "delta_spread_bps": 1.5, "dislocation_bps": 14.0}
        )
        cand_high = evaluate_superhuman_cross_venue(deriv, ob)
        self.assertEqual(cand_high.decision, "REJECT")
        self.assertTrue(any("EXCEEDS_MAX_BUFFER" in r for r in cand_high.rejection_codes))

    def test_dispatcher_shadow_discovery_mode_amendment_1(self):
        """Verifies dispatcher locks capital for SH2, preserving FM-5 Epoch 2 sample integrity."""
        async def run_test():
            cand = CandidateRecord(
                candidate_id="CAND-SH2-TEST-01",
                timestamp_ms=1793099000000,
                symbol="BTCUSDT",
                origin="SUPERHUMAN",
                strategy_id=SH2_ID,
                strategy_version="1.0.0",
                decision="ACCEPT",
                direction="SHORT",
                decision_reason="Accepted: Superhuman Cross-Venue Dislocation SHORT",
                expected_net_edge_bps=12.0,
                created_at_iso="2026-10-27T10:00:00Z",
            )
            mock_books = {"BTCUSDT": MagicMock()}

            from scripts._strategy_test_fixtures import authorized_runtime_fixture
            with authorized_runtime_fixture():
                res = await paper_dispatcher.dispatch_candidate(cand, mock_books)
            self.assertEqual(res["status"], "SHADOW_RECORDED")
            self.assertEqual(res["reason"], "SH2_SHADOW_DISCOVERY_ACTIVE_PER_FM5")

        asyncio.run(run_test())


if __name__ == "__main__":
    unittest.main()
