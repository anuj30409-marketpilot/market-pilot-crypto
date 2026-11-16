"""Production ML Inference Interface for Meta-Labeling.

Provides fast, thread-safe, non-blocking evaluation of incoming candidate signals
against the active persisted MetaLabelModel artifact using the shared causal
completed-bar feature contract (ml.feature_contract).
"""
import os
import json
import logging
from pathlib import Path
from typing import Dict, Any, Optional, Tuple, List

import numpy as np
import pandas as pd

from core.clock import now_utc_ms
from ml.feature_contract import (
    FEATURE_SCHEMA_VERSION,
    FEATURE_COLS_V2,
    FEATURE_COLS_V2_1,
    FEATURE_COLS_ACTIVE,
    compute_inference_feature_vector,
    direction_to_sign,
)
from ml.feature_store import MetaLabelModel

logger = logging.getLogger("crypto_ml_inference")

ACTIVE_MODEL_PATH = Path(__file__).resolve().parent.parent / "data" / "models" / "meta_model_active.json"

_CACHED_MODEL: Optional[MetaLabelModel] = None
_CACHED_MODEL_MTIME: float = 0.0
_INCOMPATIBLE_WARNED_ID: Optional[str] = None


def is_model_schema_compatible(model: MetaLabelModel) -> bool:
    """Validates feature schema version and parameter dimensions strictly before inference."""
    schema = getattr(model, "feature_schema_version", None)
    if schema not in (FEATURE_SCHEMA_VERSION, "v2.0-CAUSAL-DIR"):
        return False
    cols = list(getattr(model, "feature_cols", []))
    if schema == "v2.1-REGIME-AWARE" and cols not in (FEATURE_COLS_V2_1, FEATURE_COLS_V2):
        return False
    if schema == "v2.0-CAUSAL-DIR" and cols != FEATURE_COLS_V2:
        return False
    n_f = len(cols)
    return (
        len(model.weights) == n_f + 1
        and len(model.means) == n_f
        and len(model.stds) == n_f
    )


def load_active_model(
    force_reload: bool = False,
    model_path: Optional[Path] = None,
    require_schema_match: bool = True,
) -> Optional[MetaLabelModel]:
    """Loads and caches active MetaLabelModel, rejecting incompatible schema versions."""
    global _CACHED_MODEL, _CACHED_MODEL_MTIME, _INCOMPATIBLE_WARNED_ID

    path = Path(model_path) if model_path else ACTIVE_MODEL_PATH
    if not path.exists():
        return None

    try:
        mtime = os.path.getmtime(path)
        if force_reload or _CACHED_MODEL is None or mtime > _CACHED_MODEL_MTIME or model_path is not None:
            loaded = MetaLabelModel.load(path)
            if require_schema_match and not is_model_schema_compatible(loaded):
                if _INCOMPATIBLE_WARNED_ID != loaded.model_id:
                    logger.warning(
                        "Refusing to load incompatible ML model %s (schema=%s, expected=%s). Running in safe bypass.",
                        loaded.model_id,
                        getattr(loaded, "feature_schema_version", "UNKNOWN"),
                        FEATURE_SCHEMA_VERSION,
                    )
                    _INCOMPATIBLE_WARNED_ID = loaded.model_id
                if model_path is None:
                    _CACHED_MODEL = None
                    _CACHED_MODEL_MTIME = mtime
                return None
            if model_path is None:
                _CACHED_MODEL = loaded
                _CACHED_MODEL_MTIME = mtime
            return loaded
        return _CACHED_MODEL
    except Exception as e:
        logger.warning("Failed to load active model from %s: %s", path, e)
        return None


def _tracker_to_dataframes(tracker: Any) -> Tuple[Optional[pd.DataFrame], Optional[pd.DataFrame]]:
    """Extracts completed/in-memory candle and derivatives frames from SymbolDerivativesTracker."""
    if tracker is None:
        return None, None
    open_times = list(getattr(tracker, "recent_open_times", []) or [])
    closes = list(getattr(tracker, "recent_closes", []) or [])
    highs = list(getattr(tracker, "recent_highs", []) or [])
    lows = list(getattr(tracker, "recent_lows", []) or [])
    volumes = list(getattr(tracker, "recent_volumes", []) or [])
    taker_buys = list(getattr(tracker, "recent_taker_buy_volumes", []) or [])

    n = min(len(open_times), len(closes), len(highs), len(lows), len(volumes))
    if n == 0:
        return None, None

    # Align lengths from the right (most recent bars)
    open_times = open_times[-n:]
    closes = closes[-n:]
    highs = highs[-n:]
    lows = lows[-n:]
    volumes = volumes[-n:]
    if len(taker_buys) >= n:
        tb_aligned = taker_buys[-n:]
    else:
        tb_aligned = [float("nan")] * (n - len(taker_buys)) + taker_buys

    candles_df = pd.DataFrame({
        "timestamp_ms": open_times,
        "open": closes,
        "high": highs,
        "low": lows,
        "close": closes,
        "volume": volumes,
        "taker_buy_base_volume": tb_aligned,
    })

    d_times = list(getattr(tracker, "recent_deriv_times", []) or [])
    d_basis = list(getattr(tracker, "recent_deriv_basis_bps", []) or [])
    d_fund = list(getattr(tracker, "recent_deriv_funding_rates", []) or [])
    dn = min(len(d_times), len(d_basis), len(d_fund))
    deriv_df = None
    if dn > 0:
        deriv_df = pd.DataFrame({
            "timestamp_ms": d_times[-dn:],
            "basis_bps": d_basis[-dn:],
            "funding_rate": d_fund[-dn:],
        })

    return candles_df, deriv_df


def extract_inference_features_with_quality(
    cand_data: Dict[str, Any],
    tracker: Any = None,
    eval_ts_ms: Optional[int] = None,
    target_feature_cols: Optional[List[str]] = None,
) -> Tuple[Dict[str, float], List[str], str]:
    """Extracts causal completed-bar features + explicit missing-data quality report."""
    direction = cand_data.get("direction")
    ts_eval = eval_ts_ms if eval_ts_ms is not None else cand_data.get("timestamp_ms")
    target_cols = list(target_feature_cols) if target_feature_cols is not None else list(FEATURE_COLS_V2_1)

    candles_df, deriv_df = _tracker_to_dataframes(tracker)
    if candles_df is not None:
        return compute_inference_feature_vector(
            candles_completed_df=candles_df,
            deriv_df=deriv_df,
            direction=direction,
            eval_ts_ms=ts_eval if ts_eval is not None else now_utc_ms(),
            feature_cols=target_cols,
        )

    # Fallback when called directly in unit tests without a tracker: preserve explicit missingness
    features: Dict[str, float] = {}
    missing: List[str] = []
    for col in target_cols:
        if col == "direction_sign":
            val = direction_to_sign(direction) if direction else cand_data.get("direction_sign")
        else:
            val = cand_data.get(col)
        if val is None or not np.isfinite(float(val)):
            missing.append(col)
            features[col] = float("nan")
        else:
            features[col] = float(val)

    quality = "COMPLETE" if not missing else ("DEGRADED" if len(missing) <= 3 else "INVALID")
    return features, missing, quality


def extract_inference_features(cand_data: Dict[str, Any], tracker: Any = None) -> Dict[str, float]:
    """Constructs real-time causal feature vector aligned with active feature schema."""
    features, _, _ = extract_inference_features_with_quality(cand_data, tracker=tracker)
    return features


def evaluate_meta_shadow_detail(
    cand_data: Dict[str, Any],
    tracker: Any = None,
    model_path: Optional[Path] = None,
    eval_ts_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Runs non-blocking shadow ML evaluation and returns structured prediction + quality status."""
    model = load_active_model(model_path=model_path)
    target_cols = model.feature_cols if model is not None else FEATURE_COLS_V2_1
    features, missing, quality = extract_inference_features_with_quality(
        cand_data, tracker=tracker, eval_ts_ms=eval_ts_ms, target_feature_cols=target_cols
    )
    if model is None:
        return {
            "passed": True,
            "prob": None,
            "reason": "PASS_META_MODEL_NO_COMPATIBLE_MODEL_BYPASS",
            "model_id": None,
            "feature_schema_version": FEATURE_SCHEMA_VERSION,
            "threshold": None,
            "ml_recommendation": "BYPASS",
            "feature_quality_status": quality if quality != "COMPLETE" else "NO_MODEL",
            "missing_features": missing,
        }

    if quality == "INVALID":
        return {
            "passed": True,
            "prob": None,
            "reason": "PASS_META_MODEL_INVALID_FEATURES_BYPASS",
            "model_id": model.model_id,
            "feature_schema_version": model.feature_schema_version,
            "threshold": model.threshold,
            "ml_recommendation": "BYPASS",
            "feature_quality_status": "INVALID",
            "missing_features": missing,
        }

    try:
        if quality != "COMPLETE":
            return {
                "passed": True,
                "prob": None,
                "reason": f"PASS_META_MODEL_DEGRADED_FEATURES ({','.join(missing[:3])})",
                "model_id": model.model_id,
                "feature_schema_version": model.feature_schema_version,
                "threshold": model.threshold,
                "ml_recommendation": "BYPASS",
                "feature_quality_status": "DEGRADED",
                "missing_features": missing,
            }

        probs = model.predict_proba(features)
        prob = float(probs[0]) if len(probs) > 0 else 0.50
        passed = prob >= model.threshold
        rec_code = "PASS_META_MODEL" if passed else f"REJECT_META_MODEL_EDGE_LT_{int(model.threshold * 100)}PCT"
        return {
            "passed": passed,
            "prob": prob,
            "reason": rec_code,
            "model_id": model.model_id,
            "feature_schema_version": model.feature_schema_version,
            "threshold": model.threshold,
            "ml_recommendation": "ACCEPT" if passed else "REJECT",
            "feature_quality_status": quality,
            "missing_features": [],
        }
    except Exception as e:
        logger.warning("Error evaluating meta model filter: %s", e)
        return {
            "passed": True,
            "prob": None,
            "reason": f"PASS_META_MODEL_ERROR_BYPASS:{e}",
            "model_id": getattr(model, "model_id", None),
            "feature_schema_version": FEATURE_SCHEMA_VERSION,
            "threshold": getattr(model, "threshold", None),
            "ml_recommendation": "BYPASS",
            "feature_quality_status": "INVALID",
            "missing_features": missing,
        }


def evaluate_meta_filter(
    cand_data: Dict[str, Any],
    tracker: Any = None,
    model_path: Optional[Path] = None,
) -> Tuple[bool, float, str]:
    """Evaluates candidate opportunity through active ML meta-labeling model (3-tuple wrapper)."""
    detail = evaluate_meta_shadow_detail(cand_data, tracker=tracker, model_path=model_path)
    prob = detail["prob"] if detail["prob"] is not None else 0.50
    return bool(detail["passed"]), float(prob), str(detail["reason"])


def observe_candidate_ml_shadow(
    candidate_id: str,
    strategy_id: str,
    symbol: str,
    direction: Optional[str],
    event_timestamp_ms: int,
    signal_decision: str,
    tracker: Any = None,
    cand_data: Optional[Dict[str, Any]] = None,
    persist: bool = True,
) -> Optional[str]:
    """Records a strictly non-blocking ML shadow prediction into crypto_ml_predictions and returns a telemetry tag."""
    try:
        payload = dict(cand_data or {})
        payload.setdefault("symbol", symbol)
        payload.setdefault("direction", direction)
        payload.setdefault("timestamp_ms", event_timestamp_ms)

        passed, proba, reason = evaluate_meta_filter(cand_data=payload, tracker=tracker)
        _, missing, quality = extract_inference_features_with_quality(
            payload, tracker=tracker, eval_ts_ms=event_timestamp_ms
        )
        active_m = load_active_model()
        m_id = active_m.model_id if active_m else None
        m_thresh = active_m.threshold if active_m else 0.55
        f_ver = active_m.feature_schema_version if active_m else FEATURE_SCHEMA_VERSION

        is_bypass = "BYPASS" in reason or "DEGRADED_FEATURES" in reason
        if is_bypass:
            ml_rec = "BYPASS"
            stored_prob = None
            if active_m is None and quality == "COMPLETE":
                eff_quality = "NO_MODEL"
            else:
                eff_quality = quality
        else:
            ml_rec = "ACCEPT" if passed else "REJECT"
            stored_prob = float(proba)
            eff_quality = quality

        if persist:
            from storage.sqlite_store import sqlite_store
            sqlite_store.upsert_ml_prediction({
                "candidate_id": candidate_id,
                "strategy_id": strategy_id,
                "symbol": symbol.upper(),
                "direction": direction,
                "event_timestamp_ms": int(event_timestamp_ms),
                "model_id": m_id,
                "feature_schema_version": f_ver,
                "prediction_probability": stored_prob,
                "threshold": float(m_thresh) if active_m else None,
                "ml_recommendation": ml_rec,
                "feature_quality_status": eff_quality,
                "missing_features_json": json.dumps(missing),
                "signal_decision": signal_decision,
                "dispatch_outcome": "PENDING" if signal_decision == "ACCEPT" else "NOT_DISPATCHED",
                "dispatch_reason": None,
                "position_id": None,
                "trade_outcome_pnl": None,
                "trade_exit_reason": None,
                "created_at_ms": now_utc_ms(),
            })

        prob_str = f"{proba:.3f}" if not is_bypass else "NA"
        return (
            f"ML_SHADOW(prob={prob_str},pred={ml_rec},m={m_id or 'none'},"
            f"th={m_thresh:.2f},fv={f_ver},q={eff_quality},rec={reason})"
        )
    except Exception as e:
        logger.debug("Non-blocking ML shadow observation skipped for %s: %s", candidate_id, e)
        return None
