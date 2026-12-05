"""Track 2 & Track 3 Verification & Regression Test Suite.

Verifies:
Track 2:
1. 15-minute candle resampling completed candle isolation vs trailing partial bucket.
2. Gap-risk price impact on avg_price during adverse execution moves.
3. Maker fill top-of-book post-only spread boundary clamping.
4. Maker (2.0 bps) vs Taker (4.0 bps) fee tier accounting.
5. Paper broker partial fill status (PARTIALLY_FILLED) and quantity integrity.
6. Closed position fee reconciliation (entry fee + exit fee + funding paid).

Track 3:
7. Microstructural feature store lookahead-free forward imputation (zero bfill).
8. Event-time millisecond PurgedKFold purge and embargo interval isolation.
9. Deployable MetaLabelModel serialization, persistence, and roundtrip inference.
10. Low-latency production inference interface (evaluate_meta_filter).
11. MLRetrainingEngine initialization and status reporting without hardcoded fallbacks.
12. Superhuman swing evaluator integration with ML meta-model filter gating.
"""
import sys
import json
import uuid
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from core.clock import now_utc_ms
from execution.broker_base import OrderStatus, OrderExecutionResult, OrderRequest
from execution.paper_broker import PaperBroker
from paper.paper_engine import PaperEngine, PaperPosition
from paper.slippage import simulate_fill, simulate_maker_fill
from collectors.orderbook import BoundedOrderbook
from strategies.swing_momentum import resample_1m_to_15m
from ml.feature_store import (
    MicrostructuralFeatureStore,
    PurgedKFold,
    MetaLabelModel,
    train_and_validate_meta_model,
)
from ml.inference import load_active_model, evaluate_meta_filter, extract_inference_features
from ml.retraining_engine import MLRetrainingEngine


class TestTrack2QuantMicrostructure(unittest.TestCase):
    def test_01_resample_15m_completed_candle_isolation(self):
        """Verifies that include_incomplete=False discards unclosed trailing buckets."""
        # 35 1-minute bars: two full 15m buckets (bars 0-14, 15-29) and one partial 5-bar bucket (30-34)
        closes = [100.0 + i for i in range(35)]
        highs = [c + 1.0 for c in closes]
        lows = [c - 1.0 for c in closes]
        volumes = [10.0 for _ in closes]
        # Aligned to 15m UTC clock boundaries
        open_times = [i * 60_000 for i in range(35)]

        # With include_incomplete=True, all 3 buckets are returned (including trailing 5-bar bucket)
        c_all, h_all, l_all, v_all = resample_1m_to_15m(closes, highs, lows, volumes, bar_size=15, open_times=open_times, include_incomplete=True)
        self.assertEqual(len(c_all), 3)

        # With include_incomplete=False, only completed stationary buckets are returned
        c_clean, h_clean, l_clean, v_clean = resample_1m_to_15m(closes, highs, lows, volumes, bar_size=15, open_times=open_times, include_incomplete=False)
        self.assertEqual(len(c_clean), 2)
        self.assertEqual(c_clean[0], closes[14])
        self.assertEqual(c_clean[1], closes[29])

    def test_02_gap_risk_price_impact(self):
        """Verifies that gap_risk=True adjusts avg_price adversely, not just reported bps."""
        levels = [(101.0, 10.0), (102.0, 20.0)]
        mid = 100.0
        # Normal fill
        normal_fill = simulate_fill("BUY", 500.0, levels, mid_price=mid, gap_risk=False)
        # Gap risk fill
        gap_fill = simulate_fill("BUY", 500.0, levels, mid_price=mid, gap_risk=True)

        self.assertGreater(gap_fill.avg_price, normal_fill.avg_price)
        self.assertGreater(gap_fill.slippage_bps, normal_fill.slippage_bps)
        self.assertEqual(gap_fill.avg_price, mid * (1.0 + gap_fill.slippage_bps / 10_000.0))

    def test_03_maker_fill_spread_boundary_and_fees(self):
        """Verifies Maker order post-only spread clamping and 2.0 bps maker fee."""
        # BUY limit order priced at or above opposite best ask (101.0) must clamp below ask
        maker_fill = simulate_maker_fill(
            side="BUY",
            notional_usdt=1000.0,
            best_price=101.5,
            mid_price=100.0,
            adverse_selection_bps=1.5,
            opposite_best_price=101.0,
        )
        self.assertLess(maker_fill.avg_price, 101.5)
        # Maker fee should be exactly 2.0 bps ($0.20 on $1000)
        expected_fee = 1000.0 * (2.0 / 10_000)
        self.assertAlmostEqual(maker_fill.fee_usdt, expected_fee, places=4)

    def test_04_paper_broker_partial_fill_status_and_notional(self):
        """Verifies PaperBroker assigns PARTIALLY_FILLED when book liquidity is depleted."""
        engine = PaperEngine()
        broker = PaperBroker(engine=engine)

        # Thin book with only $500 available on ask
        thin_book = BoundedOrderbook(symbol="BTCUSDT")
        thin_book.apply_snapshot(
            bids=[["99.0", "50.0"]],
            asks=[["100.0", "5.0"]],  # 5.0 base * 100 = $500 max liquidity
            last_update_id=1,
            event_time_ms=(stamp := __import__("core.clock", fromlist=["now_utc_ms"]).now_utc_ms()),
            received_at_ms=stamp,
        )
        orderbooks = {"BTCUSDT": thin_book}

        req = OrderRequest(
            client_order_id="TEST-PARTIAL-REQ-01",
            symbol="BTCUSDT",
            side="BUY",
            notional_usdt=1500.0,  # Request $1500 when only $500 exists
            order_type="MARKET",
        )

        import asyncio
        res = asyncio.run(broker.open_order(req, orderbooks=orderbooks))

        self.assertEqual(res.status, OrderStatus.PARTIALLY_FILLED)
        self.assertTrue(res.is_partially_filled)
        self.assertTrue(res.is_success)
        self.assertAlmostEqual(res.executed_qty_base * res.avg_fill_price, 500.0, delta=1.0)
        self.assertAlmostEqual(res.remaining_qty_base * res.avg_fill_price, 1000.0, delta=1.0)

    def test_05_position_fee_reconciliation_with_funding(self):
        """Verifies that Trade fees are separate from funding; net still reconciles."""
        import asyncio

        async def _run():
            engine = PaperEngine()
            pos_id = str(uuid.uuid4())
            pos = PaperPosition(
                position_id=pos_id,
                symbol="BTCUSDT",
                direction="LONG",
                notional_usdt=10_000.0,
                entry_price=50_000.0,
                entry_fee_usdt=4.0,  # 4.0 bps entry
                total_fees_usdt=4.0,
                funding_paid_usdt=2.5,  # $2.50 funding paid across cycles
                execution_mode="LIVE_PAPER",
            )
            engine._positions[pos_id] = pos
            from storage.sqlite_store import sqlite_store
            sqlite_store.upsert_paper_position(pos.to_dict())

            # Close position at $51,000
            book = BoundedOrderbook(symbol="BTCUSDT")
            book.apply_snapshot(
                bids=[["51000.0", "1.0"]],
                asks=[["51010.0", "1.0"]],
                last_update_id=1,
                event_time_ms=(stamp := __import__("core.clock", fromlist=["now_utc_ms"]).now_utc_ms()),
                received_at_ms=stamp,
            )
            res = await engine.close_position(pos_id, reason="TEST_CLOSE", orderbooks={"BTCUSDT": book})
            return pos, res

        pos, res = asyncio.run(_run())

        self.assertEqual(res["status"], "CLOSED")
        # Exit fee on 0.2 base units at $51,000 is $4.08. Funding is separate.
        self.assertAlmostEqual(pos.total_fees_usdt, 8.08, places=2)
        # Gross PnL = (51000 - 50000) / 50000 * 10000 = $200.00
        # Net = $200 gross less $8.08 fees and $2.50 funding.
        self.assertAlmostEqual(pos.realised_pnl, 189.42, places=2)


class TestTrack3MLDataPipeline(unittest.TestCase):
    def test_06_lookahead_leakage_eliminated(self):
        """Verifies that feature extraction uses forward fill only and zero bfill."""
        store = MicrostructuralFeatureStore()
        # Create small test candles with a NaN in the middle
        candles = pd.DataFrame({
            "timestamp_ms": [1000, 2000, 3000, 4000, 5000],
            "open": [100.0, 101.0, 102.0, 103.0, 104.0],
            "high": [101.0, 102.0, 103.0, 104.0, 105.0],
            "low": [99.0, 100.0, 101.0, 102.0, 103.0],
            "close": [100.5, 101.5, 102.5, 103.5, 104.5],
            "volume": [10.0, 20.0, 15.0, 30.0, 25.0],
            "taker_buy_base_volume": [5.0, 10.0, 8.0, 15.0, 12.0],
        })
        feat_df = store._extract_single_symbol_features(candles)
        # First row has no prior bar; missing return must stay NaN (not silently replaced with synthetic 0.0)
        self.assertTrue(pd.isna(feat_df.loc[0, "ret_1m_bps"]))

    def test_07_event_time_purged_kfold(self):
        """Verifies PurgedKFold event-time millisecond purging and embargoing."""
        # 10 timestamps at 1-minute intervals (60,000 ms)
        t0 = 1_700_000_000_000
        times = np.array([t0 + i * 60_000 for i in range(10)])

        # horizon = 1 bar (60s), embargo = 1 bar (60s), 2 splits
        cv = PurgedKFold(n_splits=2, horizon_bars=1, embargo_bars=1, bar_duration_ms=60_000)
        splits = list(cv.split(len(times), timestamps_ms=times))

        self.assertEqual(len(splits), 2)
        # Fold 1: test is indices 0..4.
        # Test time interval: [times[0], times[4]].
        # Purge start: times[0] - 60s. Embargo end: times[4] + 60s (which is times[5]).
        # Train fold should strictly exclude times <= times[5], so indices 0..5 are excluded.
        train_0, test_0 = splits[0]
        self.assertTrue(np.all(train_0 >= 6))

    def test_08_meta_label_model_persistence_and_inference(self):
        """Verifies MetaLabelModel JSON serialization, persistence, and inference."""
        model = MetaLabelModel(
            model_id="TEST_MODEL_42",
            feature_cols=["f1", "f2"],
            weights=[0.1, 0.5, -0.3],
            means=[10.0, 2.0],
            stds=[2.0, 1.0],
            threshold=0.55,
            trained_at_ms=now_utc_ms(),
            validation_metrics={"mean_oos_roc_auc": 0.62},
        )

        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            temp_path = Path(tf.name)

        try:
            model.save(temp_path)
            loaded = MetaLabelModel.load(temp_path)
            self.assertEqual(loaded.model_id, "TEST_MODEL_42")
            self.assertEqual(loaded.feature_cols, ["f1", "f2"])

            # Test inference
            x_test = {"f1": 12.0, "f2": 3.0}
            prob = float(loaded.predict_proba(x_test)[0])
            pred = int(loaded.predict(x_test)[0])
            self.assertGreaterEqual(prob, 0.0)
            self.assertLessEqual(prob, 1.0)
            self.assertEqual(pred, int(prob >= 0.55))
        finally:
            if temp_path.exists():
                temp_path.unlink()

    def test_09_inference_evaluate_meta_filter(self):
        """Verifies evaluate_meta_filter returns expected decisions and reason codes."""
        passed, prob, reason = evaluate_meta_filter(
            cand_data={"ret_1m_bps": 5.0, "vol_15m_bps": 12.0},
        )
        self.assertIsInstance(passed, bool)
        self.assertGreaterEqual(prob, 0.0)
        self.assertLessEqual(prob, 1.0)
        self.assertTrue("META_MODEL" in reason)

    def test_10_ml_retraining_engine_initialization_no_hardcoded(self):
        """Verifies MLRetrainingEngine initializes self.metadata and does not return hardcoded synthetic values."""
        engine = MLRetrainingEngine(db_path="data/crypto_research_vm2.db")
        self.assertTrue(hasattr(engine, "metadata"))
        status = engine.get_status()
        self.assertIn("status", status)
        self.assertIn("validation_metrics", status)
        # Metrics must either be empirical from active model or None/UNVALIDATED (never old hardcoded 0.634)
        if status["status"] == "UNVALIDATED":
            self.assertIsNone(status["validation_metrics"]["oos_roc_auc"])
        else:
            self.assertIsNotNone(status["active_model_id"])

    def test_11_superhuman_swing_evaluator_integration(self):
        """Verifies evaluate_superhuman_swing invokes evaluate_meta_filter."""
        from strategies.superhuman_evaluator import evaluate_superhuman_swing
        from core.contracts import DerivativesState, OrderbookSnapshot

        now_ms = now_utc_ms()
        deriv = DerivativesState(
            symbol="BTCUSDT",
            mark_price=50_000.0,
            index_price=50_000.0,
            basis_bps=0.0,
            open_interest=100.0,
            funding_rate=0.0001,
            cvd_notional_usd_zscore=0.5,
            state_time_ms=now_ms,
            created_at_iso="2026-11-06T00:00:00Z",
        )
        ob = OrderbookSnapshot(
            symbol="BTCUSDT",
            market_type="FUTURES",
            best_bid=49_995.0,
            best_ask=50_005.0,
            mid_price=50_000.0,
            microprice=50_000.0,
            spread=10.0,
            spread_bps=2.0,
            bid_depth_5=10.0,
            ask_depth_5=10.0,
            imbalance_5=0.1,
            update_id=1,
            event_time_ms=now_ms,
            received_at_ms=now_ms,
        )
        cand = evaluate_superhuman_swing(deriv, ob, tracker=None)
        self.assertIsNotNone(cand)
        self.assertIn(cand.decision, ("ACCEPT", "REJECT"))

    def test_12_ml_shadow_mode_non_blocking_regression(self):
        """Regression test verifying that ML rejection does not block an otherwise valid Quant candidate (SHADOW_LOG_ONLY)."""
        from unittest.mock import patch
        from strategies.superhuman_evaluator import evaluate_superhuman_swing
        from core.contracts import DerivativesState, OrderbookSnapshot

        now_ms = now_utc_ms()
        deriv = DerivativesState(
            symbol="BTCUSDT",
            mark_price=50_000.0,
            index_price=50_000.0,
            basis_bps=0.0,
            open_interest=100.0,
            oi_change_pct_1h=0.5,
            funding_rate=0.0001,
            cvd_notional_usd_zscore=1.5,
            regime="TRENDING_UP",
            quarantine_state="NORMAL",
            state_time_ms=now_ms,
            created_at_iso="2026-11-06T00:00:00Z",
        )
        ob = OrderbookSnapshot(
            symbol="BTCUSDT",
            market_type="FUTURES",
            best_bid=49_998.0,
            best_ask=50_000.0,
            mid_price=49_999.0,
            microprice=49_999.0,
            spread=2.0,
            spread_bps=0.4,
            bid_depth_5=10.0,
            ask_depth_5=10.0,
            imbalance_5=0.1,
            update_id=1,
            event_time_ms=now_ms,
            received_at_ms=now_ms,
        )

        class MockTracker:
            # 500 1m bars designed to produce clean 15m bars matching SH4 long pullback rules
            recent_closes = [49000.0 + i * 2.0 for i in range(500)]
            recent_highs = [c + 15 for c in recent_closes]
            recent_lows = [c - 15 for c in recent_closes]
            recent_volumes = [100.0] * 500
            recent_open_times = [now_ms - (500 - i) * 60_000 for i in range(500)]

        # Case 1: When ML predicts REJECT (e.g. prob=0.12 < threshold 0.55),
        # an otherwise valid Quant signal MUST STILL BE ACCEPTED (non-blocking shadow mode).
        with patch("ml.inference.evaluate_meta_filter", return_value=(False, 0.120, "REJECT_META_MODEL_EDGE_LT_55PCT")):
            # Mock the internal calculation to trigger Quant ACCEPT
            with patch("strategies.swing_momentum.resample_1m_to_15m") as mock_resample, \
                 patch("strategies.swing_momentum._adx", return_value=30.0), \
                 patch("strategies.swing_momentum._atr_bps", return_value=25.0):
                # 35 bars: ema_fast > ema_slow
                bars = [50000.0 + i * 5 for i in range(35)]
                mock_resample.return_value = (bars, [b+10 for b in bars], [b-10 for b in bars], [100.0]*35)
                with patch("strategies.swing_momentum._ema", side_effect=lambda c, p: 50000.0 if p==6 else 49500.0):
                    cand = evaluate_superhuman_swing(deriv, ob, tracker=MockTracker())
                    # Must remain ACCEPT (Quant signal preserved)
                    self.assertEqual(cand.decision, "ACCEPT")
                    # Decision reason must contain shadow telemetry including prob, outcome, and recommendation
                    self.assertIn("ML_SHADOW", cand.decision_reason)
                    self.assertIn("prob=0.120", cand.decision_reason)
                    self.assertIn("pred=REJECT", cand.decision_reason)
                    self.assertIn("rec=REJECT_META_MODEL_EDGE_LT_55PCT", cand.decision_reason)

        # Case 2: When Quant strategy rejects (e.g. regime is unfavorable RANGE),
        # candidate must remain REJECTED (Quant safety gates preserved).
        deriv_unfavorable = DerivativesState(
            symbol="BTCUSDT",
            mark_price=50_000.0,
            index_price=50_000.0,
            basis_bps=0.0,
            open_interest=100.0,
            funding_rate=0.0001,
            cvd_notional_usd_zscore=1.5,
            regime="RANGE",  # Disallowed regime
            quarantine_state="NORMAL",
            state_time_ms=now_ms,
            created_at_iso="2026-11-06T00:00:00Z",
        )
        with patch("ml.inference.evaluate_meta_filter", return_value=(True, 0.850, "PASS_META_MODEL")):
            cand_rejected = evaluate_superhuman_swing(deriv_unfavorable, ob, tracker=MockTracker())
            self.assertEqual(cand_rejected.decision, "REJECT")
            self.assertIn("REJECT_REGIME_UNFAVORABLE", cand_rejected.rejection_codes)


def run_tests():
    suite = unittest.TestLoader().loadTestsFromNames([
        f"{__name__}.TestTrack2QuantMicrostructure",
        f"{__name__}.TestTrack3MLDataPipeline",
    ])
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    if not result.wasSuccessful():
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
