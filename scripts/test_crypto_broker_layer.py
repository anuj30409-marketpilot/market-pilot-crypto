"""Comprehensive Verification Test Suite for Crypto Broker Abstraction Layer.

Verifies:
1. BaseCryptoBroker interface and PaperBroker implementation compliance.
2. Deterministic clientOrderId generation protocol.
3. Signed base contract quantity (qty_base) tracking and reconciliation.
4. Persistent order recovery ledger (crypto_order_recovery_ledger) across engine re-instantiation.
5. Broker factory fail-safe gating and dual-key environment lockout.
"""
import asyncio
import os
import sys
from pathlib import Path

# Ensure project root is in sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.clock import now_utc_ms, now_utc_iso
from scripts.paper_test_fixtures import fresh_book, publish_cross_after_post
from execution.broker_base import (
    BaseCryptoBroker,
    OrderRequest,
    OrderExecutionResult,
    BrokerPosition,
    BrokerBalance,
    OrderStatus,
)
from execution.paper_broker import PaperBroker, paper_broker
from execution.factory import get_crypto_broker
from execution.recovery import OrderRecoveryEngine, OrderRecoveryState
from reconciliation.engine import ReconciliationEngine
from storage.sqlite_store import sqlite_store


async def test_paper_broker_lifecycle():
    print("[1/5] Testing BaseCryptoBroker Contract & PaperBroker Lifecycle...")
    broker = PaperBroker()
    assert isinstance(broker, BaseCryptoBroker), "PaperBroker must inherit BaseCryptoBroker"

    # 1. Deterministic clientOrderId
    cid = broker.generate_client_order_id("QUANT", "STRAT_ORDERBOOK_MOMENTUM_V1", "BTCUSDT")
    assert cid.startswith("MPC_QUA_ORDERB_BTC_"), f"Unexpected clientOrderId format: {cid}"

    # 2. Open Order with OrderRequest
    req = OrderRequest(
        client_order_id=cid,
        symbol="BTCUSDT",
        side="BUY",
        order_type="MAKER",
        notional_usdt=2000.0,
        leverage=5,
        stop_loss_price=82000.0,
        take_profit_price=84000.0,
        desk="QUANT",
        strategy_id="STRAT_ORDERBOOK_MOMENTUM_V1",
        execution_mode="TEST_SYNTHETIC",
    )

    # Use simulated orderbooks
    ob = fresh_book("BTCUSDT", 83000, 83001)
    orderbooks = {"BTCUSDT": ob}

    cross = asyncio.create_task(publish_cross_after_post(ob, 83000))
    res: OrderExecutionResult = await broker.open_order(req, orderbooks=orderbooks)
    await cross
    assert res.is_success, f"Open order failed: {res.error}"
    assert res.status == OrderStatus.FILLED
    assert res.executed_qty_base > 0.0, f"qty_base must be positive: {res.executed_qty_base}"
    assert res.position_id is not None
    print(f"      [OK] Order placed: {res.symbol} {res.side} qty={res.executed_qty_base:.4f} price=${res.avg_fill_price:.2f}")

    # 3. Fetch Positions
    positions = await broker.get_positions(desk="QUANT")
    matched = [p for p in positions if p.position_id == res.position_id]
    assert len(matched) == 1, "Position must be returned by get_positions"
    pos = matched[0]
    assert pos.qty_base == res.executed_qty_base, "Position qty_base must match executed_qty_base"
    print(f"      [OK] Position queried: {pos.position_id[:8]}... qty_base={pos.qty_base:.4f} notional=${pos.notional_usdt:.2f}")

    # 4. Fetch Balance
    balance: BrokerBalance = await broker.get_balance(desk="QUANT")
    assert balance.total_equity_usdt > 0.0
    print(f"      [OK] Balance queried: equity=${balance.total_equity_usdt:.2f}, avail=${balance.available_balance_usdt:.2f}")

    # 5. Close Position
    close_res = await broker.close_position(
        position_id=res.position_id,
        reason="TEST_CLOSE",
        exit_price=83100.0,
        orderbooks=orderbooks,
    )
    assert close_res is not None
    assert close_res.status == OrderStatus.FILLED
    print(f"      [OK] Position closed: exit=${close_res.avg_fill_price:.2f}, fee=${close_res.fee_usdt:.4f}")


def test_persistent_recovery_ledger():
    print("[2/5] Testing Persistent Recovery Ledger (Auditor Amendment 1)...")
    engine1 = OrderRecoveryEngine()
    cid = f"TEST_RECOVERY_{now_utc_ms()}"

    # Register an unknown order
    rec = engine1.register_unknown_order(
        client_order_id=cid,
        symbol="BTCUSDT",
        side="BUY",
        quantity=0.125,
        price=83000.0,
        strategy_id="STRAT_ORDERBOOK_MOMENTUM_V1",
    )
    assert rec.state == OrderRecoveryState.UNKNOWN_PENDING

    # Verify order is written to SQLite table crypto_order_recovery_ledger
    unresolved = sqlite_store.get_unresolved_recovery_orders()
    matching = [r for r in unresolved if r["client_order_id"] == cid]
    assert len(matching) == 1, "Order must be persisted in SQLite crypto_order_recovery_ledger"
    assert matching[0]["state"] == "UNKNOWN_PENDING"
    assert matching[0]["quantity"] == 0.125
    print("      [OK] In-flight order written to SQLite with write-ahead logging.")

    # Instantiate a fresh engine to simulate process restart / systemd reboot
    engine2 = OrderRecoveryEngine()
    assert cid in engine2.pending_orders, "Order must be hydrated from SQLite upon process restart"
    hydrated_rec = engine2.pending_orders[cid]
    assert hydrated_rec.quantity == 0.125
    assert hydrated_rec.strategy_id == "STRAT_ORDERBOOK_MOMENTUM_V1"
    print("      [OK] Process restart hydration verified. Zero RAM state loss.")


def test_base_quantity_reconciliation():
    print("[3/5] Testing Base-Quantity Reconciliation Calibration (Auditor Amendment 2)...")
    recon = ReconciliationEngine(size_tolerance_pct=0.01)

    # Internal position: 0.05 BTC bought at $80,000 ($4,000 entry notional)
    internal = [{
        "symbol": "BTCUSDT",
        "direction": "LONG",
        "qty_base": 0.05,
        "notional_usdt": 4000.0,
        "entry_price": 80000.0,
        "status": "OPEN",
    }]

    # Exchange position: 0.05 BTC, but current mark price ticked to $84,000 (notional = $4,200)
    # Under old logic, $4,200 vs $4,000 (5% drift) triggered false SIZE_VARIANCE_EXCEEDED!
    # Under new logic, 0.05 BTC vs 0.05 BTC matches exactly (0.0% variance).
    exchange = [{
        "symbol": "BTCUSDT",
        "direction": "LONG",
        "qty_base": 0.05,
        "notional_usdt": 4200.0,
        "entry_price": 80000.0,
    }]

    discrepancies = recon.reconcile_positions(internal, exchange)
    assert len(discrepancies) == 0, f"Expected 0 discrepancies on mark price drift, got: {discrepancies}"
    print("      [OK] Mark price floating notional drift did NOT trigger false alarm.")

    # True discrepancy test: internal 0.05 BTC vs exchange 0.08 BTC (60% contract mismatch)
    exchange_mismatch = [{
        "symbol": "BTCUSDT",
        "direction": "LONG",
        "qty_base": 0.08,
        "notional_usdt": 6400.0,
        "entry_price": 80000.0,
    }]
    disc_mismatch = recon.reconcile_positions(internal, exchange_mismatch)
    assert len(disc_mismatch) == 1
    assert disc_mismatch[0]["discrepancy_type"] == "SIZE_VARIANCE_EXCEEDED"
    print("      [OK] True contract quantity mismatch detected correctly.")


def test_factory_failsafe_gates():
    print("[4/5] Testing Factory Dual-Key Safety Lockout...")

    # Case A: Default environment (no env set)
    os.environ.pop("CRYPTO_EXECUTION_MODE", None)
    os.environ.pop("ALLOW_LIVE_CRYPTO_EXECUTION", None)
    broker = get_crypto_broker(force_refresh=True)
    assert isinstance(broker, PaperBroker), "Default broker must strictly be PaperBroker"
    print("      [OK] Default-safe invariant enforced (PaperBroker).")

    # Case B: LIVE_PILOT requested, but ALLOW_LIVE_CRYPTO_EXECUTION is NOT set
    os.environ["CRYPTO_EXECUTION_MODE"] = "LIVE_PILOT"
    os.environ["ALLOW_LIVE_CRYPTO_EXECUTION"] = "0"
    broker_locked = get_crypto_broker(force_refresh=True)
    assert isinstance(broker_locked, PaperBroker), "Must fallback to PaperBroker if secondary key is missing"
    print("      [OK] Secondary key lockout enforced (fallback to PaperBroker).")

    # Case C: Both env keys set, but Readiness Gates not passed
    os.environ["CRYPTO_EXECUTION_MODE"] = "LIVE_PILOT"
    os.environ["ALLOW_LIVE_CRYPTO_EXECUTION"] = "true"
    broker_gated = get_crypto_broker(force_refresh=True)
    assert isinstance(broker_gated, PaperBroker), "Must fallback to PaperBroker if readiness gates are not met"
    print("      [OK] Promotion policy (INV-CRYPTO-001 / core/readiness.py) lockout enforced.")

    # Clean up environment
    os.environ.pop("CRYPTO_EXECUTION_MODE", None)
    os.environ.pop("ALLOW_LIVE_CRYPTO_EXECUTION", None)


async def test_dispatcher_integration():
    print("[5/5] Testing Dispatcher Integration with Abstract Broker...")
    from paper.dispatcher import paper_dispatcher
    from paper.paper_engine import paper_engine
    from core.contracts import CandidateRecord

    # Clean in-memory and database open positions so unit test starts with clean desk risk slate
    paper_engine._positions.clear()
    with sqlite_store._get_connection() as conn:
        conn.execute("UPDATE crypto_paper_positions SET status = 'CLOSED' WHERE status = 'OPEN'")
        conn.commit()

    candidate = CandidateRecord(
        candidate_id=f"TEST-DISPATCH-{now_utc_ms()}",
        timestamp_ms=now_utc_ms(),
        symbol="ETHUSDT",
        origin="QUANT",
        strategy_id="STRAT_QUANT_HTF_SQUEEZE_V1",
        strategy_version="1.0.0",
        signal_score=0.85,
        expected_edge_bps=22.5,
        estimated_cost_bps=11.5,
        expected_net_edge_bps=11.0,
        regime="RANGE",
        decision="ACCEPT",
        direction="LONG",
        decision_reason="Valid LONG momentum: Net edge=11.0 bps",
        created_at_iso=now_utc_iso(),
    )

    ob = fresh_book("ETHUSDT", 3500, 3501)
    orderbooks = {"ETHUSDT": ob}

    try:
        from scripts._strategy_test_fixtures import authorized_runtime_fixture
        with authorized_runtime_fixture(spot_at_ms=candidate.timestamp_ms):
            cross = asyncio.create_task(publish_cross_after_post(ob, 3500))
            res = await paper_dispatcher.dispatch_candidate(candidate, orderbooks)
            await cross
        assert res.get("status") == "EXECUTED", f"Dispatch failed: {res}"
        pos_data = res.get("position", {})
        assert pos_data.get("entry_price") is not None
        print(f"      [OK] Candidate dispatched through broker: entry=${pos_data.get('entry_price'):.2f}")
    finally:
        paper_engine._positions.clear()
        with sqlite_store._get_connection() as conn:
            conn.execute("UPDATE crypto_paper_positions SET status = 'CLOSED' WHERE status = 'OPEN'")
            conn.commit()


async def main():
    print("=" * 60)
    print("Running Crypto Broker Layer Verification Suite")
    print("=" * 60)
    await test_paper_broker_lifecycle()
    test_persistent_recovery_ledger()
    test_base_quantity_reconciliation()
    test_factory_failsafe_gates()
    await test_dispatcher_integration()
    print("=" * 60)
    print("ALL BROKER LAYER TESTS PASSED CLEANLY (100%)")
    print("=" * 60)


if __name__ == "__main__":
    asyncio.run(main())
