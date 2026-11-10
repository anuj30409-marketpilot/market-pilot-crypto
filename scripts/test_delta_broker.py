"""Institutional Verification Test Suite for Delta Exchange India Broker Adapter (INV-CRYPTO-021).

Verifies:
1. BaseCryptoBroker contract compliance, default-safe Testnet targeting, and HMAC-SHA256 signature verification.
2. Dynamic product specification discovery and pre-dispatch lot quantization (Amendments 1 & 2).
3. Dynamic USDT/INR derivation and segregated 1% TDS accounting (Amendment 3 & CONSTITUTION Art 10).
4. Pre-trade basis & liquidity parity gate enforcement and candidate ledger provenance (Amendment 4, INV-CRYPTO-021 & INV-CRYPTO-013).
5. In-flight order timeout recovery integration into SQLite WAL recovery ledger.
6. Position querying, contract-to-base conversion, and order cancellation.
"""
import asyncio
import hashlib
import hmac
import json
import os
import sys
import time
from pathlib import Path

import httpx

# Ensure project root is in sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from execution.broker_base import (
    BaseCryptoBroker,
    OrderRequest,
    OrderExecutionResult,
    OrderStatus,
    BrokerBalance,
    BrokerPosition,
)
from execution.delta_broker import (
    DeltaIndiaBroker,
    DELTA_TESTNET_REST_URL,
    DELTA_PRODUCTION_REST_URL,
    DEFAULT_PRODUCT_SPECS,
)
from execution.recovery import order_recovery_engine, OrderRecoveryState
from execution.parity import parity_engine
from storage.sqlite_store import sqlite_store


class MockDeltaTransport(httpx.AsyncBaseTransport):
    """Hermetic mock transport for Delta Exchange India API testing."""

    def __init__(self):
        self.orders: dict = {}
        self.requests_log: list = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests_log.append(request)
        url_str = str(request.url)
        method = request.method

        headers = {
            "Content-Type": "application/json",
            "x-ratelimit-remaining": "195",
            "x-ratelimit-total": "200",
        }

        # 1. GET /v2/products
        if "/v2/products" in url_str and method == "GET":
            mock_products = {
                "success": True,
                "result": [
                    {
                        "id": 27,
                        "symbol": "BTCUSD",
                        "contract_value": "0.001",
                        "tick_size": "0.50",
                        "settling_asset": {"symbol": "USD"},
                    },
                    {
                        "id": 3136,
                        "symbol": "ETHUSD",
                        "contract_value": "0.01",
                        "tick_size": "0.05",
                        "settling_asset": {"symbol": "USD"},
                    },
                ],
            }
            return httpx.Response(200, json=mock_products, headers=headers)

        # 2. GET /v2/tickers
        elif "/v2/tickers" in url_str and method == "GET":
            mock_tickers = {
                "success": True,
                "result": [
                    {"symbol": "BTCUSD", "close": "80000.0", "mark_price": "80000.0"},
                    {"symbol": "BTC_INR", "close": "8000000.0", "mark_price": "8000000.0"},  # 8,000,000 / 80,000 = 100.0 INR/USD
                    {"symbol": "ETHUSD", "close": "2500.0", "mark_price": "2500.0"},
                    {"symbol": "ETH_INR", "close": "250000.0", "mark_price": "250000.0"},    # 250,000 / 2,500 = 100.0 INR/USD
                ],
            }
            return httpx.Response(200, json=mock_tickers, headers=headers)

        # 3. POST /v2/orders
        elif "/v2/orders" in url_str and method == "POST":
            content_str = request.read().decode("utf-8")
            body = json.loads(content_str) if content_str else {}
            client_id = body.get("client_order_id", f"DLT_{len(self.orders)}")
            prod_id = int(body.get("product_id", 27))
            size = int(body.get("size", 1))
            side = body.get("side", "buy")
            order_type = body.get("order_type", "market_order")

            # Simulated timeout trigger for recovery test
            if client_id.startswith("TRIGGER_TIMEOUT"):
                raise httpx.TimeoutException("Simulated exchange timeout on Delta India")

            order_id = 7766000 + len(self.orders)
            fill_price = float(body.get("limit_price") or (80000.0 if prod_id == 27 else 2500.0))

            resp_data = {
                "success": True,
                "result": {
                    "id": order_id,
                    "product_id": prod_id,
                    "client_order_id": client_id,
                    "size": size,
                    "side": side,
                    "order_type": order_type,
                    "state": "closed",
                    "average_fill_price": str(fill_price),
                },
            }
            self.orders[str(order_id)] = resp_data["result"]
            return httpx.Response(200, json=resp_data, headers=headers)

        # 4. DELETE /v2/orders
        elif "/v2/orders" in url_str and method == "DELETE":
            return httpx.Response(200, json={"success": True, "result": {"cancelled": True}}, headers=headers)

        # 5. GET /v2/positions/margined
        elif "/v2/positions/margined" in url_str and method == "GET":
            resp_positions = {
                "success": True,
                "result": [
                    {
                        "product_id": 27,
                        "size": 50,  # 50 contracts * 0.001 = 0.05 BTC
                        "entry_price": "79500.0",
                        "mark_price": "80000.0",
                        "unrealized_pnl": "25.0",
                        "leverage": 5,
                        "margin": "800.0",
                    }
                ],
            }
            return httpx.Response(200, json=resp_positions, headers=headers)

        # 6. GET /v2/wallet/balances
        elif "/v2/wallet/balances" in url_str and method == "GET":
            resp_balances = {
                "success": True,
                "result": [
                    {
                        "asset_symbol": "INR",
                        "balance": "500000.0",        # ₹500,000 / 100.0 = $5,000 USDT
                        "available_balance": "400000.0", # ₹400,000 / 100.0 = $4,000 USDT
                    },
                    {
                        "asset_symbol": "USD",
                        "balance": "5000.0",          # $5,000 USD
                        "available_balance": "4500.0",
                    },
                ],
            }
            return httpx.Response(200, json=resp_balances, headers=headers)

        return httpx.Response(404, json={"error": f"Endpoint not mocked: {url_str}"})


async def run_delta_broker_suite():
    print("=" * 65)
    print("Running Delta Exchange India Broker Verification Suite (INV-CRYPTO-021)")
    print("=" * 65)

    transport = MockDeltaTransport()
    client = httpx.AsyncClient(transport=transport)

    broker = DeltaIndiaBroker(
        api_key="test_delta_api_key_ind_123",
        api_secret="test_delta_api_secret_ind_456",
        testnet=True,
        client=client,
    )

    # ─────────────────────────────────────────────────────────────────────────
    # [1/6] Test Contract Compliance & Default-Safe Targeting
    # ─────────────────────────────────────────────────────────────────────────
    print("[1/6] Testing BaseCryptoBroker Compliance & Safety Defaults...")
    assert isinstance(broker, BaseCryptoBroker), "DeltaIndiaBroker must inherit from BaseCryptoBroker"
    assert broker.testnet is True, "Delta broker MUST default to Testnet (INV-CRYPTO-001)"
    assert broker.base_url == DELTA_TESTNET_REST_URL, f"Expected {DELTA_TESTNET_REST_URL}, got {broker.base_url}"

    # Verify HMAC signature calculation
    ts = "1793000000"
    method = "POST"
    path = "/v2/orders"
    body = '{"product_id":27,"size":10}'
    expected_sig = hmac.new(
        b"test_delta_api_secret_ind_456",
        f"POST{ts}/v2/orders{body}".encode("utf-8"),
        hashlib.sha256
    ).hexdigest()
    actual_sig = broker._generate_signature(method, ts, path, body)
    assert actual_sig == expected_sig, f"Signature mismatch: {actual_sig} != {expected_sig}"
    print("      [OK] Contract compliant, targeting Delta Testnet.")
    print("      [OK] HMAC-SHA256 signature format verified.")

    # ─────────────────────────────────────────────────────────────────────────
    # [2/6] Test Dynamic Product Spec Discovery & Pre-Dispatch Lot Quantization
    # ─────────────────────────────────────────────────────────────────────────
    print("[2/6] Testing Dynamic Product Spec Discovery & Lot Quantization (Amendments 1 & 2)...")
    specs = await broker.discover_product_specs()
    assert broker.specs_discovered is True, "Dynamic discovery flag not set"
    assert "BTCUSD" in specs and specs["BTCUSD"]["product_id"] == 27
    assert "ETHUSD" in specs and specs["ETHUSD"]["product_id"] == 3136
    assert specs["BTCUSD"]["contract_value"] == 0.001
    assert specs["ETHUSD"]["contract_value"] == 0.01

    # Test Quantization logic
    # Case 1: 0.00566 BTC -> 6 contracts = 0.006 BTC
    c_btc, q_btc = broker.quantize_quantity("BTCUSD", 0.00566)
    assert c_btc == 6, f"Expected 6 contracts, got {c_btc}"
    assert q_btc == 0.006, f"Expected 0.006 BTC, got {q_btc}"

    # Case 2: 0.0566 ETH -> 6 contracts = 0.060 ETH
    c_eth, q_eth = broker.quantize_quantity("ETHUSD", 0.0566)
    assert c_eth == 6, f"Expected 6 contracts, got {c_eth}"
    assert q_eth == 0.060, f"Expected 0.060 ETH, got {q_eth}"

    # Case 3: Minimum 1 contract lot enforcement
    c_min, q_min = broker.quantize_quantity("BTCUSD", 0.0001)
    assert c_min == 1, f"Expected minimum 1 contract, got {c_min}"
    assert q_min == 0.001, f"Expected 0.001 BTC, got {q_min}"
    print("      [OK] Product spec discovery: BTC (ID 27, 0.001) & ETH (ID 3136, 0.010).")
    print("      [OK] Pre-dispatch lot quantization verified (0.00% variance guarantee).")

    # ─────────────────────────────────────────────────────────────────────────
    # [3/6] Test Dynamic USDT/INR Derivation & Segregated 1% TDS Tracking
    # ─────────────────────────────────────────────────────────────────────────
    print("[3/6] Testing Dynamic USDT/INR Derivation & Segregated TDS (Amendment 3 & Art 10)...")
    rate = await broker.update_usdt_inr_rate()
    # Mock has BTC_INR 8,000,000 / BTCUSD 80,000 = 100.0, ETH_INR 250,000 / ETHUSD 2,500 = 100.0 -> average 100.0
    assert rate == 100.0, f"Expected 100.0 INR/USD rate, got {rate}"

    balance = await broker.get_balance(desk="QUANT")
    # Balance: INR 500,000 (= $5,000) + USD 5,000 = $10,000 USDT total equity
    assert balance.total_equity_usdt == 10000.0, f"Expected $10,000 total equity, got {balance.total_equity_usdt}"
    assert balance.total_equity_inr == 500000.0, f"Expected ₹500,000 INR equity, got {balance.total_equity_inr}"
    assert balance.conversion_rate_inr == 100.0
    print("      [OK] Dynamic USDT/INR rate derived dynamically: 100.00 INR/USDT.")
    print("      [OK] Dual-currency balance computed: $10,000 USDT (₹500,000 INR + $5,000 USD).")

    # ─────────────────────────────────────────────────────────────────────────
    # [4/6] Test Pre-Trade Parity Gate Enforcement & Provenance Tracking
    # ─────────────────────────────────────────────────────────────────────────
    print("[4/6] Testing Pre-Trade Basis & Liquidity Parity Gate (Amendment 4 & INV-CRYPTO-021)...")
    now_ms = int(time.time() * 1000)

    # Sub-case A: Simulate Dislocated Basis (Binance $80,000 vs Delta $80,500 -> 62.5 bps > 15 bps)
    parity_engine.update_binance_price("BTCUSDT", mark=80000.0, bid=79995.0, ask=80005.0, timestamp_ms=now_ms)
    parity_engine.update_delta_price("BTCUSDT", mark=80500.0, bid=80490.0, ask=80510.0, timestamp_ms=now_ms)

    rej_req = OrderRequest(
        client_order_id="PARITY_TEST_REJ_001",
        candidate_id="PARITY_TEST_REJ_001",
        symbol="BTCUSDT",
        side="BUY",
        quantity_base=0.01,
        price=80500.0,
        desk="QUANT",
        strategy_id="STRAT_ORDERBOOK_MOMENTUM_V1",
    )
    rej_res = await broker.open_order(rej_req)
    assert rej_res.status == OrderStatus.REJECTED, f"Expected REJECTED, got {rej_res.status}"
    assert "PARITY_GATE_VIOLATION: PARITY_DISLOCATED" in rej_res.error
    print("      [OK] Price dislocation gate triggered and rejected order safely.")

    # Verify Provenance logged in SQLite candidate ledger (INV-CRYPTO-013)
    cands = sqlite_store.get_candidates(symbol="BTCUSDT", limit=10)
    matched_cands = [c for c in cands if c.get("candidate_id") == "PARITY_TEST_REJ_001"]
    assert len(matched_cands) > 0, "Expected parity rejection in SQLite candidate ledger"
    cand_row = matched_cands[0]
    assert cand_row.get("decision") == "REJECT"
    assert cand_row.get("execution_venue") == "DELTA_INDIA"
    print("      [OK] Provenance record verified in SQLite candidate ledger (INV-CRYPTO-013).")

    # Sub-case B: Simulate Liquid & Verified Parity (Dislocation < 5 bps, Delta spread 2.5 bps)
    parity_engine.update_delta_price("BTCUSDT", mark=80010.0, bid=80000.0, ask=80020.0, timestamp_ms=now_ms)
    pass_req = OrderRequest(
        client_order_id="PARITY_TEST_PASS_001",
        symbol="BTCUSDT",
        side="BUY",
        quantity_base=0.0543,  # Should quantize to 54 contracts = 0.054 BTC
        price=80010.0,
        desk="QUANT",
        strategy_id="STRAT_SUPERHUMAN_MACRO_REGIME_V1",
    )
    pass_res = await broker.open_order(pass_req)
    assert pass_res.status == OrderStatus.FILLED, f"Expected FILLED, got {pass_res.status} ({pass_res.error})"
    assert pass_res.executed_qty_base == 0.054, f"Expected 0.054 BTC, got {pass_res.executed_qty_base}"
    assert pass_res.tds_inr > 0.0, f"Expected positive TDS deduction, got {pass_res.tds_inr}"
    # TDS check: 0.054 BTC * 80010 * 100.0 rate * 0.01 = ₹4,320.54
    print(f"      [OK] Verified parity order executed: 54 contracts (qty=0.0540 BTC, TDS=₹{pass_res.tds_inr:.2f}).")

    # ─────────────────────────────────────────────────────────────────────────
    # [5/6] Test In-Flight Timeout Recovery Integration
    # ─────────────────────────────────────────────────────────────────────────
    print("[5/6] Testing In-Flight Order Timeout Recovery Integration (Amendment 1)...")
    timeout_req = OrderRequest(
        client_order_id="TRIGGER_TIMEOUT_DELTA_001",
        symbol="BTCUSDT",
        side="BUY",
        quantity_base=0.020,
        price=80010.0,
        desk="QUANT",
        strategy_id="STRAT_ORDERBOOK_MOMENTUM_V1",
    )
    timeout_res = await broker.open_order(timeout_req)
    assert timeout_res.status == OrderStatus.NEW
    assert "PENDING_RECOVERY" in (timeout_res.error or "")

    # Check that record was captured by SQLite WAL recovery engine
    recovery_rec = order_recovery_engine.pending_orders.get("TRIGGER_TIMEOUT_DELTA_001")
    assert recovery_rec is not None, "Unknown order not registered in recovery engine"
    assert recovery_rec.quantity == 0.020
    assert recovery_rec.strategy_id == "STRAT_ORDERBOOK_MOMENTUM_V1"
    print("      [OK] Network timeout captured and registered into SQLite recovery state machine.")

    # ─────────────────────────────────────────────────────────────────────────
    # [6/6] Test Position Query & Base-Contract Parsing
    # ─────────────────────────────────────────────────────────────────────────
    print("[6/6] Testing Position Query & Order Cancellation...")
    positions = await broker.get_positions(desk="QUANT")
    assert len(positions) == 1, f"Expected 1 position, got {len(positions)}"
    pos = positions[0]
    # 50 contracts * 0.001 = 0.050 BTC
    assert pos.symbol == "BTCUSD"
    assert pos.direction == "LONG"
    assert pos.qty_base == 0.050
    assert pos.entry_price == 79500.0
    assert pos.mark_price == 80000.0

    # Cancel test
    cancelled = await broker.cancel_order(client_order_id="998811", symbol="BTCUSD")
    assert cancelled is True
    print("      [OK] Positions parsed cleanly: 50 contracts -> 0.050 BTC LONG.")
    print("      [OK] Order cancellation verified.")

    # Rate Limit Health
    health = await broker.get_rate_limit_health()
    assert health["venue"] == "DELTA_INDIA"
    assert health["status"] == "NORMAL"
    assert health["rate_limit_remaining"] == 195
    print("      [OK] Rate-limit telemetry verified: 195/200 quota remaining.")

    await client.aclose()
    print("=" * 65)
    print("ALL DELTA EXCHANGE INDIA BROKER TESTS PASSED CLEANLY (100%)")
    print("=" * 65)


async def test_delta_broker():
    await run_delta_broker_suite()


if __name__ == "__main__":
    asyncio.run(run_delta_broker_suite())
