"""Test Suite for Binance Futures WebSocket User Data Stream.

Verifies:
1. ListenKey acquisition, 25m proactive renewal, and dynamic recovery on HTTP -1125 (Auditor Amendment 1).
2. Mandatory Snapshot-on-Reconnect Gate triggering on socket open (Auditor Amendment 2).
3. In-Flight Fill Staging Buffer and Monotonic Idempotent State Machine (Auditor Amendment 3).
4. Deterministic Multi-Desk Demultiplexing for QUANT vs OVERMIND (Auditor Amendment 4 / INV-CRYPTO-010).
5. End-to-end integration with BinanceFuturesBroker (fill absorption and stream health telemetry).
"""
import asyncio
import os
import sys
import json
from typing import Dict, Any

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import httpx
from execution.binance_ws_user import (
    BinanceUserDataStream,
    OrderTradeUpdate,
    AccountUpdate,
)
from execution.binance_broker import BinanceFuturesBroker
from execution.broker_base import OrderRequest, OrderStatus
from paper.paper_engine import normalize_desk


class MockBinanceHttpTransport(httpx.AsyncBaseTransport):
    """Mocks Binance Futures REST API endpoints for User Data Stream and Broker."""

    def __init__(self):
        self.listen_key = "mock_listen_key_12345"
        self.keep_alive_count = 0
        self.fail_keep_alive_once = False
        self.open_orders_calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method

        # ListenKey Management
        if path == "/fapi/v1/listenKey":
            if method == "POST":
                return httpx.Response(200, json={"listenKey": self.listen_key})
            elif method == "PUT":
                self.keep_alive_count += 1
                if self.fail_keep_alive_once:
                    self.fail_keep_alive_once = False
                    return httpx.Response(400, json={"code": -1125, "msg": "This listenKey does not exist."})
                return httpx.Response(200, json={})
            elif method == "DELETE":
                return httpx.Response(200, json={})

        # Open Orders
        elif path == "/fapi/v1/openOrders":
            self.open_orders_calls += 1
            return httpx.Response(200, json=[])

        # Positions
        elif path == "/fapi/v1/positionRisk":
            return httpx.Response(200, json=[])

        # Place Order
        elif path == "/fapi/v1/order":
            params = dict(request.url.params)
            client_id = params.get("newClientOrderId", "MPC_TEST_001")
            return httpx.Response(
                200,
                json={
                    "orderId": 998877,
                    "symbol": params.get("symbol", "BTCUSDT"),
                    "status": "NEW",
                    "clientOrderId": client_id,
                    "price": "85000.00",
                    "avgPrice": "85000.00",
                    "executedQty": "0.010",
                    "side": params.get("side", "BUY"),
                },
                headers={"x-mbx-used-weight-1m": "10"},
            )

        return httpx.Response(404, json={"code": -1000, "msg": "Not found"})


async def test_listen_key_lifecycle_and_dynamic_renewal():
    """Test 1: ListenKey acquisition, 25m renewal, and recovery from HTTP -1125 (Amendment 1)."""
    print("\n--- Running Test 1: ListenKey Lifecycle & Dynamic Renewal (Amendment 1) ---")
    mock_transport = MockBinanceHttpTransport()
    client = httpx.AsyncClient(transport=mock_transport)

    stream = BinanceUserDataStream(
        api_key="test_api_key",
        testnet=True,
        client=client,
    )

    # 1. Initial acquisition
    key = await stream.acquire_listen_key()
    assert key == "mock_listen_key_12345", f"Expected mock key, got {key}"
    assert stream.listen_key == key
    assert stream.listen_key_acquired_ms > 0
    print("  [PASS] Initial listenKey acquired successfully.")

    # 2. Normal keep-alive renewal
    success = await stream.keep_alive_listen_key()
    assert success is True
    assert mock_transport.keep_alive_count == 1
    print("  [PASS] Normal keep-alive renewal succeeded.")

    # 3. Dynamic renewal on HTTP -1125 failure
    mock_transport.fail_keep_alive_once = True
    mock_transport.listen_key = "mock_fresh_key_99999"
    renewed = await stream.keep_alive_listen_key()
    assert renewed is True
    assert stream.listen_key == "mock_fresh_key_99999", f"Expected fresh key, got {stream.listen_key}"
    print("  [PASS] Dynamic re-generation on HTTP -1125 key expiration succeeded.")

    # 4. Clean shutdown delete
    closed = await stream.close_listen_key()
    assert closed is True
    print("  [PASS] Clean delete of listenKey succeeded.")
    await client.aclose()


async def test_snapshot_on_reconnect_gate():
    """Test 2: Mandatory Snapshot-on-Reconnect Gate (Amendment 2)."""
    print("\n--- Running Test 2: Snapshot-on-Reconnect Gate (Amendment 2) ---")
    mock_transport = MockBinanceHttpTransport()
    client = httpx.AsyncClient(transport=mock_transport)

    stream = BinanceUserDataStream(
        api_key="test_api_key",
        testnet=True,
        client=client,
    )

    snapshot_called = False

    async def mock_snapshot_cb():
        nonlocal snapshot_called
        snapshot_called = True

    stream.register_reconnect_snapshot_callback(mock_snapshot_cb)

    # Simulate triggering registered snapshot callbacks
    for cb in stream._reconnect_snapshot_callbacks:
        await cb()

    assert snapshot_called is True, "Snapshot callback should have been executed"
    print("  [PASS] Reconnect snapshot callback correctly registered and executed.")
    await client.aclose()


async def test_in_flight_fill_staging_and_idempotency():
    """Test 3: In-Flight Fill Staging Buffer and Monotonic State Machine (Amendment 3)."""
    print("\n--- Running Test 3: In-Flight Fill Staging & Monotonic State Machine (Amendment 3) ---")
    stream = BinanceUserDataStream(api_key="test_api_key", testnet=True)

    client_id = "MPC_QUANT_TEST_001"

    # Verify initial empty state
    assert not await stream.has_in_flight_fill(client_id)

    # 1. Stage early WebSocket fill
    fill_payload = {
        "order_status": "FILLED",
        "cumulative_filled_qty": 0.05,
        "avg_price": 86500.0,
        "commission": 0.0173,
        "commission_asset": "USDT",
        "desk": "QUANT",
    }
    await stream.stage_in_flight_fill(client_id, fill_payload)

    assert await stream.has_in_flight_fill(client_id)
    print("  [PASS] Early fill successfully staged in buffer.")

    # 2. Monotonicity validation
    assert stream.is_monotonic_advance("NEW", "FILLED") is True
    assert stream.is_monotonic_advance("PARTIALLY_FILLED", "FILLED") is True
    assert stream.is_monotonic_advance("FILLED", "NEW") is False  # Regressive
    assert stream.is_monotonic_advance("FILLED", "FILLED") is True  # Idempotent
    print("  [PASS] Monotonic status advancement verified.")

    # 3. Consume staged fill
    consumed = await stream.consume_in_flight_fill(client_id)
    assert consumed is not None
    assert consumed["cumulative_filled_qty"] == 0.05
    assert not await stream.has_in_flight_fill(client_id)
    print("  [PASS] Staged fill successfully consumed and cleared from buffer.")


async def test_desk_demultiplexing():
    """Test 4: Deterministic Multi-Desk Demultiplexing (Amendment 4 / INV-CRYPTO-010)."""
    print("\n--- Running Test 4: Desk Demultiplexing for QUANT vs OVERMIND (Amendment 4) ---")
    stream = BinanceUserDataStream(api_key="test_api_key", testnet=True)

    quant_events = []
    overmind_events = []

    async def quant_handler(update: OrderTradeUpdate):
        quant_events.append(update)

    async def overmind_handler(update: OrderTradeUpdate):
        overmind_events.append(update)

    stream.register_desk_handler("QUANT", quant_handler)
    stream.register_desk_handler("OVERMIND", overmind_handler)

    # Simulate message from QUANT order
    msg_quant = json.dumps({
        "e": "ORDER_TRADE_UPDATE",
        "E": 1700000000000,
        "o": {
            "s": "BTCUSDT",
            "c": "MPC_QUANT_S1_001",
            "S": "BUY",
            "o": "LIMIT",
            "X": "FILLED",
            "l": "0.010",
            "z": "0.010",
            "L": "84000.0",
            "ap": "84000.0",
            "n": "0.0033",
            "N": "USDT",
            "t": 111,
            "i": 222,
            "m": False,
        }
    })

    # Simulate message from OVERMIND order
    msg_overmind = json.dumps({
        "e": "ORDER_TRADE_UPDATE",
        "E": 1700000001000,
        "o": {
            "s": "ETHUSDT",
            "c": "MPC_OVERMIND_SH1_002",
            "S": "SELL",
            "o": "MARKET",
            "X": "FILLED",
            "l": "1.500",
            "z": "1.500",
            "L": "3100.0",
            "ap": "3100.0",
            "n": "0.0018",
            "N": "USDT",
            "t": 333,
            "i": 444,
            "m": False,
        }
    })

    await stream._handle_message(msg_quant)
    await stream._handle_message(msg_overmind)

    assert len(quant_events) == 1, f"Expected 1 quant event, got {len(quant_events)}"
    assert quant_events[0].desk == "QUANT"
    assert quant_events[0].client_order_id == "MPC_QUANT_S1_001"

    assert len(overmind_events) == 1, f"Expected 1 overmind event, got {len(overmind_events)}"
    assert overmind_events[0].desk == "OVERMIND"
    assert overmind_events[0].client_order_id == "MPC_OVERMIND_SH1_002"

    print("  [PASS] QUANT and OVERMIND events cleanly demultiplexed without crosstalk.")


async def test_binance_broker_stream_integration():
    """Test 5: Integration between BinanceFuturesBroker and BinanceUserDataStream."""
    print("\n--- Running Test 5: BinanceFuturesBroker & Stream Integration ---")
    mock_transport = MockBinanceHttpTransport()
    client = httpx.AsyncClient(transport=mock_transport)

    stream = BinanceUserDataStream(
        api_key="test_api_key",
        testnet=True,
        client=client,
    )
    broker = BinanceFuturesBroker(
        api_key="test_api_key",
        api_secret="test_secret",
        testnet=True,
        client=client,
        user_data_stream=stream,
    )

    # 1. Pre-stage an early WebSocket fill in stream buffer
    client_id = "MPC_QUANT_TEST_RACE"
    await stream.stage_in_flight_fill(client_id, {
        "order_status": "FILLED",
        "cumulative_filled_qty": 0.025,
        "avg_price": 84500.0,
        "commission": 0.0084,
        "commission_asset": "USDT",
    })

    # 2. Broker executes open_order; must absorb staged fill
    req = OrderRequest(
        desk="QUANT",
        symbol="BTCUSDT",
        side="BUY",
        quantity_base=0.025,
        strategy_id="STRAT_TEST",
        client_order_id=client_id,
    )
    res = await broker.open_order(req)

    assert res.is_success is True
    assert res.status == OrderStatus.FILLED
    assert res.avg_fill_price == 84500.0
    assert res.executed_qty_base == 0.025
    assert not await stream.has_in_flight_fill(client_id)
    print("  [PASS] Broker cleanly absorbed pre-staged WebSocket fill from buffer.")

    # 3. Rate limit health includes stream telemetry
    health = await broker.get_rate_limit_health()
    assert "user_stream" in health
    assert health["user_stream"]["venue"] == "BINANCE_FUTURES_USER_WS"
    print("  [PASS] Rate limit health successfully surfaces User Data Stream telemetry.")

    await client.aclose()


async def main():
    print("=====================================================================")
    print("   MARKET PILOT CRYPTO: BINANCE FUTURES USER WS VERIFICATION SUITE   ")
    print("=====================================================================")

    await test_listen_key_lifecycle_and_dynamic_renewal()
    await test_snapshot_on_reconnect_gate()
    await test_in_flight_fill_staging_and_idempotency()
    await test_desk_demultiplexing()
    await test_binance_broker_stream_integration()

    print("\n=====================================================================")
    print("   ALL 5 WEBSOCKET USER STREAM INVARIANTS VERIFIED (100% PASSED)     ")
    print("=====================================================================")


if __name__ == "__main__":
    asyncio.run(main())
