"""Verification Test Suite for Dual-Horizon & Rolling Capital Readiness Framework.

Verifies the 4 Auditor Amendments:
1. Rolling Window Capital Lockout Invariant (ROLLING_100 is strictly observational; ready=False, max_capital=$0.00).
2. Chronological Ordering & Walk-Forward Efficiency Bug Fix (opened_at_ms ASC, in-sample vs out-of-sample forward walk).
3. Strict Entry Epoch Filter (opened_at_ms >= 1793095000000 boundary anchor).
4. API Backward Compatibility & Tri-Horizon Payload structure (quant, superhuman, all_time, rolling_100).
5. Desk Isolation (QUANT vs SUPERHUMAN evaluated independently per INV-CRYPTO-010).
"""
import os
import sys
import unittest
from pathlib import Path

# Ensure project root is in sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.readiness import CapitalReadinessService, capital_readiness_service
from storage.sqlite_store import SQLiteStore, EPOCH_2_START_MS


class MockReadinessStore:
    """Hermetic mock store for testing capital readiness gates across epochs."""

    def __init__(self):
        self.positions = []

    def get_paper_positions(
        self,
        symbol=None,
        status=None,
        desk=None,
        version=None,
        execution_mode="LIVE_PAPER",
        exclude_test=True,
        limit=2000,
        epoch=None,
    ):
        res = []
        for p in self.positions:
            if status and p.get("status") != status:
                continue
            if desk and desk != "ALL":
                if desk in ("OVERMIND", "SUPERHUMAN") and p.get("desk") not in ("OVERMIND", "SUPERHUMAN"):
                    continue
                elif desk not in ("OVERMIND", "SUPERHUMAN") and p.get("desk") != desk:
                    continue
            if execution_mode and execution_mode != "ALL" and p.get("execution_mode") != execution_mode:
                continue
            if exclude_test and p.get("exit_reason") in ("TEST_CLOSE", "TEST_DISPATCH"):
                continue

            # Epoch filtering
            opened = int(p.get("opened_at_ms") or 0)
            if epoch == "EPOCH_2" and opened < EPOCH_2_START_MS:
                continue
            elif epoch == "EPOCH_1" and opened >= EPOCH_2_START_MS:
                continue

            res.append(p)

        # Return newest first as raw sqlite_store does
        res.sort(key=lambda x: int(x.get("opened_at_ms") or 0), reverse=True)
        return res if limit < 0 else res[:limit]


class TestEpochReadiness(unittest.TestCase):
    """Test suite for Dual-Horizon & Rolling Capital Readiness Framework."""

    def setUp(self):
        self.mock_store = MockReadinessStore()
        self.service = CapitalReadinessService()
        # Patch sqlite_store in service module
        import core.readiness
        self.orig_store = core.readiness.sqlite_store
        core.readiness.sqlite_store = self.mock_store

    def tearDown(self):
        import core.readiness
        core.readiness.sqlite_store = self.orig_store

    def _generate_synthetic_trade(self, position_id, opened_ms, desk, pnl, fee=0.80, regime="TREND"):
        return {
            "position_id": position_id,
            "symbol": "BTCUSDT",
            "direction": "LONG",
            "notional_usdt": 2000.0,
            "leverage": 5,
            "entry_price": 80000.0,
            "entry_slippage_bps": 0.0,
            "entry_fee_usdt": fee / 2.0,
            "margin_usdt": 400.0,
            "mark_price": 80500.0,
            "unrealised_pnl": 0.0,
            "total_fees_usdt": fee,
            "exit_price": 80500.0,
            "exit_slippage_bps": 0.0,
            "exit_fee_usdt": fee / 2.0,
            "realised_pnl": pnl,
            "exit_reason": "TAKE_PROFIT",
            "status": "CLOSED",
            "opened_at_ms": opened_ms,
            "closed_at_ms": opened_ms + 60000,
            "desk": desk,
            "execution_mode": "LIVE_PAPER",
            "regime": regime,
        }

    def test_amendment_1_rolling_window_capital_lockout(self):
        """Amendment 1: ROLLING_100 window must strictly lock capital (ready=False, max_capital=$0.00)."""
        # Populate 120 winning trades in rolling window
        for i in range(120):
            t = self._generate_synthetic_trade(
                position_id=f"ROLL_TRADE_{i}",
                opened_ms=EPOCH_2_START_MS + (i * 1000),
                desk="QUANT",
                pnl=25.0,  # Highly profitable
                regime=["TREND", "RANGE", "VOLATILITY"][i % 3],
            )
            self.mock_store.positions.append(t)

        eval_res = self.service.evaluate_desk("QUANT", epoch="ROLLING_100")
        self.assertFalse(eval_res["ready_for_real_capital"], "Rolling window MUST NEVER unlock real capital")
        self.assertEqual(eval_res["max_capital_allowed_usd"], 0.0, "Rolling window max capital MUST be $0.00")
        self.assertEqual(eval_res["badge_color"], "blue")
        self.assertIn("ROLLING OBSERVATION", eval_res["status_badge"])
        self.assertEqual(eval_res["trades_count"], 100, "Rolling window must cap at 100 trades")

    def test_amendment_2_chronological_ordering_and_wfe(self):
        """Amendment 2: Trades must be ordered chronologically (opened_at_ms ASC) for correct WFE."""
        # Create 20 trades where older half made $10/trade and recent half made $20/trade
        # WFE should be 20.0 / 10.0 = 2.00
        for i in range(20):
            opened = EPOCH_2_START_MS + (i * 10000)
            pnl = 10.0 if i < 10 else 20.0
            t = self._generate_synthetic_trade(
                position_id=f"WFE_TRADE_{i}",
                opened_ms=opened,
                desk="QUANT",
                pnl=pnl,
                regime=["TREND", "RANGE", "VOLATILITY"][i % 3],
            )
            self.mock_store.positions.append(t)

        eval_res = self.service.evaluate_desk("QUANT", epoch="EPOCH_2")
        # With correct chronological ordering:
        # In-sample older half (first 10) = $10.0
        # Out-of-sample forward walk recent half (next 10) = $20.0
        # WFE = 20.0 / 10.0 = 2.00 >= 0.65 -> WFE gate passes
        wfe_unmet = [c for c in eval_res["unmet_conditions"] if "Walk-Forward Efficiency" in c]
        self.assertEqual(len(wfe_unmet), 0, "WFE should pass when out-of-sample forward walk outperforms in-sample")

    def test_amendment_3_strict_opened_at_epoch_filtering(self):
        """Amendment 3: Epoch boundary must anchor strictly on opened_at_ms >= EPOCH_2_START_MS."""
        # Trade opened 1ms BEFORE cutoff, closed AFTER cutoff -> Belongs to Epoch 1
        t_epoch1 = self._generate_synthetic_trade(
            position_id="LEGACY_TRADE_001",
            opened_ms=EPOCH_2_START_MS - 1,
            desk="QUANT",
            pnl=-50.0,
        )
        t_epoch1["closed_at_ms"] = EPOCH_2_START_MS + 50000
        self.mock_store.positions.append(t_epoch1)

        # Trade opened AT cutoff -> Belongs to Epoch 2
        t_epoch2 = self._generate_synthetic_trade(
            position_id="MAKER_TRADE_001",
            opened_ms=EPOCH_2_START_MS,
            desk="QUANT",
            pnl=30.0,
        )
        self.mock_store.positions.append(t_epoch2)

        # Epoch 2 evaluation should only see 1 trade (MAKER_TRADE_001)
        eval_epoch2 = self.service.evaluate_desk("QUANT", epoch="EPOCH_2")
        self.assertEqual(eval_epoch2["trades_count"], 1)
        self.assertEqual(eval_epoch2["metrics"]["net_expectancy_usd"], 30.0)

        # All Time evaluation should see both trades
        eval_all = self.service.evaluate_desk("QUANT", epoch="ALL_TIME")
        self.assertEqual(eval_all["trades_count"], 2)
        # Average: (30 - 50) / 2 = -10.0
        self.assertEqual(eval_all["metrics"]["net_expectancy_usd"], -10.0)

    def test_amendment_4_api_backward_compatibility_and_tri_horizon(self):
        """Amendment 4: get_readiness_report must preserve top-level keys and embed multi-horizon summaries."""
        # Add a trade to Quant and Superhuman
        self.mock_store.positions.append(
            self._generate_synthetic_trade("Q_01", EPOCH_2_START_MS + 1000, "QUANT", 15.0)
        )
        self.mock_store.positions.append(
            self._generate_synthetic_trade("SH_01", EPOCH_2_START_MS + 2000, "SUPERHUMAN", 25.0)
        )

        report = self.service.get_readiness_report(epoch="EPOCH_2")

        # Top-level backwards compatibility for frontend-v3
        self.assertIn("overall_status", report)
        self.assertIn("overall_mode", report)
        self.assertIn("promotion_policy", report)
        self.assertIn("quant", report)
        self.assertIn("superhuman", report)
        self.assertEqual(report["overall_status"], "LOCKED")  # Needs 120 trades

        # Epoch metadata
        self.assertIn("epoch_metadata", report)
        self.assertEqual(report["epoch_metadata"]["epoch_id"], "EPOCH_2_MAKER_POST_ONLY")
        self.assertEqual(report["epoch_metadata"]["trades_required"], 120)

        # Multi-horizon embeds
        self.assertIn("rolling_100", report)
        self.assertIn("all_time", report)
        self.assertIn("quant", report["rolling_100"])
        self.assertIn("superhuman", report["rolling_100"])

    def test_desk_isolation(self):
        """Desk Isolation (INV-CRYPTO-010): Quant and Superhuman must be evaluated independently."""
        # Add 120 trades to QUANT only
        for i in range(120):
            self.mock_store.positions.append(
                self._generate_synthetic_trade(f"Q_ISOL_{i}", EPOCH_2_START_MS + (i * 1000), "QUANT", 10.0)
            )

        report = self.service.get_readiness_report(epoch="EPOCH_2")
        self.assertEqual(report["quant"]["trades_count"], 120)
        self.assertEqual(report["superhuman"]["trades_count"], 0, "Superhuman must not inherit Quant trades")


if __name__ == "__main__":
    unittest.main()


def test_real_sqlite_cohorts_and_api_default(tmp_path, monkeypatch):
    import inspect
    import pytest
    from fastapi import HTTPException
    from api.server import get_capital_readiness
    from core.epochs import EPOCH_STARTS, EPOCH_5_START_MS

    ledger = SQLiteStore(tmp_path / "cohorts.db")
    ledger.init_paper_tables()
    monkeypatch.setattr("core.readiness.sqlite_store", ledger)
    factory = TestEpochReadiness()._generate_synthetic_trade
    expected = {f"EPOCH_{i}": set() for i in range(1, 6)}
    for idx, start in enumerate(EPOCH_STARTS.values(), 2):
        for offset in (-1, 0, 1):
            pid = f"{idx}_{offset}"
            expected[f"EPOCH_{idx if offset >= 0 else idx - 1}"].add(pid)
            row = factory(pid, start + offset, "QUANT", 10)
            ledger.upsert_paper_position(dict(row, funding_paid_usdt=0, stop_loss_price=79000,
                                              take_profit_price=80500, last_funding_at_ms=start))
    for horizon, ids in expected.items():
        assert {r["position_id"] for r in ledger.get_paper_positions(epoch=horizon)} == ids
        assert capital_readiness_service.evaluate_desk("QUANT", horizon)["trades_count"] == len(ids)
    default = inspect.signature(get_capital_readiness).parameters["epoch"].default.default
    assert default == "EPOCH_5"
    report = get_capital_readiness(default)
    assert report == capital_readiness_service.get_readiness_report()
    assert report["active_epoch"] == report["current_epoch"] == "EPOCH_5"
    assert report["epoch_metadata"]["epoch_start_ms"] == EPOCH_5_START_MS
    assert report["epoch_metadata"]["epoch_start_iso"] == "2026-12-05T17:33:20Z"
    assert report["quant"]["trades_count"] == 2
    assert report["superhuman"]["trades_count"] == 0
    assert report["all_time"]["quant"]["trades_count"] == 12
    assert get_capital_readiness("epoch_4")["epoch_metadata"]["epoch_end_ms_exclusive"] == EPOCH_5_START_MS
    for bad in ("EPOCH_50", "", "  "):
        with pytest.raises(HTTPException) as exc:
            get_capital_readiness(bad)
        assert exc.value.status_code == 422
        with pytest.raises(ValueError):
            ledger.get_paper_positions(epoch=bad)
        with pytest.raises(ValueError):
            capital_readiness_service.evaluate_desk("QUANT", bad)


def test_candidate_prefixes_aliases_and_liquidations(monkeypatch):
    from core.epochs import EPOCH_5_START_MS
    store = MockReadinessStore()
    monkeypatch.setattr("core.readiness.sqlite_store", store)
    factory = TestEpochReadiness()._generate_synthetic_trade
    for i, candidate in enumerate(("test-dispatch", "CAND-TEST-001", "SYNTHETIC", " cand-synthetic-x")):
        row = factory(f"excluded-{i}", EPOCH_5_START_MS, "QUANT", 999)
        store.positions.append(dict(row, candidate_id=candidate))
    for i, desk in enumerate(("OVERMIND", "OVERMIND_AI", "SUPERHUMAN", "UNKNOWN")):
        row = factory(f"market-{i}", EPOCH_5_START_MS, desk, -7)
        store.positions.append(dict(row, candidate_id="CAND-REAL", status="LIQUIDATED"))
    report = capital_readiness_service.get_readiness_report()
    assert report["quant"]["trades_count"] == 0
    assert report["superhuman"]["trades_count"] == 3
    assert report["superhuman"]["metrics"]["net_expectancy_usd"] == -7
    assert capital_readiness_service.evaluate_desk("OVERMIND")["trades_count"] == 3
