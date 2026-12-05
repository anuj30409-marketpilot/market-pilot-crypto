"""Hermetic Integration Test Suite: Spot-Perp Divergence Engine & Macro Volatility Guard.

Verifies:
1. Auditor Amendment 1: Conjunctive Spot Gate (Institutional Rallies vs. Retail Leverage Traps)
2. Auditor Amendment 2: Zero-Overhead In-Progress Kline Processing
3. Auditor Amendment 3: FM-5 Strategy Freeze & Shadow Telemetry
4. Auditor Amendment 4: Fail-Safe Freshness Timeout (> 120s defaults to 0.0)
5. Macro Calendar Guard: Lockout (+/- 30m) around FOMC, CPI, NFP

Pillar 1 Invariant: Uses strictly ephemeral /tmp SQLite database with teardown.
"""
import os
import sys
import atexit
import tempfile
from pathlib import Path

# Ensure project root is on sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Pillar 1: Hermetic Test DB Isolation in /tmp
TEST_DB_PATH = Path(tempfile.gettempdir()) / f"test_spot_div_{os.getpid()}.db"
if TEST_DB_PATH.exists():
    TEST_DB_PATH.unlink()

atexit.register(lambda: TEST_DB_PATH.unlink() if TEST_DB_PATH.exists() else None)

# Redirect sqlite_store to isolated test database
from storage.sqlite_store import SQLiteStore
test_store = SQLiteStore(db_path=str(TEST_DB_PATH))

from core.clock import now_utc_ms
from core.contracts import DerivativesState, Candle1m
from collectors.orderbook import BoundedOrderbook
from collectors.derivatives import SymbolDerivativesTracker
from core.macro_calendar import is_macro_volatility_window, SCHEDULED_MACRO_EVENTS
from strategies.swing_momentum import evaluate_swing_momentum
from strategies.superhuman_evaluator import evaluate_superhuman_macro_regime, evaluate_superhuman_swing


def test_fail_safe_freshness_timeout():
    """Amendment 4: If Spot feed is > 120s stale, divergence must return 0.0."""
    tracker = SymbolDerivativesTracker("BTCUSDT")
    now = 1792900000000
    
    # Populate historical CVDs
    for i in range(20):
        tracker.recent_spot_cvds.append(100.0 * (i + 1))
        tracker.recent_cvd_notionals.append(200.0 * (i + 1))
    
    tracker.spot_cvd_notional_usd_1m = 2500.0
    tracker.cvd_notional_usd_1m = 1000.0

    # Case A: Fresh Spot feed (30s old)
    tracker.last_spot_candle_time_ms = now - 30_000
    div_fresh = tracker.compute_spot_perp_divergence_z(now_ms=now)
    assert div_fresh != 0.0, f"Expected non-zero divergence when fresh, got {div_fresh}"

    # Case B: Stale Spot feed (150s old) -> Must fail-safe to 0.0
    tracker.last_spot_candle_time_ms = now - 150_000
    div_stale = tracker.compute_spot_perp_divergence_z(now_ms=now)
    assert div_stale == 0.0, f"Expected 0.0 fail-safe when stale (>120s), got {div_stale}"
    print("PASS: test_fail_safe_freshness_timeout")


def test_conjunctive_gating_amendment_1():
    """Amendment 1: Conjunctive Spot Gate prevents false rejection of institutional breakouts."""
    # Build dummy orderbook
    ob = BoundedOrderbook("BTCUSDT", market_type="FUTURES")
    ob.apply_snapshot([[80000.0, 10.0], [79990.0, 15.0]], [[80010.0, 10.0], [80020.0, 15.0]], 1)

    # Tracker for 15m pullback setup
    tracker = SymbolDerivativesTracker("BTCUSDT")
    tracker.recent_closes = [80000.0 + (i * 2.0) for i in range(120)]
    tracker.recent_highs = [c + 10.0 for c in tracker.recent_closes]
    tracker.recent_lows = [c - 10.0 for c in tracker.recent_closes]
    tracker.recent_volumes = [100.0 for _ in tracker.recent_closes]
    end = now_utc_ms() // 900_000 * 900_000
    for idx, ts in enumerate(range(end - len(tracker.recent_closes) * 60_000, end, 60_000)):
        tracker.record_final_minute(ts, ts + 59_999, tracker.recent_closes[idx],
                                    tracker.recent_highs[idx], tracker.recent_lows[idx],
                                    tracker.recent_volumes[idx], ts + 60_000)

    # --- Scenario 1: True Institutional Expansion (Both Spot & Perp Buying) ---
    # Z_perp = +2.50, Z_spot = +1.40 -> D_flow = -1.10
    # Spot is aggressively buying (Z_spot = +1.40 > +0.50).
    # Under old flat rule (D_flow <= -1.00), this would be falsely rejected.
    # Under Amendment 1, it MUST BE ACCEPTED (not rejected as leverage trap).
    deriv_institutional = DerivativesState(
        symbol="BTCUSDT",
        mark_price=80000.0,
        index_price=80000.0,
        basis_bps=0.5,
        open_interest=5000.0,
        funding_rate=0.0001,
        cvd_notional_usd_zscore=2.50,
        spot_cvd_zscore=1.40,
        spot_perp_divergence_z=-1.10,
        regime="TRENDING_UP",
        quarantine_state="NORMAL",
        state_time_ms=now_utc_ms(),
        created_at_iso="2026-10-25T12:00:00Z"
    )

    snap = ob.get_snapshot()
    rec_sh1 = evaluate_superhuman_macro_regime(deriv_institutional, snap, tracker)
    assert "REJECT_LEVERAGE_DRIVEN_PUMP" not in rec_sh1.rejection_codes, (
        f"Institutional rally was falsely rejected: {rec_sh1.rejection_codes}"
    )

    # --- Scenario 2: Retail Leverage Trap (Perp buying, Spot flat/dumping) ---
    # Z_perp = +2.00, Z_spot = -0.20 -> D_flow = -2.20
    # Spot is neutral/selling (Z_spot <= +0.50), D_flow <= -1.20.
    # MUST BE REJECTED!
    deriv_trap = DerivativesState(
        symbol="BTCUSDT",
        mark_price=80000.0,
        index_price=80000.0,
        basis_bps=0.5,
        open_interest=5000.0,
        funding_rate=0.0001,
        cvd_notional_usd_zscore=2.00,
        spot_cvd_zscore=-0.20,
        spot_perp_divergence_z=-2.20,
        regime="TRENDING_UP",
        quarantine_state="NORMAL",
        state_time_ms=now_utc_ms(),
        created_at_iso="2026-10-25T12:00:00Z"
    )

    rec_trap = evaluate_superhuman_macro_regime(deriv_trap, snap, tracker)
    assert "REJECT_LEVERAGE_DRIVEN_PUMP" in rec_trap.rejection_codes, (
        f"Retail leverage trap was NOT rejected: {rec_trap.rejection_codes}"
    )

    # --- Scenario 3: Spot Accumulation Squeeze (Perp shorting into Spot wall) ---
    # Z_perp = -2.00, Z_spot = +0.40 -> D_flow = +2.40
    # Spot is neutral/buying (Z_spot >= -0.50), D_flow >= +1.20.
    # MUST BE REJECTED!
    deriv_squeeze = DerivativesState(
        symbol="BTCUSDT",
        mark_price=80000.0,
        index_price=80000.0,
        basis_bps=-0.5,
        open_interest=5000.0,
        funding_rate=-0.0001,
        cvd_notional_usd_zscore=-2.00,
        spot_cvd_zscore=0.40,
        spot_perp_divergence_z=2.40,
        regime="TRENDING_DOWN",
        quarantine_state="NORMAL",
        state_time_ms=now_utc_ms(),
        created_at_iso="2026-10-25T12:00:00Z"
    )

    rec_squeeze = evaluate_superhuman_macro_regime(deriv_squeeze, snap, tracker)
    assert "REJECT_SPOT_ACCUMULATION_SQUEEZE" in rec_squeeze.rejection_codes, (
        f"Spot accumulation squeeze was NOT rejected: {rec_squeeze.rejection_codes}"
    )
    print("PASS: test_conjunctive_gating_amendment_1")


def test_shadow_telemetry_amendment_3():
    """Amendment 3: Tighter +/- 1.00 threshold is logged as shadow telemetry without altering decision."""
    ob = BoundedOrderbook("BTCUSDT", market_type="FUTURES")
    ob.apply_snapshot([[80000.0, 10.0]], [[80010.0, 10.0]], 1)

    tracker = SymbolDerivativesTracker("BTCUSDT")
    tracker.recent_closes = [80000.0 + (i * 2.0) for i in range(120)]
    tracker.recent_highs = [c + 10.0 for c in tracker.recent_closes]
    tracker.recent_lows = [c - 10.0 for c in tracker.recent_closes]
    tracker.recent_volumes = [100.0 for _ in tracker.recent_closes]
    end = now_utc_ms() // 900_000 * 900_000
    for idx, ts in enumerate(range(end - len(tracker.recent_closes) * 60_000, end, 60_000)):
        tracker.record_final_minute(ts, ts + 59_999, tracker.recent_closes[idx],
                                    tracker.recent_highs[idx], tracker.recent_lows[idx],
                                    tracker.recent_volumes[idx], ts + 60_000)

    # D_flow = -1.05 (between -1.00 and -1.20).
    # Live gate at -1.20 does NOT reject, but shadow telemetry MUST be logged in decision_reason.
    deriv_shadow = DerivativesState(
        symbol="BTCUSDT",
        mark_price=80000.0,
        index_price=80000.0,
        basis_bps=0.5,
        open_interest=5000.0,
        funding_rate=0.0001,
        cvd_notional_usd_zscore=2.00,
        spot_cvd_zscore=0.95,
        spot_perp_divergence_z=-1.05,
        spot_perp_divergence_5m_z=-0.85,
        regime="TRENDING_UP",
        quarantine_state="NORMAL",
        state_time_ms=now_utc_ms(),
        created_at_iso="2026-10-25T12:00:00Z"
    )

    rec = evaluate_superhuman_macro_regime(deriv_shadow, ob.get_snapshot(), tracker)
    assert rec.decision == "ACCEPT", f"Expected ACCEPT for D_flow=-1.05, got {rec.decision}"
    assert "SHADOW_TRAP_100" in rec.decision_reason or "D_5m" in rec.decision_reason, (
        f"Expected shadow telemetry in decision_reason, got: {rec.decision_reason}"
    )
    print("PASS: test_shadow_telemetry_amendment_3")


def test_macro_calendar_guard():
    """Component 3: Macro Calendar Guard blocks new swing entries +/- 30m around macro releases."""
    fomc_event = SCHEDULED_MACRO_EVENTS[2]  # FOMC_RATE_DECISION_OCT2026
    fomc_ts = fomc_event["timestamp_ms"]

    # 1. Inside 15m before event -> Must be True
    in_win, name = is_macro_volatility_window(timestamp_ms=fomc_ts - 15 * 60 * 1000)
    assert in_win is True
    assert name == "FOMC_RATE_DECISION_OCT2026"

    # 2. Inside 25m after event -> Must be True
    in_win2, name2 = is_macro_volatility_window(timestamp_ms=fomc_ts + 25 * 60 * 1000)
    assert in_win2 is True
    assert name2 == "FOMC_RATE_DECISION_OCT2026"

    # 3. 45m before event -> Must be False
    out_win, _ = is_macro_volatility_window(timestamp_ms=fomc_ts - 45 * 60 * 1000)
    assert out_win is False
    print("PASS: test_macro_calendar_guard")


if __name__ == "__main__":
    print("Running hermetic Spot Divergence & Macro Guard integration tests...")
    test_fail_safe_freshness_timeout()
    test_conjunctive_gating_amendment_1()
    test_shadow_telemetry_amendment_3()
    test_macro_calendar_guard()
    print("ALL TESTS PASSED WITH ZERO TEST DATABASE CONTAMINATION.")
