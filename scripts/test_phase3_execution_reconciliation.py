"""Unit tests for Phase 3: Live Execution Engine & Reconciliation Hardening.

Verifies:
1. P0-1: Order recovery engine retry backoff resilience without premature early-abort on replication lag.
2. P0-3: Reconciliation canonical symbol mapping (BTCUSD <-> BTCUSDT) eliminating false alarms.
3. P0-3: Reconciliation multi-position aggregation supporting twin positions across desks without clobbering.
4. P0-2: Live position hydration into lifecycle supervisor.
"""
import asyncio
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from execution.recovery import OrderRecoveryEngine, OrderRecoveryState, UnknownOrderRecord
from reconciliation.engine import ReconciliationEngine, canonical_symbol
from paper.paper_engine import PaperEngine, DEFAULT_LEVERAGE


def test_canonical_symbol_aliasing():
    assert canonical_symbol("BTCUSD") == "BTCUSDT"
    assert canonical_symbol("BTC-USDT") == "BTCUSDT"
    assert canonical_symbol("BTC_USDT") == "BTCUSDT"
    assert canonical_symbol("BTCUSDT") == "BTCUSDT"
    assert canonical_symbol("ETHUSD") == "ETHUSDT"
    assert canonical_symbol("ETH-USDT") == "ETHUSDT"
    assert canonical_symbol("ETHUSDT") == "ETHUSDT"


def test_reconciliation_symbol_aliasing_and_twin_aggregation():
    engine = ReconciliationEngine(size_tolerance_pct=0.01)

    # Internal ledger has 2 open positions on BTC:
    # 1. Quant desk: 0.047 BTC ($3760 notional)
    # 2. Overmind desk: 0.053 BTC ($4240 notional)
    # Total internal = 0.100 BTC
    internal_positions = [
        {
            "symbol": "BTCUSDT",
            "direction": "LONG",
            "qty_base": 0.047,
            "notional_usdt": 3760.0,
            "status": "OPEN",
            "desk": "QUANT",
        },
        {
            "symbol": "BTCUSDT",
            "direction": "LONG",
            "qty_base": 0.053,
            "notional_usdt": 4240.0,
            "status": "OPEN",
            "desk": "OVERMIND",
        },
    ]

    # Delta Exchange India reports single aggregated position for the account under "BTCUSD":
    exchange_positions = [
        {
            "symbol": "BTCUSD",  # Note Delta India symbol alias!
            "direction": "LONG",
            "qty_base": 0.100,  # Exact sum of 0.047 + 0.053
            "notional_usdt": 8000.0,
        }
    ]

    discrepancies = engine.reconcile_positions(internal_positions, exchange_positions)
    assert len(discrepancies) == 0, f"Expected 0 discrepancies with canonical mapping and twin aggregation, got: {discrepancies}"
    assert engine.critical_discrepancies == 0


def test_recovery_retry_machine_replication_lag():
    engine = OrderRecoveryEngine()
    client_order_id = "TEST_CID_REPL_LAG_001"
    rec = UnknownOrderRecord(
        client_order_id=client_order_id,
        symbol="BTCUSDT",
        side="LONG",
        quantity=0.05,
        price=80000.0,
        strategy_id="STRAT_SWING_MOMENTUM_V1",
        attempted_at_ms=1700000000000,
        execution_mode="LIVE_EXCHANGE",
    )
    engine.pending_orders[client_order_id] = rec

    query_attempts = 0

    async def _query_fn(cid):
        nonlocal query_attempts
        query_attempts += 1
        # Attempt 1 returns None (simulating exchange read-replica replication lag)
        if query_attempts == 1:
            return None
        # Attempt 2 returns filled order!
        return {
            "status": "FILLED",
            "order_id": "EXCH_ORD_12345",
            "avg_fill_price": 80005.0,
        }

    # Run recovery with short backoffs
    state = asyncio.run(engine.recover_order(
        client_order_id=client_order_id,
        exchange_query_fn=_query_fn,
        backoffs=[0.01, 0.01, 0.01],
    ))

    assert state == OrderRecoveryState.RESOLVED_FILLED, f"Expected RESOLVED_FILLED, got {state}"
    assert query_attempts == 2, f"Should have retried after attempt 1 None, query_attempts={query_attempts}"
    assert rec.fill_price == 80005.0


def test_recovery_retry_machine_not_placed():
    engine = OrderRecoveryEngine()
    client_order_id = "TEST_CID_NOT_PLACED_002"
    rec = UnknownOrderRecord(
        client_order_id=client_order_id,
        symbol="BTCUSDT",
        side="LONG",
        quantity=0.05,
        price=80000.0,
        strategy_id="STRAT_SWING_MOMENTUM_V1",
        attempted_at_ms=1700000000000,
        execution_mode="LIVE_EXCHANGE",
    )
    engine.pending_orders[client_order_id] = rec

    async def _query_fn(cid):
        # Consistently returns None across all attempts (order genuinely never placed)
        return None

    state = asyncio.run(engine.recover_order(
        client_order_id=client_order_id,
        exchange_query_fn=_query_fn,
        backoffs=[0.01, 0.01],
    ))

    assert state == OrderRecoveryState.RESOLVED_NOT_PLACED, f"Expected RESOLVED_NOT_PLACED after all retries, got {state}"
    assert rec.attempts == 2


async def async_test_live_position_hydration():
    engine = PaperEngine()
    pos_id = "LIVE_POS_001"

    pos_dict = await engine.hydrate_live_position(
        position_id=pos_id,
        symbol="BTCUSDT",
        direction="LONG",
        notional_usdt=4000.0,
        leverage=DEFAULT_LEVERAGE,
        entry_price=80000.0,
        entry_slippage_bps=1.0,
        entry_fee_usdt=1.60,
        stop_loss_price=79500.0,
        take_profit_price=81500.0,
        strategy_id="STRAT_SWING_MOMENTUM_V1",
        desk="QUANT",
        execution_mode="LIVE_EXCHANGE",
    )

    assert pos_dict["position_id"] == pos_id
    assert pos_dict["execution_mode"] == "LIVE_EXCHANGE"
    assert pos_dict["status"] == "OPEN"

    # Verify position is monitored in engine._positions
    pos = engine._positions.get(pos_id)
    assert pos is not None
    assert pos.mark_price == 80000.0
    # Simulate mark price tick
    pos.update_mark(80500.0)
    assert pos.unrealised_pnl > 0.0


def test_live_position_hydration():
    asyncio.run(async_test_live_position_hydration())


if __name__ == "__main__":
    test_canonical_symbol_aliasing()
    test_reconciliation_symbol_aliasing_and_twin_aggregation()
    test_recovery_retry_machine_replication_lag()
    test_recovery_retry_machine_not_placed()
    test_live_position_hydration()
    print("ALL PHASE 3 EXECUTION & RECONCILIATION TESTS PASSED!")
