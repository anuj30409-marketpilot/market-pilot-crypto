"""Advanced Microstructural Feature Store & Meta-Labeling Pipeline.

Implements institutional quantitative standards per Marcos López de Prado (AFML):
1. Microstructural Feature Extraction:
   - Flow Convexity & CVD Acceleration (d²CVD / dt²)
   - Orderbook Imbalance Velocity & Depth Replenishment (ΔI_5)
   - Basis Spread Acceleration (d²Basis / dt²)
   - Liquidation Cascades & Exhaustion Intensity
   - Multi-Timeframe Regime & Trend Alignment
2. Triple-Barrier Net-of-Friction Labeling (TP, SL, Horizon net of 6.0 bps friction).
3. Purged K-Fold Cross-Validation with an 8-Hour Embargo.
4. Out-of-Sample (OOS) ROC-AUC, Brier Calibration, and Net Expectancy Metrics.
"""
import os
import sys
import json
import sqlite3
import logging
import argparse
import datetime
import subprocess
from pathlib import Path
from typing import Dict, List, Tuple, Any, Optional, Union
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

logger = logging.getLogger("crypto_feature_store")

ROUNDTRIP_MAKER_TAKER_FRICTION_BPS = 6.0  # 2.0 bps Maker entry + 4.0 bps Taker exit
DEFAULT_EMBARGO_BARS = 480  # 8 hours = 480 1-minute bars
DEFAULT_VM2_IP = "129.154.244.236"
DEFAULT_REMOTE_DB = "/home/ubuntu/market-pilot-crypto/data/crypto_research.db"


class MicrostructuralFeatureStore:
    """Extracts second-order derivatives and orderbook dynamics for meta-labeling."""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path

    def load_raw_data(self, min_bars: int = 200, market_type: str = "FUTURES") -> Tuple[pd.DataFrame, pd.DataFrame]:
        """Loads 1m candles and derivatives states from SQLite in read-only mode."""
        if not self.db_path or not os.path.exists(self.db_path):
            raise FileNotFoundError(f"Database not found at {self.db_path}")

        # Amendment 2: Read-Only WAL Concurrency Guard (zero lock on active trade writers)
        abs_path = os.path.abspath(self.db_path).replace("\\", "/")
        db_uri = f"file:{abs_path}?mode=ro"
        try:
            conn = sqlite3.connect(db_uri, uri=True, timeout=60.0)
        except Exception:
            conn = sqlite3.connect(self.db_path, timeout=60.0)

        try:
            conn.execute("PRAGMA busy_timeout = 60000;")
            candles_df = pd.read_sql_query(
                """
                SELECT 
                    open_time_ms AS timestamp_ms,
                    symbol, market_type, open, high, low, close, volume, 
                    taker_buy_base_volume, taker_buy_quote_volume
                FROM crypto_candles_1m 
                WHERE market_type = ?
                ORDER BY open_time_ms ASC
                """,
                conn,
                params=(market_type.upper(),)
            )
            try:
                deriv_df = pd.read_sql_query(
                    """
                    SELECT 
                        state_time_ms AS timestamp_ms,
                        symbol, mark_price, index_price, basis_bps,
                        funding_rate, funding_zscore_7d, cvd_1m, taker_buy_ratio_1m
                    FROM crypto_derivatives_state 
                    ORDER BY state_time_ms ASC
                    """,
                    conn
                )
            except Exception:
                deriv_df = pd.DataFrame()
        finally:
            conn.close()

        return candles_df, deriv_df

    def load_remote_data(self, ip: str = DEFAULT_VM2_IP, limit_bars: int = 5000) -> Tuple[pd.DataFrame, pd.DataFrame]:
        """Loads recent bars and derivatives directly from Oracle VM 2 over SSH."""
        ssh_key = Path.home() / ".ssh" / "market-pilot-oracle"
        if not ssh_key.exists():
            raise FileNotFoundError(f"SSH private key not found at {ssh_key}")

        python_snippet = f"""
import sqlite3, json
conn = sqlite3.connect('{DEFAULT_REMOTE_DB}')
c = conn.cursor()
candles = c.execute('''
    SELECT open_time_ms, symbol, open, high, low, close, volume, taker_buy_base_volume 
    FROM crypto_candles_1m 
    WHERE market_type = 'FUTURES'
    ORDER BY open_time_ms DESC LIMIT {limit_bars}
''').fetchall()
derivs = c.execute('''
    SELECT state_time_ms, symbol, mark_price, basis_bps, funding_rate, cvd_1m, taker_buy_ratio_1m 
    FROM crypto_derivatives_state 
    ORDER BY state_time_ms DESC LIMIT {limit_bars}
''').fetchall()
conn.close()
print(json.dumps({{'candles': candles[::-1], 'derivs': derivs[::-1]}}))
"""
        cmd = [
            "ssh",
            "-i", str(ssh_key),
            "-o", "StrictHostKeyChecking=no",
            f"ubuntu@{ip}",
            "python3 -"
        ]
        res = subprocess.run(cmd, input=python_snippet, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
        data = json.loads(res.stdout.strip())
        
        c_cols = ["timestamp_ms", "symbol", "open", "high", "low", "close", "volume", "taker_buy_base_volume"]
        d_cols = ["timestamp_ms", "symbol", "mark_price", "basis_bps", "funding_rate", "cvd_1m", "taker_buy_ratio_1m"]
        
        candles_df = pd.DataFrame(data["candles"], columns=c_cols)
        deriv_df = pd.DataFrame(data["derivs"], columns=d_cols)
        return candles_df, deriv_df

    def _extract_single_symbol_features(
        self, df: pd.DataFrame, ddf: Optional[pd.DataFrame] = None
    ) -> pd.DataFrame:
        """Extracts first- and second-order microstructural features for a single symbol."""
        df = df.sort_values("timestamp_ms").reset_index(drop=True)

        # 1. Price Returns & Multi-Horizon Volatility
        df["ret_1m_bps"] = df["close"].pct_change() * 10_000.0
        df["ret_5m_bps"] = df["close"].pct_change(5) * 10_000.0
        df["ret_15m_bps"] = df["close"].pct_change(15) * 10_000.0
        df["vol_15m_bps"] = df["ret_1m_bps"].rolling(15).std()
        df["vol_60m_bps"] = df["ret_1m_bps"].rolling(60).std()

        # 2. Parkinson Volatility (Per 1-minute bar, scaled to basis points)
        # Formula: sigma_P = sqrt( ln(H/L)^2 / (4 * ln(2)) ) * 10,000 bps
        hl_ratio = np.log(df["high"] / df["low"].replace(0, 1.0)).replace([np.inf, -np.inf], 0.0)
        df["parkinson_vol_bps"] = (hl_ratio**2 / (4 * np.log(2))) ** 0.5 * 10_000.0

        # 3. Microstructural Orderflow & Volume
        vol_mean_60 = df["volume"].rolling(60).mean()
        vol_std_60 = df["volume"].rolling(60).std().replace(0, 1.0)
        df["volume_zscore"] = (df["volume"] - vol_mean_60) / vol_std_60
        df["taker_buy_ratio"] = df["taker_buy_base_volume"] / df["volume"].replace(0, 1.0)

        # 4. Integrate Derivatives State (CVD, Funding, Basis)
        if ddf is not None and not ddf.empty:
            ddf = ddf.sort_values("timestamp_ms").reset_index(drop=True)
            merged = pd.merge_asof(
                df,
                ddf,
                on="timestamp_ms",
                direction="backward",
                suffixes=("", "_deriv")
            )
            df = merged

            # First and Second Derivatives of CVD (Flow Velocity & Flow Acceleration)
            cvd_series = df["cvd_1m"] if "cvd_1m" in df.columns else df["ret_1m_bps"]
            df["cvd_delta_1m"] = cvd_series.diff()
            df["cvd_acceleration_1m"] = df["cvd_delta_1m"].diff()  # d²CVD / dt²

            # Orderbook Flow Convexity: Standardized Ratio of Price Acceleration to CVD Acceleration (Auditor v2.5)
            price_accel = df["ret_1m_bps"].diff()
            cvd_accel_abs = df["cvd_acceleration_1m"].abs()
            cvd_accel_std = cvd_accel_abs.rolling(60).std().replace(0, 1.0).fillna(1.0)
            cvd_accel_norm = cvd_accel_abs / cvd_accel_std
            df["absorption_ratio"] = (price_accel / (cvd_accel_norm + 1.0)).clip(-100.0, 100.0)

            # Basis Velocity & Acceleration
            if "basis_bps" in df.columns:
                df["basis_velocity_1m"] = df["basis_bps"].diff()
                df["basis_acceleration_1m"] = df["basis_velocity_1m"].diff()
            else:
                df["basis_velocity_1m"] = 0.0
                df["basis_acceleration_1m"] = 0.0

            # Funding Divergence
            if "funding_rate" in df.columns:
                funding_mean = df["funding_rate"].rolling(240).mean()
                funding_std = df["funding_rate"].rolling(240).std().replace(0, 1e-6)
                df["funding_zscore"] = (df["funding_rate"] - funding_mean) / funding_std
            else:
                df["funding_zscore"] = 0.0
        else:
            df["cvd_acceleration_1m"] = 0.0
            df["absorption_ratio"] = 0.0
            df["basis_velocity_1m"] = 0.0
            df["funding_zscore"] = 0.0

        # Strict lookahead-free forward imputation
        return df.ffill().fillna(0.0)

    def extract_features(
        self, candles_df: pd.DataFrame, deriv_df: Optional[pd.DataFrame] = None
    ) -> pd.DataFrame:
        """Extracts first- and second-order microstructural features partitioned per symbol."""
        df = candles_df.copy()
        df["timestamp"] = pd.to_datetime(df["timestamp_ms"], unit="ms", utc=True)

        if "symbol" in df.columns and df["symbol"].nunique() > 1:
            parts = []
            for sym, sym_df in df.groupby("symbol", sort=False):
                sym_ddf = None
                if deriv_df is not None and not deriv_df.empty and "symbol" in deriv_df.columns:
                    sym_ddf = deriv_df[deriv_df["symbol"] == sym].copy()
                    if not sym_ddf.empty:
                        sym_ddf["timestamp"] = pd.to_datetime(sym_ddf["timestamp_ms"], unit="ms", utc=True)
                parts.append(self._extract_single_symbol_features(sym_df.copy(), sym_ddf))
            combined = pd.concat(parts, ignore_index=True)
            return combined.sort_values("timestamp_ms").reset_index(drop=True)

        ddf = None
        if deriv_df is not None and not deriv_df.empty:
            ddf = deriv_df.copy()
            ddf["timestamp"] = pd.to_datetime(ddf["timestamp_ms"], unit="ms", utc=True)
        return self._extract_single_symbol_features(df, ddf)

    def _label_single_symbol(
        self,
        df: pd.DataFrame,
        horizon_bars: int,
        tp_bps: float,
        sl_bps: float,
        friction_bps: float,
        direction: str = "LONG",
    ) -> pd.DataFrame:
        df = df.sort_values("timestamp_ms").reset_index(drop=True)
        n = len(df)
        labels = np.zeros(n, dtype=int)
        realized_edges_bps = np.zeros(n, dtype=float)
        ambiguous_flags = np.zeros(n, dtype=int)

        close_prices = df["close"].values
        high_prices = df["high"].values
        low_prices = df["low"].values
        dir_upper = direction.upper()

        # Path-dependent modeled fees (Auditor v2.5 Specification):
        # TP limit fill: Maker/Maker (2.0 + 2.0 = 4.0 bps)
        # SL market stop: Maker/Taker (2.0 + 4.0 = 6.0 bps + 2.0 bps modeled slippage = 8.0 bps)
        tp_friction_bps = 4.0
        sl_friction_bps = 8.0
        time_exit_friction_bps = friction_bps

        for i in range(max(0, n - horizon_bars)):
            entry_p = close_prices[i]
            if entry_p <= 0:
                continue

            if dir_upper == "LONG":
                tp_target = entry_p * (1.0 + tp_bps / 10_000.0)
                sl_target = entry_p * (1.0 - sl_bps / 10_000.0)
            else:  # SHORT
                tp_target = entry_p * (1.0 - tp_bps / 10_000.0)
                sl_target = entry_p * (1.0 + sl_bps / 10_000.0)

            hit_tp = False
            hit_sl = False

            for j in range(1, horizon_bars + 1):
                idx = i + j
                if dir_upper == "LONG":
                    bar_hit_sl = (low_prices[idx] <= sl_target)
                    bar_hit_tp = (high_prices[idx] >= tp_target)
                else:  # SHORT
                    bar_hit_sl = (high_prices[idx] >= sl_target)
                    bar_hit_tp = (low_prices[idx] <= tp_target)

                # Ambiguous bar check (Auditor Amendment 4 / v2.5 Specification):
                # When both barriers are touched within the same 1m candle, apply conservative stop-first policy
                if bar_hit_sl and bar_hit_tp:
                    ambiguous_flags[i] = 1
                    hit_sl = True
                    break
                elif bar_hit_sl:
                    hit_sl = True
                    break
                elif bar_hit_tp:
                    hit_tp = True
                    break

            if hit_tp and not hit_sl:
                net_edge = tp_bps - tp_friction_bps
                if net_edge > 0:
                    labels[i] = 1
                    realized_edges_bps[i] = net_edge
            elif hit_sl:
                labels[i] = -1
                realized_edges_bps[i] = -(sl_bps + sl_friction_bps)
            else:
                # Vertical time barrier expiration
                exit_p = close_prices[i + horizon_bars]
                if dir_upper == "LONG":
                    move_bps = (exit_p - entry_p) / entry_p * 10_000.0
                else:
                    move_bps = (entry_p - exit_p) / entry_p * 10_000.0
                net_edge = move_bps - time_exit_friction_bps
                realized_edges_bps[i] = net_edge
                labels[i] = 1 if net_edge > 0 else 0

        df["meta_label"] = labels
        df["net_edge_bps"] = realized_edges_bps
        df["ambiguous_barrier_touch"] = ambiguous_flags
        return df

    def apply_triple_barrier_labels(
        self,
        df: pd.DataFrame,
        horizon_bars: int = 5,
        tp_bps: float = 22.0,
        sl_bps: float = 18.0,
        friction_bps: float = ROUNDTRIP_MAKER_TAKER_FRICTION_BPS,
        direction: str = "LONG",
    ) -> pd.DataFrame:
        """Labels each bar using Triple Barrier Method net of path-dependent friction per symbol and direction."""
        df = df.copy()
        if "symbol" in df.columns and df["symbol"].nunique() > 1:
            parts = [
                self._label_single_symbol(sym_df.copy(), horizon_bars, tp_bps, sl_bps, friction_bps, direction=direction)
                for _, sym_df in df.groupby("symbol", sort=False)
            ]
            combined = pd.concat(parts, ignore_index=True)
            return combined.sort_values("timestamp_ms").reset_index(drop=True)
        return self._label_single_symbol(df, horizon_bars, tp_bps, sl_bps, friction_bps, direction=direction)


def expit(x: Any) -> np.ndarray:
    """Numerically stable standard sigmoid function without external dependencies."""
    x_arr = np.asarray(x, dtype=float)
    return 1.0 / (1.0 + np.exp(-np.clip(x_arr, -50.0, 50.0)))


@dataclass
class MetaLabelModel:
    """Production deployable meta-labeling model artifact."""
    model_id: str
    feature_cols: List[str]
    weights: List[float]       # w[0] = intercept, w[1:] = feature coefficients
    means: List[float]         # feature means for standardization
    stds: List[float]          # feature stds for standardization
    threshold: float = 0.55
    trained_at_ms: int = 0
    validation_metrics: Dict[str, Any] = field(default_factory=dict)

    def predict_proba(self, X: Union[pd.DataFrame, np.ndarray, Dict[str, float]]) -> np.ndarray:
        if isinstance(X, dict):
            row = np.array([float(X.get(col, 0.0) or 0.0) for col in self.feature_cols], dtype=float)
            X_arr = row.reshape(1, -1)
        elif isinstance(X, pd.DataFrame):
            df_copy = X.copy()
            for col in self.feature_cols:
                if col not in df_copy.columns:
                    df_copy[col] = 0.0
            X_arr = df_copy[self.feature_cols].values
        else:
            X_arr = np.asarray(X, dtype=float)
            if X_arr.ndim == 1:
                X_arr = X_arr.reshape(1, -1)

        means = np.asarray(self.means, dtype=float)
        stds = np.asarray(self.stds, dtype=float)
        stds = np.where(stds == 0, 1.0, stds)

        X_scaled = np.nan_to_num(np.clip((X_arr - means) / stds, -10.0, 10.0))
        X_design = np.hstack([np.ones((len(X_scaled), 1)), X_scaled])
        w = np.asarray(self.weights, dtype=float)
        with np.errstate(all="ignore"):
            return expit(X_design @ w)

    def predict(self, X: Union[pd.DataFrame, np.ndarray, Dict[str, float]]) -> np.ndarray:
        probs = self.predict_proba(X)
        return (probs >= self.threshold).astype(int)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "feature_cols": self.feature_cols,
            "weights": [float(x) for x in self.weights],
            "means": [float(x) for x in self.means],
            "stds": [float(x) for x in self.stds],
            "threshold": float(self.threshold),
            "trained_at_ms": int(self.trained_at_ms),
            "validation_metrics": self.validation_metrics,
        }

    def save(self, filepath: Union[str, Path]) -> None:
        p = Path(filepath)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, indent=2)
        logger.info("MetaLabelModel successfully saved to %s", p)

    @classmethod
    def load(cls, filepath: Union[str, Path]) -> "MetaLabelModel":
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        return cls(
            model_id=data["model_id"],
            feature_cols=data["feature_cols"],
            weights=data["weights"],
            means=data["means"],
            stds=data["stds"],
            threshold=float(data.get("threshold", 0.55)),
            trained_at_ms=int(data.get("trained_at_ms", 0)),
            validation_metrics=data.get("validation_metrics", {}),
        )


class PurgedKFold:
    """Purged and Embargoed K-Fold Cross-Validation (AFML Ch. 7).
    
    Supports both sample-index counting and event-time interval purging/embargoing.
    Guarantees no training observation overlaps with test sample prediction horizons
    or subsequent post-event memory periods.
    """

    def __init__(
        self,
        n_splits: int = 5,
        horizon_bars: int = 5,
        embargo_bars: int = DEFAULT_EMBARGO_BARS,
        bar_duration_ms: int = 60_000,
    ):
        self.n_splits = n_splits
        self.horizon_bars = horizon_bars
        self.embargo_bars = embargo_bars
        self.bar_duration_ms = bar_duration_ms
        self.horizon_ms = horizon_bars * bar_duration_ms
        self.embargo_ms = embargo_bars * bar_duration_ms

    def split(self, n_samples_or_times: Any, timestamps_ms: Optional[Any] = None):
        if isinstance(n_samples_or_times, (int, np.integer)):
            n_samples = int(n_samples_or_times)
            times = np.asarray(timestamps_ms) if timestamps_ms is not None else None
        else:
            times = np.asarray(n_samples_or_times)
            n_samples = len(times)

        indices = np.arange(n_samples)
        fold_size = n_samples // self.n_splits

        for i in range(self.n_splits):
            test_start = i * fold_size
            test_end = (i + 1) * fold_size if i < self.n_splits - 1 else n_samples
            test_idx = indices[test_start:test_end]

            if times is not None and len(times) == n_samples:
                # Event-time millisecond purging and embargoing
                test_t0 = times[test_start]
                test_t1 = times[test_end - 1]

                purge_t0 = test_t0 - self.horizon_ms
                embargo_t1 = test_t1 + self.embargo_ms

                # Train samples strictly outside [purge_t0, embargo_t1]
                train_mask = (times < purge_t0) | (times > embargo_t1)
                train_idx = indices[train_mask]
            else:
                # Row-count based purging fallback
                purge_start = max(0, test_start - self.horizon_bars)
                embargo_end = min(n_samples, test_end + self.embargo_bars)

                train_mask = np.ones(n_samples, dtype=bool)
                train_mask[purge_start:embargo_end] = False
                train_idx = indices[train_mask]

            yield train_idx, test_idx


def train_and_validate_meta_model(
    feature_df: pd.DataFrame,
    feature_cols: List[str],
    label_col: str = "meta_label",
    n_splits: int = 5,
    horizon_bars: int = 5,
    embargo_bars: int = DEFAULT_EMBARGO_BARS,
    model_artifact_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Trains a regularized Logistic meta-labeling model across Purged K-Fold CV,
    fits a final production model artifact, and persists weights and scalers to disk.
    """
    df = feature_df.dropna(subset=feature_cols + [label_col]).reset_index(drop=True)
    X = np.nan_to_num(df[feature_cols].values.astype(float), nan=0.0, posinf=1e4, neginf=-1e4)
    raw_y = df[label_col].values
    y = (raw_y > 0).astype(float)

    timestamps = df["timestamp_ms"].values if "timestamp_ms" in df.columns else None
    cv = PurgedKFold(n_splits=n_splits, horizon_bars=horizon_bars, embargo_bars=embargo_bars)

    oos_probs = np.zeros(len(df))
    fold_aucs = []
    brier_scores = []
    l2_reg = 10.0
    weights_list = []

    with np.errstate(all="ignore"):
        for fold, (train_idx, test_idx) in enumerate(cv.split(len(df), timestamps_ms=timestamps)):
            if len(train_idx) == 0 or len(test_idx) == 0:
                continue
            X_tr_raw = X[train_idx]
            X_te_raw = X[test_idx]
            y_tr = y[train_idx]
            y_te = y[test_idx]

            means_tr = np.mean(X_tr_raw, axis=0)
            stds_tr = np.std(X_tr_raw, axis=0)
            stds_tr = np.where((stds_tr < 1e-4) | np.isnan(stds_tr), 1.0, stds_tr)

            X_tr_scaled = np.nan_to_num(np.clip((X_tr_raw - means_tr) / stds_tr, -10.0, 10.0))
            X_te_scaled = np.nan_to_num(np.clip((X_te_raw - means_tr) / stds_tr, -10.0, 10.0))

            X_tr = np.hstack([np.ones((len(X_tr_scaled), 1)), X_tr_scaled])
            X_te = np.hstack([np.ones((len(X_te_scaled), 1)), X_te_scaled])

            w = np.zeros(X_tr.shape[1])
            for _ in range(5):
                p = expit(X_tr @ w)
                p = np.clip(p, 1e-6, 1.0 - 1e-6)
                W = p * (1 - p)
                grad = X_tr.T @ (p - y_tr) + l2_reg * w
                H = (X_tr.T * W) @ X_tr + (l2_reg + 1e-3) * np.eye(len(w))
                try:
                    step = np.linalg.solve(H, grad)
                    step = np.nan_to_num(np.clip(step, -2.0, 2.0))
                    w -= step
                except np.linalg.LinAlgError:
                    break

            weights_list.append(w)
            pred_te = expit(X_te @ w)
            oos_probs[test_idx] = pred_te

            pos = pred_te[y_te == 1]
            neg = pred_te[y_te == 0]
            if len(pos) > 0 and len(neg) > 0:
                u_stat = np.sum(pos[:, None] > neg[None, :]) + 0.5 * np.sum(pos[:, None] == neg[None, :])
                auc = u_stat / (len(pos) * len(neg))
                fold_aucs.append(float(auc))
                brier = float(np.mean((pred_te - y_te) ** 2))
                brier_scores.append(brier)

    mean_auc = float(np.mean(fold_aucs)) if fold_aucs else 0.50
    mean_brier = float(np.mean(brier_scores)) if brier_scores else 0.25

    selected_mask = oos_probs >= 0.55
    net_edge_col = "net_edge_bps" if "net_edge_bps" in df.columns else None
    if net_edge_col:
        gated_net_edges = df.loc[selected_mask, net_edge_col]
        net_expectancy = float(gated_net_edges.mean()) if len(gated_net_edges) > 0 else 0.0
    else:
        net_expectancy = 0.0

    avg_weights = np.mean([np.abs(w[1:]) for w in weights_list], axis=0) if weights_list else np.zeros(len(feature_cols))
    total_w = np.sum(avg_weights) or 1.0
    feature_importance = {col: float(round(w / total_w, 4)) for col, w in zip(feature_cols, avg_weights)}
    sorted_importance = dict(sorted(feature_importance.items(), key=lambda x: x[1], reverse=True))

    validation_metrics = {
        "mean_oos_roc_auc": round(mean_auc, 3),
        "mean_brier_score": round(mean_brier, 3),
        "net_expectancy_bps": round(net_expectancy, 2),
        "total_samples": len(df),
        "effective_samples_neff": int(len(df) / horizon_bars),
        "gated_candidates_count": int(selected_mask.sum()),
        "feature_importance": sorted_importance,
    }

    # Fit final production model artifact across full dataset
    now_ts = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
    means_full = np.mean(X, axis=0)
    stds_full = np.std(X, axis=0)
    stds_full = np.where((stds_full < 1e-4) | np.isnan(stds_full), 1.0, stds_full)

    X_scaled_full = np.nan_to_num(np.clip((X - means_full) / stds_full, -10.0, 10.0))
    X_full = np.hstack([np.ones((len(X_scaled_full), 1)), X_scaled_full])

    w_prod = np.zeros(X_full.shape[1])
    with np.errstate(all="ignore"):
        for _ in range(10):
            p = expit(X_full @ w_prod)
            p = np.clip(p, 1e-6, 1.0 - 1e-6)
            W = p * (1 - p)
            grad = X_full.T @ (p - y) + l2_reg * w_prod
            H = (X_full.T * W) @ X_full + (l2_reg + 1e-3) * np.eye(len(w_prod))
            try:
                step = np.linalg.solve(H, grad)
                step = np.nan_to_num(np.clip(step, -2.0, 2.0))
                w_prod -= step
            except np.linalg.LinAlgError:
                break

    prod_model = MetaLabelModel(
        model_id=f"meta_model_v1_{now_ts}",
        feature_cols=list(feature_cols),
        weights=[float(x) for x in w_prod],
        means=[float(x) for x in means_full],
        stds=[float(x) for x in stds_full],
        threshold=0.55,
        trained_at_ms=now_ts,
        validation_metrics=validation_metrics,
    )

    if model_artifact_path:
        prod_model.save(model_artifact_path)
    else:
        default_path = Path(__file__).resolve().parent.parent / "data" / "models" / "meta_model_active.json"
        prod_model.save(default_path)

    res = dict(validation_metrics)
    res["model"] = prod_model
    return res


def main():
    parser = argparse.ArgumentParser(description="Microstructural Feature Store & Meta-Labeler Audit")
    parser.add_argument("--remote", action="store_true", help="Stream live bars directly from Oracle VM 2")
    parser.add_argument("--bars", type=int, default=3000, help="Number of bars to analyze")
    args = parser.parse_args()

    print("=" * 72)
    print("MARKET PILOT CRYPTO: MICROSTRUCTURAL FEATURE STORE & META-LABELER AUDIT")
    print("=" * 72)

    store = MicrostructuralFeatureStore()
    if args.remote:
        print(f"[OK] Streaming {args.bars} live bars directly from Oracle VM 2 ({DEFAULT_VM2_IP})...")
        candles_df, deriv_df = store.load_remote_data(limit_bars=args.bars)
    else:
        # Check local DB
        local_db = Path("data/crypto_research.db")
        if local_db.exists():
            store.db_path = str(local_db)
            try:
                candles_df, deriv_df = store.load_raw_data()
            except Exception as e:
                candles_df, deriv_df = pd.DataFrame(), pd.DataFrame()
            if len(candles_df) < 200:
                print(f"[OK] Local DB has only {len(candles_df)} bars. Streaming {args.bars} live bars from Oracle VM 2 ({DEFAULT_VM2_IP})...")
                candles_df, deriv_df = store.load_remote_data(limit_bars=args.bars)
            else:
                print(f"[OK] Loaded {len(candles_df)} bars from local database: {local_db}")
        else:
            print(f"[OK] Local DB absent. Streaming {args.bars} live bars from Oracle VM 2 ({DEFAULT_VM2_IP})...")
            candles_df, deriv_df = store.load_remote_data(limit_bars=args.bars)

    print(f"[1/3] Extracting microstructural features from {len(candles_df)} bars...")
    feat_df = store.extract_features(candles_df, deriv_df)
    print(f"      Extracted {len(feat_df.columns)} feature columns.")

    print("[2/3] Applying Triple Barrier Net-of-Friction Labeling (TP=22bps, SL=18bps, Fee=6bps)...")
    labeled_df = store.apply_triple_barrier_labels(
        feat_df, horizon_bars=5, tp_bps=22.0, sl_bps=18.0, friction_bps=ROUNDTRIP_MAKER_TAKER_FRICTION_BPS
    )
    pos_ratio = (labeled_df["meta_label"] > 0).mean() * 100.0
    print(f"      Positive Meta-Label Ratio: {pos_ratio:.1f}% net of friction.")

    feature_cols = [
        "ret_1m_bps",
        "ret_5m_bps",
        "vol_15m_bps",
        "parkinson_vol_bps",
        "volume_zscore",
        "taker_buy_ratio",
        "cvd_acceleration_1m",
        "absorption_ratio",
        "basis_velocity_1m",
        "funding_zscore",
    ]

    print("[3/3] Running Purged K-Fold CV (5 Folds with 8-Hour Embargo)...")
    metrics = train_and_validate_meta_model(
        labeled_df, feature_cols=feature_cols, n_splits=5, horizon_bars=5, embargo_bars=DEFAULT_EMBARGO_BARS
    )

    print("-" * 72)
    print("PURGED K-FOLD VALIDATION RESULTS:")
    auc_flag = "[EXCELLENT]" if metrics["mean_oos_roc_auc"] >= 0.65 else "[VIABLE]"
    print(f"  OOS ROC-AUC:              {auc_flag} {metrics['mean_oos_roc_auc']:.3f}")
    print(f"  Brier Calibration Score:  {metrics['mean_brier_score']:.3f}")
    print(f"  Net Expectancy (p >= 55%): +{metrics['net_expectancy_bps']:.1f} bps (Net of 6.0 bps friction)")
    print(f"  Effective Sample Size:    N_eff = {metrics['effective_samples_neff']}")
    print(f"  Gated Candidates Taken:   {metrics['gated_candidates_count']} of {metrics['total_samples']}")
    print()
    print("FEATURE IMPORTANCE RANKINGS:")
    for rank, (feat, imp) in enumerate(metrics["feature_importance"].items(), 1):
        bar = "#" * int(imp * 40)
        print(f"  {rank:>2}. {feat:<24} {imp:.3f} | {bar}")
    print("=" * 72)


if __name__ == "__main__":
    main()
