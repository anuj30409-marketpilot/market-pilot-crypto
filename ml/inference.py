"""Production ML Inference Interface for Meta-Labeling.

Provides fast, thread-safe, low-latency evaluation of incoming candidate signals
against the active persisted MetaLabelModel artifact (AFML Ch. 3 / Ch. 7).
"""
import os
import json
import logging
from pathlib import Path
from typing import Dict, Any, Optional, Tuple

import numpy as np

from ml.feature_store import MetaLabelModel

logger = logging.getLogger("crypto_ml_inference")

ACTIVE_MODEL_PATH = Path(__file__).resolve().parent.parent / "data" / "models" / "meta_model_active.json"

_CACHED_MODEL: Optional[MetaLabelModel] = None
_CACHED_MODEL_MTIME: float = 0.0


def load_active_model(force_reload: bool = False, model_path: Optional[Path] = None) -> Optional[MetaLabelModel]:
    """Loads and caches the active MetaLabelModel from disk, reloading automatically if the file updates."""
    global _CACHED_MODEL, _CACHED_MODEL_MTIME

    path = model_path or ACTIVE_MODEL_PATH
    if not path.exists():
        return None

    try:
        mtime = os.path.getmtime(path)
        if force_reload or _CACHED_MODEL is None or mtime > _CACHED_MODEL_MTIME:
            _CACHED_MODEL = MetaLabelModel.load(path)
            _CACHED_MODEL_MTIME = mtime
            logger.info("Loaded active ML meta-model: %s (features=%d)", _CACHED_MODEL.model_id, len(_CACHED_MODEL.feature_cols))
        return _CACHED_MODEL
    except Exception as e:
        logger.warning("Failed to load active model from %s: %s", path, e)
        return None


def extract_inference_features(cand_data: Dict[str, Any], tracker: Any = None) -> Dict[str, float]:
    """Constructs real-time feature vector aligned with MetaLabelModel feature schema."""
    features: Dict[str, float] = {}

    # Extract price returns and historical stats from tracker if available
    closes = getattr(tracker, "recent_closes", []) if tracker else []
    highs = getattr(tracker, "recent_highs", []) if tracker else []
    lows = getattr(tracker, "recent_lows", []) if tracker else []
    volumes = getattr(tracker, "recent_volumes", []) if tracker else []

    if len(closes) >= 2:
        features["ret_1m_bps"] = float((closes[-1] - closes[-2]) / closes[-2] * 10_000.0)
    else:
        features["ret_1m_bps"] = float(cand_data.get("ret_1m_bps", 0.0))

    if len(closes) >= 6:
        features["ret_5m_bps"] = float((closes[-1] - closes[-6]) / closes[-6] * 10_000.0)
    else:
        features["ret_5m_bps"] = float(cand_data.get("ret_5m_bps", 0.0))

    if len(closes) >= 16:
        features["ret_15m_bps"] = float((closes[-1] - closes[-16]) / closes[-16] * 10_000.0)
        ret_1m_series = [float((closes[i] - closes[i - 1]) / closes[i - 1] * 10_000.0) for i in range(len(closes) - 15, len(closes))]
        features["vol_15m_bps"] = float(np.std(ret_1m_series))
    else:
        features["ret_15m_bps"] = float(cand_data.get("ret_15m_bps", 0.0))
        features["vol_15m_bps"] = float(cand_data.get("vol_15m_bps", 0.0))

    if len(closes) >= 61:
        ret_60m_series = [float((closes[i] - closes[i - 1]) / closes[i - 1] * 10_000.0) for i in range(len(closes) - 60, len(closes))]
        features["vol_60m_bps"] = float(np.std(ret_60m_series))
    else:
        features["vol_60m_bps"] = float(cand_data.get("vol_60m_bps", features["vol_15m_bps"]))

    if len(highs) >= 1 and len(lows) >= 1 and lows[-1] > 0:
        hl_ratio = np.log(highs[-1] / lows[-1])
        features["parkinson_vol_bps"] = float((hl_ratio**2 / (4 * np.log(2))) ** 0.5 * 10_000.0)
    else:
        features["parkinson_vol_bps"] = float(cand_data.get("parkinson_vol_bps", 0.0))

    if len(volumes) >= 60:
        vol_window = volumes[-60:]
        v_mean = np.mean(vol_window)
        v_std = np.std(vol_window) or 1.0
        features["volume_zscore"] = float((volumes[-1] - v_mean) / v_std)
    else:
        features["volume_zscore"] = float(cand_data.get("volume_zscore", 0.0))

    features["taker_buy_ratio"] = float(cand_data.get("taker_buy_ratio", 0.5))
    features["cvd_acceleration_1m"] = float(cand_data.get("cvd_acceleration_1m", cand_data.get("cvd_z", 0.0)))
    features["absorption_ratio"] = float(cand_data.get("absorption_ratio", 0.0))
    features["basis_velocity_1m"] = float(cand_data.get("basis_velocity_1m", 0.0))
    features["funding_zscore"] = float(cand_data.get("funding_zscore", 0.0))

    return features


def evaluate_meta_filter(
    cand_data: Dict[str, Any],
    tracker: Any = None,
    model_path: Optional[Path] = None,
) -> Tuple[bool, float, str]:
    """Evaluates candidate opportunity through the active ML meta-labeling model.

    Returns:
        (passed: bool, predicted_probability: float, reason_code: str)
    """
    model = load_active_model(model_path=model_path)
    if model is None:
        return True, 0.50, "PASS_META_MODEL_UNVALIDATED_BYPASS"

    try:
        feat_dict = extract_inference_features(cand_data, tracker=tracker)
        probs = model.predict_proba(feat_dict)
        prob = float(probs[0]) if len(probs) > 0 else 0.50

        if prob >= model.threshold:
            return True, prob, "PASS_META_MODEL"
        else:
            return False, prob, f"REJECT_META_MODEL_EDGE_LT_{int(model.threshold * 100)}PCT"
    except Exception as e:
        logger.warning("Error evaluating meta model filter: %s", e)
        return True, 0.50, f"PASS_META_MODEL_ERROR_BYPASS:{e}"
