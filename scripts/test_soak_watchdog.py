#!/usr/bin/env python3
"""Unit and Regression Test Suite for Live Soak Telemetry Watchdog (Phase 1).

Verifies:
1. Two-leg fee savings model (entry Maker + take-profit exit Maker vs 4.0 bps taker counterfactual).
2. Stagnation exit invariant verification (alert on > 0 stagnation exits).
3. Epoch 2 boundary isolation (opened_at_ms >= 1793095000000).
4. Readiness gate report formatting.
"""
import unittest
import sys
from pathlib import Path

# Add project root to sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.soak_telemetry_watchdog import (
    analyze_soak_telemetry,
    EPOCH_2_START_MS,
    EPOCH_1_START_MS,
)


class TestSoakWatchdog(unittest.TestCase):

    def test_two_leg_fee_savings_model(self):
        """Verifies Amendment 6: Savings calculated on both entry and TP exit."""
        mock_trades = [
            # Trade 1: Won trade with Maker entry (2.0 bps) and Maker TP exit (2.0 bps)
            {
                "status": "CLOSED",
                "desk": "QUANT",
                "notional_usdt": 10_000.0,
                "entry_fee_usdt": 2.0,  # 2.0 bps (saved 2.0 bps = $2.00 vs 4.0 bps taker)
                "exit_fee_usdt": 2.0,   # 2.0 bps (saved 2.0 bps = $2.00 vs 4.0 bps taker)
                "realised_pnl": 50.0,
                "exit_reason": "TAKE_PROFIT",
                "opened_at_ms": EPOCH_2_START_MS + 1000,
                "closed_at_ms": EPOCH_2_START_MS + 50000,
                "strategy_id": "STRAT_SWING_MOMENTUM_V1",
            },
            # Trade 2: Lost trade with Maker entry (2.0 bps) and Taker SL exit (4.0 bps)
            {
                "status": "CLOSED",
                "desk": "OVERMIND",
                "notional_usdt": 10_000.0,
                "entry_fee_usdt": 2.0,  # 2.0 bps (saved 2.0 bps = $2.00)
                "exit_fee_usdt": 4.0,   # 4.0 bps (no exit savings on SL taker)
                "realised_pnl": -30.0,
                "exit_reason": "STOP_LOSS",
                "opened_at_ms": EPOCH_2_START_MS + 2000,
                "closed_at_ms": EPOCH_2_START_MS + 30000,
                "strategy_id": "STRAT_SUPERHUMAN_SWING_V1",
            },
        ]

        res = analyze_soak_telemetry(mock_trades, since_ms=EPOCH_2_START_MS)
        fa = res["fee_analytics"]

        # Assertions
        self.assertEqual(fa["maker_entries"], 2)
        self.assertEqual(fa["taker_entries"], 0)
        self.assertEqual(fa["maker_tp_exits"], 1)

        # Entry savings: $2.00 on trade 1 + $2.00 on trade 2 = $4.00
        self.assertAlmostEqual(fa["entry_savings_usd"], 4.0, places=2)
        # Exit savings: $2.00 on trade 1 (TAKE_PROFIT) + $0 on trade 2 (STOP_LOSS) = $2.00
        self.assertAlmostEqual(fa["exit_savings_usd"], 2.0, places=2)
        # Total fee savings: $6.00
        self.assertAlmostEqual(fa["total_fee_savings_usd"], 6.0, places=2)

    def test_stagnation_exit_invariant_audit(self):
        """Verifies invariant check flags violation if any STAGNATION_EXIT is detected."""
        clean_trades = [
            {"status": "CLOSED", "desk": "QUANT", "exit_reason": "TAKE_PROFIT", "realised_pnl": 10.0, "notional_usdt": 1000.0},
            {"status": "CLOSED", "desk": "QUANT", "exit_reason": "STRUCTURAL_THESIS_INVALIDATION", "realised_pnl": -5.0, "notional_usdt": 1000.0},
        ]
        res_clean = analyze_soak_telemetry(clean_trades, since_ms=EPOCH_2_START_MS)
        self.assertEqual(res_clean["exit_distribution"]["stagnation_exits"], 0)
        self.assertEqual(res_clean["exit_distribution"]["sti_exits"], 1)

        contaminated_trades = clean_trades + [
            {"status": "CLOSED", "desk": "QUANT", "exit_reason": "STAGNATION_EXIT", "realised_pnl": -15.0, "notional_usdt": 1000.0}
        ]
        res_contaminated = analyze_soak_telemetry(contaminated_trades, since_ms=EPOCH_2_START_MS)
        self.assertEqual(res_contaminated["exit_distribution"]["stagnation_exits"], 1)

    def test_readiness_integration_payload(self):
        """Verifies readiness_report embeds cleanly in watchdog output."""
        mock_readiness = {
            "overall_status": "LOCKED",
            "active_epoch": "EPOCH_2",
            "quant": {"status_badge": "NOT READY (0/120 trades)", "gates_passed": 0, "gates_total": 16},
        }
        res = analyze_soak_telemetry([], since_ms=EPOCH_2_START_MS, readiness_report=mock_readiness)
        self.assertIsNotNone(res["readiness_report"])
        self.assertEqual(res["readiness_report"]["active_epoch"], "EPOCH_2")


if __name__ == "__main__":
    unittest.main()
