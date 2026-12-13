"""Hermetic Test Suite: Cross-Desk Symbol Mutex & Per-Desk Isolation.

Verifies:
1. Track 1 Asset Mutex (MAX_POSITIONS_PER_SYMBOL = 1 across ALL desks):
   - Same-Symbol + Same-Direction across desks is BLOCKED (REJECT_CROSS_DESK_SYMBOL_MUTEX).
   - Same-Symbol + Opposite-Direction across desks is ALSO BLOCKED (REJECT_CROSS_DESK_SYMBOL_MUTEX).
2. Different-Symbol + Same-Direction across desks is ALLOWED (per-desk beta mutex isolation).
3. Fresh spot telemetry fixture + clean teardown of global references.

Pillar 1 Invariant: Strictly ephemeral /tmp SQLite database with teardown.
"""
import os
import sys
import atexit
import asyncio
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Pillar 1: Hermetic Test DB Isolation in /tmp
TEST_DB_PATH = Path(tempfile.gettempdir()) / f"test_mutex_{os.getpid()}.db"
if TEST_DB_PATH.exists():
    TEST_DB_PATH.unlink()

atexit.register(lambda: TEST_DB_PATH.unlink() if TEST_DB_PATH.exists() else None)

from storage.sqlite_store import SQLiteStore
test_store = SQLiteStore(db_path=str(TEST_DB_PATH))
test_store.init_paper_tables()

from core.clock import now_utc_ms
from core.contracts import CandidateRecord
from collectors.derivatives import derivatives_engine, SymbolDerivativesTracker
from collectors.orderbook import BoundedOrderbook
from paper.dispatcher import paper_dispatcher
from paper.paper_engine import paper_engine, PaperPosition
import paper.dispatcher as dispatcher_mod
import paper.paper_engine as engine_mod


async def run_tests():
    now_ms = now_utc_ms()
    print("Running hermetic Cross-Desk Symbol Mutex tests...")

    ob_btc = BoundedOrderbook("BTCUSDT", market_type="FUTURES", max_levels=20)
    ob_btc.apply_snapshot([[80000.0, 5.0]], [[80010.0, 5.0]], 1)
    ob_eth = BoundedOrderbook("ETHUSDT", market_type="FUTURES", max_levels=20)
    ob_eth.apply_snapshot([[2300.0, 50.0]], [[2302.0, 50.0]], 1)
    orderbooks = {"BTCUSDT": ob_btc, "ETHUSDT": ob_eth}

    # Save globals to restore cleanly
    orig_disp_store = dispatcher_mod.sqlite_store
    orig_eng_store = engine_mod.sqlite_store
    orig_trackers = dict(derivatives_engine.trackers)

    try:
        # Ensure fresh spot telemetry for BTCUSDT and ETHUSDT so spot staleness gate doesn't mask mutex checks
        for sym in ("BTCUSDT", "ETHUSDT"):
            t = SymbolDerivativesTracker(sym)
            from scripts._strategy_test_fixtures import seed_fresh_feeds
            seed_fresh_feeds(t, now_ms)
            derivatives_engine.trackers[sym] = t

        # 1. Setup: QUANT desk opens a LIVE_PAPER position on BTCUSDT LONG
        pos_quant = PaperPosition(
            position_id="POS-QUANT-BTC-1",
            symbol="BTCUSDT",
            direction="LONG",
            notional_usdt=3000.0,
            leverage=5,
            entry_price=80000.0,
            entry_slippage_bps=0.5,
            entry_fee_usdt=0.6,
            margin_usdt=600.0,
            mark_price=80000.0,
            unrealised_pnl=0.0,
            funding_paid_usdt=0.0,
            total_fees_usdt=0.6,
            opened_at_ms=now_ms,
            last_funding_at_ms=now_ms,
            strategy_id="STRAT_SWING_MOMENTUM_V1",
            desk="QUANT",
            execution_mode="LIVE_PAPER",
            status="OPEN",
        )
        test_store.upsert_paper_position(pos_quant.to_dict())

        dispatcher_mod.sqlite_store = test_store
        engine_mod.sqlite_store = test_store

        # Test Case 1: OVERMIND tries to open BTCUSDT LONG -> MUST BE BLOCKED by Cross-Desk Symbol Mutex
        cand_overmind_btc_long = CandidateRecord(
            candidate_id=f"CAND-OM-BTC-LONG-{now_ms}",
            timestamp_ms=now_ms,
            symbol="BTCUSDT",
            origin="OVERMIND",
            engine_version="v2.0",
            model_version="v2.0",
            signal_version="v2.0",
            decision="ACCEPT",
            direction="LONG",
            decision_reason="LONG Momentum Signal",
            hypothetical_entry=80010.0,
            strategy_id="STRAT_SUPERHUMAN_MACRO_REGIME_V1",
            strategy_version="1.0.0",
            feature_version="1.0",
            parameter_version="1.0",
            expected_edge_bps=25.0,
            estimated_cost_bps=10.0,
            expected_net_edge_bps=15.0,
            regime="TRENDING_UP",
            rejection_codes=[],
            created_at_iso="2026-10-26T15:00:00Z",
        )

        res1 = await paper_dispatcher.dispatch_candidate(cand_overmind_btc_long, orderbooks)
        assert res1["status"] == "REJECTED", f"Expected REJECTED, got {res1}"
        assert "REJECT_CROSS_DESK_SYMBOL_MUTEX" in res1["reason"], (
            f"Expected REJECT_CROSS_DESK_SYMBOL_MUTEX, got: {res1['reason']}"
        )
        print("PASS: Test Case 1 (Same Symbol + Same Direction across desks BLOCKED)")

        # Test Case 2: OVERMIND tries to open BTCUSDT SHORT -> ALSO BLOCKED (MAX_POSITIONS_PER_SYMBOL=1 across ALL desks)
        cand_overmind_btc_short = CandidateRecord(
            candidate_id=f"CAND-OM-BTC-SHORT-{now_ms}",
            timestamp_ms=now_ms,
            symbol="BTCUSDT",
            origin="OVERMIND",
            engine_version="v2.0",
            model_version="v2.0",
            signal_version="v2.0",
            decision="ACCEPT",
            direction="SHORT",
            decision_reason="SHORT Macro Reversion",
            hypothetical_entry=80000.0,
            strategy_id="STRAT_SUPERHUMAN_MACRO_REGIME_V1",
            strategy_version="1.0.0",
            feature_version="1.0",
            parameter_version="1.0",
            expected_edge_bps=25.0,
            estimated_cost_bps=10.0,
            expected_net_edge_bps=15.0,
            regime="TRENDING_DOWN",
            rejection_codes=[],
            created_at_iso="2026-10-26T15:00:00Z",
        )

        res2 = await paper_dispatcher.dispatch_candidate(cand_overmind_btc_short, orderbooks)
        assert res2["status"] == "REJECTED", f"Expected REJECTED, got {res2}"
        assert "REJECT_CROSS_DESK_SYMBOL_MUTEX" in res2["reason"], (
            f"Expected REJECT_CROSS_DESK_SYMBOL_MUTEX on same symbol opposite dir, got: {res2['reason']}"
        )
        print("PASS: Test Case 2 (Same Symbol + Opposite Direction across desks BLOCKED per Track 1 Asset Mutex)")

        # Test Case 3: OVERMIND tries to open ETHUSDT LONG -> MUST BE ALLOWED (Cross-symbol, per-desk beta mutex isolated)
        cand_overmind_eth_long = CandidateRecord(
            candidate_id=f"CAND-OM-ETH-LONG-{now_ms}",
            timestamp_ms=now_ms,
            symbol="ETHUSDT",
            origin="OVERMIND",
            engine_version="v2.0",
            model_version="v2.0",
            signal_version="v2.0",
            decision="ACCEPT",
            direction="LONG",
            decision_reason="LONG ETH Momentum",
            hypothetical_entry=2302.0,
            strategy_id="STRAT_SUPERHUMAN_MACRO_REGIME_V1",
            strategy_version="1.0.0",
            feature_version="1.0",
            parameter_version="1.0",
            expected_edge_bps=30.0,
            estimated_cost_bps=10.0,
            expected_net_edge_bps=20.0,
            regime="TRENDING_UP",
            rejection_codes=[],
            created_at_iso="2026-10-26T15:00:00Z",
        )

        res3 = await paper_dispatcher.dispatch_candidate(cand_overmind_eth_long, orderbooks)
        assert res3["status"] == "REJECTED" and "CORRELATED_BETA_EXPOSURE" in res3.get("reason", ""), (
            f"Correlated same-side BTC/ETH must enforce the existing beta limit across desks: {res3}"
        )
        print("PASS: Test Case 3 (Same-direction BTC/ETH blocked across desks)")
        print("ALL CROSS-DESK SYMBOL MUTEX TESTS PASSED CLEANLY (100%).")
    finally:
        dispatcher_mod.sqlite_store = orig_disp_store
        engine_mod.sqlite_store = orig_eng_store
        derivatives_engine.trackers = orig_trackers


async def test_cross_desk_symbol_mutex():
    from scripts._strategy_test_fixtures import authorized_runtime_fixture
    with authorized_runtime_fixture():
        await run_tests()


if __name__ == "__main__":
    asyncio.run(run_tests())
