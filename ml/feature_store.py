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

from ml.feature_contract import (
    FEATURE_SCHEMA_VERSION,
    FEATURE_COLS_V2,
    FEATURE_COLS_V2_1,
    FEATURE_COLS_ACTIVE,
    CANDLE_STEP_MS,
    compute_causal_features_df,
    compute_roc_auc_fast,
    direction_to_sign,
    point_in_time_feature_clock,
)

logger = logging.getLogger("crypto_feature_store")

ROUNDTRIP_MAKER_TAKER_FRICTION_BPS = 6.0  # 2.0 bps Maker entry + 4.0 bps Taker exit
DEFAULT_EMBARGO_BARS = 480  # 8 hours = 480 1-minute bars
DEFAULT_LOOKBACK_DAYS = 30
MIN_GATED_CANDIDATES = 50
DEFAULT_MAX_CANDLE_ROWS = 90_000
DEFAULT_MAX_DERIV_ROWS = 90_000
DEFAULT_MAX_CANDLE_ROWS_PER_SYMBOL = 45_000
DEFAULT_MAX_CANDIDATE_ROWS = 15_000
DEFAULT_VM2_IP = "129.154.244.236"
DEFAULT_REMOTE_DB = "/home/ubuntu/market-pilot-crypto/data/crypto_research.db"
MODELED_LABEL_BASIS = "CANDLE_MODELED_NEXT_MINUTE_OPEN"
MODELED_VALIDATION_BASIS = "RETROSPECTIVE_PURGED_CV_DIAGNOSTIC"
PROMOTION_EVIDENCE_HOLD = "UNVERIFIED_FORWARD_EXECUTION_EVIDENCE: modeled candle labels and retrospective validation only"


class MicrostructuralFeatureStore:
    """Extracts second-order derivatives and orderbook dynamics for meta-labeling."""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path

    def _connect_ro(self) -> sqlite3.Connection:
        uri = Path(self.db_path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=60.0)
        conn.execute("PRAGMA query_only = ON;")
        conn.execute("PRAGMA busy_timeout = 60000;")
        return conn

    def load_verified_symbol_data(
        self, symbol: str, min_timestamp_ms: int, max_timestamp_ms: int,
        evaluation_cutoff_ms: int, max_rows: int = DEFAULT_MAX_CANDLE_ROWS_PER_SYMBOL,
    ) -> Tuple[pd.DataFrame, pd.DataFrame]:
        """Use only canonical finalized Futures candles for scheduled challenger research.

        Candles missing the separate atomic provenance row are legacy/unknown,
        even if an old storage row happens to look complete. Derivative
        snapshots use actual persistence clocks, not their bar-open keys.
        """
        conn = self._connect_ro()
        try:
            has_receipts = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='crypto_candle_provenance'"
            ).fetchone()
            if not has_receipts:
                return pd.DataFrame(), pd.DataFrame()
            candles = pd.read_sql_query(
                """
                SELECT c.open_time_ms AS timestamp_ms, c.open, c.high, c.low, c.close,
                       c.volume, c.taker_buy_base_volume,
                       MAX(c.open_time_ms + 60000, p.received_at_ms, p.event_time_ms) AS available_at_ms
                FROM crypto_candles_1m c
                JOIN crypto_candle_provenance p USING (symbol, market_type, open_time_ms)
                WHERE c.symbol = ? AND c.market_type = 'FUTURES'
                  AND c.open_time_ms BETWEEN ? AND ?
                  AND c.open_time_ms % 60000 = 0
                  AND c.close_time_ms = c.open_time_ms + 59999
                  AND p.is_closed = 1 AND p.source IN ('BINANCE_WS', 'BINANCE_REST')
                  AND p.event_time_ms = c.event_time_ms AND p.received_at_ms = c.received_at_ms
                  AND p.event_time_ms >= c.close_time_ms AND p.received_at_ms >= c.close_time_ms
                  AND MAX(c.open_time_ms + 60000, p.received_at_ms, p.event_time_ms) <= ?
                ORDER BY c.open_time_ms DESC LIMIT ?
                """,
                conn, params=(symbol.upper(), min_timestamp_ms, max_timestamp_ms, evaluation_cutoff_ms, max_rows),
            )
            if candles.empty:
                return candles, pd.DataFrame()
            deriv = pd.read_sql_query(
                """
                SELECT state_time_ms AS timestamp_ms, basis_bps, funding_rate, created_at_iso
                FROM crypto_derivatives_state
                WHERE symbol = ? AND state_time_ms BETWEEN ? AND ?
                  AND quarantine_state = 'NORMAL'
                  AND mark_price > 0 AND index_price > 0
                ORDER BY state_time_ms DESC LIMIT ?
                """,
                conn, params=(symbol.upper(), min_timestamp_ms - 180_000, max_timestamp_ms, max_rows + 3),
            )
            if not deriv.empty:
                clock = deriv["created_at_iso"].astype("string")
                utc_clock = clock.str.endswith(("Z", "+00:00"), na=False)
                parsed = pd.to_datetime(clock.where(utc_clock), format="ISO8601", utc=True, errors="coerce")
                available = (parsed - pd.Timestamp("1970-01-01T00:00:00Z")) // pd.Timedelta(milliseconds=1)
                deriv["available_at_ms"] = available
                deriv = deriv.loc[available.notna() & (available <= evaluation_cutoff_ms)]
            return candles.iloc[::-1].reset_index(drop=True), deriv
        finally:
            conn.close()

    def load_symbol_data(
        self,
        symbol: str,
        market_type: str = "FUTURES",
        lookback_days: int = DEFAULT_LOOKBACK_DAYS,
        max_rows: int = DEFAULT_MAX_CANDLE_ROWS_PER_SYMBOL,
        min_timestamp_ms: Optional[int] = None,
        max_timestamp_ms: Optional[int] = None,
    ) -> Tuple[pd.DataFrame, pd.DataFrame]:
        """Memory-bounded per-symbol loader selecting only columns required by the causal contract."""
        if not self.db_path or not os.path.exists(self.db_path):
            raise FileNotFoundError(f"Database not found at {self.db_path}")

        cutoff_ms = min_timestamp_ms if min_timestamp_ms is not None else int((datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=lookback_days)).timestamp() * 1000)
        sym_u = symbol.upper()
        conn = self._connect_ro()
        try:
            if max_timestamp_ms is not None:
                candles_df = pd.read_sql_query(
                    """
                    SELECT open_time_ms AS timestamp_ms, high, low, close, volume, taker_buy_base_volume
                    FROM crypto_candles_1m
                    WHERE symbol = ? AND market_type = ? AND open_time_ms >= ? AND open_time_ms <= ?
                    ORDER BY open_time_ms DESC
                    LIMIT ?
                    """,
                    conn,
                    params=(sym_u, market_type.upper(), int(cutoff_ms), int(max_timestamp_ms), int(max_rows)),
                )
            else:
                candles_df = pd.read_sql_query(
                    """
                    SELECT open_time_ms AS timestamp_ms, high, low, close, volume, taker_buy_base_volume
                    FROM crypto_candles_1m
                    WHERE symbol = ? AND market_type = ? AND open_time_ms >= ?
                    ORDER BY open_time_ms DESC
                    LIMIT ?
                    """,
                    conn,
                    params=(sym_u, market_type.upper(), int(cutoff_ms), int(max_rows)),
                )
            if candles_df.empty and lookback_days > 0 and min_timestamp_ms is None and max_timestamp_ms is None:
                candles_df = pd.read_sql_query(
                    """
                    SELECT open_time_ms AS timestamp_ms, high, low, close, volume, taker_buy_base_volume
                    FROM crypto_candles_1m
                    WHERE symbol = ? AND market_type = ?
                    ORDER BY open_time_ms DESC
                    LIMIT ?
                    """,
                    conn,
                    params=(sym_u, market_type.upper(), int(max_rows)),
                )
            if not candles_df.empty:
                candles_df["symbol"] = sym_u
                candles_df = candles_df.iloc[::-1].reset_index(drop=True)

            try:
                deriv_cutoff = int(candles_df["timestamp_ms"].min()) - 86_400_000 if not candles_df.empty else cutoff_ms
                if max_timestamp_ms is not None:
                    deriv_df = pd.read_sql_query(
                        """
                        SELECT state_time_ms AS timestamp_ms, basis_bps, funding_rate
                        FROM crypto_derivatives_state
                        WHERE symbol = ? AND state_time_ms >= ? AND state_time_ms <= ?
                        ORDER BY state_time_ms DESC
                        LIMIT ?
                        """,
                        conn,
                        params=(sym_u, int(deriv_cutoff), int(max_timestamp_ms), int(max_rows)),
                    )
                else:
                    deriv_df = pd.read_sql_query(
                        """
                        SELECT state_time_ms AS timestamp_ms, basis_bps, funding_rate
                        FROM crypto_derivatives_state
                        WHERE symbol = ? AND state_time_ms >= ?
                        ORDER BY state_time_ms DESC
                        LIMIT ?
                        """,
                        conn,
                        params=(sym_u, int(deriv_cutoff), int(max_rows)),
                    )
                if not deriv_df.empty:
                    deriv_df["symbol"] = sym_u
                    deriv_df = deriv_df.iloc[::-1].reset_index(drop=True)
            except Exception:
                deriv_df = pd.DataFrame()
        finally:
            conn.close()

        return candles_df, deriv_df

    def load_raw_data(
        self,
        min_bars: int = 200,
        market_type: str = "FUTURES",
        lookback_days: int = DEFAULT_LOOKBACK_DAYS,
        max_candle_rows: int = DEFAULT_MAX_CANDLE_ROWS,
        max_deriv_rows: int = DEFAULT_MAX_DERIV_ROWS,
    ) -> Tuple[pd.DataFrame, pd.DataFrame]:
        """Loads bounded 1m candles and derivatives states from SQLite in read-only mode."""
        if not self.db_path or not os.path.exists(self.db_path):
            raise FileNotFoundError(f"Database not found at {self.db_path}")

        cutoff_ms = int((datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=lookback_days)).timestamp() * 1000)
        conn = self._connect_ro()
        try:
            candles_df = pd.read_sql_query(
                """
                SELECT
                    open_time_ms AS timestamp_ms,
                    symbol, market_type, open, high, low, close, volume,
                    taker_buy_base_volume, taker_buy_quote_volume
                FROM crypto_candles_1m
                WHERE market_type = ? AND open_time_ms >= ?
                ORDER BY open_time_ms DESC
                LIMIT ?
                """,
                conn,
                params=(market_type.upper(), cutoff_ms, int(max_candle_rows)),
            )
            if candles_df.empty and lookback_days > 0:
                # Fallback for offline historical test DBs whose synthetic/recorded timestamps predate local wall clock
                candles_df = pd.read_sql_query(
                    """
                    SELECT
                        open_time_ms AS timestamp_ms,
                        symbol, market_type, open, high, low, close, volume,
                        taker_buy_base_volume, taker_buy_quote_volume
                    FROM crypto_candles_1m
                    WHERE market_type = ?
                    ORDER BY open_time_ms DESC
                    LIMIT ?
                    """,
                    conn,
                    params=(market_type.upper(), int(max_candle_rows)),
                )
            if not candles_df.empty:
                candles_df = candles_df.iloc[::-1].reset_index(drop=True)

            try:
                deriv_cutoff = int(candles_df["timestamp_ms"].min()) - 86_400_000 if not candles_df.empty else cutoff_ms
                deriv_df = pd.read_sql_query(
                    """
                    SELECT
                        state_time_ms AS timestamp_ms,
                        symbol, mark_price, index_price, basis_bps,
                        funding_rate, funding_zscore_7d, cvd_1m, taker_buy_ratio_1m
                    FROM crypto_derivatives_state
                    WHERE state_time_ms >= ?
                    ORDER BY state_time_ms DESC
                    LIMIT ?
                    """,
                    conn,
                    params=(deriv_cutoff, int(max_deriv_rows)),
                )
                if not deriv_df.empty:
                    deriv_df = deriv_df.iloc[::-1].reset_index(drop=True)
            except Exception:
                deriv_df = pd.DataFrame()
        finally:
            conn.close()

        return candles_df, deriv_df

    def load_eligible_candidates(
        self,
        lookback_days: int = DEFAULT_LOOKBACK_DAYS,
        max_rows: int = DEFAULT_MAX_CANDIDATE_ROWS,
        min_timestamp_ms: Optional[int] = None,
    ) -> pd.DataFrame:
        """Loads bounded eligible S4/SH1/SH4 signal-accepted candidate events (plus execution outcomes if present)."""
        if not self.db_path or not os.path.exists(self.db_path):
            raise FileNotFoundError(f"Database not found at {self.db_path}")

        cutoff_ms = min_timestamp_ms if min_timestamp_ms is not None else int(
            (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=lookback_days)).timestamp() * 1000
        )
        eligible_strats = (
            "STRAT_SWING_MOMENTUM_V1",
            "STRAT_SUPERHUMAN_MACRO_REGIME_V1",
            "STRAT_SUPERHUMAN_SWING_V1",
            "STRAT_QUANT_HTF_SQUEEZE_V1",
        )
        conn = self._connect_ro()
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(crypto_candidate_ledger)").fetchall()}
            sig_expr = "COALESCE(c.signal_decision, c.decision)" if "signal_decision" in cols else "c.decision"
            disp_expr = "c.dispatch_status" if "dispatch_status" in cols else "NULL"
            dir_expr = "c.direction" if "direction" in cols else "NULL"

            strat_placeholders = ", ".join("?" for _ in eligible_strats)
            has_pos = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='crypto_paper_positions'"
            ).fetchone() is not None

            if has_pos:
                query = f"""
                    SELECT
                        c.candidate_id, c.timestamp_ms, c.symbol, c.origin, c.strategy_id,
                        {sig_expr} AS signal_decision, c.decision, c.decision_reason,
                        {disp_expr} AS dispatch_status, {dir_expr} AS direction, c.regime,
                        c.expected_edge_bps, c.estimated_cost_bps, c.expected_net_edge_bps,
                        c.actual_paper_entry, c.actual_paper_exit, c.actual_pnl,
                        p.position_id, p.realised_pnl AS pos_realised_pnl,
                        p.exit_reason AS pos_exit_reason, p.opened_at_ms AS pos_opened_at_ms,
                        p.closed_at_ms AS pos_closed_at_ms
                    FROM crypto_candidate_ledger c
                    LEFT JOIN crypto_paper_positions p ON p.candidate_id = c.candidate_id
                    WHERE c.strategy_id IN ({strat_placeholders})
                      AND c.timestamp_ms >= ?
                      AND c.candidate_id NOT LIKE 'TEST-%'
                      AND ({sig_expr} = 'ACCEPT' OR c.decision_reason LIKE '%DISPATCH_REJECT%')
                    ORDER BY c.timestamp_ms DESC
                    LIMIT ?
                """
            else:
                query = f"""
                    SELECT
                        c.candidate_id, c.timestamp_ms, c.symbol, c.origin, c.strategy_id,
                        {sig_expr} AS signal_decision, c.decision, c.decision_reason,
                        {disp_expr} AS dispatch_status, {dir_expr} AS direction, c.regime,
                        c.expected_edge_bps, c.estimated_cost_bps, c.expected_net_edge_bps,
                        c.actual_paper_entry, c.actual_paper_exit, c.actual_pnl
                    FROM crypto_candidate_ledger c
                    WHERE c.strategy_id IN ({strat_placeholders})
                      AND c.timestamp_ms >= ?
                      AND c.candidate_id NOT LIKE 'TEST-%'
                      AND ({sig_expr} = 'ACCEPT' OR c.decision_reason LIKE '%DISPATCH_REJECT%')
                    ORDER BY c.timestamp_ms DESC
                    LIMIT ?
                """
            df = pd.read_sql_query(query, conn, params=(*eligible_strats, int(cutoff_ms), int(max_rows)))
            if df.empty and min_timestamp_ms is None:
                # Fallback if DB holds older historical research snapshot
                df = pd.read_sql_query(
                    query.replace("AND c.timestamp_ms >= ?", "AND c.timestamp_ms >= 0"),
                    conn,
                    params=(*eligible_strats, int(max_rows)),
                )
            if not df.empty:
                df = df.iloc[::-1].reset_index(drop=True)
            return df
        finally:
            conn.close()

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
        self, df: pd.DataFrame, ddf: Optional[pd.DataFrame] = None, direction: Optional[str] = None
    ) -> pd.DataFrame:
        """Extracts first- and second-order microstructural features via the shared causal contract."""
        return compute_causal_features_df(df, ddf, direction=direction)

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


def fit_platt_scaling(
    logits: np.ndarray,
    y: np.ndarray,
    sw: Optional[np.ndarray] = None,
    max_iter: int = 25,
) -> Tuple[float, float]:
    """Fits 2-parameter logistic calibration A*z + B via Newton-Raphson (Platt 1999 / AFML)."""
    z = np.asarray(logits, dtype=float)
    y_arr = np.asarray(y, dtype=float)
    w = np.asarray(sw, dtype=float) if sw is not None else np.ones(len(y_arr), dtype=float)

    if len(z) < 10 or len(np.unique(y_arr)) < 2:
        return 1.0, 0.0

    # Bayesian smoothed target labels to prevent target probability collapse (Platt 1999)
    n_pos = float(np.sum(w[y_arr == 1]))
    n_neg = float(np.sum(w[y_arr == 0]))
    t = np.where(y_arr == 1, (n_pos + 1.0) / (n_pos + 2.0), 1.0 / (n_neg + 2.0))

    A = 1.0
    B = 0.0

    for _ in range(max_iter):
        f = A * z + B
        p = expit(f)
        d1 = p - t
        d2 = np.maximum(p * (1.0 - p), 1e-6)

        g_A = float(np.sum(w * d1 * z))
        g_B = float(np.sum(w * d1))

        h_AA = float(np.sum(w * d2 * (z ** 2))) + 1e-4
        h_BB = float(np.sum(w * d2)) + 1e-4
        h_AB = float(np.sum(w * d2 * z))

        det = h_AA * h_BB - (h_AB ** 2)
        if det <= 1e-12:
            break

        step_A = (h_BB * g_A - h_AB * g_B) / det
        step_B = (h_AA * g_B - h_AB * g_A) / det

        A -= float(np.clip(step_A, -2.0, 2.0))
        B -= float(np.clip(step_B, -2.0, 2.0))

        if abs(step_A) < 1e-4 and abs(step_B) < 1e-4:
            break

    # Directionality guard: Platt scaling should never flip logit sign (A must be positive)
    if A <= 0.05 or not np.isfinite(A) or not np.isfinite(B):
        return 1.0, 0.0

    return float(round(A, 4)), float(round(B, 4))


@dataclass
class MetaLabelModel:
    """Production deployable meta-labeling model artifact with explicit schema versioning."""
    model_id: str
    feature_cols: List[str]
    weights: List[float]       # w[0] = intercept, w[1:] = feature coefficients
    means: List[float]         # feature means for standardization
    stds: List[float]          # feature stds for standardization
    threshold: float = 0.55
    trained_at_ms: int = 0
    validation_metrics: Dict[str, Any] = field(default_factory=dict)
    feature_schema_version: str = "v1.0-LEGACY"
    platt_a: float = 1.0       # Platt scaling slope
    platt_b: float = 0.0       # Platt scaling intercept

    def predict_proba(self, X: Union[pd.DataFrame, np.ndarray, Dict[str, float]]) -> np.ndarray:
        if isinstance(X, dict):
            row = []
            for col in self.feature_cols:
                v = X.get(col)
                row.append(float(v) if (v is not None and np.isfinite(float(v))) else 0.0)
            X_arr = np.array(row, dtype=float).reshape(1, -1)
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
            raw_logits = X_design @ w
            a = float(getattr(self, "platt_a", 1.0))
            b = float(getattr(self, "platt_b", 0.0))
            return expit(a * raw_logits + b)

    def predict(self, X: Union[pd.DataFrame, np.ndarray, Dict[str, float]]) -> np.ndarray:
        probs = self.predict_proba(X)
        return (probs >= self.threshold).astype(int)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "feature_schema_version": self.feature_schema_version,
            "feature_cols": self.feature_cols,
            "weights": [float(x) for x in self.weights],
            "means": [float(x) for x in self.means],
            "stds": [float(x) for x in self.stds],
            "threshold": float(self.threshold),
            "trained_at_ms": int(self.trained_at_ms),
            "validation_metrics": self.validation_metrics,
            "platt_a": float(getattr(self, "platt_a", 1.0)),
            "platt_b": float(getattr(self, "platt_b", 0.0)),
        }

    def save(self, filepath: Union[str, Path]) -> None:
        """Atomically writes model artifact via temp file + POSIX os.replace."""
        p = Path(filepath)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp_p = p.with_name(f"{p.name}.tmp.{os.getpid()}")
        with open(tmp_p, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, indent=2)
        os.replace(tmp_p, p)
        logger.info("MetaLabelModel successfully saved atomically to %s", p)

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
            feature_schema_version=data.get("feature_schema_version", "v1.0-LEGACY"),
            platt_a=float(data.get("platt_a", 1.0)),
            platt_b=float(data.get("platt_b", 0.0)),
        )


def rollback_active_model(
    active_path: Optional[Union[str, Path]] = None,
    backup_path: Optional[Union[str, Path]] = None,
) -> Optional[MetaLabelModel]:
    """Restores the previous champion artifact atomically if active model promotion must be rolled back."""
    base_dir = Path(__file__).resolve().parent.parent / "data" / "models"
    act_p = Path(active_path) if active_path else (base_dir / "meta_model_active.json")
    bak_p = Path(backup_path) if backup_path else (base_dir / "meta_model_previous.json")
    if not bak_p.exists():
        return None
    prev = MetaLabelModel.load(bak_p)
    prev.save(act_p)
    return prev


class PurgedKFold:
    """Purged and Embargoed K-Fold Cross-Validation (AFML Ch. 7).

    Supports both fixed horizon_ms and exact per-event [t0_ms, t1_ms] intervals
    so overlapping trade spans across gaps are purged without leakage.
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

    def split(
        self,
        n_samples_or_times: Any,
        timestamps_ms: Optional[Any] = None,
        exit_timestamps_ms: Optional[Any] = None,
    ):
        if isinstance(n_samples_or_times, (int, np.integer)):
            n_samples = int(n_samples_or_times)
            times = np.asarray(timestamps_ms, dtype=np.int64) if timestamps_ms is not None else None
        else:
            times = np.asarray(n_samples_or_times, dtype=np.int64)
            n_samples = len(times)

        t1 = (
            np.asarray(exit_timestamps_ms, dtype=np.int64)
            if exit_timestamps_ms is not None
            else (times + self.horizon_ms if times is not None else None)
        )

        indices = np.arange(n_samples)
        fold_size = n_samples // self.n_splits

        for i in range(self.n_splits):
            test_start = i * fold_size
            test_end = (i + 1) * fold_size if i < self.n_splits - 1 else n_samples
            test_idx = indices[test_start:test_end]
            if len(test_idx) == 0:
                continue

            if times is not None and len(times) == n_samples:
                test_t0 = int(times[test_start])
                test_t1 = int(np.max(t1[test_start:test_end])) if t1 is not None else int(times[test_end - 1])
                embargo_t1 = test_t1 + self.embargo_ms
                # Any training sample [t_i, t1_i] overlapping [test_t0, embargo_t1] is purged
                # Symmetric horizon buffer when t1 is fixed: also exclude starts in [test_t0 - horizon_ms, embargo_t1]
                if exit_timestamps_ms is not None:
                    overlap = (t1 >= test_t0) & (times <= embargo_t1)
                    train_mask = ~overlap
                else:
                    purge_t0 = test_t0 - self.horizon_ms
                    train_mask = (times < purge_t0) | (times > embargo_t1)
                train_idx = indices[train_mask]
            else:
                purge_start = max(0, test_start - self.horizon_bars)
                embargo_end = min(n_samples, test_end + self.embargo_bars)
                train_mask = np.ones(n_samples, dtype=bool)
                train_mask[purge_start:embargo_end] = False
                train_idx = indices[train_mask]

            yield train_idx, test_idx


def _fit_weighted_irls(
    X_scaled: np.ndarray,
    y: np.ndarray,
    sample_weights: np.ndarray,
    l2_reg: float = 10.0,
    n_iters: int = 8,
) -> np.ndarray:
    """Weighted L2-regularized logistic regression via IRLS."""
    X_des = np.hstack([np.ones((len(X_scaled), 1)), X_scaled])
    w = np.zeros(X_des.shape[1], dtype=float)
    sw = np.asarray(sample_weights, dtype=float)
    reg_eye = (l2_reg + 1e-3) * np.eye(len(w))
    reg_eye[0, 0] = 1e-3  # do not shrink intercept
    with np.errstate(all="ignore"):
        for _ in range(n_iters):
            p = expit(X_des @ w)
            p = np.clip(p, 1e-6, 1.0 - 1e-6)
            W = sw * p * (1.0 - p)
            reg_vec = l2_reg * w
            reg_vec[0] = 0.0
            grad = X_des.T @ (sw * (p - y)) + reg_vec
            H = (X_des.T * W) @ X_des + reg_eye
            try:
                step = np.linalg.solve(H, grad)
                step = np.nan_to_num(np.clip(step, -2.0, 2.0))
                w -= step
            except np.linalg.LinAlgError:
                break
    return w


def _compute_calibration_ece(y_true: np.ndarray, y_prob: np.ndarray, n_bins: int = 5) -> float:
    """Expected Calibration Error across quantile-binned probability predictions."""
    if len(y_true) == 0:
        return 0.0
    edges = np.unique(np.percentile(y_prob, np.linspace(0, 100, n_bins + 1)))
    if len(edges) < 2:
        return float(abs(np.mean(y_prob) - np.mean(y_true)))
    edges[0] -= 1e-6
    edges[-1] += 1e-6
    ece = 0.0
    n = len(y_true)
    for k in range(len(edges) - 1):
        mask = (y_prob > edges[k]) & (y_prob <= edges[k + 1])
        cnt = int(np.sum(mask))
        if cnt > 0:
            ece += (cnt / n) * abs(float(np.mean(y_prob[mask])) - float(np.mean(y_true[mask])))
    return float(ece)


def train_and_validate_meta_model(
    feature_df: pd.DataFrame,
    feature_cols: List[str],
    label_col: str = "meta_label",
    n_splits: int = 5,
    horizon_bars: int = 5,
    embargo_bars: int = DEFAULT_EMBARGO_BARS,
    model_artifact_path: Optional[Union[str, Path]] = None,
    save_active: bool = False,
    feature_schema_version: Optional[str] = None,
    threshold: float = 0.55,
) -> Dict[str, Any]:
    """Trains a regularized Logistic meta-labeling model across Purged K-Fold CV,
    computes tie-aware O(N log N) ROC-AUC, calibration, and real cost-stress metrics,
    and optionally persists the artifact atomically without blindly overwriting active.
    """
    df = feature_df.dropna(subset=feature_cols + [label_col]).reset_index(drop=True)
    if len(df) == 0:
        raise ValueError("No valid non-NaN rows available for meta-model training.")

    X = np.nan_to_num(df[feature_cols].values.astype(float), nan=0.0, posinf=1e4, neginf=-1e4)
    raw_y = df[label_col].values
    y = (raw_y > 0).astype(float)

    if "sample_weight" in df.columns:
        sw = np.clip(df["sample_weight"].values.astype(float), 1e-6, None)
        sw = sw * (len(df) / float(np.sum(sw)))
    else:
        sw = np.ones(len(df), dtype=float)

    timestamps = df["timestamp_ms"].values if "timestamp_ms" in df.columns else None
    exit_timestamps = df["t1_ms"].values if "t1_ms" in df.columns else None
    cv = PurgedKFold(n_splits=n_splits, horizon_bars=horizon_bars, embargo_bars=embargo_bars)

    oos_logits = np.full(len(df), np.nan, dtype=float)
    oos_probs = np.full(len(df), np.nan, dtype=float)
    fold_aucs: List[float] = []
    l2_reg = 10.0
    weights_list: List[np.ndarray] = []

    with np.errstate(all="ignore"):
        for _, (train_idx, test_idx) in enumerate(
            cv.split(len(df), timestamps_ms=timestamps, exit_timestamps_ms=exit_timestamps)
        ):
            if len(train_idx) < 5 or len(test_idx) == 0:
                continue
            X_tr_raw = X[train_idx]
            X_te_raw = X[test_idx]
            y_tr = y[train_idx]
            y_te = y[test_idx]
            sw_tr = sw[train_idx]
            if len(np.unique(y_tr)) < 2:
                continue

            means_tr = np.mean(X_tr_raw, axis=0)
            stds_tr = np.std(X_tr_raw, axis=0)
            stds_tr = np.where((stds_tr < 1e-4) | np.isnan(stds_tr), 1.0, stds_tr)

            X_tr_scaled = np.nan_to_num(np.clip((X_tr_raw - means_tr) / stds_tr, -10.0, 10.0))
            X_te_scaled = np.nan_to_num(np.clip((X_te_raw - means_tr) / stds_tr, -10.0, 10.0))

            w = _fit_weighted_irls(X_tr_scaled, y_tr, sw_tr, l2_reg=l2_reg, n_iters=6)
            weights_list.append(w)

            # Nested fold-local Platt calibration eliminates OOS calibration leakage
            X_tr_des = np.hstack([np.ones((len(X_tr_scaled), 1)), X_tr_scaled])
            pred_logits_tr = X_tr_des @ w
            fold_a, fold_b = fit_platt_scaling(pred_logits_tr, y_tr, sw=sw_tr)

            X_te = np.hstack([np.ones((len(X_te_scaled), 1)), X_te_scaled])
            pred_logits_te = X_te @ w
            pred_te = expit(fold_a * pred_logits_te + fold_b)
            oos_logits[test_idx] = pred_logits_te
            oos_probs[test_idx] = pred_te

            if np.any(y_te == 1) and np.any(y_te == 0):
                fold_aucs.append(compute_roc_auc_fast(y_te, pred_te))

    eval_mask = np.isfinite(oos_logits) & np.isfinite(oos_probs)
    oos_y = y[eval_mask]
    oos_raw_logits = oos_logits[eval_mask]
    calibrated_oos_probs = oos_probs[eval_mask]
    sw_eval = sw[eval_mask] if len(sw) == len(df) else None

    # Fit production artifact Platt calibration on OOS logits without leaking into CV metrics above
    platt_a, platt_b = fit_platt_scaling(oos_raw_logits, oos_y, sw=sw_eval)

    mean_auc = float(np.mean(fold_aucs)) if fold_aucs else (compute_roc_auc_fast(oos_y, calibrated_oos_probs) if len(oos_y) > 0 else 0.50)
    mean_brier = float(np.mean((calibrated_oos_probs - oos_y) ** 2)) if len(oos_y) > 0 else 0.25

    p_base = float(np.mean(oos_y)) if len(oos_y) > 0 else float(np.mean(y))
    base_rate_brier = float(p_base * (1.0 - p_base))
    brier_skill = (1.0 - mean_brier / base_rate_brier) if base_rate_brier > 1e-9 else 0.0
    ece = _compute_calibration_ece(oos_y, calibrated_oos_probs) if len(oos_y) > 0 else 0.0

    net_edge_col = "net_edge_bps" if "net_edge_bps" in df.columns else None
    n_eval = int(np.sum(eval_mask))
    baseline_net_exp = float(df.loc[eval_mask, net_edge_col].mean()) if (net_edge_col and n_eval > 0) else 0.0

    # OOS Threshold grid optimization over [0.50, 0.70] with minimum gated sample floor
    min_gated = min(MIN_GATED_CANDIDATES, max(10, int(0.15 * n_eval)))
    best_thresh = float(threshold or 0.55)
    best_stress_2x = -999.0
    thresh_candidates = np.round(np.arange(0.50, 0.72, 0.02), 2)
    for th in thresh_candidates:
        th_mask = np.zeros(len(df), dtype=bool)
        th_mask[eval_mask] = calibrated_oos_probs >= th
        th_cnt = int(np.sum(th_mask))
        acc = float(th_cnt / max(1, n_eval))
        if 0.15 <= acc <= 0.90 and th_cnt >= min_gated:
            if "net_edge_stress_2x_bps" in df.columns:
                cand_stress = float(df.loc[th_mask, "net_edge_stress_2x_bps"].mean()) if th_cnt > 0 else -999.0
            elif net_edge_col:
                cand_stress = float(df.loc[th_mask, net_edge_col].mean()) - ROUNDTRIP_MAKER_TAKER_FRICTION_BPS if th_cnt > 0 else -999.0
            else:
                cand_stress = -999.0

            if cand_stress > best_stress_2x:
                best_stress_2x = cand_stress
                best_thresh = float(th)

    effective_thresh = best_thresh
    selected_mask = np.zeros(len(df), dtype=bool)
    selected_mask[eval_mask] = calibrated_oos_probs >= effective_thresh
    selected_cnt = int(np.sum(selected_mask))
    acceptance_rate = float(selected_cnt / max(1, n_eval))

    if net_edge_col and int(np.sum(eval_mask)) > 0:
        gated_net_edges = df.loc[selected_mask, net_edge_col]
        net_expectancy = float(gated_net_edges.mean()) if len(gated_net_edges) > 0 else 0.0
        paired_incremental_edge = (net_expectancy - baseline_net_exp) if len(gated_net_edges) > 0 else 0.0
    else:
        net_expectancy = 0.0
        paired_incremental_edge = 0.0

    if "net_edge_stress_2x_bps" in df.columns and int(np.sum(selected_mask)) > 0:
        stress_2x_exp = float(df.loc[selected_mask, "net_edge_stress_2x_bps"].mean())
    elif int(np.sum(selected_mask)) > 0 and net_edge_col:
        stress_2x_exp = net_expectancy - ROUNDTRIP_MAKER_TAKER_FRICTION_BPS
    else:
        stress_2x_exp = 0.0

    # Fit full model artifact
    now_ts = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
    means_full = np.mean(X, axis=0)
    stds_full = np.std(X, axis=0)
    stds_full = np.where((stds_full < 1e-4) | np.isnan(stds_full), 1.0, stds_full)
    X_scaled_full = np.nan_to_num(np.clip((X - means_full) / stds_full, -10.0, 10.0))

    w_prod = _fit_weighted_irls(X_scaled_full, y, sw, l2_reg=l2_reg, n_iters=10)

    # Genuine Walk-Forward Efficiency: OOS net expectancy / IS net expectancy
    with np.errstate(all="ignore"):
        is_raw_logits = np.hstack([np.ones((len(X_scaled_full), 1)), X_scaled_full]) @ w_prod
        is_probs = expit(platt_a * is_raw_logits + platt_b)
    is_sel = is_probs >= effective_thresh
    if net_edge_col and int(np.sum(is_sel)) > 0:
        is_net_exp = float(df.loc[is_sel, net_edge_col].mean())
        wfe = round(net_expectancy / is_net_exp, 3) if is_net_exp > 0 else 0.0
    else:
        wfe = 0.0

    n_eff = float((np.sum(sw) ** 2) / max(1e-9, float(np.sum(sw ** 2)))) if "sample_weight" in df.columns else float(len(df) / max(1, horizon_bars))

    avg_weights = np.mean([np.abs(w[1:]) for w in weights_list], axis=0) if weights_list else np.abs(w_prod[1:])
    total_w = np.sum(avg_weights) or 1.0
    feature_importance = {col: float(round(w / total_w, 4)) for col, w in zip(feature_cols, avg_weights)}
    sorted_importance = dict(sorted(feature_importance.items(), key=lambda x: x[1], reverse=True))

    schema_ver = feature_schema_version or (
        FEATURE_SCHEMA_VERSION if list(feature_cols) == FEATURE_COLS_V2_1 else (
            "v2.0-CAUSAL-DIR" if list(feature_cols) == FEATURE_COLS_V2 else "v1.0-LEGACY"
        )
    )
    validation_metrics = {
        "mean_oos_roc_auc": round(mean_auc, 3),
        "mean_brier_score": round(mean_brier, 4),
        "base_rate_brier": round(base_rate_brier, 4),
        "brier_skill_score": round(brier_skill, 4),
        "calibration_ece": round(ece, 4),
        "platt_a": round(platt_a, 4),
        "platt_b": round(platt_b, 4),
        "positive_base_rate": round(p_base, 4),
        "acceptance_rate": round(acceptance_rate, 4),
        "baseline_net_expectancy_bps": round(baseline_net_exp, 2),
        "net_expectancy_bps": round(net_expectancy, 2),
        "paired_incremental_net_edge_bps": round(paired_incremental_edge, 2),
        "cost_stress_2x_net_expectancy_bps": round(stress_2x_exp, 2),
        "cost_stress_2x_passed": bool(stress_2x_exp > 0.0 and selected_cnt >= min_gated),
        "walk_forward_efficiency": round(wfe, 3),
        "total_samples": int(len(df)),
        "effective_samples_neff": int(round(n_eff)),
        "gated_candidates_count": int(np.sum(selected_mask)),
        "feature_importance": sorted_importance,
    }

    prod_model = MetaLabelModel(
        model_id=f"meta_model_v2_{now_ts}" if schema_ver == FEATURE_SCHEMA_VERSION else f"meta_model_v1_{now_ts}",
        feature_cols=list(feature_cols),
        weights=[float(x) for x in w_prod],
        means=[float(x) for x in means_full],
        stds=[float(x) for x in stds_full],
        threshold=float(effective_thresh),
        trained_at_ms=now_ts,
        validation_metrics=validation_metrics,
        feature_schema_version=schema_ver,
        platt_a=float(platt_a),
        platt_b=float(platt_b),
    )

    if model_artifact_path:
        prod_model.save(model_artifact_path)
    elif save_active:
        default_path = Path(__file__).resolve().parent.parent / "data" / "models" / "meta_model_active.json"
        prod_model.save(default_path)

    res = dict(validation_metrics)
    res["model"] = prod_model
    res["oos_probs"] = oos_probs
    return res


def _next_modeled_entry_index(ts_arr: np.ndarray, candidate_ts_ms: int) -> Optional[int]:
    """Start no earlier than the next clock boundary; missing entry bar is unknown."""
    expected_open = (int(candidate_ts_ms) // CANDLE_STEP_MS + 1) * CANDLE_STEP_MS
    idx = int(np.searchsorted(ts_arr, expected_open))
    return idx if idx < len(ts_arr) and int(ts_arr[idx]) == expected_open else None


# Strategy-aligned swing profiles matching paper/dispatcher.py & paper/paper_engine.py
_CHALLENGER_PROFILES = {
    "STRAT_SWING_MOMENTUM_V1": {"sl_bps": 60.0, "tp_bps": 160.0, "max_hold_ms": 5 * 3600 * 1000, "entry_fee_bps": 2.0, "entry_adverse_bps": 1.0},
    "STRAT_SUPERHUMAN_SWING_V1": {"sl_bps": 60.0, "tp_bps": 160.0, "max_hold_ms": 5 * 3600 * 1000, "entry_fee_bps": 2.0, "entry_adverse_bps": 1.0},
    "STRAT_SUPERHUMAN_MACRO_REGIME_V1": {"sl_bps": 75.0, "tp_bps": 200.0, "max_hold_ms": 4 * 3600 * 1000, "entry_fee_bps": 4.0, "entry_adverse_bps": 2.0},
    "STRAT_QUANT_HTF_SQUEEZE_V1": {"sl_bps": 75.0, "tp_bps": 180.0, "max_hold_ms": 24 * 3600 * 1000, "entry_fee_bps": 4.0, "entry_adverse_bps": 1.0},
}
_RATCHET_TIERS = ((80.0, 35.0), (95.0, 60.0), (140.0, 100.0))


def _simulate_ratchet_swing_outcome(
    ts_arr: np.ndarray,
    high_arr: np.ndarray,
    low_arr: np.ndarray,
    close_arr: np.ndarray,
    start_idx: int,
    entry_price: float,
    direction: str,
    strategy_id: str,
    available_at_ms: Optional[np.ndarray] = None,
) -> Optional[Dict[str, Any]]:
    """Retrospective OHLC path only, with stop-first ordering and cost stress."""
    prof = _CHALLENGER_PROFILES.get(strategy_id)
    if (prof is None or not np.isfinite(entry_price) or entry_price <= 0
            or start_idx < 0 or start_idx >= len(ts_arr) or direction not in ("LONG", "SHORT")):
        return None

    t0_ms = int(ts_arr[start_idx])
    sl_bps = prof["sl_bps"]
    tp_bps = prof["tp_bps"]
    max_hold_ms = prof["max_hold_ms"]
    ceiling_ms = min(int(max_hold_ms * 2.5), 24 * 3600 * 1000)

    # Strategy-aligned entry cost: Taker (4.0 bps) for breakout strategies (SH1, S5), Maker (2.0 bps) for passive swing
    entry_cost_bps = prof.get("entry_fee_bps", 2.0) + prof["entry_adverse_bps"]
    stop_bps = -sl_bps
    is_long = direction == "LONG"

    def _finalize(gross_bps: float, exit_cost_bps: float, exit_ts: int, exit_reason: str) -> Dict[str, Any]:
        total_1x = entry_cost_bps + exit_cost_bps
        total_2x = 2.0 * total_1x
        net_1x = gross_bps - total_1x
        net_2x = gross_bps - total_2x
        return {
            "t1_ms": int(exit_ts),
            "label_basis": MODELED_LABEL_BASIS,
            "gross_bps": float(gross_bps),
            "net_edge_bps": float(net_1x),
            "net_edge_stress_2x_bps": float(net_2x),
            "meta_label": 1 if net_1x > 0.0 else 0,
            "sim_exit_reason": exit_reason,
        }

    outcome_available_ms = t0_ms
    for k in range(start_idx, len(ts_arr)):
        ts_k = int(ts_arr[k])
        elapsed = ts_k - t0_ms
        if elapsed != (k - start_idx) * CANDLE_STEP_MS:
            return None  # Cannot simulate through a missing/unknown bar.
        bar_available = (
            int(available_at_ms[k]) if available_at_ms is not None else ts_k + CANDLE_STEP_MS
        )
        if bar_available < ts_k + CANDLE_STEP_MS:
            return None
        outcome_available_ms = max(outcome_available_ms, bar_available)
        h_p, l_p, c_p = float(high_arr[k]), float(low_arr[k]), float(close_arr[k])
        if not (np.isfinite(h_p) and np.isfinite(l_p) and np.isfinite(c_p) and 0 < l_p <= c_p <= h_p):
            return None
        if is_long:
            best = (h_p - entry_price) / entry_price * 10_000.0
            worst = (l_p - entry_price) / entry_price * 10_000.0
            fl = (c_p - entry_price) / entry_price * 10_000.0
        else:
            best = (entry_price - l_p) / entry_price * 10_000.0
            worst = (entry_price - h_p) / entry_price * 10_000.0
            fl = (entry_price - c_p) / entry_price * 10_000.0

        # 1. Conservative stop-first ordering (Taker 4.0 bps + 2.0 bps gap/overshoot modeled)
        if worst <= stop_bps:
            reason = "RATCHET_PROFIT_LOCK" if stop_bps > 0 else "STOP_LOSS"
            return _finalize(stop_bps, 6.0, outcome_available_ms, reason)

        # 2. Resting Maker Take-Profit (2.0 bps fee, 0 slippage)
        if best >= tp_bps:
            return _finalize(tp_bps, 2.0, outcome_available_ms, "TAKE_PROFIT")

        # 3. Tier 1/2/3 profit ratchets
        for trig, lock in _RATCHET_TIERS:
            if best >= trig and stop_bps < lock:
                stop_bps = lock

        # 4. Time-stop with Floating Runner exemption
        if elapsed >= max_hold_ms:
            armored = (stop_bps >= 20.0) or (fl >= 35.0)
            if armored:
                if stop_bps < 20.0:
                    stop_bps = 20.0
                if elapsed >= ceiling_ms:
                    return _finalize(fl, 5.0, outcome_available_ms, "RUNNER_MAX_HOLD_CEILING")
            else:
                return _finalize(fl, 5.0, outcome_available_ms, "TIME_STOP")

    return None  # Horizon incomplete at end of available candle history


def _compute_event_uniqueness_weights(t0_arr: np.ndarray, t1_arr: np.ndarray, step_ms: int = CANDLE_STEP_MS) -> Tuple[np.ndarray, float]:
    """Computes AFML Ch. 4 average event uniqueness weights and Kish effective sample size."""
    n = len(t0_arr)
    if n == 0:
        return np.array([], dtype=float), 0.0

    # Sweep-line concurrency per bar step is O(total_bars) without dense 2D allocations
    min_t = int(np.min(t0_arr))
    max_t = int(np.max(t1_arr))
    n_bins = max(1, int((max_t - min_t) // step_ms) + 2)
    if n_bins > 200_000:
        # Cap memory via coarser 5m grid if history spans months
        step_ms = 5 * CANDLE_STEP_MS
        n_bins = max(1, int((max_t - min_t) // step_ms) + 2)

    diff = np.zeros(n_bins + 1, dtype=np.int32)
    s_idx = np.clip(((t0_arr - min_t) // step_ms).astype(np.int64), 0, n_bins - 1)
    e_idx = np.clip(((t1_arr - min_t) // step_ms).astype(np.int64), 0, n_bins - 1)
    np.add.at(diff, s_idx, 1)
    np.add.at(diff, e_idx + 1, -1)
    concurrency = np.cumsum(diff[:-1]).astype(float)
    inv_c = np.where(concurrency > 0, 1.0 / np.maximum(concurrency, 1.0), 1.0)
    prefix_inv_c = np.concatenate(([0.0], np.cumsum(inv_c)))

    weights = np.empty(n, dtype=float)
    for i in range(n):
        a, b = int(s_idx[i]), int(e_idx[i])
        span = max(1, b - a + 1)
        weights[i] = float((prefix_inv_c[b + 1] - prefix_inv_c[a]) / span)

    # Kish effective sample size + sum of uniqueness
    sw = np.clip(weights, 1e-6, None)
    n_eff = float((np.sum(sw) ** 2) / max(1e-9, float(np.sum(sw ** 2))))
    return sw, n_eff


def evaluate_and_train_candidate_challenger(
    store: MicrostructuralFeatureStore,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    min_events: int = 40,
    embargo_bars: int = DEFAULT_EMBARGO_BARS,
    threshold: float = 0.55,
    max_candle_rows_per_symbol: int = DEFAULT_MAX_CANDLE_ROWS_PER_SYMBOL,
) -> Dict[str, Any]:
    """Builds a candidate-conditioned, direction- and ratchet-aware challenger dataset
    over actual eligible S4/SH1/SH4 signals, streaming one symbol at a time to stay
    safely within VM2's 600 MB systemd memory ceiling.
    """
    import gc
    # Outcomes are allowed after the signal, but must already have been
    # observed at this training run's evaluation cutoff. This bounded
    # training path does not fall back to older research snapshots.
    evaluation_cutoff_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
    cands_df = store.load_eligible_candidates(
        lookback_days=lookback_days,
        min_timestamp_ms=evaluation_cutoff_ms - lookback_days * 86_400_000,
    )
    if not cands_df.empty:
        cands_df = cands_df.loc[
            (cands_df["timestamp_ms"] <= evaluation_cutoff_ms)
            & (cands_df["signal_decision"] == "ACCEPT")
            & cands_df["direction"].isin(("LONG", "SHORT"))
            & ~cands_df["candidate_id"].duplicated(keep=False)
        ]

    if cands_df.empty:
        return {"status": "INSUFFICIENT_DATA", "reason": "No eligible unambiguous candidate events with a recorded direction", "n_raw": 0, "n_eff": 0.0}

    rows_out: List[Dict[str, Any]] = []
    chunk_span_ms = 25 * 86_400_000  # 25d + 48h pre + 13h post < 28d (39.6k 1m bars < 45k limit)
    pre_overlap_ms = 48 * 3600 * 1000
    post_overlap_ms = 13 * 3600 * 1000
    base_merge_cols = [c for c in FEATURE_COLS_V2_1 if c not in ("direction_sign", "range_position_aligned")]

    # Process one symbol (and bounded window chunks when span exceeds 25d) to cap VM2 RAM & prevent 45k truncation
    for sym, sym_cands in cands_df.groupby("symbol", sort=False):
        sc_all = sym_cands.sort_values("timestamp_ms").reset_index(drop=True)
        c_min_ts = int(sc_all["timestamp_ms"].min())
        c_max_ts = int(sc_all["timestamp_ms"].max())

        chunk_bounds: List[Tuple[int, int]] = []
        if lookback_days > 30 or (c_max_ts - c_min_ts) > chunk_span_ms:
            cur_start = c_min_ts
            while cur_start <= c_max_ts:
                chunk_bounds.append((cur_start, min(c_max_ts, cur_start + chunk_span_ms - 1)))
                cur_start += chunk_span_ms
        else:
            chunk_bounds.append((c_min_ts, c_max_ts))

        for ch_start, ch_end in chunk_bounds:
            sc_sorted = sc_all[
                (sc_all["timestamp_ms"] >= ch_start) & (sc_all["timestamp_ms"] <= ch_end)
            ].reset_index(drop=True)
            if sc_sorted.empty:
                continue

            sym_c, sym_d = store.load_verified_symbol_data(
                symbol=str(sym),
                max_rows=max_candle_rows_per_symbol,
                min_timestamp_ms=ch_start - pre_overlap_ms,
                max_timestamp_ms=ch_end + post_overlap_ms,
                evaluation_cutoff_ms=evaluation_cutoff_ms,
            )
            if sym_c.empty:
                continue

            feature_clock = point_in_time_feature_clock(sym_c)
            if feature_clock.empty:
                continue
            fdf = compute_causal_features_df(sym_c, sym_d, direction=None)
            fdf = fdf.merge(feature_clock, on="timestamp_ms", validate="one_to_one")
            fdf = fdf.sort_values("completed_at_ms").reset_index(drop=True)

            sc = sym_c.sort_values("timestamp_ms").drop_duplicates(subset=["timestamp_ms"], keep="last").reset_index(drop=True)
            ts_arr = sc["timestamp_ms"].to_numpy(dtype=np.int64)
            open_arr = sc["open"].to_numpy(dtype=float)
            available_arr = sc["available_at_ms"].to_numpy(dtype=np.int64)
            high_arr = sc["high"].to_numpy(dtype=float)
            low_arr = sc["low"].to_numpy(dtype=float)
            close_arr = sc["close"].to_numpy(dtype=float)

            joined = pd.merge_asof(
                sc_sorted,
                fdf[["completed_at_ms", "feature_available_at_ms"] + [c for c in base_merge_cols if c in fdf.columns]],
                left_on="timestamp_ms",
                right_on="completed_at_ms",
                direction="backward",
                tolerance=3 * CANDLE_STEP_MS,
            )

            del sym_c, sym_d, fdf, sc, feature_clock
            gc.collect()

            for _, row in joined.iterrows():
                direction = str(row["direction"])
                d_sign = direction_to_sign(direction)
                ts_cand = int(row["timestamp_ms"])
                feature_available = row["feature_available_at_ms"]
                if not np.isfinite(feature_available) or feature_available > ts_cand:
                    continue

                feat_vals = {c: row.get(c) for c in base_merge_cols}
                if any(v is None or not np.isfinite(float(v)) for v in feat_vals.values()):
                    continue

                start_idx = _next_modeled_entry_index(ts_arr, ts_cand)
                if start_idx is None:
                    continue
                entry_p = float(open_arr[start_idx])

                outcome = _simulate_ratchet_swing_outcome(
                    ts_arr, high_arr, low_arr, close_arr,
                    start_idx=start_idx,
                    entry_price=entry_p,
                    direction=direction,
                    strategy_id=str(row["strategy_id"]),
                    available_at_ms=available_arr,
                )
                if outcome is None:
                    continue

                rec = {c: float(feat_vals[c]) for c in feat_vals}
                rec["direction_sign"] = d_sign
                range_p = float(feat_vals.get("range_position_60m", 0.5))
                rec["range_position_aligned"] = d_sign * (1.0 - 2.0 * range_p)
                rec["timestamp_ms"] = ts_cand
                rec["t1_ms"] = outcome["t1_ms"]
                rec["symbol"] = str(sym)
                rec["strategy_id"] = str(row["strategy_id"])
                rec["candidate_id"] = str(row["candidate_id"])
                rec["meta_label"] = outcome["meta_label"]
                rec["net_edge_bps"] = outcome["net_edge_bps"]
                rec["net_edge_stress_2x_bps"] = outcome["net_edge_stress_2x_bps"]
                rec["label_basis"] = outcome["label_basis"]
                rec["modeled_entry_time_ms"] = int(ts_arr[start_idx])
                rec["modeled_entry_price"] = entry_p
                # Historical booked (paper) P&L is not an independently
                # verified fill and is never substituted into the label.
                rec["recorded_ledger_pnl"] = row.get("pos_realised_pnl") if pd.notna(row.get("pos_realised_pnl")) else row.get("actual_pnl")
                rows_out.append(rec)

            del ts_arr, open_arr, available_arr, high_arr, low_arr, close_arr, joined
            gc.collect()

    if len(rows_out) < min_events:
        return {
            "status": "INSUFFICIENT_DATA",
            "reason": f"Only {len(rows_out)} point-in-time modeled outcomes (< {min_events} minimum)",
            "n_raw": len(rows_out),
            "n_eff": 0.0,
        }

    cand_dataset = pd.DataFrame(rows_out).sort_values("timestamp_ms").reset_index(drop=True)
    weights, n_eff = _compute_event_uniqueness_weights(
        cand_dataset["timestamp_ms"].to_numpy(dtype=np.int64),
        cand_dataset["t1_ms"].to_numpy(dtype=np.int64),
    )
    cand_dataset["sample_weight"] = weights

    cv_res = train_and_validate_meta_model(
        cand_dataset,
        feature_cols=FEATURE_COLS_V2_1,
        label_col="meta_label",
        n_splits=5,
        horizon_bars=300,
        embargo_bars=embargo_bars,
        save_active=False,
        feature_schema_version=FEATURE_SCHEMA_VERSION,
        threshold=threshold,
    )

    # Gate 1 checks (strictly shadow-only promotion criteria; never grants blocking permission)
    evidence = {
        "label_basis": MODELED_LABEL_BASIS,
        "validation_basis": MODELED_VALIDATION_BASIS,
        "observed_execution_rows": 0,
        "recorded_ledger_rows": int(cand_dataset["recorded_ledger_pnl"].notna().sum()),
        "verified_forward_performance": False,
    }
    cv_res.update(evidence)
    cv_res["model"].validation_metrics.update(evidence)
    # Numeric thresholds are unchanged; retrospectively tuned simulation
    # cannot replace an existing champion as if independently proven.
    gate1_reasons: List[str] = [PROMOTION_EVIDENCE_HOLD]
    if n_eff < 150.0:
        gate1_reasons.append(f"N_eff={n_eff:.1f} < 150")
    if cv_res["mean_oos_roc_auc"] < 0.55:
        gate1_reasons.append(f"OOS_AUC={cv_res['mean_oos_roc_auc']:.3f} < 0.55")
    if cv_res["mean_brier_score"] >= cv_res["base_rate_brier"]:
        gate1_reasons.append(f"Brier={cv_res['mean_brier_score']:.4f} >= base={cv_res['base_rate_brier']:.4f}")
    if not cv_res["cost_stress_2x_passed"]:
        gate1_reasons.append(f"2x_stress={cv_res['cost_stress_2x_net_expectancy_bps']:.2f}bps <= 0")
    if not (0.15 <= cv_res["acceptance_rate"] <= 0.90):
        gate1_reasons.append(f"acceptance_rate={cv_res['acceptance_rate']:.2f} outside [0.15, 0.90]")
    min_gated_gate1 = min(MIN_GATED_CANDIDATES, max(10, int(0.15 * len(cand_dataset))))
    if cv_res["gated_candidates_count"] < min_gated_gate1:
        gate1_reasons.append(f"gated_candidates={cv_res['gated_candidates_count']} < {min_gated_gate1}")

    return {
        "status": "OK",
        "model": cv_res["model"],
        "validation_metrics": {k: v for k, v in cv_res.items() if k not in ("model", "oos_probs")},
        "cost_stress_metrics": {
            "net_expectancy_1x_bps": cv_res["net_expectancy_bps"],
            "net_expectancy_2x_bps": cv_res["cost_stress_2x_net_expectancy_bps"],
            "cost_stress_2x_passed": cv_res["cost_stress_2x_passed"],
            "paired_incremental_net_edge_bps": cv_res["paired_incremental_net_edge_bps"],
        },
        "n_raw": int(len(cand_dataset)),
        "n_eff": round(float(n_eff), 2),
        "training_cutoff_ms": int(cand_dataset["t1_ms"].max()),
        "gate1_passed": len(gate1_reasons) == 0,
        "gate1_reasons": gate1_reasons,
    }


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
