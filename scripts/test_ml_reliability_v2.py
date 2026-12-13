#!/usr/bin/env python3
"""Comprehensive Verification Suite for Targeted ML Reliability Implementation (Sections B-G).

Tests:
1. Train-serve causal feature parity (completed bars only, gap checks, ddof=1, explicit missingness).
2. Incompatible schema version refusal (never silently load v1 weights onto v2 features).
3. LONG/SHORT direction handling & ratchet-aware swing outcome labeling + 2x cost stress.
4. Tie-aware O(N log N) ROC-AUC exactness vs O(N^2) reference + PurgedKFold [t0, t1] interval purging.
5. Bounded DB reads + peak retraining memory profiling under tracemalloc.
6. Gate 1 failure preserves active model + atomic persistence + backup/rollback + model history.
7. Non-blocking shadow predictions across S4, SH1, SH4 (even with missing model/features).
8. Ledger integrity: all dispatcher rejections + liquidation PnL attribution + signal vs dispatch separation.
"""
import asyncio
import json
import math
import os
import sqlite3
import sys
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from core.clock import now_utc_ms, ms_to_iso
from core.contracts import DerivativesState, OrderbookSnapshot, CandidateRecord
from collectors.derivatives import SymbolDerivativesTracker
from collectors.orderbook import BoundedOrderbook
from ml.feature_contract import (
    FEATURE_SCHEMA_VERSION,
    FEATURE_COLS_V2,
    CANDLE_STEP_MS,
    compute_causal_features_df,
    compute_inference_feature_vector,
    compute_roc_auc_fast,
)
from ml.feature_store import (
    MicrostructuralFeatureStore,
    MetaLabelModel,
    PurgedKFold,
    rollback_active_model,
    _simulate_ratchet_swing_outcome,
    evaluate_and_train_candidate_challenger,
)
import ml.inference as inf_mod
import ml.retraining_engine as re_mod
from paper.dispatcher import paper_dispatcher
from paper.paper_engine import paper_engine, PaperPosition
from storage.sqlite_store import SQLiteStore


def _build_synthetic_market(n_bars: int = 360, t0: int = 1_793_500_000_000, gap_idx: int = None):
    candles = []
    derivs = []
    px = 80_000.0
    for i in range(n_bars):
        ts = t0 + i * CANDLE_STEP_MS
        if gap_idx is not None and i >= gap_idx:
            ts += 5 * CANDLE_STEP_MS  # 5m outage gap
        px = px * (1.0 + 0.0005 * math.sin(i * 0.21) + 0.0002 * math.cos(i * 0.07))
        h = px * (1.0 + 0.0006 + 0.0002 * abs(math.sin(i)))
        l = px * (1.0 - 0.0005 - 0.0002 * abs(math.cos(i)))
        vol = 120.0 + 30.0 * math.sin(i * 0.3)
        tb = vol * (0.45 + 0.15 * math.sin(i * 0.19))
        candles.append({
            "timestamp_ms": ts,
            "symbol": "BTCUSDT",
            "market_type": "FUTURES",
            "open": px * 0.9999,
            "high": h,
            "low": l,
            "close": px,
            "volume": vol,
            "taker_buy_base_volume": tb,
        })
        derivs.append({
            "timestamp_ms": ts,
            "symbol": "BTCUSDT",
            "mark_price": px,
            "index_price": px * (1.0 - 0.0001 * math.sin(i * 0.13)),
            "basis_bps": 1.0 * math.sin(i * 0.13),
            "funding_rate": 0.0001 + 0.00005 * math.cos(i * 0.05),
            "cvd_1m": tb - (vol - tb),
            "taker_buy_ratio_1m": tb / vol,
        })
    return pd.DataFrame(candles), pd.DataFrame(derivs)


class TestMLReliabilityV2(unittest.TestCase):

    def test_01_exact_train_serve_feature_parity_and_incomplete_bar_exclusion(self):
        """Training batch DF and online tracker inference must match to <=1e-10 and exclude in-progress bar."""
        c_df, d_df = _build_synthetic_market(n_bars=320, gap_idx=120)
        # Eval timestamp sits 25s INSIDE the final bar (bar 319 is incomplete; bar 318 is last completed)
        last_completed_open = int(c_df.iloc[-2]["timestamp_ms"])
        in_progress_open = int(c_df.iloc[-1]["timestamp_ms"])
        eval_ts_ms = in_progress_open + 25_000  # 25s into bar 319

        # 1) Training side on historical completed bars strictly <= last_completed_open
        train_df = compute_causal_features_df(c_df[c_df["timestamp_ms"] <= last_completed_open], d_df, direction="LONG")
        train_row = train_df.iloc[-1]

        # 2) Online inference side via SymbolDerivativesTracker (including the in-progress bar 319!)
        tracker = SymbolDerivativesTracker("BTCUSDT")
        tracker.recent_open_times = [int(x) for x in c_df["timestamp_ms"]]
        tracker.recent_closes = [float(x) for x in c_df["close"]]
        tracker.recent_highs = [float(x) for x in c_df["high"]]
        tracker.recent_lows = [float(x) for x in c_df["low"]]
        tracker.recent_volumes = [float(x) for x in c_df["volume"]]
        tracker.recent_taker_buy_volumes = [float(x) for x in c_df["taker_buy_base_volume"]]
        # Corrupt the in-progress bar massively to prove it is strictly ignored at inference
        tracker.recent_closes[-1] = 999_999.0
        tracker.recent_highs[-1] = 1_500_000.0
        tracker.recent_volumes[-1] = 1.0

        tracker.recent_deriv_times = [int(x) for x in d_df["timestamp_ms"]]
        tracker.recent_deriv_basis_bps = [float(x) for x in d_df["basis_bps"]]
        tracker.recent_deriv_funding_rates = [float(x) for x in d_df["funding_rate"]]

        inf_feats, missing, quality = inf_mod.extract_inference_features_with_quality(
            cand_data={"symbol": "BTCUSDT", "direction": "LONG", "timestamp_ms": eval_ts_ms},
            tracker=tracker,
            eval_ts_ms=eval_ts_ms,
        )
        self.assertEqual(quality, "COMPLETE")
        self.assertEqual(missing, [])
        for col in FEATURE_COLS_V2:
            self.assertAlmostEqual(
                float(inf_feats[col]),
                float(train_row[col]),
                places=10,
                msg=f"Train-serve parity mismatch on {col}",
            )

        # 3) Explicit missingness check: remove derivatives -> must report DEGRADED with explicit missing columns
        tracker.recent_deriv_times = []
        tracker.recent_deriv_basis_bps = []
        tracker.recent_deriv_funding_rates = []
        inf_deg, missing_deg, quality_deg = inf_mod.extract_inference_features_with_quality(
            cand_data={"symbol": "BTCUSDT", "direction": "SHORT", "timestamp_ms": eval_ts_ms},
            tracker=tracker,
            eval_ts_ms=eval_ts_ms,
        )
        self.assertEqual(quality_deg, "DEGRADED")
        self.assertIn("basis_velocity_1m", missing_deg)
        self.assertIn("funding_zscore", missing_deg)
        self.assertEqual(inf_deg["direction_sign"], -1.0)
        self.assertTrue(math.isnan(inf_deg["basis_velocity_1m"]))

        # 4) Gap check: right at gap_idx in batch DF, ret_1m_bps must be NaN (never synthetic jump)
        self.assertTrue(pd.isna(train_df.loc[120, "ret_1m_bps"]))

    def test_02_refuses_incompatible_v1_schema_model(self):
        """Must refuse loading v1.0-LEGACY model weights onto v2.0-CAUSAL-DIR features."""
        legacy_path = REPO_ROOT / "data" / "models" / "meta_model_active.json"
        if legacy_path.exists():
            raw = MetaLabelModel.load(legacy_path)
            self.assertEqual(raw.feature_schema_version, "v1.0-LEGACY")
            loaded = inf_mod.load_active_model(force_reload=True, model_path=legacy_path, require_schema_match=True)
            self.assertIsNone(loaded, "Incompatible v1 schema artifact must never be silently loaded")

    def test_03_roc_auc_fast_matches_quadratic_with_ties_and_purging(self):
        """O(N log N) ROC-AUC matches quadratic Mann-Whitney on ties and PurgedKFold purges [t0, t1] overlaps."""
        rng = np.random.default_rng(7)
        for _ in range(10):
            y = rng.integers(0, 2, size=80)
            scores = np.round(rng.uniform(0.0, 1.0, size=80), 1)  # force many ties
            pos = scores[y == 1]
            neg = scores[y == 0]
            if len(pos) == 0 or len(neg) == 0:
                continue
            ref = float((np.sum(pos[:, None] > neg[None, :]) + 0.5 * np.sum(pos[:, None] == neg[None, :])) / (len(pos) * len(neg)))
            fast = compute_roc_auc_fast(y, scores)
            self.assertAlmostEqual(fast, ref, places=12)

        # Interval purging across [t0, t1]
        t0 = np.array([i * 60_000 for i in range(20)], dtype=np.int64)
        t1 = t0 + np.array([600_000 if i == 2 else 60_000 for i in range(20)], dtype=np.int64)
        cv = PurgedKFold(n_splits=4, horizon_bars=1, embargo_bars=1)
        splits = list(cv.split(len(t0), timestamps_ms=t0, exit_timestamps_ms=t1))
        # Fold 1 has test indices 5..9 (test_t0 = 300_000). Index 2 ends at 120_000+600_000=720_000 >= 300_000 -> MUST BE PURGED!
        train_1, test_1 = splits[1]
        self.assertNotIn(2, train_1)

    def test_04_direction_conditioned_ratchet_labeling(self):
        """Verifies symmetric LONG vs SHORT outcomes with ratchets and 2x friction stress."""
        ts = np.array([i * 60_000 for i in range(50)], dtype=np.int64)
        # Monotonic +200 bps rally
        close = np.array([80_000.0 * (1.0 + 0.0005 * i) for i in range(50)], dtype=float)
        high = close * 1.0002
        low = close * 0.9998

        long_out = _simulate_ratchet_swing_outcome(ts, high, low, close, 0, 80_000.0, "LONG", "STRAT_SWING_MOMENTUM_V1")
        short_out = _simulate_ratchet_swing_outcome(ts, high, low, close, 0, 80_000.0, "SHORT", "STRAT_SWING_MOMENTUM_V1")
        self.assertEqual(long_out["sim_exit_reason"], "TAKE_PROFIT")
        self.assertGreater(long_out["net_edge_bps"], 140.0)
        self.assertLess(long_out["net_edge_stress_2x_bps"], long_out["net_edge_bps"])
        self.assertEqual(short_out["sim_exit_reason"], "STOP_LOSS")
        self.assertLess(short_out["net_edge_bps"], -60.0)

    def test_05_gate1_failure_preserves_active_model_rollback_and_bounded_memory(self):
        """Failed Gate 1 must not overwrite active model; rollback restores previous; tracemalloc stays bounded."""
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            db_p = td_p / "retrain.db"
            store = SQLiteStore(db_path=str(db_p))
            store.init_paper_tables()

            # Seed 2500 Futures bars + derivs + 50 candidate events (N_eff < 150 -> Gate 1 fails)
            t0 = ((now_utc_ms() // CANDLE_STEP_MS) - 2600) * CANDLE_STEP_MS
            c_df, d_df = _build_synthetic_market(n_bars=2500, t0=t0)
            with store._get_connection() as conn:
                conn.executemany(
                    "INSERT INTO crypto_candles_1m VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [
                        (r["symbol"], "FUTURES", int(r["timestamp_ms"]), int(r["timestamp_ms"] + 59999),
                         float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]),
                         float(r["volume"]), float(r["volume"] * r["close"]), 100, float(r["taker_buy_base_volume"]),
                         float(r["taker_buy_base_volume"] * r["close"]), int(r["timestamp_ms"] + 59999), int(r["timestamp_ms"] + 60000))
                        for _, r in c_df.iterrows()
                    ],
                )
                from scripts.test_ml_point_in_time_labels import PROVENANCE_SCHEMA
                conn.execute(PROVENANCE_SCHEMA)
                conn.execute(
                    """INSERT INTO crypto_candle_provenance
                    SELECT symbol, market_type, open_time_ms, 'BINANCE_WS', 1, event_time_ms, received_at_ms
                    FROM crypto_candles_1m"""
                )
                conn.executemany(
                    "INSERT INTO crypto_derivatives_state (symbol, mark_price, index_price, basis_bps, open_interest, funding_rate, cvd_1m, taker_buy_ratio_1m, quarantine_state, state_time_ms, created_at_iso) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    [
                        ("BTCUSDT", float(r["mark_price"]), float(r["index_price"]), float(r["basis_bps"]), 1000.0,
                         float(r["funding_rate"]), float(r["cvd_1m"]), float(r["taker_buy_ratio_1m"]), "NORMAL",
                         int(r["timestamp_ms"]), ms_to_iso(int(r["timestamp_ms"]) + CANDLE_STEP_MS))
                        for _, r in d_df.iterrows()
                    ],
                )
                for idx in range(300, 1800, 30):
                    ts = int(c_df.iloc[idx]["timestamp_ms"]) + 60_000
                    direction = "LONG" if (idx // 30) % 2 == 0 else "SHORT"
                    conn.execute(
                        "INSERT INTO crypto_candidate_ledger (candidate_id, timestamp_ms, symbol, origin, strategy_id, engine_version, model_version, signal_version, decision, decision_reason, created_at_iso, signal_decision, direction) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (f"CAND-CH-{idx}", ts, "BTCUSDT", "QUANT", "STRAT_SWING_MOMENTUM_V1", "v2", "m", "v2",
                         "ACCEPT", f"S4 15m {direction} EMA-pullback", ms_to_iso(ts), "ACCEPT", direction),
                    )
                conn.commit()

            models_dir = td_p / "models"
            models_dir.mkdir(parents=True, exist_ok=True)
            active_p = models_dir / "meta_model_active.json"
            prev_p = models_dir / "meta_model_previous.json"
            meta_p = td_p / "ml_metadata.json"

            sentinel = MetaLabelModel(
                model_id="SENTINEL_CHAMPION",
                feature_cols=FEATURE_COLS_V2,
                weights=[0.0] * (len(FEATURE_COLS_V2) + 1),
                means=[0.0] * len(FEATURE_COLS_V2),
                stds=[1.0] * len(FEATURE_COLS_V2),
                feature_schema_version=FEATURE_SCHEMA_VERSION,
            )
            sentinel.save(active_p)
            sentinel.save(prev_p)

            with patch.object(re_mod, "DATA_DIR", td_p), patch.object(re_mod, "METADATA_FILE", meta_p):
                eng = re_mod.MLRetrainingEngine(db_path=str(db_p))
                res = eng.run_retraining_cycle(min_events=20)
                self.assertEqual(res["training_status"], "SUCCESS")
                self.assertEqual(res["promotion_decision"], "REJECTED_GATE1_PRESERVED_ACTIVE")
                self.assertLess(res["peak_traced_mb"], 80.0)
                # Active model must remain untouched SENTINEL_CHAMPION
                still_active = MetaLabelModel.load(active_p)
                self.assertEqual(still_active.model_id, "SENTINEL_CHAMPION")

                # History record appended
                hist = store.get_ml_model_history(limit=5)
                self.assertEqual(len(hist), 1)
                self.assertEqual(hist[0]["promotion_decision"], "REJECTED_GATE1_PRESERVED_ACTIVE")

            # Rollback test
            corrupted = MetaLabelModel(
                model_id="BAD_PROMOTED",
                feature_cols=FEATURE_COLS_V2,
                weights=[0.1] * (len(FEATURE_COLS_V2) + 1),
                means=[0.0] * len(FEATURE_COLS_V2),
                stds=[1.0] * len(FEATURE_COLS_V2),
                feature_schema_version=FEATURE_SCHEMA_VERSION,
            )
            corrupted.save(active_p)
            restored = rollback_active_model(active_path=active_p, backup_path=prev_p)
            self.assertEqual(restored.model_id, "SENTINEL_CHAMPION")
            self.assertEqual(MetaLabelModel.load(active_p).model_id, "SENTINEL_CHAMPION")

    def test_06_non_blocking_shadow_across_s4_sh1_sh4_and_ledger_liquidation_integrity(self):
        """S4, SH1, SH4 all emit non-blocking ML_SHADOW + structured records; dispatcher reject & liquidation update both tables."""
        with tempfile.TemporaryDirectory() as td:
            db_p = Path(td) / "shadow.db"
            t_store = SQLiteStore(db_path=str(db_p))
            t_store.init_paper_tables()

            now_ms = now_utc_ms()
            c_df, d_df = _build_synthetic_market(n_bars=320, t0=now_ms - 330 * 60_000)
            tracker = SymbolDerivativesTracker("BTCUSDT")
            tracker.recent_open_times = [int(x) for x in c_df["timestamp_ms"]]
            tracker.recent_closes = [float(x) for x in c_df["close"]]
            tracker.recent_highs = [float(x) for x in c_df["high"]]
            tracker.recent_lows = [float(x) for x in c_df["low"]]
            tracker.recent_volumes = [float(x) for x in c_df["volume"]]
            tracker.recent_taker_buy_volumes = [float(x) for x in c_df["taker_buy_base_volume"]]
            tracker.recent_deriv_times = [int(x) for x in d_df["timestamp_ms"]]
            tracker.recent_deriv_basis_bps = [float(x) for x in d_df["basis_bps"]]
            tracker.recent_deriv_funding_rates = [float(x) for x in d_df["funding_rate"]]
            from scripts._strategy_test_fixtures import seed_fresh_feeds
            seed_fresh_feeds(tracker, now_ms)

            deriv = DerivativesState(
                symbol="BTCUSDT", mark_price=80000.0, index_price=80000.0, basis_bps=0.0,
                open_interest=5000.0, oi_change_pct_1h=0.5, funding_rate=0.0001,
                cvd_notional_usd_zscore=2.8, regime="TRENDING_UP", quarantine_state="NORMAL",
                state_time_ms=now_ms, created_at_iso=ms_to_iso(now_ms),
            )
            ob = OrderbookSnapshot(
                symbol="BTCUSDT", market_type="FUTURES", best_bid=79999.0, best_ask=80001.0,
                mid_price=80000.0, microprice=80000.0, spread=2.0, spread_bps=0.25,
                bid_depth_5=10.0, ask_depth_5=10.0, imbalance_5=0.2, update_id=1,
                event_time_ms=now_ms, received_at_ms=now_ms,
            )

            import storage.sqlite_store as ss_mod
            import paper.dispatcher as disp_mod
            import paper.paper_engine as eng_mod
            import collectors.derivatives as deriv_mod
            orig_ss = ss_mod.sqlite_store
            orig_ds = disp_mod.sqlite_store
            orig_es = eng_mod.sqlite_store
            orig_tr = dict(deriv_mod.derivatives_engine.trackers)

            try:
                ss_mod.sqlite_store = t_store
                disp_mod.sqlite_store = t_store
                eng_mod.sqlite_store = t_store
                deriv_mod.derivatives_engine.trackers["BTCUSDT"] = tracker

                # 1) SH1, S4, SH4 all emit ML_SHADOW and crypto_ml_predictions rows even if active model rejects!
                from strategies.swing_momentum import evaluate_swing_momentum
                from strategies.superhuman_evaluator import evaluate_superhuman_macro_regime, evaluate_superhuman_swing

                with patch.object(inf_mod, "evaluate_meta_filter", return_value=(False, 0.111, "REJECT_META_MODEL_EDGE_LT_55PCT")):
                    # SH1
                    with patch("strategies.swing_momentum._ema", return_value=80000.0):
                        c_sh1 = evaluate_superhuman_macro_regime(deriv, ob, tracker=tracker)
                    self.assertEqual(c_sh1.decision, "ACCEPT")
                    self.assertIn("ML_SHADOW", c_sh1.decision_reason)

                    # S4 & SH4 with clean mocked 15m trend alignment
                    bars = [79800.0 + i * 5.0 for i in range(35)]
                    with patch("strategies.swing_momentum.resample_1m_to_15m", return_value=(bars, [b + 20 for b in bars], [b - 20 for b in bars], [100.0] * 35)), \
                         patch("strategies.swing_momentum._adx", return_value=30.0), \
                         patch("strategies.swing_momentum._atr_bps", return_value=25.0), \
                         patch("strategies.swing_momentum._ema", side_effect=lambda c, p: 80000.0 if p == 6 else 79500.0):
                        # align tracker tail with 80000 pullback
                        tracker.recent_closes[-2:] = [79990.0, 80005.0]
                        tracker.recent_lows[-30:] = [79990.0] * 30
                        c_s4 = evaluate_swing_momentum(deriv, ob, tracker)
                        c_sh4 = evaluate_superhuman_swing(deriv, ob, tracker)
                        self.assertEqual(c_s4.decision, "ACCEPT")
                        self.assertEqual(c_sh4.decision, "ACCEPT")
                        self.assertIn("ML_SHADOW", c_s4.decision_reason)
                        self.assertIn("ML_SHADOW", c_sh4.decision_reason)

                preds = t_store.get_ml_predictions(limit=20)
                strats_logged = {p["strategy_id"] for p in preds}
                self.assertEqual(
                    strats_logged,
                    {"STRAT_SUPERHUMAN_MACRO_REGIME_V1", "STRAT_SWING_MOMENTUM_V1", "STRAT_SUPERHUMAN_SWING_V1"},
                )

                # 2) Dispatcher rejection attribution preserves signal_decision='ACCEPT' and sets dispatch_outcome='REJECTED'
                t_store.insert_candidate(c_sh1)
                ob_book = BoundedOrderbook("BTCUSDT", market_type="FUTURES")
                ob_book.apply_snapshot([[79999.0, 5.0]], [[80001.0, 5.0]], 1)
                # Hold BTCUSDT open on QUANT to force REJECT_CROSS_DESK_SYMBOL_MUTEX against OVERMIND SH1
                t_store.upsert_paper_position(PaperPosition(
                    position_id="POS-HOLD", symbol="BTCUSDT", direction="LONG", notional_usdt=2000.0,
                    leverage=5, entry_price=80000.0, margin_usdt=400.0, desk="QUANT",
                    execution_mode="LIVE_PAPER", status="OPEN", opened_at_ms=now_ms, last_funding_at_ms=now_ms,
                ).to_dict())

                res_rej = asyncio.run(paper_dispatcher.dispatch_candidate(c_sh1, {"BTCUSDT": ob_book}))
                self.assertEqual(res_rej["status"], "REJECTED")
                cand_row = t_store.get_candidate_by_id(c_sh1.candidate_id)
                self.assertEqual(cand_row["signal_decision"], "ACCEPT")
                self.assertEqual(cand_row["decision"], "REJECT")
                self.assertEqual(cand_row["dispatch_status"], "REJECTED")
                pred_row = next(p for p in t_store.get_ml_predictions(limit=20) if p["candidate_id"] == c_sh1.candidate_id)
                self.assertEqual(pred_row["dispatch_outcome"], "REJECTED")
                self.assertEqual(pred_row["signal_decision"], "ACCEPT")

                # 3) Liquidation attribution updates both candidate ledger and crypto_ml_predictions
                t_store.insert_candidate(c_sh4)
                liq_pos = PaperPosition(
                    position_id="POS-LIQ-TEST", symbol="BTCUSDT", direction="LONG", notional_usdt=4000.0,
                    leverage=5, entry_price=80000.0, margin_usdt=800.0, desk="OVERMIND",
                    candidate_id=c_sh4.candidate_id, execution_mode="LIVE_PAPER", status="OPEN",
                    opened_at_ms=now_ms, last_funding_at_ms=now_ms,
                )
                liq_pos.update_mark(60000.0)
                self.assertTrue(liq_pos.is_liquidated())
                liq_pos.status = "LIQUIDATED"
                liq_pos.exit_price = 60000.0
                liq_pos.realised_pnl = -liq_pos.margin_usdt
                liq_pos.exit_reason = "LIQUIDATION"
                t_store.upsert_paper_position(liq_pos.to_dict())
                t_store.update_candidate_paper_execution(
                    candidate_id=c_sh4.candidate_id,
                    exit_price=60000.0,
                    pnl=-800.0,
                    position_id="POS-LIQ-TEST",
                    exit_reason="LIQUIDATION",
                )
                c_liq = t_store.get_candidate_by_id(c_sh4.candidate_id)
                self.assertAlmostEqual(c_liq["actual_pnl"], -800.0)
                p_liq = next(p for p in t_store.get_ml_predictions(limit=20) if p["candidate_id"] == c_sh4.candidate_id)
                self.assertAlmostEqual(p_liq["trade_outcome_pnl"], -800.0)
                self.assertEqual(p_liq["trade_exit_reason"], "LIQUIDATION")
            finally:
                ss_mod.sqlite_store = orig_ss
                disp_mod.sqlite_store = orig_ds
                eng_mod.sqlite_store = orig_es
                deriv_mod.derivatives_engine.trackers = orig_tr
                asyncio.set_event_loop(asyncio.new_event_loop())

    def test_07_ml_api_contract_auth_and_resource_guards(self):
        """Verifies /ml/status, /ml/retrain auth+confirmation, duplicate lock, memory guard, non-auto-promote, /ml/history, /ml/predictions."""
        from fastapi.testclient import TestClient
        import api.server as srv_mod
        import ml.retraining_engine as re_mod

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            db_p = td_p / "api_ml.db"
            t_store = SQLiteStore(db_path=str(db_p))
            t_store.init_paper_tables()
            t_store.insert_ml_model_history({
                "model_id": "meta_model_v2_test_hist",
                "role": "CHALLENGER",
                "feature_schema_version": FEATURE_SCHEMA_VERSION,
                "training_mode": "CANDIDATE_CONDITIONED",
                "training_cutoff_ms": 1700000000000,
                "n_raw": 60,
                "n_eff": 42.5,
                "feature_cols_json": json.dumps(FEATURE_COLS_V2),
                "validation_metrics_json": json.dumps({
                    "oos_roc_auc": 0.487,
                    "brier_score": 0.2528,
                    "base_rate_brier": 0.2357,
                    "brier_skill_score": -0.0725,
                    "cost_stress_2x_net_expectancy_bps": -35.54,
                    "cost_stress_2x_passed": False,
                }),
                "cost_stress_metrics_json": json.dumps({"net_expectancy_2x_bps": -35.54}),
                "promotion_decision": "REJECTED_GATE1_PRESERVED_ACTIVE",
                "promotion_reason": "OOS_AUC=0.487 < 0.55; 2x_stress=-35.54bps <= 0",
                "artifact_path": None,
                "created_at_ms": 1700000001000,
                "created_at_iso": "2026-11-10T00:00:00Z",
            })
            t_store.upsert_ml_prediction({
                "candidate_id": "CAND-SH1-1",
                "strategy_id": "STRAT_SUPERHUMAN_SWING_V1",
                "symbol": "BTCUSDT",
                "direction": "SHORT",
                "event_timestamp_ms": 1700000002000,
                "model_id": None,
                "feature_schema_version": FEATURE_SCHEMA_VERSION,
                "prediction_probability": None,
                "threshold": None,
                "ml_recommendation": "BYPASS",
                "feature_quality_status": "NO_MODEL",
                "missing_features_json": json.dumps([]),
                "signal_decision": "ACCEPT",
                "dispatch_outcome": "EXECUTED",
                "dispatch_reason": None,
                "position_id": "POS-1",
                "trade_outcome_pnl": 18.5,
                "trade_exit_reason": "TAKE_PROFIT",
                "created_at_ms": 1700000002000,
            })

            orig_srv_store = srv_mod.sqlite_store
            srv_mod.sqlite_store = t_store
            try:
                eng = re_mod.MLRetrainingEngine(db_path=str(db_p))
                # Seed legacy v1 artifact + mismatched ghost ml_metadata.json to verify split-brain elimination
                legacy_v1 = MetaLabelModel(
                    model_id="meta_model_v1_legacy_disk",
                    feature_cols=FEATURE_COLS_V2[:-1],
                    weights=[0.0] * len(FEATURE_COLS_V2),
                    means=[0.0] * (len(FEATURE_COLS_V2) - 1),
                    stds=[1.0] * (len(FEATURE_COLS_V2) - 1),
                    feature_schema_version="v1.0-LEGACY",
                    validation_metrics={"oos_roc_auc": 0.614},
                )
                legacy_v1.save(td_p / "models" / "meta_model_active.json")
                (td_p / "ml_metadata.json").write_text(
                    json.dumps({
                        "status": "ACTIVE",
                        "active_model_id": "meta_lgb_crypto_20261106_0321",
                        "validation_metrics": {"oos_roc_auc": 0.614},
                    }),
                    encoding="utf-8",
                )
                with patch.object(re_mod, "DATA_DIR", td_p), patch.object(
                    re_mod, "METADATA_FILE", td_p / "ml_metadata.json"
                ), patch.object(re_mod, "retraining_engine", eng):
                    client = TestClient(srv_mod.app)

                    # 1. Enriched /ml/status contract & split-brain reconciliation
                    with patch.dict(os.environ, {"ML_RETRAIN_ADMIN_TOKEN": "op-secret-123"}):
                        st = client.get("/ml/status")
                        self.assertEqual(st.status_code, 200)
                        body = st.json()
                        self.assertEqual(body["status"], "UNVALIDATED")
                        self.assertIsNone(body["active_model_id"])
                        self.assertIsNone(body["champion"])
                        self.assertFalse(body["active_model_compatible"])
                        self.assertEqual(body["incompatible_model_detected"]["model_id"], "meta_model_v1_legacy_disk")
                        self.assertIsNone(body["validation_metrics"]["oos_roc_auc"])
                        self.assertEqual(body["execution_mode"], "SHADOW_LOG_ONLY")
                        self.assertEqual(body["feature_health"]["no_model_count"], 1)
                        self.assertEqual(body["latest_challenger"]["model_id"], "meta_model_v2_test_hist")
                        self.assertEqual(body["governance"]["auth_token_required"], True)
                        self.assertFalse(body["governance"]["live_trade_blocking"])

                        # 2. Auth token & confirmation enforcement on POST /ml/retrain
                        bad_tok = client.post("/ml/retrain", json={"confirm": True, "confirm_phrase": "TRAIN_CHALLENGER_SHADOW"})
                        self.assertEqual(bad_tok.status_code, 403)

                        bad_phrase = client.post(
                            "/ml/retrain",
                            headers={"X-ML-Admin-Token": "op-secret-123"},
                            json={"confirm": True, "confirm_phrase": "WRONG"},
                        )
                        self.assertEqual(bad_phrase.status_code, 400)

                        # 3. Resource guard: reject cleanly (503) if RSS leaves < 180 MiB headroom
                        with patch.object(re_mod, "_get_process_rss_mb", return_value=500.0), patch.object(
                            re_mod, "_get_memory_limit_mb", return_value=600.0
                        ):
                            oom_guard = client.post(
                                "/ml/retrain",
                                headers={"X-ML-Admin-Token": "op-secret-123"},
                                json={"confirm": True, "confirm_phrase": "TRAIN_CHALLENGER_SHADOW"},
                            )
                            self.assertEqual(oom_guard.status_code, 503)

                        # 4. Duplicate job prevention (409) when lock held
                        eng._retrain_lock.acquire()
                        try:
                            dup = client.post(
                                "/ml/retrain",
                                headers={"X-ML-Admin-Token": "op-secret-123"},
                                json={"confirm": True, "confirm_phrase": "TRAIN_CHALLENGER_SHADOW"},
                            )
                            self.assertEqual(dup.status_code, 409)
                        finally:
                            eng._retrain_lock.release()

                        # 5. Valid authorized trigger returns 202 non-blockingly and forbids auto-promotion
                        with patch.object(re_mod, "_get_process_rss_mb", return_value=150.0), patch.object(
                            re_mod, "_get_memory_limit_mb", return_value=600.0
                        ):
                            ok = client.post(
                                "/ml/retrain",
                                headers={"X-ML-Admin-Token": "op-secret-123"},
                                json={"confirm": True, "confirm_phrase": "TRAIN_CHALLENGER_SHADOW"},
                            )
                            self.assertEqual(ok.status_code, 202)
                            ok_json = ok.json()
                            self.assertEqual(ok_json["status"], "STARTED")
                            self.assertFalse(ok_json["allow_promotion"])
                            self.assertFalse(ok_json["job"]["allow_promotion"])

                            # Wait briefly for worker thread to finish cleanly before temp dir cleanup
                            import time as _t
                            for _ in range(40):
                                js = client.get("/ml/retrain/status").json()
                                if not js.get("is_running"):
                                    break
                                _t.sleep(0.05)

                    # 6. Enriched /ml/history and /ml/predictions
                    hist_r = client.get("/ml/history?limit=10")
                    self.assertEqual(hist_r.status_code, 200)
                    h_rows = hist_r.json()["history"]
                    self.assertGreaterEqual(len(h_rows), 1)
                    hist_match = next(r for r in h_rows if r["model_id"] == "meta_model_v2_test_hist")
                    self.assertEqual(hist_match["validation_metrics"]["oos_roc_auc"], 0.487)
                    self.assertFalse(hist_match["is_rollback"])

                    pred_r = client.get("/ml/predictions?strategy_id=STRAT_SUPERHUMAN_SWING_V1")
                    self.assertEqual(pred_r.status_code, 200)
                    pred_body = pred_r.json()
                    self.assertEqual(pred_body["summary"]["executed"], 1)
                    self.assertEqual(pred_body["summary"]["resolved_trades"], 1)
                    self.assertEqual(pred_body["predictions"][0]["missing_features"], [])
            finally:
                srv_mod.sqlite_store = orig_srv_store
                try:
                    asyncio.get_event_loop()
                except RuntimeError:
                    asyncio.set_event_loop(asyncio.new_event_loop())

    def test_08_regime_aware_range_features_and_platt_calibration(self):
        """Verifies v2.1-REGIME-AWARE range alignment, Platt probability calibration, and 30d lookback."""
        from ml.feature_contract import (
            FEATURE_SCHEMA_VERSION,
            FEATURE_COLS_V2_1,
            compute_causal_features_df,
            compute_inference_feature_vector,
            direction_to_sign,
        )
        from ml.feature_store import (
            DEFAULT_LOOKBACK_DAYS,
            MetaLabelModel,
            fit_platt_scaling,
            train_and_validate_meta_model,
        )

        # 1. 30-Day Lookback Depth Contract Invariant
        self.assertEqual(DEFAULT_LOOKBACK_DAYS, 30, "Lookback window must be at least 30 days for N_eff sufficiency")
        self.assertEqual(FEATURE_SCHEMA_VERSION, "v2.1-REGIME-AWARE")
        self.assertEqual(len(FEATURE_COLS_V2_1), 14)
        self.assertIn("range_position_60m", FEATURE_COLS_V2_1)
        self.assertIn("range_position_aligned", FEATURE_COLS_V2_1)
        self.assertIn("vol_compression_ratio", FEATURE_COLS_V2_1)

        # 2. Causal range position & directional alignment calculation
        n = 100
        t0 = 1700000000000
        times = [t0 + i * 60_000 for i in range(n)]
        # Construct price path with explicit range [100.0, 110.0] then dip to 101.0 at tail
        prices = [105.0] * 50 + [110.0] * 20 + [100.0] * 20 + [101.0] * 10
        candles = pd.DataFrame({
            "timestamp_ms": times,
            "open": prices,
            "high": [p + 0.5 for p in prices],
            "low": [p - 0.5 for p in prices],
            "close": prices,
            "volume": [10.0] * n,
            "taker_buy_base_volume": [5.0] * n,
        })

        fdf_long = compute_causal_features_df(candles, direction="LONG")
        last_long = fdf_long.iloc[-1]
        self.assertAlmostEqual(last_long["range_position_60m"], (101.0 - 99.5) / (110.5 - 99.5), delta=0.05)
        # For LONG at bottom of range: aligned score must be positive (buying near support)
        self.assertGreater(last_long["range_position_aligned"], 0.5)

        fdf_short = compute_causal_features_df(candles, direction="SHORT")
        last_short = fdf_short.iloc[-1]
        # For SHORT at bottom of range: aligned score must be negative (penalizing bear trap shorts!)
        self.assertLess(last_short["range_position_aligned"], -0.5)

        # 3. Out-of-fold Platt scaling probability calibration
        np.random.seed(42)
        true_p = np.random.uniform(0.1, 0.9, size=200)
        y_sim = (np.random.rand(200) < true_p).astype(float)
        # Uncalibrated raw logits with systematic offset / slope compression
        raw_logits = np.log(true_p / (1.0 - true_p)) * 0.4 - 0.5
        uncal_p = 1.0 / (1.0 + np.exp(-raw_logits))
        uncal_brier = float(np.mean((uncal_p - y_sim) ** 2))

        platt_a, platt_b = fit_platt_scaling(raw_logits, y_sim)
        self.assertGreater(platt_a, 0.1, "Platt slope must be positive")
        cal_p = 1.0 / (1.0 + np.exp(-(platt_a * raw_logits + platt_b)))
        cal_brier = float(np.mean((cal_p - y_sim) ** 2))
        self.assertLess(cal_brier, uncal_brier, "Platt scaling must reduce Brier score")

        # 4. MetaLabelModel artifact persistence and calibrated inference
        model = MetaLabelModel(
            model_id="meta_model_v2_regime_test",
            feature_cols=FEATURE_COLS_V2_1,
            weights=[0.0] * 15,
            means=[0.0] * 14,
            stds=[1.0] * 14,
            threshold=0.58,
            platt_a=platt_a,
            platt_b=platt_b,
            feature_schema_version=FEATURE_SCHEMA_VERSION,
        )
        with tempfile.TemporaryDirectory() as td:
            p_art = Path(td) / "model_art.json"
            model.save(p_art)
            loaded = MetaLabelModel.load(p_art)
            self.assertEqual(loaded.feature_schema_version, "v2.1-REGIME-AWARE")
            self.assertEqual(loaded.platt_a, platt_a)
            self.assertEqual(loaded.platt_b, platt_b)
            self.assertEqual(loaded.threshold, 0.58)

            # Predict proba runs calibrated logits without error
            sample_feats = {c: 0.0 for c in FEATURE_COLS_V2_1}
            p_out = loaded.predict_proba(sample_feats)
            self.assertTrue(0.0 <= float(p_out.flat[0]) <= 1.0)

    def test_09_s4_shadow_gate_nested_platt_and_30d_cadence(self):
        """Verifies S4 SHADOW_RECORDED quarantine, min_gated stress guard, 30d/250-cand eligibility, and regime_coverage refresh."""
        import datetime as _dt
        import paper.dispatcher as disp_mod
        import storage.sqlite_store as ss_mod
        from ml.feature_contract import FEATURE_COLS_V2_1
        from ml.feature_store import train_and_validate_meta_model, MIN_GATED_CANDIDATES

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            db_p = td_p / "audit_nov23.db"
            t_store = SQLiteStore(db_path=str(db_p))
            t_store.init_paper_tables()

            now_ms = now_utc_ms()
            # 1) Non-TEST-DISPATCH S4 candidate routes cleanly to SHADOW_RECORDED without opening a position
            cand_s4 = CandidateRecord(
                candidate_id=f"CAND-SWING-15M-BTCUSDT-{now_ms}",
                timestamp_ms=now_ms,
                symbol="BTCUSDT",
                origin="QUANT",
                engine_version="v2.0-S4-15M",
                model_version="rule-based-15m-pullback",
                signal_version="v2.0",
                decision="ACCEPT",
                direction="LONG",
                decision_reason="S4 15m LONG EMA-pullback",
                hypothetical_entry=80000.0,
                strategy_id="STRAT_SWING_MOMENTUM_V1",
                strategy_version="2.0.0",
                feature_version="2.0",
                parameter_version="2.0",
                signal_score=80.0,
                expected_edge_bps=65.0,
                estimated_cost_bps=10.5,
                expected_net_edge_bps=54.5,
                regime="TRENDING_UP",
                rejection_codes=[],
                created_at_iso=ms_to_iso(now_ms),
            )
            t_store.insert_candidate(cand_s4)

            orig_ds = disp_mod.sqlite_store
            orig_ss = ss_mod.sqlite_store
            try:
                disp_mod.sqlite_store = t_store
                ss_mod.sqlite_store = t_store
                from scripts._strategy_test_fixtures import authorized_runtime_fixture
                with authorized_runtime_fixture():
                    res_s4 = asyncio.run(disp_mod.paper_dispatcher.dispatch_candidate(cand_s4, {}))
                self.assertEqual(res_s4["status"], "SHADOW_RECORDED")
                self.assertEqual(res_s4["reason"], "S4_SHADOW_DISCOVERY_ACTIVE_PER_AUDIT_2026_11_23")
                row_s4 = t_store.get_candidate_by_id(cand_s4.candidate_id)
                self.assertEqual(row_s4["signal_decision"], "ACCEPT")
                self.assertEqual(row_s4["dispatch_status"], "SHADOW_RECORDED")
                self.assertEqual(len(t_store.get_paper_positions(status="ALL", desk="QUANT", execution_mode="ALL")), 0)
            finally:
                disp_mod.sqlite_store = orig_ds
                ss_mod.sqlite_store = orig_ss

            # 2) Nested Platt + gated_candidates_count < min_gated forces cost_stress_2x_passed=False
            rng = np.random.default_rng(123)
            n_rows = 400
            feats = {c: rng.normal(0.0, 1.0, size=n_rows) for c in FEATURE_COLS_V2_1}
            feats["direction_sign"] = np.where(rng.random(n_rows) > 0.5, 1.0, -1.0)
            # Zero-signal noisy labels -> Platt calibration compresses probs below 0.55 so < 50 pass fallback
            y_noise = (rng.random(n_rows) < 0.35).astype(int)
            syn_df = pd.DataFrame(feats)
            syn_df["meta_label"] = y_noise
            syn_df["net_edge_bps"] = np.where(y_noise == 1, 140.0, -65.0)
            syn_df["net_edge_stress_2x_bps"] = np.where(y_noise == 1, 130.0, -75.0)
            syn_df["timestamp_ms"] = np.array([1_793_500_000_000 + i * 600_000 for i in range(n_rows)], dtype=np.int64)
            syn_df["t1_ms"] = syn_df["timestamp_ms"] + 1_800_000

            cv_res = train_and_validate_meta_model(
                syn_df,
                feature_cols=FEATURE_COLS_V2_1,
                label_col="meta_label",
                n_splits=5,
                horizon_bars=30,
                embargo_bars=5,
                threshold=0.70,  # high fallback ensures gated_candidates_count < min_gated
            )
            self.assertLess(cv_res["gated_candidates_count"], MIN_GATED_CANDIDATES)
            self.assertFalse(cv_res["cost_stress_2x_passed"])

            # 3) check_scheduled_retrain_eligibility defers < 30d or < 250 new candidates and allows when both met
            cutoff_ms = now_ms - 10 * 86_400_000  # only 10 days ago
            t_store.insert_ml_model_history({
                "model_id": "meta_model_v2_prev",
                "role": "CHALLENGER",
                "feature_schema_version": FEATURE_SCHEMA_VERSION,
                "training_mode": "CANDIDATE_CONDITIONED_SCHEDULED",
                "training_cutoff_ms": cutoff_ms,
                "n_raw": 500,
                "n_eff": 300.0,
                "feature_cols_json": json.dumps(FEATURE_COLS_V2_1),
                "validation_metrics_json": json.dumps({}),
                "cost_stress_metrics_json": json.dumps({}),
                "promotion_decision": "REJECTED_GATE1_PRESERVED_ACTIVE",
                "promotion_reason": "test",
                "artifact_path": None,
                "created_at_ms": cutoff_ms,
                "created_at_iso": ms_to_iso(cutoff_ms),
            })

            meta_p = td_p / "ml_metadata.json"
            with patch.object(re_mod, "DATA_DIR", td_p), patch.object(re_mod, "METADATA_FILE", meta_p):
                eng = re_mod.MLRetrainingEngine(db_path=str(db_p))
                # 10d elapsed < 30d -> DEFER
                ok_short, reason_short, _ = eng.check_scheduled_retrain_eligibility(
                    now_dt=_dt.datetime.fromtimestamp(now_ms / 1000.0, tz=_dt.timezone.utc)
                )
                self.assertFalse(ok_short)
                self.assertIn("MIN_INTERVAL_NOT_MET", reason_short)

                # Simulate 31 days elapsed, but only 1 candidate after cutoff_ms -> DEFER on candidate count
                now_31d_dt = _dt.datetime.fromtimestamp((cutoff_ms + 31 * 86_400_000) / 1000.0, tz=_dt.timezone.utc)
                ok_few, reason_few, _ = eng.check_scheduled_retrain_eligibility(now_dt=now_31d_dt)
                self.assertFalse(ok_few)
                self.assertIn("MIN_NEW_CANDIDATES_NOT_MET", reason_few)

                # Insert 250 new eligible candidates after cutoff_ms -> ELIGIBLE
                with t_store._get_connection() as conn:
                    conn.executemany(
                        "INSERT INTO crypto_candidate_ledger (candidate_id, timestamp_ms, symbol, origin, strategy_id, engine_version, model_version, signal_version, decision, decision_reason, regime, created_at_iso, signal_decision) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        [
                            (
                                f"CAND-ELIG-{i}",
                                cutoff_ms + (i + 1) * 60_000,
                                "BTCUSDT",
                                "OVERMIND",
                                "STRAT_SUPERHUMAN_SWING_V1",
                                "v2",
                                "m",
                                "v2",
                                "ACCEPT",
                                "SH4 15m LONG",
                                "HIGH_VOLATILITY" if i % 2 == 0 else "TRENDING_DOWN",
                                "2026-11-23T00:00:00Z",
                                "ACCEPT",
                            )
                            for i in range(250)
                        ],
                    )
                    conn.commit()
                ok_both, reason_both, stats_both = eng.check_scheduled_retrain_eligibility(now_dt=now_31d_dt)
                self.assertTrue(ok_both, f"Expected eligible, got {reason_both} ({stats_both})")
                self.assertGreaterEqual(stats_both["new_candidates"], 250)

                # 4) run_retraining_cycle refreshes stale regime_coverage from DB
                meta_p.write_text(json.dumps({
                    "status": "UNVALIDATED",
                    "cadence": "WEEKLY_MONDAY_0000_UTC",
                    "dataset_vitals": {"regime_coverage": ["RANGE"]},
                }), encoding="utf-8")
                updated = eng.run_retraining_cycle(trigger_source="TEST")
                self.assertEqual(updated["cadence"], re_mod.RETRAIN_CADENCE_LABEL)
                regimes = set(updated["dataset_vitals"]["regime_coverage"])
                self.assertIn("HIGH_VOLATILITY", regimes)
                self.assertIn("TRENDING_DOWN", regimes)


if __name__ == "__main__":
    unittest.main()
