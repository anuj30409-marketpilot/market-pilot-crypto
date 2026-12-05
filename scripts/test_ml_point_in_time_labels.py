"""Provenance and modeled-outcome tests. The challenger must not leak or promote."""
from types import SimpleNamespace

import numpy as np
import pandas as pd

from ml import feature_store as fs
from ml.feature_contract import (
    CANDLE_STEP_MS, FEATURE_COLS_V2_1, PIT_FEATURE_WINDOW_BARS,
    compute_causal_features_df, point_in_time_feature_clock,
)
from storage.sqlite_store import SQLiteStore

M = CANDLE_STEP_MS
T = (1_793_500_000_000 // M) * M
S4 = "STRAT_SWING_MOMENTUM_V1"

# Deliberately reproduce the additive collector schema so the tests can
# independently verify both old and new databases without using the collector.
PROVENANCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS crypto_candle_provenance (
    symbol TEXT NOT NULL, market_type TEXT NOT NULL, open_time_ms INTEGER NOT NULL,
    source TEXT NOT NULL, is_closed INTEGER NOT NULL CHECK(is_closed IN (0,1)),
    event_time_ms INTEGER NOT NULL, received_at_ms INTEGER NOT NULL,
    PRIMARY KEY(symbol, market_type, open_time_ms)
) WITHOUT ROWID
"""


def test_verified_loader_excludes_legacy_provisional_late_and_mismatched_rows(tmp_path):
    db = tmp_path / "point-in-time.db"
    storage = SQLiteStore(db)
    fs_store = fs.MicrostructuralFeatureStore(db)
    with storage._get_connection() as conn:
        conn.execute(PROVENANCE_SCHEMA)
        for idx in range(5):
            start = T + idx * M
            close = start + M - 1
            receipt = (T + 20 * M) if idx == 3 else (close + 1)
            values = ("BTCUSDT", "FUTURES", start, close, 100, 101, 99, 100, 20, 2000, 2, 10, 1000, close, receipt)
            conn.execute("INSERT INTO crypto_candles_1m VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values)
            if idx:
                conn.execute(
                    "INSERT INTO crypto_candle_provenance VALUES (?,?,?,?,?,?,?)",
                    ("BTCUSDT", "FUTURES", start, "BINANCE_WS", int(idx != 1), close, receipt + int(idx == 4)),
                )
    candles, _ = fs_store.load_verified_symbol_data("BTCUSDT", T, T + 6 * M, T + 6 * M)
    assert candles["timestamp_ms"].tolist() == [T + 2 * M]
    assert candles["available_at_ms"].tolist() == [T + 3 * M]


def test_feature_window_waits_for_older_late_final_and_rejects_sequence_gap():
    ts = T + np.arange(PIT_FEATURE_WINDOW_BARS + 1) * M
    candles = pd.DataFrame({"timestamp_ms": ts, "available_at_ms": ts + M})
    delayed_until = int(ts[-1] + 5 * M)
    candles.loc[0, "available_at_ms"] = delayed_until
    got = point_in_time_feature_clock(candles)
    assert got["feature_available_at_ms"].tolist() == [delayed_until, ts[-1] + M]
    assert point_in_time_feature_clock(candles.drop(index=3)).empty


def test_derivative_snapshot_is_not_on_its_bar_open_and_late_revision_is_stale():
    ts = T + np.arange(3) * M
    candles = pd.DataFrame({
        "timestamp_ms": ts, "high": [101] * 3, "low": [99] * 3,
        "close": [100] * 3, "volume": [20] * 3, "taker_buy_base_volume": [10] * 3,
    })
    deriv = pd.DataFrame({
        "timestamp_ms": [T - M, T, T + M],
        "available_at_ms": [T, T + M + 1, T + 100 * M],
        "basis_bps": [2.0, 7.0, 500.0],
    })
    got = compute_causal_features_df(candles, deriv)["basis_velocity_1m"].to_numpy()
    assert np.isnan(got[0])
    assert got[1:].tolist() == [0.0, 5.0]


def test_outcome_clock_respects_close_receipt_and_never_jumps_a_gap():
    ts = np.array([T, T + M, T + 2 * M])
    assert fs._next_modeled_entry_index(ts, T + 25_000) == 1
    assert fs._next_modeled_entry_index(ts, T + M) == 2
    assert fs._next_modeled_entry_index(ts[[0, 2]], T + 25_000) is None
    result = fs._simulate_ratchet_swing_outcome(
        ts, np.array([100, 100.5, 102]), np.array([100, 99.9, 99.9]),
        np.array([100, 100.2, 101]), 1, 100.0, "LONG", S4,
        np.array([T + M, T + 5 * M, T + 3 * M]),
    )
    assert result["label_basis"] == fs.MODELED_LABEL_BASIS
    assert result["t1_ms"] == T + 5 * M
    assert fs._simulate_ratchet_swing_outcome(
        ts[[0, 2]], np.array([100.1, 102]), np.array([99.9, 99.9]),
        np.array([100, 101]), 0, 100.0, "LONG", S4,
    ) is None


def test_challenger_labels_next_open_and_simulated_validation_cannot_promote(monkeypatch):
    ts = T + np.arange(320) * M
    candles = pd.DataFrame({
        "timestamp_ms": ts, "available_at_ms": ts + M, "open": 100.0,
        "high": 102.0, "low": 99.9, "close": 101.0,
    })
    candles.loc[310, ["high", "close"]] = [125.0, 124.0]
    event = {
        "candidate_id": "candidate-one", "symbol": "BTCUSDT", "strategy_id": S4,
        "timestamp_ms": int(ts[310]) + 25_000, "decision_reason": "Narrative says SHORT",
        "direction": "LONG", "signal_decision": "ACCEPT", "pos_realised_pnl": -999.0,
    }
    store = SimpleNamespace(
        load_eligible_candidates=lambda **_: pd.DataFrame([event, {
            **event, "candidate_id": "legacy-no-side", "direction": None,
        }]),
        load_verified_symbol_data=lambda **_: (candles, pd.DataFrame()),
    )
    fake_features = pd.DataFrame({"timestamp_ms": ts, **{col: np.full(len(ts), 0.5) for col in FEATURE_COLS_V2_1}})
    monkeypatch.setattr(fs, "compute_causal_features_df", lambda *_args, **_kwargs: fake_features)
    monkeypatch.setattr(fs, "_compute_event_uniqueness_weights", lambda *_: (np.array([1.0]), 500.0))
    seen = []

    def train(dataset, **kwargs):
        seen.extend(dataset.to_dict("records"))
        assert kwargs["save_active"] is False
        return {
            "model": SimpleNamespace(validation_metrics={}), "mean_oos_roc_auc": 0.90,
            "mean_brier_score": 0.10, "base_rate_brier": 0.25,
            "cost_stress_2x_passed": True, "cost_stress_2x_net_expectancy_bps": 60,
            "acceptance_rate": 0.55, "gated_candidates_count": 100,
            "net_expectancy_bps": 100, "paired_incremental_net_edge_bps": 20,
        }

    monkeypatch.setattr(fs, "train_and_validate_meta_model", train)
    result = fs.evaluate_and_train_candidate_challenger(store, min_events=1)
    assert len(seen) == 1
    assert seen[0]["modeled_entry_price"] == 100.0
    assert seen[0]["modeled_entry_time_ms"] == ts[311]
    assert seen[0]["recorded_ledger_pnl"] == -999.0
    assert seen[0]["meta_label"] == 1
    assert result["training_cutoff_ms"] == ts[312]
    assert result["validation_metrics"]["observed_execution_rows"] == 0
    assert result["validation_metrics"]["recorded_ledger_rows"] == 1
    assert result["gate1_passed"] is False
    assert result["gate1_reasons"] == [fs.PROMOTION_EVIDENCE_HOLD]
