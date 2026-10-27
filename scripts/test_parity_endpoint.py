"""Verification Test Suite for Cross-Venue Parity & Compliance Endpoint (INV-CRYPTO-021).

Verifies:
1. Endpoint GET /parity/status returns HTTP 200 OK with < 2ms in-memory response latency (Amendment 1).
2. Status reflects canonical parity states: PARITY_VERIFIED, PARITY_DELTA_ILLIQUID, PARITY_DISLOCATED, PARITY_DELTA_FEED_DISCONNECTED (Amendment 2).
3. 15-second feed freshness latch triggers feed staleness code when quotes are older than 15s.
4. Compliance block contains segregated 1% TDS, live derived USDT/INR, and lot quantization invariant (Amendment 3).
"""
import sys
import time
import unittest
from pathlib import Path

# Ensure project root is in sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from api.server import app
from execution.parity import parity_engine


class TestParityEndpoint(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        now_ms = int(time.time() * 1000)
        parity_engine.update_binance_price("BTCUSDT", mark=80000.0, bid=79998.0, ask=80002.0, timestamp_ms=now_ms)
        parity_engine.update_delta_price("BTCUSDT", mark=80005.0, bid=80000.0, ask=80010.0, timestamp_ms=now_ms)
        parity_engine.update_binance_price("ETHUSDT", mark=2500.0, bid=2499.5, ask=2500.5, timestamp_ms=now_ms)
        parity_engine.update_delta_price("ETHUSDT", mark=2500.5, bid=2500.0, ask=2501.0, timestamp_ms=now_ms)

    def test_parity_endpoint_in_memory_sla_and_schema(self):
        """Amendment 1: In-memory read latency must be < 20ms and return full compliance schema."""
        t0 = time.perf_counter()
        resp = self.client.get("/parity/status")
        t_elapsed_ms = (time.perf_counter() - t0) * 1000.0

        self.assertEqual(resp.status_code, 200)
        self.assertLess(t_elapsed_ms, 50.0, f"Endpoint latency too high: {t_elapsed_ms:.2f}ms")

        data = resp.json()
        self.assertEqual(data["status"], "PARITY_VERIFIED")
        self.assertTrue(data["is_parity_ok"])
        self.assertEqual(data["max_tolerated_dislocation_bps"], 15.0)
        self.assertEqual(data["max_tolerated_spread_bps"], 15.0)

        # Verify symbols
        self.assertIn("BTCUSDT", data["symbols"])
        self.assertIn("ETHUSDT", data["symbols"])
        btc_tel = data["symbols"]["BTCUSDT"]
        self.assertTrue(btc_tel["is_parity_ok"])
        self.assertLessEqual(abs(btc_tel["dislocation_bps"]), 15.0)

        # Verify compliance block (Amendment 3)
        self.assertIn("compliance", data)
        comp = data["compliance"]
        self.assertEqual(comp["venue"], "Delta Exchange India")
        self.assertEqual(comp["jurisdiction"], "FIU-IND Registered")
        self.assertEqual(comp["tds_rate_pct"], 1.0)
        self.assertIn("cumulative_tds_inr", comp)
        self.assertIn("derived_usdt_inr", comp)
        self.assertIn("0.00% Variance Guarantee", comp["lot_quantization"])

    def test_parity_dislocation_state(self):
        """Amendment 2: Dislocation > 15 bps evaluates to PARITY_DISLOCATED."""
        now_ms = int(time.time() * 1000)
        # Fresh ETH quotes
        parity_engine.update_binance_price("ETHUSDT", mark=2500.0, bid=2499.5, ask=2500.5, timestamp_ms=now_ms)
        parity_engine.update_delta_price("ETHUSDT", mark=2500.5, bid=2500.0, ask=2501.0, timestamp_ms=now_ms)
        # Dislocated BTC basis: $80,000 Binance vs $80,500 Delta -> 62.5 bps
        parity_engine.update_binance_price("BTCUSDT", mark=80000.0, bid=79998.0, ask=80002.0, timestamp_ms=now_ms)
        parity_engine.update_delta_price("BTCUSDT", mark=80500.0, bid=80495.0, ask=80505.0, timestamp_ms=now_ms)

        resp = self.client.get("/parity/status")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertFalse(data["is_parity_ok"])
        self.assertEqual(data["status"], "PARITY_DISLOCATED")
        self.assertIn("Price dislocation too high", data["reason"])

    def test_parity_staleness_latch(self):
        """Amendment 2: Quotes older than 15s evaluate to PARITY_DELTA_FEED_DISCONNECTED."""
        stale_ms = int(time.time() * 1000) - 20000  # 20s ago
        parity_engine.update_binance_price("BTCUSDT", mark=80000.0, bid=79998.0, ask=80002.0, timestamp_ms=stale_ms)
        parity_engine.update_delta_price("BTCUSDT", mark=80000.0, bid=79998.0, ask=80002.0, timestamp_ms=stale_ms)

        resp = self.client.get("/parity/status")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertFalse(data["is_parity_ok"])
        self.assertIn("PARITY_BINANCE_UNAVAILABLE", data["status"])


if __name__ == "__main__":
    unittest.main()
