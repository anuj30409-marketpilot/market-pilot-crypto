"""Superhuman AI Strategy Engine for Crypto Perpetual Desk.

Runs in parallel with Strong Quant, maintaining an independent paper portfolio:
- origin="SUPERHUMAN"
- desk="SUPERHUMAN"
- Capital: $10,000 USDT

Strategies:
1. STRAT_SUPERHUMAN_MACRO_REGIME_V1: Regime inflection & multi-timeframe CVD momentum.
2. STRAT_SUPERHUMAN_CROSS_VENUE_V1: Single-leg basis convergence discovery (no paired execution).
3. STRAT_SUPERHUMAN_VOLATILITY_EXPANSION_V1: Compression-to-expansion breakout thesis.
"""
import asyncio
import logging
from math import isfinite
from typing import Dict, List, Optional
from config.settings import settings
from config.currency import currency_service
from paper.slippage import taker_round_trip_bps
from core.clock import now_utc_ms, ms_to_iso
from core.contracts import DerivativesState, OrderbookSnapshot, CandidateRecord
from storage.registry import StrategyDefinition, StrategyStatus, strategy_registry
from storage.sqlite_store import sqlite_store
from collectors.orderbook import BoundedOrderbook
from collectors.derivatives import derivatives_engine
from collectors.binance_ws import collector
from execution.parity import parity_engine

logger = logging.getLogger("superhuman_evaluator")

SH1_ID = "STRAT_SUPERHUMAN_MACRO_REGIME_V1"
SH2_ID = "STRAT_SUPERHUMAN_CROSS_VENUE_V1"
SH3_ID = "STRAT_SUPERHUMAN_VOLATILITY_EXPANSION_V1"
SH4_ID = "STRAT_SUPERHUMAN_SWING_V1"


def evaluate_superhuman_macro_regime(deriv: DerivativesState, ob: OrderbookSnapshot, tracker=None) -> CandidateRecord:
    now_ms = now_utc_ms()
    cand_id = f"CAND-SH1-{deriv.symbol}-{now_ms}"
    rejections = []

    try:
        friction_bps = taker_round_trip_bps(ob.spread_bps)
    except (AttributeError, TypeError, ValueError):
        rejections.append("REJECT_INVALID_SPREAD")
        friction_bps = taker_round_trip_bps(0.0)
    cvd_z = deriv.cvd_notional_usd_zscore
    regime = deriv.regime

    # Thesis: Directional and high-volatility regimes only.
    # Strictly reject RANGE, LOW_VOLATILITY, and FUNDING_EXTREME to eliminate false breakout chop.
    HARD_REGIMES = {"TRENDING_UP", "TRENDING_DOWN", "HIGH_VOLATILITY"}
    if regime not in HARD_REGIMES:
        rejections.append("REJECT_REGIME_UNFAVORABLE")

    # CVD impulse threshold: >= 1.60σ in direction of macro trend
    if abs(cvd_z) < 1.60:
        rejections.append("REJECT_SIGNAL_THRESHOLD_NOT_MET")

    # Directional Alignment: LONG in TRENDING_UP, SHORT in TRENDING_DOWN
    if regime == "TRENDING_UP" and cvd_z < 1.60:
        rejections.append("REJECT_CVD_DIRECTION_MISMATCH")
    elif regime == "TRENDING_DOWN" and cvd_z > -1.60:
        rejections.append("REJECT_CVD_DIRECTION_MISMATCH")

    # Spot-Perp CVD Divergence Guard (Auditor Amendment 1: Conjunctive Gate)
    spot_perp_div = getattr(deriv, "spot_perp_divergence_z", 0.0)
    spot_z = getattr(deriv, "spot_cvd_zscore", 0.0)
    if spot_perp_div != 0.0:
        if cvd_z >= 0 and spot_perp_div <= -1.20 and spot_z <= 0.50:
            rejections.append("REJECT_LEVERAGE_DRIVEN_PUMP")
        elif cvd_z < 0 and spot_perp_div >= 1.20 and spot_z >= -0.50:
            rejections.append("REJECT_SPOT_ACCUMULATION_SQUEEZE")

    # Edge calculation: 1.6σ CVD yields ~13.6 bps gross edge; friction is ~10-11 bps
    expected_edge_bps = abs(cvd_z) * 8.5  # e.g. 1.6 * 8.5 = 13.6 bps
    expected_net_edge_bps = expected_edge_bps - friction_bps

    if expected_net_edge_bps < 1.5:
        rejections.append("REJECT_EDGE_TOO_SMALL")

    direction = "LONG" if cvd_z >= 0 else "SHORT"

    # Symmetric Overextension Clamp (Auditor Approved: MAX_PULLBACK_EXTENSION_PCT = 0.0040 / 40 bps)
    # Prevents shorting climax bottom wicks or buying blow-off tops when price is stretched >40 bps beyond 15m Fast EMA
    MAX_PULLBACK_EXTENSION_PCT = 0.0040
    if tracker and hasattr(tracker, "recent_closes") and len(tracker.recent_closes) >= 90:
        from strategies.swing_momentum import resample_finalized_15m, _ema, EMA_FAST_15M
        c_15m, _, _, _ = resample_finalized_15m(tracker, now_ms)
        ema_fast = _ema(c_15m, EMA_FAST_15M)
        if ema_fast is None:
            rejections.append("REJECT_HTF_HISTORY_UNAVAILABLE")
        else:
            current_close = tracker.recent_closes[-1]
            if direction == "LONG" and current_close > ema_fast * (1.0 + MAX_PULLBACK_EXTENSION_PCT):
                rejections.append("REJECT_OVEREXTENDED_PULLBACK")
                direction = None
            elif direction == "SHORT" and current_close < ema_fast * (1.0 - MAX_PULLBACK_EXTENSION_PCT):
                rejections.append("REJECT_OVEREXTENDED_PULLBACK")
                direction = None

    decision = "ACCEPT" if not rejections else "REJECT"
    decision_reason = (
        f"Accepted: Superhuman Macro Regime Impulse {direction} (cvd_z={cvd_z:+.2f})"
        if not rejections else f"Rejected: {', '.join(rejections)}"
    )
    if not rejections:
        shadow_notes = []
        try:
            from ml.inference import observe_candidate_ml_shadow
            ml_note = observe_candidate_ml_shadow(
                candidate_id=cand_id,
                strategy_id=SH1_ID,
                symbol=deriv.symbol,
                direction=direction,
                event_timestamp_ms=now_ms,
                signal_decision=decision,
                tracker=tracker,
                cand_data={
                    "symbol": deriv.symbol,
                    "direction": direction,
                    "cvd_z": cvd_z,
                    "expected_edge_bps": expected_edge_bps,
                    "funding_rate": getattr(deriv, "funding_rate", 0.0),
                },
            )
            if ml_note:
                shadow_notes.append(ml_note)
        except Exception:
            pass
        if direction == "LONG" and spot_perp_div <= -1.00 and spot_z <= 0.50:
            shadow_notes.append(f"SHADOW_TRAP_100(D={spot_perp_div:+.2f})")
        elif direction == "SHORT" and spot_perp_div >= 1.00 and spot_z >= -0.50:
            shadow_notes.append(f"SHADOW_SQUEEZE_100(D={spot_perp_div:+.2f})")
        spot_5m = getattr(deriv, "spot_perp_divergence_5m_z", 0.0)
        if spot_5m != 0.0:
            shadow_notes.append(f"D_5m={spot_5m:+.2f}")
        if shadow_notes:
            decision_reason += f" [{' '.join(shadow_notes)}]"

    return CandidateRecord(
        candidate_id=cand_id,
        timestamp_ms=now_ms,
        symbol=deriv.symbol,
        origin="SUPERHUMAN",
        engine_version="v2.0-SH",
        model_version="deepseek-r1-crypto",
        signal_version="v2.0",
        decision=decision,
        direction=direction if decision == "ACCEPT" and direction in ("LONG", "SHORT") else None,
        decision_reason=decision_reason,
        hypothetical_entry=(ob.best_ask if direction == "LONG" else ob.best_bid) if not rejections else ob.mid_price,
        strategy_id=SH1_ID,
        strategy_version="1.0.0",
        feature_version="1.0",
        parameter_version="1.0",
        signal_score=min(100.0, max(0.0, (expected_edge_bps / 25.0) * 100.0)) if not rejections else 0.0,
        expected_edge_bps=expected_edge_bps,
        estimated_cost_bps=friction_bps,
        expected_net_edge_bps=expected_net_edge_bps,
        regime=regime,
        rejection_codes=rejections,
        conversion_rate_applied=currency_service.get_rate("MARKET"),
        research_venue="BINANCE",
        execution_venue="DELTA_INDIA",
        created_at_iso=ms_to_iso(now_ms),
    )


def evaluate_superhuman_cross_venue(deriv: DerivativesState, ob: OrderbookSnapshot, tracker=None) -> CandidateRecord:
    """Single-leg cross-venue basis convergence discovery (SH2).

    Binance and Delta marks form a reference spread for a hypothetical Delta
    direction. This path does not price a Delta fill, submit either leg, or
    demonstrate a hedged arbitrage. The net edge is a screening heuristic.

    Modernized with Auditor Amendments 1, 5, and 6:
    1. Tradeable Sweet Spot: max(5.0, delta_spread_bps + 2.0) <= |dislocation| <= 12.0 bps.
    2. Asymmetric Adverse Selection Defense: Vetoed if Binance CVD |z| > 1.0σ.
    3. Directional Convergence:
       - Delta premium (+basis >= min_hurdle) -> SHORT Delta perpetuals.
       - Delta discount (-basis <= -min_hurdle) -> LONG Delta perpetuals.
    4. Payoff Economics: 35 bps TP / 15 bps SL (> 1.30:1 net payoff ratio).
    5. FM-5 Protocol: Evaluated in SHADOW forward-walk discovery mode until N >= 100.
    """
    now_ms = now_utc_ms()
    cand_id = f"CAND-SH2-{deriv.symbol}-{now_ms}"
    rejections = []

    # 1. Parity telemetry query
    ok_parity, parity_code, parity_tel = parity_engine.evaluate_parity(deriv.symbol, now_ms)
    if not ok_parity:
        rejections.append(f"REJECT_EXECUTION_UNCERTAINTY_{parity_code}")

    binance_mark = float(parity_tel.get("binance_mark") or ob.mid_price or 0.0)
    delta_mark = float(parity_tel.get("delta_mark") or 0.0)
    delta_spread_bps = float(parity_tel.get("delta_spread_bps") or 2.0)

    # 2. Signed basis calculation
    if binance_mark > 0.0 and delta_mark > 0.0:
        signed_basis_bps = ((delta_mark - binance_mark) / binance_mark) * 10_000.0
    else:
        signed_basis_bps = 0.0
        rejections.append("REJECT_FEED_MARK_UNAVAILABLE")

    abs_dislocation_bps = abs(signed_basis_bps)

    # 3. Dynamic sweet-spot hurdle (Amendment 5)
    min_hurdle_bps = max(5.0, delta_spread_bps + 2.0)
    max_hurdle_bps = 12.0  # Buffer inside 15.0 bps parity gate

    if abs_dislocation_bps < min_hurdle_bps:
        rejections.append(f"REJECT_DISLOCATION_BELOW_SWEET_SPOT_{abs_dislocation_bps:.1f}LT{min_hurdle_bps:.1f}BPS")
    elif abs_dislocation_bps > max_hurdle_bps:
        rejections.append(f"REJECT_DISLOCATION_EXCEEDS_MAX_BUFFER_{abs_dislocation_bps:.1f}GT{max_hurdle_bps:.1f}BPS")

    # 4. Global CVD impulse filter (Amendment 5: adverse selection defense)
    cvd_z = getattr(deriv, "cvd_notional_usd_zscore", 0.0)
    if abs(cvd_z) > 1.0:
        rejections.append(f"REJECT_GLOBAL_IMPULSE_TOXIC_FLOW_CVD_Z_{cvd_z:+.2f}")

    # 5. Direction determination
    # Delta premium -> SHORT; Delta discount -> LONG
    if signed_basis_bps >= min_hurdle_bps:
        direction = "SHORT"
    elif signed_basis_bps <= -min_hurdle_bps:
        direction = "LONG"
    else:
        direction = "NEUTRAL"

    # Microstructure economics (4.0 bps round-trip Maker friction)
    friction_bps = 4.0
    expected_edge_bps = abs_dislocation_bps * 2.5  # Reversion expansion
    expected_net_edge_bps = expected_edge_bps - friction_bps

    if expected_net_edge_bps < 5.0:
        rejections.append(f"REJECT_NET_EDGE_TOO_SMALL_{expected_net_edge_bps:.1f}BPS")

    decision = "ACCEPT" if not rejections else "REJECT"
    decision_reason = (
        f"Accepted for discovery only: SH2 Single-Leg Basis Convergence {direction}, no paired hedge "
        f"(Basis={signed_basis_bps:+.1f}bps, DeltaSpread={delta_spread_bps:.1f}bps, HeuristicNetEdge={expected_net_edge_bps:.1f}bps)"
        if not rejections else f"Rejected: {', '.join(rejections)}"
    )

    return CandidateRecord(
        candidate_id=cand_id,
        timestamp_ms=now_ms,
        symbol=deriv.symbol,
        origin="SUPERHUMAN",
        engine_version="v2.0-SH2-SHADOW",
        model_version="deepseek-r1-cross-venue",
        signal_version="v2.0",
        decision=decision,
        direction=direction if decision == "ACCEPT" and direction in ("LONG", "SHORT") else None,
        decision_reason=decision_reason,
        hypothetical_entry=None,  # Binance quote is not a Delta execution price.
        strategy_id=SH2_ID,
        strategy_version="1.0.0",
        feature_version="1.0",
        parameter_version="1.0",
        signal_score=min(100.0, max(0.0, (expected_edge_bps / 25.0) * 100.0)) if not rejections else 0.0,
        expected_edge_bps=expected_edge_bps,
        estimated_cost_bps=friction_bps,
        expected_net_edge_bps=expected_net_edge_bps,
        regime=deriv.regime,
        rejection_codes=rejections,
        conversion_rate_applied=currency_service.get_rate("MARKET"),
        research_venue="BINANCE",
        execution_venue="DELTA_INDIA",
        created_at_iso=ms_to_iso(now_ms),
    )


def _sh3_compression_windows(tracker, decision_ms: int):
    """Three consecutive causal BB/Keltner windows on witnessed final minutes."""
    minute_ms = 60_000
    period = 20
    required = 25  # Preserve the existing warmup minimum; last 3 endpoints are evaluated.
    last_open = (decision_ms // minute_ms - 1) * minute_ms
    first_open = last_open - (required - 1) * minute_ms
    receipts = getattr(tracker, "recent_final_minutes", None)
    if not isinstance(receipts, dict) or first_open <= 0:
        return ()

    bars = []
    for open_ms in range(first_open, last_open + 1, minute_ms):
        receipt = receipts.get(open_ms)
        if not isinstance(receipt, (list, tuple)) or len(receipt) != 5:
            return ()  # Missing, provisional or unproven.
        close, high, low, _, received_ms = receipt
        if not (
            all(isinstance(v, (int, float)) and isfinite(v) for v in (close, high, low, received_ms))
            and 0 < low <= close <= high
            and open_ms + minute_ms - 1 <= received_ms <= decision_ms
        ):
            return ()
        bars.append((close, high, low))

    windows = []
    for end in range(required - 3, required):
        start = end - period + 1
        closes = [bars[k][0] for k in range(start, end + 1)]
        avg = sum(closes) / period
        std = (sum((px - avg) ** 2 for px in closes) / period) ** 0.5
        atr = sum(
            max(high - low, abs(high - bars[k - 1][0]), abs(low - bars[k - 1][0]))
            for k, (_, high, low) in enumerate(bars[start:end + 1], start)
        ) / period
        windows.append((atr > 0 and std < 0.75 * atr, atr, avg - 1.5 * atr, avg + 1.5 * atr))
    return tuple(windows)


def evaluate_superhuman_vol_expansion(deriv: DerivativesState, ob: OrderbookSnapshot, tracker=None) -> CandidateRecord:
    """SH3: Superhuman Multi-Timeframe Volatility Squeeze Expansion (STRAT_SUPERHUMAN_VOLATILITY_EXPANSION_V1).

    Modernized with Auditor Amendments 1 and 5:
    1. Volatility Squeeze: Bollinger Bands (20, 2.0σ) compressed inside Keltner Channels (20, 1.5 ATR).
    2. Squeeze Streak: Minimum 3 bars of compression prior to breakout.
    3. Orderflow Breakout Confirmation: Directional CVD flow |z| >= 1.50σ AND |imbalance_5| >= 0.35.
    4. Parity & Divergence Shields: Vetoed if Delta parity dislocated > 15 bps or spot divergence indicates retail trap.
    5. Payoff Asymmetry: 60 bps TP / 25 bps SL (1.56:1 net payoff ratio with aggressive taker execution).
    6. FM-5 Protocol: Evaluated in SHADOW forward-walk discovery mode until N >= 100.
    """
    now_ms = now_utc_ms()
    cand_id = f"CAND-SH3-{deriv.symbol}-{now_ms}"
    rejections = []

    # 1. Parity safety verification (Auditor Amendment 5)
    ok_parity, parity_code, parity_tel = parity_engine.evaluate_parity(deriv.symbol, now_ms)
    if not ok_parity:
        rejections.append(f"REJECT_EXECUTION_UNCERTAINTY_{parity_code}")

    # 2. Require three immediately consecutive compressed final bars, with
    # each window's own causal ATR. A fresh breakout price is not another bar.
    windows = _sh3_compression_windows(tracker, now_ms)
    if not windows:
        rejections.append("REJECT_INSUFFICIENT_FINAL_CANDLE_EVIDENCE")
        atr20 = 0.0
        kc_lower = kc_upper = ob.mid_price
    else:
        _, atr20, kc_lower, kc_upper = windows[-1]
        if not all(compressed for compressed, _, _, _ in windows):
            rejections.append("REJECT_NO_VOLATILITY_COMPRESSION")

    # 3. Orderflow and Breakout Trigger
    cvd_z = getattr(deriv, "cvd_notional_usd_zscore", 0.0)
    imb5 = ob.imbalance_5
    cur_price = ob.mid_price

    direction = None
    if cur_price > kc_upper:
        direction = "LONG"
    elif cur_price < kc_lower:
        direction = "SHORT"
    else:
        rejections.append("REJECT_SQUEEZE_NOT_FIRED")

    # 4. Orderflow confirmation (Amendment 5)
    if direction == "LONG":
        if cvd_z < 1.50 or imb5 < 0.35:
            rejections.append(f"REJECT_TOXIC_OR_WEAK_ORDERFLOW (cvd_z={cvd_z:+.2f}, imb5={imb5:+.2f})")
    elif direction == "SHORT":
        if cvd_z > -1.50 or imb5 > -0.35:
            rejections.append(f"REJECT_TOXIC_OR_WEAK_ORDERFLOW (cvd_z={cvd_z:+.2f}, imb5={imb5:+.2f})")

    # 5. Spot-Perp Divergence shield
    spot_div_fn = getattr(tracker, "compute_spot_perp_divergence_z", None)
    if callable(spot_div_fn):
        spot_div_z = spot_div_fn()
        if direction == "LONG" and spot_div_z <= -1.20:
            rejections.append(f"REJECT_SPOT_PERP_LEVERAGE_TRAP (spot_z={spot_div_z:+.2f})")
        elif direction == "SHORT" and spot_div_z >= 1.20:
            rejections.append(f"REJECT_SPOT_PERP_LEVERAGE_TRAP (spot_z={spot_div_z:+.2f})")

    # 6. Microstructure Economics (Auditor Recalibrated: 10.0 bps full Taker round-trip + dynamic ATR expansion edge)
    spread_bps = (abs(ob.best_ask - ob.best_bid) / ob.mid_price * 10000.0) if ob.mid_price > 0 else 1.5
    friction_bps = 8.0 + spread_bps + 0.5  # 8.0 bps taker RT + spread + slippage
    atr_bps = (atr20 / cur_price * 10000.0) if (cur_price > 0 and atr20 > 0) else 30.0
    expected_edge_bps = max(60.0, 2.0 * atr_bps)
    expected_net_edge_bps = expected_edge_bps - friction_bps

    decision = "ACCEPT" if not rejections else "REJECT"
    decision_reason = (
        f"Accepted: Superhuman Volatility Squeeze Expansion {direction} "
        f"(Price={cur_price:.2f}, KC=[{kc_lower:.2f}, {kc_upper:.2f}], CVD_z={cvd_z:+.2f}, NetEdge=+{expected_net_edge_bps:.1f}bps)"
        if not rejections else f"Rejected: {', '.join(rejections)}"
    )

    hypothetical_entry = (ob.best_ask if direction == "LONG" else ob.best_bid) if not rejections else ob.mid_price

    return CandidateRecord(
        candidate_id=cand_id,
        timestamp_ms=now_ms,
        symbol=deriv.symbol,
        origin="SUPERHUMAN",
        engine_version="v2.0-SH3-SHADOW",
        model_version="deepseek-r1-vol-squeeze",
        signal_version="v2.0",
        decision=decision,
        direction=direction if decision == "ACCEPT" and direction in ("LONG", "SHORT") else None,
        decision_reason=decision_reason,
        hypothetical_entry=hypothetical_entry,
        strategy_id=SH3_ID,
        strategy_version="1.0.0",
        feature_version="1.0",
        parameter_version="1.0",
        signal_score=min(100.0, max(0.0, (expected_edge_bps / 50.0) * 100.0)) if not rejections else 0.0,
        expected_edge_bps=expected_edge_bps,
        estimated_cost_bps=friction_bps,
        expected_net_edge_bps=expected_net_edge_bps,
        regime=deriv.regime,
        rejection_codes=rejections,
        conversion_rate_applied=currency_service.get_rate("MARKET"),
        research_venue="BINANCE",
        execution_venue="DELTA_INDIA",
        created_at_iso=ms_to_iso(now_ms),
    )


def evaluate_superhuman_swing(deriv: DerivativesState, ob: OrderbookSnapshot, tracker) -> CandidateRecord:
    """SH4: Superhuman Multi-Timeframe 15m EMA-Pullback — Multi-TF confirmation with OI & book integrity.

    Thesis:
    Confirms S4 Quant 15m EMA-pullback with Superhuman-layer checks:
    - OI must not be in liquidation contraction (oi_pct_1h >= -1.0%).
    - No counter-trend book trap (depth skew <= 0.35 against trade).
    - CVD confirms absorption at support/resistance (|cvd_z| >= 0.25).
    origin="SUPERHUMAN", desk="SUPERHUMAN"
    """
    from strategies.swing_momentum import (
        resample_finalized_15m, _ema, _adx, _atr_bps,
        BAR_SIZE_MINUTES, EMA_FAST_15M, EMA_SLOW_15M, ADX_PERIOD_15M, MIN_15M_BARS
    )

    now_ms = now_utc_ms()
    cand_id = f"CAND-SH4-15M-{deriv.symbol}-{now_ms}"
    rejections = []

    spread_bps = ob.spread_bps
    friction_bps = 8.0 + spread_bps + 2.0
    regime = deriv.regime
    cvd_z = deriv.cvd_notional_usd_zscore

    # 1. Data feed health & Strict Regime Matrix
    if deriv.quarantine_state != "NORMAL":
        rejections.append("REJECT_DATA_STALE")

    REJECTED_REGIMES = {"RANGE", "LOW_VOLATILITY", "FUNDING_EXTREME", "LIQUIDATION_EVENT", "DATA_DEGRADED"}
    if regime in REJECTED_REGIMES:
        rejections.append("REJECT_REGIME_UNFAVORABLE")

    # 2. Pull raw 1m lists
    closes     = list(getattr(tracker, "recent_closes",     []) or [])
    highs      = list(getattr(tracker, "recent_highs",      []) or [])
    lows       = list(getattr(tracker, "recent_lows",       []) or [])

    c_15m, h_15m, l_15m, v_15m = resample_finalized_15m(tracker, now_ms)

    if len(c_15m) < MIN_15M_BARS:
        rejections.append("REJECT_INSUFFICIENT_DATA")
        direction = None
        adx_val = None
        atr_15m_bps = None
        expected_edge_bps = 0.0
    else:
        ema_fast = _ema(c_15m, EMA_FAST_15M)
        ema_fast_prev = _ema(c_15m[:-1], EMA_FAST_15M) if len(c_15m) > EMA_FAST_15M else ema_fast
        ema_slow = _ema(c_15m, EMA_SLOW_15M)
        adx_val  = _adx(h_15m, l_15m, c_15m, ADX_PERIOD_15M)
        atr_15m_bps = _atr_bps(h_15m, l_15m, c_15m, period=8)

        current_close = closes[-1] if closes else ob.mid_price
        prev_close = closes[-2] if len(closes) >= 2 else current_close
        recent_15m_lows = lows[-30:] if len(lows) >= 30 else lows
        recent_15m_highs = highs[-30:] if len(highs) >= 30 else highs

        trend_bull = (ema_fast is not None and ema_slow is not None and ema_fast > ema_slow and regime == "TRENDING_UP")
        trend_bear = (ema_fast is not None and ema_slow is not None and ema_fast < ema_slow and regime == "TRENDING_DOWN")
        adx_ok = (adx_val is not None and adx_val >= 22.0)

        # Pullback test & bounce (Clamped within 40 bps of Fast EMA to prevent buying blow-off tops / shorting climax lows)
        MAX_PULLBACK_EXTENSION_PCT = 0.0040  # 40 bps max extension from 15m fast EMA
        pullback_tested_long = (ema_fast is not None and min(recent_15m_lows) <= ema_fast * 1.003)
        reclaiming_long = (ema_fast is not None and ema_fast * 0.9995 <= current_close <= ema_fast * (1.0 + MAX_PULLBACK_EXTENSION_PCT))
        long_setup = trend_bull and pullback_tested_long and reclaiming_long

        pullback_tested_short = (ema_fast is not None and max(recent_15m_highs) >= ema_fast * 0.997)
        rejecting_short = (ema_fast is not None and ema_fast * (1.0 - MAX_PULLBACK_EXTENSION_PCT) <= current_close <= ema_fast * 1.0005)
        short_setup = trend_bear and pullback_tested_short and rejecting_short

        # Falling-Knife / Reclaim Bounce & EMA Slope Confirmation Gate (D2 Fix)
        bounce_long_ok = (
            current_close >= prev_close
            and (ema_fast_prev is None or ema_fast >= ema_fast_prev * 0.9998)
        )
        bounce_short_ok = (
            current_close <= prev_close
            and (ema_fast_prev is None or ema_fast <= ema_fast_prev * 1.0002)
        )
        bounce_ok = bounce_long_ok if long_setup else (bounce_short_ok if short_setup else False)

        if not (long_setup or short_setup):
            rejections.append("REJECT_SIGNAL_THRESHOLD_NOT_MET")
            direction = None
        elif not bounce_ok:
            rejections.append("REJECT_FALLING_KNIFE_NO_BOUNCE")
            direction = None
        elif not adx_ok:
            rejections.append("REJECT_LOW_ADX_STRENGTH")
            direction = None
        else:
            direction = "LONG" if long_setup else "SHORT"

        # 3. Superhuman Layer — OI Contraction Trap Filter
        oi_pct_1h = getattr(deriv, "oi_change_pct_1h", 0.0)
        if direction is not None and oi_pct_1h < -1.0:
            rejections.append("REJECT_OI_CONTRACTION_UNWIND")
            direction = None

        # 3b. 15m ATR Volatility Vitality Gate (Reject low volatility chop to prevent TIME_STOP paper cuts)
        MIN_15M_ATR_BPS = 18.0
        if direction is not None and atr_15m_bps is not None and atr_15m_bps < MIN_15M_ATR_BPS:
            rejections.append("REJECT_LOW_VOLATILITY_CHOP")
            direction = None

        # 4. Book trap filter: reject if counter-trend depth skew > 0.35
        if direction == "LONG" and ob.imbalance_5 < -0.35:
            rejections.append("REJECT_COUNTER_TREND_BOOK_TRAP")
            direction = None
        elif direction == "SHORT" and ob.imbalance_5 > 0.35:
            rejections.append("REJECT_COUNTER_TREND_BOOK_TRAP")
            direction = None

        # 5. CVD direction confirmation: absorption flow (|z| >= 0.25)
        if direction == "LONG" and cvd_z < 0.25:
            rejections.append("REJECT_CVD_DIRECTION_MISMATCH")
            direction = None
        elif direction == "SHORT" and cvd_z > -0.25:
            rejections.append("REJECT_CVD_DIRECTION_MISMATCH")
            direction = None

        # 5b. Spot-Perp CVD Divergence Guard (Auditor Amendment 1: Conjunctive Gate)
        spot_perp_div = getattr(deriv, "spot_perp_divergence_z", 0.0)
        spot_z = getattr(deriv, "spot_cvd_zscore", 0.0)
        if spot_perp_div != 0.0 and direction is not None:
            if direction == "LONG" and spot_perp_div <= -1.20 and spot_z <= 0.50:
                rejections.append("REJECT_LEVERAGE_DRIVEN_PUMP")
                direction = None
            elif direction == "SHORT" and spot_perp_div >= 1.20 and spot_z >= -0.50:
                rejections.append("REJECT_SPOT_ACCUMULATION_SQUEEZE")
                direction = None

        # 6. Edge
        adx_factor = (adx_val / 20.0) if adx_val else 1.0
        expected_edge_bps = 55.0 * adx_factor if direction else 0.0

    friction_bps_total = friction_bps
    expected_net_edge_bps = expected_edge_bps - friction_bps_total

    if direction is not None and expected_net_edge_bps < 4.0:
        rejections.append("REJECT_EDGE_TOO_SMALL")
        direction = None
        expected_edge_bps = 0.0
        expected_net_edge_bps = -friction_bps_total

    decision = "ACCEPT" if not rejections else "REJECT"
    ml_shadow_note = None
    if decision == "ACCEPT":
        # Institutional ML Meta-Model Filter Gating (AFML Ch. 3 / Ch. 7) - STRICT SHADOW_LOG_ONLY MODE
        try:
            from ml.inference import observe_candidate_ml_shadow
            ml_shadow_note = observe_candidate_ml_shadow(
                candidate_id=cand_id,
                strategy_id=SH4_ID,
                symbol=deriv.symbol,
                direction=direction,
                event_timestamp_ms=now_ms,
                signal_decision=decision,
                tracker=tracker,
                cand_data={
                    "symbol": deriv.symbol,
                    "direction": direction,
                    "cvd_z": cvd_z,
                    "adx": adx_val,
                    "atr_15m_bps": atr_15m_bps,
                    "expected_edge_bps": expected_edge_bps,
                    "funding_rate": getattr(deriv, "funding_rate", 0.0),
                },
            )
        except Exception as e:
            logger.debug("Meta model filter shadow evaluation bypassed: %s", e)

    if decision == "ACCEPT":
        decision_reason = (
            f"SH4 15m {direction} swing pullback: ADX={adx_val:.1f}, ATR_15m={atr_15m_bps:.1f}bps, CVD_z={cvd_z:+.2f}, "
            f"net_edge={expected_net_edge_bps:.1f} bps, book_imb={ob.imbalance_5:+.2f}"
        )
        shadow_notes = []
        if ml_shadow_note:
            shadow_notes.append(ml_shadow_note)
        if direction == "LONG" and spot_perp_div <= -1.00 and spot_z <= 0.50:
            shadow_notes.append(f"SHADOW_TRAP_100(D={spot_perp_div:+.2f})")
        elif direction == "SHORT" and spot_perp_div >= 1.00 and spot_z >= -0.50:
            shadow_notes.append(f"SHADOW_SQUEEZE_100(D={spot_perp_div:+.2f})")
        spot_5m = getattr(deriv, "spot_perp_divergence_5m_z", 0.0)
        if spot_5m != 0.0:
            shadow_notes.append(f"D_5m={spot_5m:+.2f}")
        if shadow_notes:
            decision_reason += f" [{' '.join(shadow_notes)}]"
        hypothetical_entry = ob.best_ask if direction == "LONG" else ob.best_bid
    else:
        decision_reason = f"Rejected: {', '.join(rejections)}"
        hypothetical_entry = ob.mid_price

    return CandidateRecord(
        candidate_id=cand_id,
        timestamp_ms=now_ms,
        symbol=deriv.symbol,
        origin="SUPERHUMAN",
        engine_version="v2.0-SH4-15M",
        model_version="deepseek-r1-pullback-v2",
        signal_version="v2.0",
        decision=decision,
        direction=direction if decision == "ACCEPT" and direction in ("LONG", "SHORT") else None,
        decision_reason=decision_reason,
        hypothetical_entry=hypothetical_entry,
        strategy_id=SH4_ID,
        strategy_version="2.0.0",
        feature_version="2.0",
        parameter_version="2.0",
        signal_score=min(100.0, max(0.0, (expected_edge_bps / 50.0) * 100.0)) if decision == "ACCEPT" else 0.0,
        expected_edge_bps=expected_edge_bps,
        estimated_cost_bps=friction_bps_total,
        expected_net_edge_bps=expected_net_edge_bps,
        regime=regime,
        rejection_codes=rejections,
        conversion_rate_applied=currency_service.get_rate("MARKET"),
        research_venue="BINANCE",
        execution_venue="DELTA_INDIA",
        created_at_iso=ms_to_iso(now_ms),
    )


class SuperhumanEvaluator:
    """Continuous evaluation runner for Superhuman AI strategies."""

    def __init__(self):
        self.registry = strategy_registry
        self._bootstrap_strategies()
        self.is_running = False

    def _bootstrap_strategies(self):
        sh1 = StrategyDefinition(
            strategy_id=SH1_ID,
            strategy_name="Superhuman Macro Regime & CVD Impulse",
            version="1.0.0",
            hypothesis="Synthesizes 1m CVD flow with macro 7-state regime transitions.",
            feature_version="1.0",
            parameter_version="1.0",
            entry_rules={"regime": ["TRENDING_UP", "TRENDING_DOWN", "HIGH_VOLATILITY"], "cvd_zscore": 2.5},
            exit_rules={"tp_pct": 1.5, "sl_pct": 0.6, "max_hold_hours": 2},
            risk_profile={"max_risk_pct": 0.25, "leverage": 5},
            status=StrategyStatus.RESEARCH,
            research_commit_hash="HEAD"
        )
        sh2 = StrategyDefinition(
            strategy_id=SH2_ID,
            strategy_name="Superhuman Single-Leg Basis Convergence Discovery",
            version="1.0.0",
            hypothesis="Single-leg Delta convergence hypothesis screened on Binance-Delta marks; no paired hedge or executable arbitrage is modeled.",
            feature_version="1.0",
            parameter_version="1.0",
            entry_rules={"dislocation_bps": 10.0, "parity_status": "PARITY_VERIFIED"},
            exit_rules={"tp_pct": 0.80, "sl_pct": 0.40, "max_hold_mins": 45},
            risk_profile={"max_risk_pct": 0.25, "leverage": 5},
            status=StrategyStatus.PAPER_SHADOW,
            research_commit_hash="HEAD"
        )
        sh3 = StrategyDefinition(
            strategy_id=SH3_ID,
            strategy_name="Superhuman Volatility Compression Breakout",
            version="1.0.0",
            hypothesis="Exploits compression breakout when book imbalance spikes during low volatility.",
            feature_version="1.0",
            parameter_version="1.0",
            entry_rules={"regime": "LOW_VOLATILITY", "imbalance_5": 0.50, "micro_edge_bps": 1.5},
            exit_rules={"tp_pct": 2.0, "sl_pct": 0.70, "max_hold_mins": 90},
            risk_profile={"max_risk_pct": 0.25, "leverage": 5},
            status=StrategyStatus.PAPER_SHADOW,
            research_commit_hash="HEAD"
        )
        sh4 = StrategyDefinition(
            strategy_id=SH4_ID,
            strategy_name="Superhuman Intraday Swing Momentum",
            version="1.0.0",
            hypothesis="Multi-TF EMA/Donchian breakout with OI expansion, book integrity, and CVD direction confirmation.",
            feature_version="1.0",
            parameter_version="1.0",
            entry_rules={"ema_fast": 20, "ema_slow": 50, "donchian": 20, "adx_min": 22.0, "vol_ratio_min": 1.25, "cvd_z_min": 0.80},
            exit_rules={"tp_pct": 1.50, "sl_pct": 0.75, "max_hold_hours": 4},
            risk_profile={"max_risk_pct": 0.25, "leverage": 5},
            status=StrategyStatus.RESEARCH,
            research_commit_hash="HEAD"
        )
        self.registry.register_strategy(sh1)
        self.registry.register_strategy(sh2)
        self.registry.register_strategy(sh3)
        self.registry.register_strategy(sh4)
        logger.info("Superhuman strategies SH1, SH2, SH3, SH4 registered.")

    async def evaluate_once(self) -> List[CandidateRecord]:
        records: List[CandidateRecord] = []
        cycle = now_utc_ms() // 60000 * 60000
        for symbol in settings.SYMBOLS_FUTURES:
            upper = symbol.upper()
            sqlite_store.record_paper_evaluation_cycle(cycle, "OVERMIND", upper, "STARTED")
            if upper not in collector.orderbooks:
                sqlite_store.record_paper_evaluation_cycle(cycle, "OVERMIND", upper, "MISSING_BOOK")
                continue
            if upper not in derivatives_engine.trackers:
                sqlite_store.record_paper_evaluation_cycle(cycle, "OVERMIND", upper, "MISSING_DERIVATIVES")
                continue

            try:
                ob = collector.orderbooks[upper].get_snapshot()
            except Exception:
                sqlite_store.record_paper_evaluation_cycle(cycle, "OVERMIND", upper, "BOOK_UNAVAILABLE")
                continue

            deriv = derivatives_engine.trackers[upper].get_state()
            if not deriv:
                sqlite_store.record_paper_evaluation_cycle(cycle, "OVERMIND", upper, "MISSING_DERIVATIVES")
                continue

            tracker = derivatives_engine.trackers.get(upper)

            now_ms = now_utc_ms()
            reason = tracker.entry_feed_rejection(now_ms)
            if reason:
                logger.warning("Skipping OVERMIND cycle on %s: %s", upper, reason)
                sqlite_store.record_paper_evaluation_cycle(cycle, "OVERMIND", upper, "MISSING_DERIVATIVES")
                continue
            c1 = evaluate_superhuman_macro_regime(deriv, ob, tracker=tracker)
            # SH2 (CROSS_VENUE): Modernized & Active in Shadow Forward-Walk Discovery Mode (Auditor Amendments 1 & 5)
            # Evaluates basis convergence in the 5.0 to 12.0 bps sweet spot, logging negative proofs to SQLite ledger
            c2 = evaluate_superhuman_cross_venue(deriv, ob, tracker=tracker)

            # SH3 (VOLATILITY_EXPANSION): Modernized Squeeze Expansion in Shadow Forward-Walk Discovery Mode (FM-5)
            # Evaluates BB compressed inside KC with CVD impulse |z| >= 1.50σ and book imbalance |I_5| >= 0.35
            c3 = evaluate_superhuman_vol_expansion(deriv, ob, tracker=tracker)
            c4 = evaluate_superhuman_swing(deriv, ob, tracker)

            sym_cands = [c1, c2, c3, c4]
            sqlite_store.insert_candidates_batch(sym_cands)
            sqlite_store.record_paper_evaluation_cycle(cycle, "OVERMIND", upper, "EVALUATED")
            for cand in sym_cands:
                records.append(cand)
                if cand.decision == "ACCEPT":
                    try:
                        from paper.dispatcher import paper_dispatcher
                        await paper_dispatcher.dispatch_candidate(cand, collector.orderbooks)
                    except Exception as e:
                        logger.error("Error dispatching Superhuman candidate %s: %s", cand.candidate_id, e)

        return records

    async def run_loop(self):
        self.is_running = True
        logger.info("Starting SuperhumanEvaluator 60s background loop.")
        while self.is_running:
            try:
                records = await self.evaluate_once()
                accepted = [r for r in records if r.decision == "ACCEPT"]
                if accepted:
                    logger.info("Superhuman cycle: %d evaluated, %d ACCEPTED!", len(records), len(accepted))
                else:
                    logger.debug("Superhuman cycle: %d evaluated, 0 accepted (negative proofs recorded).", len(records))
            except Exception as e:
                logger.error("Error in SuperhumanEvaluator loop: %s", e, exc_info=True)
            await asyncio.sleep(60.0)


superhuman_evaluator = SuperhumanEvaluator()
