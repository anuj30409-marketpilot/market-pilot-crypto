#!/usr/bin/env python3
"""Unit & Integration Test Suite for Modernized Strategy SH3 (Volatility Squeeze Expansion).

Verifies:
1. Volatility compression detection: Bollinger Bands (20, 2.0σ) compressed inside Keltner Channels (20, 1.5 ATR).
2. Compression streak invariant: Requires prior compression streak before breakout.
3. Directional orderflow confirmation: CVD |z| >= 1.50σ and book imbalance |I_5| >= 0.35.
4. Spot-Perp divergence shield: Rejection of leverage-driven breakouts lacking spot backing.
5. Parity veto: INV-CRYPTO-021 compliance check.
6. Dispatcher Shadow Evaluation Mode: FM-5 capital preservation with negative proof logging.
"""
import sys
import unittest
import asyncio
from pathlib import Path
from unittest.mock import MagicMock, patch

# Add project root to sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.contracts import DerivativesState, OrderbookSnapshot, CandidateRecord
from strategies.superhuman_evaluator import evaluate_superhuman_vol_expansion, SH3_ID

EVAL_MS = 1_793_099_040_000
from paper.dispatcher import paper_dispatcher


class MockTracker:
    def __init__(self, closes, highs=None, lows=None, spot_z=0.0):
        self.recent_closes = closes
        self.recent_highs = highs or [c + 20.0 for c in closes]
        self.recent_lows = lows or [c - 20.0 for c in closes]
        self._spot_z = spot_z
        start = EVAL_MS - len(closes) * 60_000
        self.recent_final_minutes = {
            start + i * 60_000: (c, h, l, 100.0, start + (i + 1) * 60_000)
            for i, (c, h, l) in enumerate(zip(self.recent_closes, self.recent_highs, self.recent_lows))
        }

    def compute_spot_perp_divergence_z(self):
        return self._spot_z


class TestSH3Squeeze(unittest.TestCase):

    def setUp(self):
        clock = patch("strategies.superhuman_evaluator.now_utc_ms", return_value=EVAL_MS)
        clock.start()
        self.addCleanup(clock.stop)

    def _create_mock_state(self, cvd_z: float = 1.6, imb_5: float = 0.40, mid_price: float = 80000.0):
        deriv = DerivativesState(
            symbol="BTCUSDT",
            mark_price=mid_price,
            index_price=mid_price,
            basis_bps=0.0,
            open_interest=5000.0,
            funding_rate=0.0001,
            funding_zscore_7d=0.2,
            cvd_1m=10.0,
            taker_buy_ratio_1m=0.55,
            quarantine_state="NORMAL",
            state_time_ms=1793099000000,
            created_at_iso="2026-10-27T10:00:00Z",
            cvd_notional_usd_zscore=cvd_z,
            regime="LOW_VOLATILITY",
        )
        ob = OrderbookSnapshot(
            symbol="BTCUSDT",
            market_type="FUTURES",
            best_bid=mid_price - 2.0,
            best_ask=mid_price + 2.0,
            mid_price=mid_price,
            microprice=mid_price,
            spread=4.0,
            spread_bps=0.5,
            microprice_edge_bps=0.2,
            bid_depth_5=10.0,
            ask_depth_5=10.0,
            imbalance_5=imb_5,
            update_id=12345,
            event_time_ms=1793099000000,
            received_at_ms=1793099000000,
        )
        return deriv, ob

    @patch("strategies.superhuman_evaluator.parity_engine.evaluate_parity")
    def test_sh3_long_squeeze_breakout_accept(self, mock_parity):
        """Verifies clean LONG volatility breakout when price pierces upper Keltner with CVD & book support."""
        mock_parity.return_value = (True, "PARITY_VERIFIED", {"dislocation_bps": 2.0, "delta_spread_bps": 1.0})

        # Generate tightly compressed prices (low std dev) followed by breakout
        base_price = 80000.0
        # 30 bars of tight chop (std ~ 5)
        closes = [base_price + (i % 3) * 5.0 for i in range(30)]
        # Keltner ATR ~ 40, so kc_upper = sma20 + 1.5 * 40 = ~80060
        # Breakout price at 80100 (> kc_upper)
        deriv, ob = self._create_mock_state(cvd_z=1.8, imb_5=0.45, mid_price=80100.0)
        tracker = MockTracker(closes=closes, spot_z=0.5)

        cand = evaluate_superhuman_vol_expansion(deriv, ob, tracker=tracker)

        self.assertEqual(cand.decision, "ACCEPT")
        self.assertIn("LONG", cand.decision_reason)
        self.assertEqual(cand.strategy_id, SH3_ID)
        self.assertEqual(cand.engine_version, "v2.0-SH3-SHADOW")
        self.assertGreaterEqual(cand.expected_net_edge_bps, 50.0)

    @patch("strategies.superhuman_evaluator.parity_engine.evaluate_parity")
    def test_sh3_short_squeeze_breakout_accept(self, mock_parity):
        """Verifies clean SHORT volatility breakout when price pierces lower Keltner with negative CVD & book sell pressure."""
        mock_parity.return_value = (True, "PARITY_VERIFIED", {"dislocation_bps": 2.0, "delta_spread_bps": 1.0})

        base_price = 80000.0
        closes = [base_price + (i % 3) * 5.0 for i in range(30)]
        # Breakout downward price at 79900 (< kc_lower)
        deriv, ob = self._create_mock_state(cvd_z=-1.75, imb_5=-0.42, mid_price=79900.0)
        tracker = MockTracker(closes=closes, spot_z=-0.5)

        cand = evaluate_superhuman_vol_expansion(deriv, ob, tracker=tracker)

        self.assertEqual(cand.decision, "ACCEPT")
        self.assertIn("SHORT", cand.decision_reason)
        self.assertEqual(cand.strategy_id, SH3_ID)
        self.assertEqual(cand.engine_version, "v2.0-SH3-SHADOW")

    @patch("strategies.superhuman_evaluator.parity_engine.evaluate_parity")
    def test_sh3_rejects_weak_orderflow(self, mock_parity):
        """Rejects breakout if CVD z-score is weak (|z| < 1.50) or book imbalance < 0.35."""
        mock_parity.return_value = (True, "PARITY_VERIFIED", {"dislocation_bps": 2.0, "delta_spread_bps": 1.0})

        base_price = 80000.0
        closes = [base_price + (i % 3) * 5.0 for i in range(30)]
        # Price broke out up, but CVD is only +0.8 (weak flow)
        deriv, ob = self._create_mock_state(cvd_z=0.8, imb_5=0.45, mid_price=80100.0)
        tracker = MockTracker(closes=closes)

        cand = evaluate_superhuman_vol_expansion(deriv, ob, tracker=tracker)

        self.assertEqual(cand.decision, "REJECT")
        self.assertIn("REJECT_TOXIC_OR_WEAK_ORDERFLOW", cand.decision_reason)

    @patch("strategies.superhuman_evaluator.parity_engine.evaluate_parity")
    def test_sh3_rejects_spot_divergence_trap(self, mock_parity):
        """Rejects breakout if spot-perp divergence indicates leverage pump with no spot backing (spot_z <= -1.20)."""
        mock_parity.return_value = (True, "PARITY_VERIFIED", {"dislocation_bps": 2.0, "delta_spread_bps": 1.0})

        base_price = 80000.0
        closes = [base_price + (i % 3) * 5.0 for i in range(30)]
        deriv, ob = self._create_mock_state(cvd_z=2.0, imb_5=0.50, mid_price=80100.0)
        tracker = MockTracker(closes=closes, spot_z=-1.45)  # Severe leverage trap divergence

        cand = evaluate_superhuman_vol_expansion(deriv, ob, tracker=tracker)

        self.assertEqual(cand.decision, "REJECT")
        self.assertIn("REJECT_SPOT_PERP_LEVERAGE_TRAP", cand.decision_reason)

    @patch("strategies.superhuman_evaluator.parity_engine.evaluate_parity")
    def test_sh3_rejects_on_parity_veto(self, mock_parity):
        """Rejects entry if cross-venue basis parity is dislocated or Delta is illiquid (INV-CRYPTO-021)."""
        mock_parity.return_value = (False, "PARITY_DELTA_ILLIQUID", {"dislocation_bps": 18.0, "delta_spread_bps": 20.0})

        base_price = 80000.0
        closes = [base_price + (i % 3) * 5.0 for i in range(30)]
        deriv, ob = self._create_mock_state(cvd_z=1.8, imb_5=0.45, mid_price=80100.0)
        tracker = MockTracker(closes=closes)

        cand = evaluate_superhuman_vol_expansion(deriv, ob, tracker=tracker)

        self.assertEqual(cand.decision, "REJECT")
        self.assertIn("REJECT_EXECUTION_UNCERTAINTY_PARITY_DELTA_ILLIQUID", cand.decision_reason)

    @patch("strategies.superhuman_evaluator.parity_engine.evaluate_parity", return_value=(True, "PARITY_VERIFIED", {}))
    def test_sh3_rejects_single_compressed_window_even_with_supported_breakout(self, _):
        from strategies.superhuman_evaluator import _sh3_compression_windows

        closes = [80000.0 + i * 5 for i in range(30)]
        highs = [c + 1 for c in closes]
        lows = [c - 1 for c in closes]
        # Widen only the last range, which must not retroactively increase the
        # ATR used by the previous two compression decisions.
        highs[-1] = closes[-1] + 700
        lows[-1] = closes[-1] - 700
        tracker = MockTracker(closes, highs, lows)
        self.assertEqual([w[0] for w in _sh3_compression_windows(tracker, EVAL_MS)], [False, False, True])
        deriv, ob = self._create_mock_state(cvd_z=1.8, imb_5=0.45, mid_price=80500.0)
        cand = evaluate_superhuman_vol_expansion(deriv, ob, tracker)
        self.assertIn("REJECT_NO_VOLATILITY_COMPRESSION", cand.rejection_codes)
        self.assertNotIn("REJECT_SQUEEZE_NOT_FIRED", cand.rejection_codes)

    @patch("strategies.superhuman_evaluator.parity_engine.evaluate_parity", return_value=(True, "PARITY_VERIFIED", {}))
    def test_sh3_rejects_gap_and_future_receipt_despite_populated_legacy_arrays(self, _):
        deriv, ob = self._create_mock_state(cvd_z=1.8, imb_5=0.45, mid_price=80100.0)
        for mutate in ("gap", "future_receipt"):
            tracker = MockTracker([80000.0 + i % 3 * 5 for i in range(30)])
            key = EVAL_MS - 3 * 60_000
            if mutate == "gap":
                tracker.recent_final_minutes.pop(key)
            else:
                tracker.recent_final_minutes[key] = (*tracker.recent_final_minutes[key][:4], EVAL_MS + 1)
            cand = evaluate_superhuman_vol_expansion(deriv, ob, tracker)
            self.assertEqual(cand.decision, "REJECT")
            self.assertIn("REJECT_INSUFFICIENT_FINAL_CANDLE_EVIDENCE", cand.rejection_codes)

    def test_sh3_dispatcher_shadow_intercept(self):
        """Verifies PaperDispatcher intercepts accepted SH3 candidates and records them in shadow mode without spending capital."""
        now_ms = 1793099000000
        cand = CandidateRecord(
            candidate_id=f"CAND-SH3-BTCUSDT-{now_ms}",
            timestamp_ms=now_ms,
            symbol="BTCUSDT",
            origin="SUPERHUMAN",
            engine_version="v2.0-SH3-SHADOW",
            model_version="deepseek-r1-vol-squeeze",
            signal_version="v2.0",
            decision="ACCEPT",
            direction="LONG",
            decision_reason="Accepted: Superhuman Volatility Squeeze Expansion LONG (Price=80100.00, CVD_z=+1.80, NetEdge=+56.0bps)",
            hypothetical_entry=80102.0,
            strategy_id=SH3_ID,
            strategy_version="1.0.0",
            feature_version="1.0",
            parameter_version="1.0",
            signal_score=85.0,
            expected_edge_bps=60.0,
            estimated_cost_bps=4.0,
            expected_net_edge_bps=56.0,
            regime="LOW_VOLATILITY",
            rejection_codes=[],
            conversion_rate_applied=90.0,
            research_venue="BINANCE",
            execution_venue="DELTA_INDIA",
            created_at_iso="2026-10-27T10:00:00Z",
        )

        from scripts._strategy_test_fixtures import authorized_runtime_fixture
        with authorized_runtime_fixture():
            res = asyncio.run(paper_dispatcher.dispatch_candidate(cand, {}))
        self.assertEqual(res["status"], "SHADOW_RECORDED")
        self.assertEqual(res["reason"], "SH3_SHADOW_DISCOVERY_ACTIVE_PER_FM5")

    @patch("strategies.superhuman_evaluator.parity_engine.evaluate_parity")
    def test_sh3_cold_start_under_25_bars(self, mock_parity):
        """Cold start (<25 final bars) must reject with an explicit evidence reason."""
        mock_parity.return_value = (True, "PARITY_VERIFIED", {"dislocation_bps": 1.0, "delta_spread_bps": 1.0})
        deriv, ob = self._create_mock_state(cvd_z=0.5, imb_5=0.1, mid_price=80000.0)
        tracker = MockTracker(closes=[80000.0, 80005.0, 80010.0])

        cand = evaluate_superhuman_vol_expansion(deriv, ob, tracker=tracker)
        self.assertEqual(cand.decision, "REJECT")
        self.assertIn("REJECT_INSUFFICIENT_FINAL_CANDLE_EVIDENCE", cand.rejection_codes)


if __name__ == "__main__":
    unittest.main()
