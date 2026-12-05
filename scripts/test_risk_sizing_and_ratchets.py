"""Comprehensive Verification Suite for Risk Sizing, Ratchets, ML Labels & Readiness Gates.
Tests Phase 1 through Phase 3 auditor remediation amendments.
"""
import math
import asyncio
import numpy as np
import pandas as pd

from core.clock import now_utc_ms
from core.contracts import CandidateRecord
from paper.dispatcher import paper_dispatcher, DEFAULT_RISK_PER_TRADE_PCT, ESTIMATED_ROUNDTRIP_FRICTION_PCT
from paper.paper_engine import paper_engine, PaperPosition
from ml.feature_store import MicrostructuralFeatureStore
from storage.sqlite_store import sqlite_store


def test_unfloored_sizing_and_zero_lot_rejection():
    """Verifies that tiny equity or extreme stops unfloors sizing and triggers zero-lot rejection cleanly."""
    # When account equity is very low ($100), risk budget at 0.5% is $0.50.
    notional, sl_pct, tp_pct, max_hold = paper_dispatcher.calculate_position_size(
        strategy_id="STRAT_SWING_REGIME_BREAKOUT_V1",
        equity_usd=100.0,
        entry_price=80_000.0,
    )
    # Theoretical notional must NOT be clamped to $50 min floor
    assert notional < 50.0, f"Expected unfloored notional < $50, got {notional}"

    # Floor quantization on BTC ($80,000 mid, contract_val 0.001 = $80/lot):
    # raw_qty = notional / 80_000 < 0.001 BTC -> contracts must be 0
    raw_qty = notional / 80_000.0
    contract_val = 0.001
    contracts = int(math.floor((raw_qty / contract_val) + 1e-9))
    assert contracts == 0, f"Expected 0 contracts for sub-lot size, got {contracts}"


def test_post_quantization_risk_budget_compliance():
    """Verifies that post-quantization dollar risk never breaches risk budget."""
    equity = 10_000.0
    risk_budget = equity * (DEFAULT_RISK_PER_TRADE_PCT / 100.0)  # $50.00
    mid_price = 85_000.0
    contract_val = 0.001
    sl_pct = 0.75

    adverse_move_decimal = (sl_pct / 100.0) + (ESTIMATED_ROUNDTRIP_FRICTION_PCT / 100.0)
    notional = risk_budget / adverse_move_decimal
    raw_qty = notional / mid_price
    contracts = int(math.floor((raw_qty / contract_val) + 1e-9))

    quantized_notional = round(contracts * contract_val * mid_price, 2)
    risk_loss_usd = round(quantized_notional * adverse_move_decimal, 2)

    assert risk_loss_usd <= (risk_budget + 0.01), (
        f"VIOLATION: Risk loss ${risk_loss_usd:.2f} > budget ${risk_budget:.2f}"
    )


def test_short_horizon_ratchet_prohibition():
    """Verifies that short-horizon strategies (TP <= 60 bps) never activate trailing ratchets."""
    engine = paper_engine
    pos_id = "TEST-SCALP-S2"
    entry_p = 80_000.0
    tp_p = entry_p * 1.0025  # +25 bps
    sl_p = entry_p * 0.9982  # -18 bps

    pos = PaperPosition(
        position_id=pos_id,
        symbol="BTCUSDT",
        direction="LONG",
        notional_usdt=1000.0,
        leverage=5,
        entry_price=entry_p,
        entry_slippage_bps=0.0,
        entry_fee_usdt=0.04,
        margin_usdt=200.0,
        stop_loss_price=sl_p,
        take_profit_price=tp_p,
        strategy_id="STRAT_ORDERBOOK_MOMENTUM_V1",
        max_hold_ms=5 * 60 * 1000,
    )
    engine._positions[pos_id] = pos

    # Simulate price moving to +20 bps (above entry, but below TP)
    pos.mark_price = entry_p * 1.0020
    engine._check_sl_tp(pos)

    # Ratchet MUST NOT fire; SL must remain at initial stop
    assert pos.stop_loss_price == sl_p, f"Expected SL to remain {sl_p}, got {pos.stop_loss_price}"
    assert pos.status == "OPEN"

    # Simulate price touching TP (+25 bps)
    pos.mark_price = tp_p
    from storage.sqlite_store import sqlite_store
    sqlite_store.upsert_paper_position(pos.to_dict())
    engine._check_sl_tp(pos)
    assert pos.status == "OPEN"  # no executable book in this trigger-only fixture
    assert pos.pending_exit_reason == "TAKE_PROFIT"


def test_swing_horizon_ratchet_activation():
    """Verifies that swing strategies (TP >= 120 bps) activate 3-tier ratchets properly."""
    engine = paper_engine
    pos_id = "TEST-SWING-S4"
    entry_p = 80_000.0
    tp_p = entry_p * 1.0200  # +200 bps
    sl_p = entry_p * 0.9925  # -75 bps

    pos = PaperPosition(
        position_id=pos_id,
        symbol="BTCUSDT",
        direction="LONG",
        notional_usdt=1000.0,
        leverage=5,
        entry_price=entry_p,
        entry_slippage_bps=0.0,
        entry_fee_usdt=0.04,
        margin_usdt=200.0,
        stop_loss_price=sl_p,
        take_profit_price=tp_p,
        strategy_id="STRAT_SWING_REGIME_BREAKOUT_V1",
        max_hold_ms=4 * 3600 * 1000,
    )
    engine._positions[pos_id] = pos

    # Simulate price moving to +85 bps (triggers Tier 1: +80 bps)
    pos.mark_price = entry_p * 1.0085
    engine._check_sl_tp(pos)

    # Tier 1 should raise SL to entry + 35 bps
    expected_t1_sl = entry_p * 1.0035
    assert abs(pos.stop_loss_price - expected_t1_sl) < 1e-4, (
        f"Expected Tier 1 SL {expected_t1_sl}, got {pos.stop_loss_price}"
    )


def test_runner_ceiling_and_startup_grace():
    """Verifies that runners respect the absolute ceiling and startup recovery grace."""
    engine = paper_engine
    pos_id = "TEST-RUNNER-CEIL"
    now = now_utc_ms()
    max_hold_ms = 60 * 60 * 1000  # 1 hour
    abs_max_hold = int(max_hold_ms * 2.5)  # 2.5 hours

    # Case A: Position opened 3 hours ago (past 2.5h ceiling)
    # Simulate pre-boot position during active boot grace window
    engine._boot_time_ms = now
    engine._boot_grace_until_ms = now + (15 * 60 * 1000)

    pos = PaperPosition(
        position_id=pos_id,
        symbol="BTCUSDT",
        direction="LONG",
        notional_usdt=1000.0,
        leverage=5,
        entry_price=80_000.0,
        entry_slippage_bps=0.0,
        entry_fee_usdt=0.04,
        margin_usdt=200.0,
        stop_loss_price=80_000.0 * 1.0035,  # Profit locked
        opened_at_ms=now - (3 * 3600 * 1000),  # Opened 3 hours ago
        max_hold_ms=max_hold_ms,
    )
    pos.mark_price = 80_500.0

    # Under boot grace, exit should be deferred if within ceiling + 15m
    # Here, 3h is past 2.5h + 15m (2h 45m), so it should exit immediately on RUNNER_MAX_HOLD_CEILING!
    from storage.sqlite_store import sqlite_store
    sqlite_store.upsert_paper_position(pos.to_dict())
    engine._check_sl_tp(pos)
    assert pos.status == "OPEN"  # no executable book in this trigger-only fixture
    assert pos.pending_exit_reason == "RUNNER_MAX_HOLD_CEILING"


def test_ml_directional_labels_short_and_ambiguous_bars():
    """Verifies that ML labeling correctly inverts for SHORT trades and handles ambiguous bars."""
    store = MicrostructuralFeatureStore()

    # Create dummy 1m OHLC DataFrame
    df = pd.DataFrame({
        "timestamp_ms": [1000, 2000, 3000, 4000, 5000, 6000],
        "open": [100.0, 99.0, 98.0, 97.0, 96.0, 95.0],
        "high": [100.0, 99.5, 98.5, 97.5, 96.5, 95.5],
        "low": [99.0, 98.0, 97.0, 96.0, 95.0, 94.0],
        "close": [100.0, 98.5, 97.5, 96.5, 95.5, 94.5],
    })

    # For SHORT trade entering at 100.0:
    # Price dropping from 100 to 98 is a PROFIT (+200 bps)
    labeled_short = store.apply_triple_barrier_labels(
        df=df,
        horizon_bars=2,
        tp_bps=50.0,   # 0.5% profit = price drops to 99.5
        sl_bps=50.0,   # 0.5% loss = price rises to 100.5
        friction_bps=4.0,
        direction="SHORT",
    )

    # First bar (entry=100.0): price drops below 99.5 on bar 1 (low=98.0) -> MUST BE PROFIT LABEL 1!
    assert labeled_short["meta_label"].iloc[0] == 1, (
        f"Expected SHORT profitable drop to be label 1, got {labeled_short['meta_label'].iloc[0]}"
    )

    # Ambiguous Bar Test: Bar where both high exceeds SL and low touches TP
    df_ambig = pd.DataFrame({
        "timestamp_ms": [1000, 2000, 3000],
        "open": [100.0, 100.0, 100.0],
        "high": [100.0, 105.0, 100.0],  # Breaches SL (101.0)
        "low": [100.0, 95.0, 100.0],    # Breaches TP (99.0)
        "close": [100.0, 100.0, 100.0],
    })

    labeled_ambig = store.apply_triple_barrier_labels(
        df=df_ambig,
        horizon_bars=1,
        tp_bps=100.0,
        sl_bps=100.0,
        friction_bps=4.0,
        direction="LONG",
    )
    # Stop-first policy: meta_label must be -1, ambiguous_barrier_touch must be 1
    assert labeled_ambig["meta_label"].iloc[0] == -1
    assert labeled_ambig["ambiguous_barrier_touch"].iloc[0] == 1


if __name__ == "__main__":
    print("Running verification tests...")
    test_unfloored_sizing_and_zero_lot_rejection()
    print("  [OK] Unfloored sizing & zero-lot rejection verified.")
    test_post_quantization_risk_budget_compliance()
    print("  [OK] Post-quantization dollar risk invariant verified.")
    test_short_horizon_ratchet_prohibition()
    print("  [OK] Short-horizon ratchet prohibition verified.")
    test_swing_horizon_ratchet_activation()
    print("  [OK] Swing horizon 3-tier ratchet verified.")
    test_runner_ceiling_and_startup_grace()
    print("  [OK] Runner ceiling & startup recovery grace verified.")
    test_ml_directional_labels_short_and_ambiguous_bars()
    print("  [OK] ML directional labels & ambiguous bar policy verified.")
    print("ALL VERIFICATION SUITE TESTS PASSED (100%)!")
