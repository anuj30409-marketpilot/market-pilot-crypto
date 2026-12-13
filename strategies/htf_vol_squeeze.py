"""Strategy 5: Higher-Timeframe 1h Volatility Compression -> Expansion Breakout (S5 — QUANT Desk).

Hypothesis (Family B2 — Walk-Forward Validated on 55.7d Futures History):
Multi-hour volatility compression on completed UTC 1-hour bars (ATR_1h(6) / ATR_1h(24) < 0.80
for two consecutive prior completed bars) identifies coiled energy. When followed by a volume-backed
range expansion breakout (volume_1h >= 1.30x SMA_20 and 1h close outside the trailing 6-bar
Donchian range), a taker entry aims to capture sustained multi-hour breakout drift orthogonal
to 1m/15m OVERMIND strategies.

Data source:
- tracker.recent_1h_bars : List[Dict[str, Any]] — completed UTC 1h OHLCV bars (up to 60 items)
"""
import logging
from math import isfinite
from typing import Any, Dict, List, Optional

from config.currency import currency_service
from paper.slippage import taker_round_trip_bps
from core.clock import ms_to_iso, now_utc_ms
from core.contracts import CandidateRecord, DerivativesState, OrderbookSnapshot

logger = logging.getLogger("htf_vol_squeeze")

STRATEGY_ID = "STRAT_QUANT_HTF_SQUEEZE_V1"
VERSION = "1.0.0"
FEATURE_VERSION = "1.0"
PARAMETER_VERSION = "1.0"

# Family B2 Parameters (Completed UTC 1h Bars)
BAR_MS = 3_600_000
ATR_FAST_PERIOD = 6
ATR_SLOW_PERIOD = 24
SQUEEZE_RATIO_MAX = 0.80
DONCHIAN_PERIOD = 6
VOL_SMA_PERIOD = 20
VOL_EXPANSION_MIN = 1.30
MIN_1H_BARS = 26  # Needs 24 TR bars at t-2 plus bars t-1 and t
FRESH_CLOSE_WINDOW_MS = 5 * 60_000
MIN_NET_EDGE_BPS = 10.0

# Execution Risk Parameters (Synced with PaperDispatcher STRATEGY_PROFILES)
SL_PCT = 0.75
TP_PCT = 1.80
MAX_HOLD_MS = 24 * 3600 * 1000


def _extract_completed_1h_bars(tracker: Any, now_ms: int) -> List[Dict[str, float]]:
    """Returns deduplicated, strictly closed 1h OHLCV bars sorted ascending by open_time_ms."""
    raw_bars = list(getattr(tracker, "recent_1h_bars", []) or [])
    by_open: Dict[int, Dict[str, float]] = {}
    for item in raw_bars:
        if not isinstance(item, dict) or "open_time_ms" not in item:
            continue
        try:
            open_ms = int(item["open_time_ms"])
            close_ms = int(item.get("close_time_ms", open_ms + BAR_MS))
            if close_ms > now_ms:
                continue
            by_open[open_ms] = {
                "open_time_ms": open_ms,
                "close_time_ms": close_ms,
                "open": float(item["open"]),
                "high": float(item["high"]),
                "low": float(item["low"]),
                "close": float(item["close"]),
                "volume": float(item["volume"]),
            }
        except (TypeError, ValueError, KeyError):
            continue

    return [by_open[k] for k in sorted(by_open.keys())]


def _compute_true_ranges(bars: List[Dict[str, float]]) -> List[float]:
    """Computes causal True Range per bar matching the walk-forward offline harness."""
    tr_vals: List[float] = []
    for idx, bar in enumerate(bars):
        prev_close = bars[idx - 1]["close"] if idx > 0 else bar["close"]
        hl = bar["high"] - bar["low"]
        hc = abs(bar["high"] - prev_close)
        lc = abs(bar["low"] - prev_close)
        tr_vals.append(max(hl, hc, lc))
    return tr_vals


def _sma_at(values: List[float], end_idx: int, period: int) -> Optional[float]:
    """Computes trailing simple moving average ending inclusively at end_idx."""
    if period <= 0 or end_idx < (period - 1) or end_idx >= len(values):
        return None
    window = values[end_idx - period + 1 : end_idx + 1]
    return sum(window) / float(period)


def _compute_atr_ratio_at(tr_vals: List[float], idx: int) -> Optional[float]:
    """Computes ATR(6) / ATR(24) ratio at bar index idx."""
    atr6 = _sma_at(tr_vals, idx, ATR_FAST_PERIOD)
    atr24 = _sma_at(tr_vals, idx, ATR_SLOW_PERIOD)
    if atr6 is None or atr24 is None or atr24 <= 0.0:
        return None
    return atr6 / atr24


def evaluate_htf_vol_squeeze(
    deriv: DerivativesState,
    ob: OrderbookSnapshot,
    tracker: Any,
    *,
    durable_runtime: bool = False,
) -> CandidateRecord:
    """Evaluates S5 (STRAT_QUANT_HTF_SQUEEZE_V1) on completed UTC 1h bars."""
    now_ms = now_utc_ms()
    candidate_id = f"CAND-S5-1H-{deriv.symbol}-{now_ms}"
    rejection_codes: List[str] = []
    regime = deriv.regime

    direction: Optional[str] = None
    expected_edge_bps = 0.0
    try:
        friction_bps = taker_round_trip_bps(ob.spread_bps)
    except (AttributeError, TypeError, ValueError):
        rejection_codes.append("REJECT_INVALID_SPREAD")
        friction_bps = taker_round_trip_bps(0.0)
    expected_net_edge_bps = -friction_bps

    ratio_t1: Optional[float] = None
    ratio_t2: Optional[float] = None
    vol_ratio = 0.0
    close_t = 0.0
    donch_hi = 0.0
    donch_lo = 0.0

    # 1. Telemetry Health Guard
    if deriv.quarantine_state != "NORMAL" or regime == "DATA_DEGRADED":
        rejection_codes.append("REJECT_DATA_STALE")

    # 2. Completed 1h History Requirement
    completed = _extract_completed_1h_bars(tracker, now_ms)
    if durable_runtime:
        contiguous = []
        for bar in completed:
            opened = bar["open_time_ms"]
            geometry_ok = (
                opened > 0 and opened % BAR_MS == 0
                and bar["close_time_ms"] in (opened + BAR_MS - 1, opened + BAR_MS)
                and all(isfinite(bar[k]) for k in ("open", "high", "low", "close", "volume"))
                and 0 < bar["low"] <= min(bar["open"], bar["close"])
                and bar["high"] >= max(bar["open"], bar["close"]) and bar["volume"] >= 0
            )
            if not geometry_ok:
                contiguous.clear()
                continue
            if contiguous and opened != contiguous[-1]["open_time_ms"] + BAR_MS:
                contiguous.clear()
            contiguous.append(bar)
        completed = contiguous
    if not rejection_codes and len(completed) < MIN_1H_BARS:
        rejection_codes.append("REJECT_INSUFFICIENT_1H_DATA")

    # 3. Fresh-Close, Deduplication, and Family B2 Breakout Rules
    if not rejection_codes:
        t_idx = len(completed) - 1
        bar_t = completed[t_idx]
        bar_open_ms = int(bar_t["open_time_ms"])
        bar_close_ms = int(bar_t["close_time_ms"])

        if (now_ms - bar_close_ms) > FRESH_CLOSE_WINDOW_MS:
            rejection_codes.append("REJECT_WAIT_NEXT_1H_BAR_CLOSE")
        else:
            last_eval = getattr(tracker, "_s5_last_evaluated_bar_ms", None)
            if not durable_runtime and isinstance(last_eval, int) and last_eval == bar_open_ms:
                rejection_codes.append("REJECT_BAR_ALREADY_EVALUATED")
            else:
                if durable_runtime:
                    candidate_id = f"CAND-S5-HOUR-{deriv.symbol}-{bar_open_ms}"
                else:
                    try:
                        if tracker is not None:
                            setattr(tracker, "_s5_last_evaluated_bar_ms", bar_open_ms)
                    except Exception:
                        pass

                tr_vals = _compute_true_ranges(completed)
                ratio_t1 = _compute_atr_ratio_at(tr_vals, t_idx - 1)
                ratio_t2 = _compute_atr_ratio_at(tr_vals, t_idx - 2)
                atr24_t = _sma_at(tr_vals, t_idx, ATR_SLOW_PERIOD)
                volumes = [b["volume"] for b in completed]
                vol_sma20 = _sma_at(volumes, t_idx, VOL_SMA_PERIOD)

                if (
                    ratio_t1 is None
                    or ratio_t2 is None
                    or ratio_t1 >= SQUEEZE_RATIO_MAX
                    or ratio_t2 >= SQUEEZE_RATIO_MAX
                ):
                    rejection_codes.append("REJECT_NO_VOL_COMPRESSION")
                elif vol_sma20 is None or vol_sma20 <= 0.0 or bar_t["volume"] < (VOL_EXPANSION_MIN * vol_sma20):
                    rejection_codes.append("REJECT_WEAK_BREAKOUT_VOLUME")
                else:
                    vol_ratio = bar_t["volume"] / vol_sma20
                    lookback_bars = completed[t_idx - DONCHIAN_PERIOD : t_idx]
                    donch_hi = max(b["high"] for b in lookback_bars)
                    donch_lo = min(b["low"] for b in lookback_bars)
                    close_t = bar_t["close"]

                    breakout_bps = 0.0
                    if close_t > donch_hi:
                        direction = "LONG"
                        breakout_bps = ((close_t - donch_hi) / donch_hi) * 10_000.0 if donch_hi > 0 else 0.0
                    elif close_t < donch_lo:
                        direction = "SHORT"
                        breakout_bps = ((donch_lo - close_t) / donch_lo) * 10_000.0 if donch_lo > 0 else 0.0
                    else:
                        rejection_codes.append("REJECT_NO_DONCHIAN_BREAKOUT")

                    if direction is not None and close_t > 0.0 and atr24_t is not None:
                        atr24_bps = (atr24_t / close_t) * 10_000.0
                        expected_edge_bps = round(max(30.0, min(180.0, 1.5 * atr24_bps + breakout_bps)), 2)
                        expected_net_edge_bps = round(expected_edge_bps - friction_bps, 2)
                        if expected_net_edge_bps < MIN_NET_EDGE_BPS:
                            rejection_codes.append("REJECT_EDGE_TOO_SMALL")
                            direction = None

    # 4. Decision Formatting & Non-Blocking ML Shadow Observation
    is_accepted = (len(rejection_codes) == 0 and direction is not None)
    decision = "ACCEPT" if is_accepted else "REJECT"

    if is_accepted:
        hypothetical_entry = ob.best_ask if direction == "LONG" else ob.best_bid
        decision_reason = (
            f"S5 1h {direction} HTF-Vol-Squeeze: "
            f"ATR6/24[t-1]={ratio_t1:.2f}, [t-2]={ratio_t2:.2f}, "
            f"Vol={vol_ratio:.2f}x, close={close_t:.2f}, donch=[{donch_lo:.2f},{donch_hi:.2f}], "
            f"net_edge={expected_net_edge_bps:.1f} bps"
        )
        if durable_runtime:
            decision_reason += " [S5 rules only; strategy-specific ML validation unavailable]"
        else:
            try:
                from ml.inference import observe_candidate_ml_shadow
                ml_note = observe_candidate_ml_shadow(
                    candidate_id=candidate_id,
                    strategy_id=STRATEGY_ID,
                    symbol=deriv.symbol,
                    direction=direction,
                    event_timestamp_ms=now_ms,
                    signal_decision=decision,
                    tracker=tracker,
                    cand_data={
                        "symbol": deriv.symbol,
                        "direction": direction,
                        "atr_6_24_ratio": ratio_t1,
                        "vol_ratio_1h": vol_ratio,
                        "expected_edge_bps": expected_edge_bps,
                        "funding_rate": getattr(deriv, "funding_rate", 0.0),
                    },
                )
                if ml_note:
                    decision_reason += f" [{ml_note}]"
            except Exception:
                pass
    else:
        hypothetical_entry = ob.mid_price
        decision_reason = f"Rejected: {', '.join(rejection_codes)}"

    signal_score = min(100.0, max(0.0, (expected_edge_bps / 50.0) * 100.0)) if is_accepted else 0.0

    return CandidateRecord(
        candidate_id=candidate_id,
        timestamp_ms=now_ms,
        symbol=deriv.symbol,
        origin="QUANT",
        engine_version="v1.0-S5-1H",
        model_version="rule-based-1h-vol-squeeze",
        signal_version="v1.0",
        decision=decision,
        direction=direction if decision == "ACCEPT" and direction in ("LONG", "SHORT") else None,
        decision_reason=decision_reason,
        hypothetical_entry=hypothetical_entry,
        strategy_id=STRATEGY_ID,
        strategy_version=VERSION,
        feature_version=FEATURE_VERSION,
        parameter_version=PARAMETER_VERSION,
        signal_score=signal_score,
        expected_edge_bps=expected_edge_bps,
        estimated_cost_bps=friction_bps,
        expected_net_edge_bps=expected_net_edge_bps,
        regime=regime,
        rejection_codes=rejection_codes,
        conversion_rate_applied=currency_service.get_rate("MARKET"),
        research_venue="BINANCE",
        execution_venue="DELTA_INDIA",
        created_at_iso=ms_to_iso(now_ms),
    )
