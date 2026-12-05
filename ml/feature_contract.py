"""Causal Shared Feature Contract for Market Pilot Crypto ML Meta-Labeling.

Shares feature formulas across training and online tracker inference. Training
requires receipt provenance; legacy in-memory inference remains advisory:
1. Completed 1-minute Futures bars only (open_time_ms + 60_000 <= eval_ts_ms).
2. Explicit gap detection (dt == 60_000 ms for 1m returns/diffs; 300_000 ms for 5m).
3. Unified sample standard deviation convention (ddof=1) in both training and inference.
4. Backward as-of derivatives alignment with explicit staleness ceiling (180_000 ms).
5. Direction-conditioned feature vector (direction_sign: +1.0 LONG, -1.0 SHORT).
6. Explicit missing-data reporting (missing_features + feature_quality_status) instead
   of silent zero-imputation of missing market evidence.
"""
import math
from typing import Dict, Any, List, Optional, Tuple
import numpy as np
import pandas as pd

FEATURE_SCHEMA_VERSION = "v2.1-REGIME-AWARE"
CANDLE_STEP_MS = 60_000
PIT_FEATURE_WINDOW_BARS = 300
DERIV_MAX_STALE_MS = 180_000  # 3 minutes max lag for as-of derivatives join

# Legacy V2 11-feature contract preserved for backwards compatibility
FEATURE_COLS_V2: List[str] = [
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
    "direction_sign",
]

# Regime-aware V2.1 14-feature contract adding range location, directional alignment, and volatility compression
FEATURE_COLS_V2_1: List[str] = [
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
    "direction_sign",
    "range_position_60m",
    "range_position_aligned",
    "vol_compression_ratio",
]
FEATURE_COLS_ACTIVE: List[str] = FEATURE_COLS_V2_1


def compute_roc_auc_fast(y_true: Any, y_score: Any) -> float:
    """Tie-aware O(N log N) Mann-Whitney ROC-AUC with O(N) memory footprint."""
    yt = np.asarray(y_true, dtype=int)
    ys = np.asarray(y_score, dtype=float)
    valid = np.isfinite(ys)
    yt = yt[valid]
    ys = ys[valid]

    pos_mask = yt == 1
    n_pos = int(np.sum(pos_mask))
    n_neg = len(yt) - n_pos
    if n_pos == 0 or n_neg == 0:
        return 0.5

    order = np.argsort(ys, kind="mergesort")
    sorted_scores = ys[order]
    n = len(sorted_scores)

    # Identify tie group boundaries in O(N)
    change_idx = np.flatnonzero(
        np.concatenate(([True], sorted_scores[1:] != sorted_scores[:-1], [True]))
    )
    ranks_sorted = np.empty(n, dtype=float)
    for k in range(len(change_idx) - 1):
        start = int(change_idx[k])
        end = int(change_idx[k + 1])
        # 1-based average rank across [start, end)
        ranks_sorted[start:end] = 0.5 * ((start + 1) + end)

    ranks = np.empty(n, dtype=float)
    ranks[order] = ranks_sorted
    sum_pos_ranks = float(np.sum(ranks[pos_mask]))
    u_pos = sum_pos_ranks - (n_pos * (n_pos + 1)) / 2.0
    return float(u_pos / (n_pos * n_neg))


def direction_to_sign(direction: Optional[str]) -> float:
    if not direction:
        return float("nan")
    d = str(direction).strip().upper()
    if d == "LONG":
        return 1.0
    if d == "SHORT":
        return -1.0
    return float("nan")


def point_in_time_feature_clock(candles_df: pd.DataFrame) -> pd.DataFrame:
    """Return completion and availability clocks for contiguous feature windows.

    A late-arriving older candle can affect a feature calculated for a newer
    bar. The entire rolling window must be known, not only the newest close.
    Missing provenance is never inferred from a candle's close timestamp.
    """
    required = {"timestamp_ms", "available_at_ms"}
    if not required.issubset(candles_df.columns):
        return pd.DataFrame(columns=["timestamp_ms", "completed_at_ms", "feature_available_at_ms"])
    df = candles_df[["timestamp_ms", "available_at_ms"]].sort_values("timestamp_ms").copy()
    df["completed_at_ms"] = df["timestamp_ms"] + CANDLE_STEP_MS
    span = df["timestamp_ms"] - df["timestamp_ms"].shift(PIT_FEATURE_WINDOW_BARS - 1)
    distinct = ~df["timestamp_ms"].duplicated(keep=False)
    available = df["available_at_ms"].where(
        distinct & (df["available_at_ms"] >= df["completed_at_ms"])
    )
    df["feature_available_at_ms"] = available.rolling(PIT_FEATURE_WINDOW_BARS).max().where(
        span == (PIT_FEATURE_WINDOW_BARS - 1) * CANDLE_STEP_MS
    )
    return df[["timestamp_ms", "completed_at_ms", "feature_available_at_ms"]].dropna()


def _derivatives_asof_clock(deriv_df: pd.DataFrame) -> pd.DataFrame:
    ddf = deriv_df.copy()
    if "timestamp_ms" not in ddf.columns:
        ddf["timestamp_ms"] = ddf["state_time_ms"]
    if "available_at_ms" in ddf.columns:
        # A snapshot keyed to the candle open is not known at that open.
        # Drop snapshots that arrived too late to represent that market state.
        recorded = pd.to_numeric(ddf["available_at_ms"], errors="coerce")
        state_closed = pd.to_numeric(ddf["timestamp_ms"], errors="coerce") + CANDLE_STEP_MS
        valid = recorded.notna() & state_closed.notna() & (recorded >= state_closed) & (
            recorded - state_closed <= DERIV_MAX_STALE_MS
        )
        ddf = ddf.loc[valid].copy()
        ddf["timestamp_ms"] = recorded.loc[valid]
    ddf["timestamp_ms"] = ddf["timestamp_ms"].astype("int64")
    return ddf.sort_values("timestamp_ms", kind="stable").drop_duplicates(subset=["timestamp_ms"], keep="last")


def compute_causal_features_df(
    candles_df: pd.DataFrame,
    deriv_df: Optional[pd.DataFrame] = None,
    direction: Optional[str] = None,
) -> pd.DataFrame:
    """Computes causal completed-bar features for a single symbol in chronological order.

    Missing or gap-broken observations remain NaN so downstream training drops them
    explicitly rather than treating synthetic zeros as market evidence.
    """
    if candles_df is None or candles_df.empty:
        return pd.DataFrame(columns=["timestamp_ms"] + FEATURE_COLS_V2)

    df = candles_df.copy()
    if "timestamp_ms" not in df.columns and "open_time_ms" in df.columns:
        df["timestamp_ms"] = df["open_time_ms"]

    df["timestamp_ms"] = df["timestamp_ms"].astype("int64")
    df = df.sort_values("timestamp_ms").drop_duplicates(subset=["timestamp_ms"], keep="last").reset_index(drop=True)

    ts = df["timestamp_ms"].to_numpy(dtype=np.int64)
    dt = np.diff(ts, prepend=-1)
    contig_1m = dt == CANDLE_STEP_MS

    close = df["close"].to_numpy(dtype=float)
    high = df["high"].to_numpy(dtype=float)
    low = df["low"].to_numpy(dtype=float)
    vol = df["volume"].to_numpy(dtype=float)
    if "taker_buy_base_volume" in df.columns:
        taker_buy = df["taker_buy_base_volume"].to_numpy(dtype=float)
    else:
        taker_buy = np.full(len(df), np.nan, dtype=float)

    n = len(df)

    # 1. Contiguous 1m & 5m returns (bps)
    ret_1m = np.full(n, np.nan, dtype=float)
    prev_close = np.roll(close, 1)
    valid_1m = contig_1m & np.isfinite(close) & np.isfinite(prev_close) & (prev_close > 0.0) & (close > 0.0)
    valid_1m[0] = False
    ret_1m[valid_1m] = (close[valid_1m] / prev_close[valid_1m] - 1.0) * 10_000.0
    df["ret_1m_bps"] = ret_1m

    ret_5m = np.full(n, np.nan, dtype=float)
    if n > 5:
        dt_5m = ts[5:] - ts[:-5]
        c5 = close[:-5]
        c0 = close[5:]
        v5 = (dt_5m == 5 * CANDLE_STEP_MS) & np.isfinite(c5) & np.isfinite(c0) & (c5 > 0.0) & (c0 > 0.0)
        out5 = np.full(n - 5, np.nan, dtype=float)
        out5[v5] = (c0[v5] / c5[v5] - 1.0) * 10_000.0
        ret_5m[5:] = out5
    df["ret_5m_bps"] = ret_5m

    # 2. Sample Volatility (ddof=1) over contiguous 1m returns
    ret_s = pd.Series(ret_1m)
    df["vol_15m_bps"] = ret_s.rolling(15, min_periods=12).std(ddof=1).to_numpy()
    df["vol_60m_bps"] = ret_s.rolling(60, min_periods=30).std(ddof=1).to_numpy()

    # 3. Parkinson 1m Volatility (bps)
    parkinson = np.full(n, np.nan, dtype=float)
    valid_hl = np.isfinite(high) & np.isfinite(low) & (high > 0.0) & (low > 0.0) & (high >= low)
    with np.errstate(divide="ignore", invalid="ignore"):
        hl_log = np.log(high[valid_hl] / low[valid_hl])
        parkinson[valid_hl] = np.sqrt((hl_log ** 2) / (4.0 * math.log(2.0))) * 10_000.0
    df["parkinson_vol_bps"] = parkinson

    # 4. Volume z-score (ddof=1) & taker buy ratio
    vol_s = pd.Series(np.where(np.isfinite(vol) & (vol >= 0.0), vol, np.nan))
    vol_mean_60 = vol_s.rolling(60, min_periods=30).mean()
    vol_std_60 = vol_s.rolling(60, min_periods=30).std(ddof=1)
    vol_z = np.where(
        vol_mean_60.notna() & vol_std_60.notna(),
        np.where(vol_std_60 > 1e-9, (vol_s - vol_mean_60) / vol_std_60, 0.0),
        np.nan,
    )
    df["volume_zscore"] = vol_z

    tbr = np.full(n, np.nan, dtype=float)
    valid_tbr = np.isfinite(vol) & np.isfinite(taker_buy) & (vol > 0.0) & (taker_buy >= 0.0)
    tbr[valid_tbr] = np.clip(taker_buy[valid_tbr] / vol[valid_tbr], 0.0, 1.0)
    df["taker_buy_ratio"] = tbr

    # 5. Base-unit 1m CVD & Flow Convexity (computed directly from completed Futures candles for parity)
    cvd_1m = np.full(n, np.nan, dtype=float)
    valid_cvd = np.isfinite(vol) & np.isfinite(taker_buy) & (vol >= 0.0) & (taker_buy >= 0.0)
    taker_sell = np.maximum(0.0, vol - taker_buy)
    cvd_1m[valid_cvd] = taker_buy[valid_cvd] - taker_sell[valid_cvd]

    cvd_delta = np.full(n, np.nan, dtype=float)
    prev_cvd = np.roll(cvd_1m, 1)
    vc1 = contig_1m & np.isfinite(cvd_1m) & np.isfinite(prev_cvd)
    vc1[0] = False
    cvd_delta[vc1] = cvd_1m[vc1] - prev_cvd[vc1]

    cvd_accel = np.full(n, np.nan, dtype=float)
    prev_cd = np.roll(cvd_delta, 1)
    vc2 = contig_1m & np.isfinite(cvd_delta) & np.isfinite(prev_cd)
    vc2[0] = False
    cvd_accel[vc2] = cvd_delta[vc2] - prev_cd[vc2]
    df["cvd_delta_1m"] = cvd_delta
    df["cvd_acceleration_1m"] = cvd_accel

    price_accel = np.full(n, np.nan, dtype=float)
    prev_r1 = np.roll(ret_1m, 1)
    vr2 = contig_1m & np.isfinite(ret_1m) & np.isfinite(prev_r1)
    vr2[0] = False
    price_accel[vr2] = ret_1m[vr2] - prev_r1[vr2]

    cvd_accel_abs_s = pd.Series(np.abs(cvd_accel))
    cvd_accel_std = cvd_accel_abs_s.rolling(60, min_periods=10).std(ddof=1).to_numpy()
    cvd_accel_std_safe = np.where(np.isfinite(cvd_accel_std) & (cvd_accel_std > 1e-9), cvd_accel_std, 1.0)
    absorption = np.full(n, np.nan, dtype=float)
    va = np.isfinite(price_accel) & np.isfinite(cvd_accel) & np.isfinite(cvd_accel_std)
    absorption[va] = np.clip(
        price_accel[va] / ((np.abs(cvd_accel[va]) / cvd_accel_std_safe[va]) + 1.0),
        -100.0,
        100.0,
    )
    df["absorption_ratio"] = absorption

    # 6. Backward As-Of Derivatives Join (basis_velocity_1m & funding_zscore) with staleness guard
    basis_vel = np.full(n, np.nan, dtype=float)
    funding_z = np.full(n, np.nan, dtype=float)

    if ddf_in_valid(deriv_df):
        ddf = _derivatives_asof_clock(deriv_df)

        # Match only snapshots available by this candle's open. Legacy
        # diagnostic callers without receipts retain the old alignment.
        joined = pd.merge_asof(
            pd.DataFrame({"timestamp_ms": ts}),
            ddf[[c for c in ("timestamp_ms", "basis_bps", "funding_rate") if c in ddf.columns]],
            on="timestamp_ms",
            direction="backward",
            tolerance=DERIV_MAX_STALE_MS,
        )

        if "basis_bps" in joined.columns:
            b_arr = joined["basis_bps"].to_numpy(dtype=float)
            prev_b = np.roll(b_arr, 1)
            vb = contig_1m & np.isfinite(b_arr) & np.isfinite(prev_b)
            vb[0] = False
            basis_vel[vb] = b_arr[vb] - prev_b[vb]

        if "funding_rate" in joined.columns:
            f_s = pd.Series(joined["funding_rate"].to_numpy(dtype=float))
            f_mean = f_s.rolling(240, min_periods=10).mean()
            f_std = f_s.rolling(240, min_periods=10).std(ddof=1)
            funding_z = np.where(
                f_mean.notna() & f_std.notna() & f_s.notna(),
                np.where(f_std > 1e-9, (f_s - f_mean) / f_std, 0.0),
                np.nan,
            )

    df["basis_velocity_1m"] = basis_vel
    df["funding_zscore"] = funding_z

    # 7. Range position (60m) and volatility compression ratio
    high_s = pd.Series(high)
    low_s = pd.Series(low)
    high_60 = high_s.rolling(60, min_periods=10).max().to_numpy()
    low_60 = low_s.rolling(60, min_periods=10).min().to_numpy()
    range_span = high_60 - low_60
    eps = 1e-6 * np.maximum(close, 1.0)
    range_pos_60m = np.where(
        np.isfinite(close) & np.isfinite(high_60) & np.isfinite(low_60),
        np.clip((close - low_60) / np.maximum(range_span, eps), 0.0, 1.0),
        np.nan,
    )
    df["range_position_60m"] = range_pos_60m

    # vol_compression_ratio = vol_15m / vol_60m
    vol_60m = df["vol_60m_bps"].to_numpy(dtype=float)
    vol_15m = df["vol_15m_bps"].to_numpy(dtype=float)
    valid_vol_ratio = np.isfinite(vol_15m) & np.isfinite(vol_60m) & (vol_60m > 1e-4)
    vol_ratio = np.full(n, np.nan, dtype=float)
    vol_ratio[valid_vol_ratio] = np.clip(vol_15m[valid_vol_ratio] / vol_60m[valid_vol_ratio], 0.0, 10.0)
    df["vol_compression_ratio"] = vol_ratio

    if "direction" in df.columns and direction is None:
        df["direction_sign"] = [direction_to_sign(d) for d in df["direction"]]
    else:
        df["direction_sign"] = direction_to_sign(direction)

    dir_sign = df["direction_sign"].to_numpy(dtype=float)
    df["range_position_aligned"] = np.where(
        np.isfinite(dir_sign) & np.isfinite(range_pos_60m),
        dir_sign * (1.0 - 2.0 * range_pos_60m),
        np.nan,
    )

    return df


def ddf_in_valid(deriv_df: Optional[pd.DataFrame]) -> bool:
    return deriv_df is not None and not deriv_df.empty and (
        "timestamp_ms" in deriv_df.columns or "state_time_ms" in deriv_df.columns
    )


def compute_inference_feature_vector(
    candles_completed_df: pd.DataFrame,
    deriv_df: Optional[pd.DataFrame] = None,
    direction: Optional[str] = None,
    eval_ts_ms: Optional[int] = None,
    feature_cols: Optional[List[str]] = None,
) -> Tuple[Dict[str, float], List[str], str]:
    """Computes causal inference vector from completed 1m candles + as-of derivatives.

    Strictly drops any incomplete bar (open_time_ms + 60_000 > eval_ts_ms) when eval_ts_ms
    is provided, runs the exact same shared contract as training, and returns:
        (features_dict, missing_features, feature_quality_status)
    where feature_quality_status is 'COMPLETE', 'DEGRADED', or 'INVALID'.
    """
    target_cols = list(feature_cols) if feature_cols is not None else list(FEATURE_COLS_V2_1)

    if candles_completed_df is None or candles_completed_df.empty:
        return {}, target_cols, "INVALID"

    df = candles_completed_df.copy()
    if "timestamp_ms" not in df.columns and "open_time_ms" in df.columns:
        df["timestamp_ms"] = df["open_time_ms"]

    if eval_ts_ms is not None:
        cutoff = int(eval_ts_ms) - CANDLE_STEP_MS
        df = df[df["timestamp_ms"].astype("int64") <= cutoff]
        if "available_at_ms" in df.columns:
            df = df[(df["available_at_ms"] <= int(eval_ts_ms)) &
                    (df["available_at_ms"] >= df["timestamp_ms"] + CANDLE_STEP_MS)]

    if len(df) < 20:
        return {}, target_cols, "INVALID"

    # Tail window of 300 bars guarantees exact parity for 240-bar funding and 60-bar rolling stats
    df = df.sort_values("timestamp_ms").tail(PIT_FEATURE_WINDOW_BARS).reset_index(drop=True)

    ddf = None
    if ddf_in_valid(deriv_df):
        ddf = deriv_df.copy()
        if "timestamp_ms" not in ddf.columns and "state_time_ms" in ddf.columns:
            ddf["timestamp_ms"] = ddf["state_time_ms"]
        if eval_ts_ms is not None:
            ddf = ddf[ddf["timestamp_ms"].astype("int64") <= int(eval_ts_ms)]
        ddf = ddf.sort_values("timestamp_ms").tail(320).reset_index(drop=True)

    feat_df = compute_causal_features_df(df, ddf, direction=direction)
    if feat_df.empty:
        return {}, target_cols, "INVALID"

    last = feat_df.iloc[-1]
    features: Dict[str, float] = {}
    missing: List[str] = []
    for col in target_cols:
        val = last.get(col)
        if val is None or not np.isfinite(float(val)):
            missing.append(col)
            features[col] = float("nan")
        else:
            features[col] = float(val)

    core_required = {"ret_1m_bps", "vol_15m_bps", "parkinson_vol_bps", "direction_sign"}
    if any(c in missing for c in core_required) or len(missing) > 4:
        quality = "INVALID"
    elif missing:
        quality = "DEGRADED"
    else:
        quality = "COMPLETE"

    return features, missing, quality
