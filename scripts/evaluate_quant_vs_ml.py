"""Evaluates and compares Quant-only vs Quant + ML Meta-Model filtering on empirical data.

Measures:
1. Trade counts and acceptance rates.
2. Win rate (% positive realized net return).
3. Mean net edge / expectancy (bps net of 6.0 bps friction).
4. Total cumulative return (bps).
5. False positive reduction / loss avoidance.
"""
import sys
import logging
from pathlib import Path
import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from ml.feature_store import MicrostructuralFeatureStore, MetaLabelModel
from ml.inference import load_active_model

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("evaluate_quant_vs_ml")


def run_comparative_evaluation(db_path: str = "data/crypto_research_vm2.db"):
    print("=" * 76)
    print("EMPIRICAL COMPARATIVE EVALUATION: QUANT-ONLY BASELINE vs QUANT + ML META-MODEL")
    print("=" * 76)

    store = MicrostructuralFeatureStore(db_path)
    candles_df, deriv_df = store.load_raw_data(min_bars=500, market_type="FUTURES")
    print(f"Loaded {len(candles_df)} historical 1m bars from {db_path}.")

    # Extract features strictly forward without lookahead
    feat_df = store.extract_features(candles_df, deriv_df)
    labeled_df = store.apply_triple_barrier_labels(
        feat_df,
        horizon_bars=5,
        tp_bps=22.0,
        sl_bps=18.0,
        friction_bps=6.0,
    )

    feature_cols = [
        "ret_1m_bps", "ret_5m_bps", "vol_15m_bps", "parkinson_vol_bps",
        "volume_zscore", "taker_buy_ratio", "cvd_acceleration_1m",
        "absorption_ratio", "basis_velocity_1m", "funding_zscore",
    ]

    model = load_active_model()
    if model is None:
        print("No active model found. Training active model...")
        from ml.retraining_engine import MLRetrainingEngine
        engine = MLRetrainingEngine(db_path=db_path)
        engine.run_retraining_cycle()
        model = load_active_model()

    print(f"Active Model ID: {model.model_id}")
    print(f"Model Feature Columns: {len(model.feature_cols)}")
    print(f"Model Gating Probability Threshold: {model.threshold:.2f}")

    # Baseline: All candidates passing Quant triple-barrier conditions
    total_candidates = len(labeled_df)
    baseline_returns = labeled_df["net_edge_bps"].values
    baseline_labels = (labeled_df["meta_label"].values > 0).astype(int)

    # ML Inference Evaluation
    X_mat = np.nan_to_num(labeled_df[feature_cols].values.astype(float))
    probs = model.predict_proba(X_mat)
    ml_passed_mask = probs >= model.threshold

    # Quant + ML Filtered Subset
    ml_candidates_count = int(np.sum(ml_passed_mask))
    ml_returns = baseline_returns[ml_passed_mask]
    ml_labels = baseline_labels[ml_passed_mask]

    # Metrics computation
    def calc_metrics(returns: np.ndarray, labels: np.ndarray):
        n = len(returns)
        if n == 0:
            return {"count": 0, "win_rate": 0.0, "mean_net_edge": 0.0, "total_net_return": 0.0, "profit_factor": 0.0}
        win_rate = float(np.mean(labels)) * 100.0
        mean_edge = float(np.mean(returns))
        total_pnl = float(np.sum(returns))
        wins = returns[returns > 0]
        losses = returns[returns < 0]
        gross_profit = float(np.sum(wins)) if len(wins) > 0 else 0.0
        gross_loss = float(abs(np.sum(losses))) if len(losses) > 0 else 1.0
        profit_factor = gross_profit / gross_loss if gross_loss > 0 else 0.0
        return {
            "count": n,
            "win_rate": round(win_rate, 2),
            "mean_net_edge": round(mean_edge, 2),
            "total_net_return": round(total_pnl, 1),
            "profit_factor": round(profit_factor, 2),
        }

    base_m = calc_metrics(baseline_returns, baseline_labels)
    ml_m = calc_metrics(ml_returns, ml_labels)

    # Rejection impact
    rejected_mask = ~ml_passed_mask
    rej_returns = baseline_returns[rejected_mask]
    rej_labels = baseline_labels[rejected_mask]
    rej_m = calc_metrics(rej_returns, rej_labels)

    print("\n" + "-" * 76)
    print(f"{'Performance Metric':<32} | {'Quant Baseline':<18} | {'Quant + ML Meta':<18}")
    print("-" * 76)
    print(f"{'Total Evaluated Signals':<32} | {base_m['count']:<18} | {ml_m['count']:<18}")
    acc_pct = f"{ml_m['count'] / base_m['count'] * 100:.1f}%" if base_m['count'] > 0 else "0.0%"
    print(f"{'Signal Acceptance Rate':<32} | {'100.0%':<18} | {acc_pct:<18}")
    print(f"{'Empirical Win Rate':<32} | {base_m['win_rate']:<17}% | {ml_m['win_rate']:<17}%")
    print(f"{'Mean Net Edge (bps / trade)':<32} | {base_m['mean_net_edge']:<18} | {ml_m['mean_net_edge']:<18}")
    print(f"{'Cumulative Net Return (bps)':<32} | {base_m['total_net_return']:<18} | {ml_m['total_net_return']:<18}")
    print(f"{'Profit Factor':<32} | {base_m['profit_factor']:<18} | {ml_m['profit_factor']:<18}")
    print("-" * 76)

    print("\nREJECTED TRADES PROFILE (Negative Proof / Loss Avoidance):")
    print(f"  - Rejected Count: {rej_m['count']} ({rej_m['count'] / base_m['count'] * 100:.1f}% of total)")
    print(f"  - Rejected Win Rate: {rej_m['win_rate']}%")
    print(f"  - Rejected Mean Edge: {rej_m['mean_net_edge']} bps")
    print(f"  - Avoided Losses / Drag: {rej_m['total_net_return']} bps")

    win_rate_delta = ml_m['win_rate'] - base_m['win_rate']
    edge_delta = ml_m['mean_net_edge'] - base_m['mean_net_edge']
    print("\nVERDICT:")
    if edge_delta > 0 and win_rate_delta >= 0:
        print(f"  [POSITIVE ALPHA] ML Meta-Model IMPROVES performance over Quant baseline:")
        print(f"  Win Rate Delta: {win_rate_delta:+.2f}%, Net Edge Delta: {edge_delta:+.2f} bps/trade.")
    elif edge_delta > 0:
        print(f"  [EDGE EXPANSION] ML Meta-Model expands net edge (+{edge_delta:.2f} bps) by pruning high-drag trades.")
    else:
        print(f"  [NO MARGINAL EDGE] ML Meta-Model does not show net edge expansion on this sample ({edge_delta:+.2f} bps).")
    print("=" * 76)
    return base_m, ml_m, rej_m


if __name__ == "__main__":
    run_comparative_evaluation()
