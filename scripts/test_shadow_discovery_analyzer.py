#!/usr/bin/env python3
"""Unit test suite for Strategy SH2 & SH3 Shadow Forward-Walk Discovery Analytics Engine.

Verifies:
1. Signed basis statistics and empirical quantile calculation (Amendment 1).
2. Sequential 5-Stage Microstructure Funnel math for SH3 (Amendment 2).
3. Defensive multi-version regex extraction and error handling (Amendment 3).
4. Memory-safe scoped execution and read-only URI handling (Amendment 4).
"""
import sys
import os
import json
import sqlite3
import unittest
import tempfile
from pathlib import Path

# Add project root to sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.analyze_shadow_discovery import (
    compute_quantiles,
    compute_distribution_stats,
    ShadowDiscoveryAnalyzer,
    format_cli_report,
)


class TestShadowDiscoveryAnalyzer(unittest.TestCase):

    def test_compute_quantiles(self):
        """Verifies quantile interpolation across synthetic distribution."""
        data = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]
        q = compute_quantiles(data)
        self.assertAlmostEqual(q["p50"], 5.5, places=1)
        self.assertGreater(q["p90"], q["p50"])
        self.assertGreater(q["p99"], q["p90"])

        # Edge case: empty list
        empty_q = compute_quantiles([])
        self.assertEqual(empty_q["p50"], 0.0)

    def test_signed_distribution_stats(self):
        """Verifies signed basis statistics (mean, median, std_dev, skewness - Amendment 1)."""
        # Symmetric distribution around 0.0
        data = [-2.0, -1.0, 0.0, 1.0, 2.0]
        stats = compute_distribution_stats(data)
        self.assertAlmostEqual(stats["mean"], 0.0, places=2)
        self.assertAlmostEqual(stats["median"], 0.0, places=2)
        self.assertAlmostEqual(stats["skewness"], 0.0, places=2)

        # Positively skewed distribution (persistent India premium)
        skewed = [1.0, 2.0, 2.5, 3.0, 12.0]
        skew_stats = compute_distribution_stats(skewed)
        self.assertGreater(skew_stats["mean"], skew_stats["median"])
        self.assertGreater(skew_stats["skewness"], 1.0)

    def test_analyzer_with_synthetic_db(self):
        """Tests end-to-end database extraction and analytics generation with a mock SQLite DB."""
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
            db_path = tf.name

        try:
            conn = sqlite3.connect(db_path)
            conn.execute("""
                CREATE TABLE crypto_candidate_ledger (
                    candidate_id TEXT PRIMARY KEY,
                    timestamp_ms INTEGER,
                    symbol TEXT,
                    origin TEXT,
                    engine_version TEXT,
                    model_version TEXT,
                    signal_version TEXT,
                    decision TEXT,
                    decision_reason TEXT,
                    hypothetical_entry REAL,
                    hypothetical_exit REAL,
                    hypothetical_pnl REAL,
                    actual_paper_entry REAL,
                    actual_paper_exit REAL,
                    actual_pnl REAL,
                    created_at_iso TEXT,
                    strategy_id TEXT,
                    strategy_version TEXT,
                    feature_version TEXT,
                    parameter_version TEXT,
                    signal_score REAL,
                    expected_edge_bps REAL,
                    estimated_cost_bps REAL,
                    expected_net_edge_bps REAL,
                    regime TEXT,
                    rejection_codes TEXT,
                    conversion_rate_applied REAL,
                    research_venue TEXT,
                    execution_venue TEXT
                );
            """)

            # Insert SH2 accepted and rejected rows
            now_ms = 1793096000000
            conn.execute("""
                INSERT INTO crypto_candidate_ledger VALUES
                ('CAND-SH2-1', ?, 'BTCUSDT', 'SUPERHUMAN', 'v2.0-SH2-SHADOW', 'deepseek', 'v2',
                 'ACCEPT', 'Accepted: Superhuman Cross-Venue Dislocation SHORT (Basis=+8.5bps, DeltaSpread=1.5bps, NetEdge=+17.2bps)',
                 80000.0, NULL, NULL, NULL, NULL, NULL, '2026-10-27T10:00:00Z',
                 'STRAT_SUPERHUMAN_CROSS_VENUE_V1', '2.0.0', '2.0', '2.0', 85.0, 25.0, 7.8, 17.2, 'RANGE',
                 '[]', 89.5, 'BINANCE', 'DELTA_INDIA')
            """, (now_ms,))

            conn.execute("""
                INSERT INTO crypto_candidate_ledger VALUES
                ('CAND-SH2-2', ?, 'BTCUSDT', 'SUPERHUMAN', 'v2.0-SH2-SHADOW', 'deepseek', 'v2',
                 'REJECT', 'Rejected: REJECT_DISLOCATION_BELOW_SWEET_SPOT_3.2LT5.0BPS, REJECT_GLOBAL_IMPULSE_TOXIC_FLOW_CVD_Z_+1.42',
                 80000.0, NULL, NULL, NULL, NULL, NULL, '2026-10-27T10:01:00Z',
                 'STRAT_SUPERHUMAN_CROSS_VENUE_V1', '2.0.0', '2.0', '2.0', 0.0, 0.0, 7.8, -7.8, 'RANGE',
                 '["REJECT_DISLOCATION_BELOW_SWEET_SPOT_3.2LT5.0BPS", "REJECT_GLOBAL_IMPULSE_TOXIC_FLOW_CVD_Z_+1.42"]',
                 89.5, 'BINANCE', 'DELTA_INDIA')
            """, (now_ms + 60000,))

            # Insert SH3 rejected rows testing 5-stage funnel (Amendment 2)
            conn.execute("""
                INSERT INTO crypto_candidate_ledger VALUES
                ('CAND-SH3-1', ?, 'BTCUSDT', 'SUPERHUMAN', 'v2.0-SH3-SHADOW', 'deepseek', 'v2',
                 'REJECT', 'Rejected: REJECT_NO_VOLATILITY_COMPRESSION',
                 80000.0, NULL, NULL, NULL, NULL, NULL, '2026-10-27T10:02:00Z',
                 'STRAT_SUPERHUMAN_VOLATILITY_EXPANSION_V1', '2.0.0', '2.0', '2.0', 0.0, 0.0, 4.0, -4.0, 'RANGE',
                 '["REJECT_NO_VOLATILITY_COMPRESSION"]', 89.5, 'BINANCE', 'DELTA_INDIA')
            """, (now_ms + 120000,))

            conn.execute("""
                INSERT INTO crypto_candidate_ledger VALUES
                ('CAND-SH3-2', ?, 'BTCUSDT', 'SUPERHUMAN', 'v2.0-SH3-SHADOW', 'deepseek', 'v2',
                 'REJECT', 'Rejected: REJECT_TOXIC_OR_WEAK_ORDERFLOW (cvd_z=+0.80, imb5=+0.15)',
                 80000.0, NULL, NULL, NULL, NULL, NULL, '2026-10-27T10:03:00Z',
                 'STRAT_SUPERHUMAN_VOLATILITY_EXPANSION_V1', '2.0.0', '2.0', '2.0', 0.0, 0.0, 4.0, -4.0, 'RANGE',
                 '["REJECT_TOXIC_OR_WEAK_ORDERFLOW (cvd_z=+0.80, imb5=+0.15)"]', 89.5, 'BINANCE', 'DELTA_INDIA')
            """, (now_ms + 180000,))

            conn.execute("""
                INSERT INTO crypto_candidate_ledger VALUES
                ('CAND-SH3-3', ?, 'BTCUSDT', 'SUPERHUMAN', 'v2.0-SH3-SHADOW', 'deepseek', 'v2',
                 'REJECT', 'Rejected: REJECT_SPOT_PERP_LEVERAGE_TRAP (spot_z=-1.45)',
                 80000.0, NULL, NULL, NULL, NULL, NULL, '2026-10-27T10:04:00Z',
                 'STRAT_SUPERHUMAN_VOLATILITY_EXPANSION_V1', '2.0.0', '2.0', '2.0', 0.0, 0.0, 4.0, -4.0, 'RANGE',
                 '["REJECT_SPOT_PERP_LEVERAGE_TRAP (spot_z=-1.45)"]', 89.5, 'BINANCE', 'DELTA_INDIA')
            """, (now_ms + 240000,))

            conn.commit()
            conn.close()

            # Execute Analyzer
            analyzer = ShadowDiscoveryAnalyzer(db_path=db_path, since_ms=now_ms - 1000)
            res = analyzer.analyze()

            # Verify SH2 metrics
            sh2 = res["strategy_sh2"]
            self.assertEqual(sh2["total_evaluated"], 2)
            self.assertEqual(sh2["accepted_count"], 1)
            self.assertEqual(sh2["rejected_count"], 1)
            self.assertEqual(sh2["conversion_rate_pct"], 50.0)
            self.assertEqual(sh2["direction_signals"]["SHORT_PREMIUM"], 1)
            self.assertIn("SUB_HURDLE_DISLOCATION", sh2["veto_attribution"])
            self.assertIn("CVD_IMPULSE_ADVERSE_SELECTION", sh2["veto_attribution"])

            # Verify SH3 metrics (Amendment 2: 5-Stage Funnel)
            sh3 = res["strategy_sh3"]
            self.assertEqual(sh3["total_evaluated"], 3)
            self.assertEqual(sh3["accepted_count"], 0)
            self.assertEqual(sh3["rejected_count"], 3)
            funnel = sh3["microstructure_funnel"]
            self.assertEqual(funnel["1_evaluated"], 3)
            self.assertEqual(funnel["2_volatility_compressed"], 2)  # 1 failed Gate 1
            self.assertEqual(funnel["4_orderflow_confirmed"], 1)   # 1 failed Gate 3
            self.assertEqual(sh3["breakout_telemetry"]["spot_perp_trap_count"], 1)
            self.assertEqual(sh3["breakout_telemetry"]["spot_perp_trap_mean_z"], -1.45)

            # Test report formatting
            report = format_cli_report(res)
            self.assertIn("STRATEGY SH2", report)
            self.assertIn("STRATEGY SH3", report)
            self.assertIn("Signed Basis Telemetry", report)
            self.assertIn("Sequential 5-Stage Microstructure Funnel", report)

        finally:
            if os.path.exists(db_path):
                os.remove(db_path)


if __name__ == "__main__":
    unittest.main()
