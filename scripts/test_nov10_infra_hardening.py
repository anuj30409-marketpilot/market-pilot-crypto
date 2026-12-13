#!/usr/bin/env python3
"""Verification suite for the 2026-11-10 infra-only hardening (FM-5 compliant: zero strategy parameter changes).

Covers:
A1. Delta shadow bridge self-disables on missing credentials and latches off after repeated auth rejections.
A2. Stop/ratchet exits record the adverse overshoot vs the trigger level (`exit_overshoot_bps`) and persist it.
A3. EPOCH_4 (Nov 6 deploy) filter isolates trades opened at/after EPOCH_4_START_MS.
A4. Soak watchdog emits payoff, direction/strategy attribution and stop-overshoot diagnostics.
"""
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.paper_test_fixtures import fresh_book
from unittest.mock import patch as book_patch
from core.clock import now_utc_ms
from execution.shadow_bridge import DeltaShadowBridge, AUTH_FAILURE_LATCH_THRESHOLD
from paper.paper_engine import paper_engine, PaperPosition
from scripts.soak_telemetry_watchdog import analyze_soak_telemetry, EPOCH_4_START_MS as WD_EPOCH_4
from storage.sqlite_store import sqlite_store, EPOCH_3_START_MS, EPOCH_4_START_MS


def _broker(api_key="k", api_secret="s"):
    b = MagicMock()
    b.testnet = True
    b.api_key = api_key
    b.api_secret = api_secret
    return b


class TestShadowBridgeAuthLatch(unittest.TestCase):

    def test_disabled_without_credentials(self):
        bridge = DeltaShadowBridge(broker=_broker(api_key="", api_secret=""))
        self.assertFalse(bridge.enabled)
        self.assertEqual(bridge.disabled_reason, "NO_CREDENTIALS")
        self.assertIsNone(bridge.dispatch_shadow_order(MagicMock()))
        self.assertEqual(bridge.get_telemetry()["status"], "DISABLED")
        self.assertEqual(bridge.get_telemetry()["disabled_reason"], "NO_CREDENTIALS")

    def test_enabled_with_credentials(self):
        bridge = DeltaShadowBridge(broker=_broker())
        self.assertTrue(bridge.enabled)
        self.assertIsNone(bridge.disabled_reason)

    def test_latches_off_after_repeated_auth_rejections(self):
        bridge = DeltaShadowBridge(broker=_broker())
        for _ in range(AUTH_FAILURE_LATCH_THRESHOLD - 1):
            bridge._note_result_for_auth_latch("{'code': 'invalid_api_key'}")
        self.assertTrue(bridge.enabled, "Must not latch before threshold")
        bridge._note_result_for_auth_latch("{'code': 'invalid_api_key'}")
        self.assertFalse(bridge.enabled)
        self.assertEqual(bridge.disabled_reason, "AUTH_FAILURE_LATCHED")

    def test_non_auth_outcome_resets_counter(self):
        bridge = DeltaShadowBridge(broker=_broker())
        bridge._note_result_for_auth_latch("invalid_api_key")
        bridge._note_result_for_auth_latch("invalid_api_key")
        bridge._note_result_for_auth_latch(None)  # success
        bridge._note_result_for_auth_latch("invalid_api_key")
        self.assertTrue(bridge.enabled)


class TestExitOvershoot(unittest.TestCase):

    def setUp(self):
        sqlite_store.init_paper_tables()
        self._created_pids = []

    def tearDown(self):
        for pid in self._created_pids:
            paper_engine._positions.pop(pid, None)
            if hasattr(paper_engine, "_open_position_ids"):
                paper_engine._open_position_ids.discard(pid)

    def _stop_pos(self, pid, direction, entry, stop, mark, reason_hint="STOP_LOSS"):
        pos = PaperPosition(
            position_id=pid,
            symbol="BTCUSDT",
            direction=direction,
            notional_usdt=4000.0,
            leverage=5,
            entry_price=entry,
            entry_slippage_bps=1.0,
            entry_fee_usdt=0.8,
            margin_usdt=800.0,
            mark_price=mark,
            stop_loss_price=stop,
            take_profit_price=entry * (1.016 if direction == "LONG" else 0.984),
            strategy_id="STRAT_SWING_MOMENTUM_V1",
            max_hold_ms=5 * 3600 * 1000,
            opened_at_ms=now_utc_ms(),
        )
        paper_engine._positions[pid] = pos
        sqlite_store.upsert_paper_position(pos.to_dict())
        self._created_pids.append(pid)
        return pos

    def test_long_stop_records_positive_overshoot(self):
        pos = self._stop_pos("T-OVR-LONG", "LONG", 80_000.0, 79_520.0, 79_480.0)
        with book_patch("collectors.binance_ws.collector.orderbooks", {pos.symbol: fresh_book(pos.symbol, pos.mark_price - 1, pos.mark_price + 1)}):
            paper_engine._check_sl_tp(pos)
        self.assertEqual(pos.status, "CLOSED")
        self.assertEqual(pos.exit_reason, "STOP_LOSS")
        self.assertIsNotNone(pos.exit_overshoot_bps)
        self.assertGreater(pos.exit_overshoot_bps, 0.0)
        expected = (79_520.0 - pos.exit_price) / 80_000.0 * 10_000.0
        self.assertAlmostEqual(pos.exit_overshoot_bps, expected, places=1)

    def test_short_stop_records_positive_overshoot(self):
        pos = self._stop_pos("T-OVR-SHORT", "SHORT", 80_000.0, 80_480.0, 80_520.0)
        with book_patch("collectors.binance_ws.collector.orderbooks", {pos.symbol: fresh_book(pos.symbol, pos.mark_price - 1, pos.mark_price + 1)}):
            paper_engine._check_sl_tp(pos)
        self.assertEqual(pos.status, "CLOSED")
        self.assertGreater(pos.exit_overshoot_bps, 0.0)

    def test_overshoot_persists_to_sqlite(self):
        pos = self._stop_pos("T-OVR-DB", "LONG", 80_000.0, 79_520.0, 79_480.0)
        with book_patch("collectors.binance_ws.collector.orderbooks", {pos.symbol: fresh_book(pos.symbol, pos.mark_price - 1, pos.mark_price + 1)}):
            paper_engine._check_sl_tp(pos)
        rows = sqlite_store.get_paper_positions(status="CLOSED", desk="ALL", execution_mode="ALL", limit=500)
        row = next(r for r in rows if r["position_id"] == "T-OVR-DB")
        self.assertAlmostEqual(row["exit_overshoot_bps"], pos.exit_overshoot_bps, places=2)

    def test_take_profit_has_no_overshoot(self):
        entry = 80_000.0
        pos = self._stop_pos("T-OVR-TP", "LONG", entry, 79_520.0, entry * 1.0165)
        with book_patch("collectors.binance_ws.collector.orderbooks", {pos.symbol: fresh_book(pos.symbol, pos.mark_price - 1, pos.mark_price + 1)}):
            paper_engine._check_sl_tp(pos)
        self.assertEqual(pos.exit_reason, "TAKE_PROFIT")
        self.assertIsNone(pos.exit_overshoot_bps)


class TestEpoch4(unittest.TestCase):

    def setUp(self):
        sqlite_store.init_paper_tables()

    def test_constant_ordering_and_value(self):
        self.assertGreater(EPOCH_4_START_MS, EPOCH_3_START_MS)
        self.assertEqual(EPOCH_4_START_MS, 1793944030000)  # 2026-11-06 05:47:10 UTC
        self.assertEqual(WD_EPOCH_4, EPOCH_4_START_MS)

    def test_epoch4_filter_excludes_earlier_trades(self):
        base = dict(
            symbol="ETHUSDT", direction="LONG", notional_usdt=1000.0, leverage=5,
            entry_price=3000.0, entry_slippage_bps=0.0, entry_fee_usdt=0.2, margin_usdt=200.0,
            mark_price=3000.0, unrealised_pnl=0.0, funding_paid_usdt=0.0, total_fees_usdt=0.4,
            realised_pnl=1.0, status="CLOSED", exit_reason="TAKE_PROFIT", desk="QUANT",
            execution_mode="LIVE_PAPER", strategy_id="STRAT_SWING_MOMENTUM_V1",
            exit_price=3001.0, exit_slippage_bps=0.0, exit_fee_usdt=0.2,
            stop_loss_price=2970.0, take_profit_price=3048.0, last_funding_at_ms=1,
        )
        sqlite_store.upsert_paper_position({**base, "position_id": "E4-OLD", "opened_at_ms": EPOCH_4_START_MS - 60_000, "closed_at_ms": EPOCH_4_START_MS - 1000})
        sqlite_store.upsert_paper_position({**base, "position_id": "E4-NEW", "opened_at_ms": EPOCH_4_START_MS + 60_000, "closed_at_ms": EPOCH_4_START_MS + 120_000})
        ids = {r["position_id"] for r in sqlite_store.get_paper_positions(desk="ALL", epoch="EPOCH_4", limit=500)}
        self.assertIn("E4-NEW", ids)
        self.assertNotIn("E4-OLD", ids)

    def test_readiness_accepts_epoch4(self):
        from core.readiness import capital_readiness_service
        rep = capital_readiness_service.get_readiness_report(epoch="EPOCH_4")
        self.assertEqual(rep["active_epoch"], "EPOCH_4")
        self.assertEqual(rep["epoch_metadata"]["epoch_start_ms"], EPOCH_4_START_MS)
        self.assertIn("epoch_4", rep)
        self.assertFalse(rep["quant"]["ready_for_real_capital"] and rep["quant"]["trades_count"] < 120)


class TestWatchdogEdgeStructure(unittest.TestCase):

    def _t(self, sym, direction, strat, pnl, fees, reason, over=None):
        return {
            "status": "CLOSED", "execution_mode": "LIVE_PAPER", "desk": "QUANT", "symbol": sym, "direction": direction, "strategy_id": strat,
            "realised_pnl": pnl, "total_fees_usdt": fees, "notional_usdt": 4000.0,
            "entry_fee_usdt": 0.8, "exit_fee_usdt": 0.8, "exit_reason": reason,
            "exit_overshoot_bps": over, "opened_at_ms": 1, "closed_at_ms": 2,
        }

    def test_payoff_direction_and_overshoot(self):
        trades = [
            self._t("BTCUSDT", "LONG", "S4", 30.0, 2.0, "TAKE_PROFIT"),
            self._t("BTCUSDT", "LONG", "S4", -20.0, 2.0, "STOP_LOSS", over=4.0),
            self._t("ETHUSDT", "SHORT", "SH4", -20.0, 2.0, "STOP_LOSS", over=6.0),
            self._t("ETHUSDT", "SHORT", "SH4", 10.0, 2.0, "RATCHET_PROFIT_LOCK", over=0.0),
        ]
        res = analyze_soak_telemetry(trades, 0)
        es = res["edge_structure"]
        self.assertEqual(es["overall"]["n"], 4)
        self.assertAlmostEqual(es["overall"]["avg_win"], 20.0)
        self.assertAlmostEqual(es["overall"]["avg_loss"], -20.0)
        self.assertAlmostEqual(es["payoff_ratio"], 1.0)
        self.assertAlmostEqual(es["breakeven_win_rate_pct"], 50.0)
        self.assertEqual(es["by_direction"]["BTCUSDT LONG"]["n"], 2)
        self.assertEqual(es["by_strategy"]["SH4"]["n"], 2)
        self.assertEqual(es["stop_overshoot"]["samples"], 3)
        self.assertAlmostEqual(es["stop_overshoot"]["avg_bps"], (4.0 + 6.0 + 0.0) / 3)
        self.assertAlmostEqual(es["stop_overshoot"]["max_bps"], 6.0)

    def test_old_rows_without_overshoot_column(self):
        res = analyze_soak_telemetry([self._t("BTCUSDT", "LONG", "S4", 5.0, 1.0, "STOP_LOSS")], 0)
        self.assertEqual(res["edge_structure"]["stop_overshoot"]["samples"], 0)
        self.assertIsNone(res["edge_structure"]["stop_overshoot"]["avg_bps"])


class TestMLDriftAndMetadata(unittest.TestCase):

    def _make_candle_db(self, path: Path, n_futures: int = 1200, add_spot_after: int = 800, gap_at: int = None, flat: bool = False):
        import math, sqlite3
        conn = sqlite3.connect(str(path))
        conn.execute(
            "CREATE TABLE crypto_candles_1m (symbol TEXT, market_type TEXT, open_time_ms INTEGER, "
            "open REAL, high REAL, low REAL, close REAL, volume REAL, "
            "PRIMARY KEY (symbol, market_type, open_time_ms))"
        )
        t0 = 1793000000000
        rows = []
        px = 80000.0
        for i in range(n_futures):
            ts = t0 + i * 60_000
            if gap_at is not None and i >= gap_at:
                ts += 3 * 3600 * 1000  # 3-hour collector outage gap
            if not flat:
                px = 80000.0 + 40.0 * math.sin(i * 0.35) + 15.0 * math.cos(i * 0.17)
            rows.append(("BTCUSDT", "FUTURES", ts, px, px + 5, px - 5, px, 10.0))
            if add_spot_after is not None and i >= add_spot_after:
                # Interleaved SPOT with +8 bps basis jump: must be excluded from Futures drift
                spot_px = px * 0.9992
                rows.append(("BTCUSDT", "SPOT", ts, spot_px, spot_px + 5, spot_px - 5, spot_px, 8.0))
        conn.executemany("INSERT INTO crypto_candles_1m VALUES (?,?,?,?,?,?,?,?)", rows)
        conn.commit()
        conn.close()

    def test_drift_ignores_interleaved_spot_candles(self):
        import json, tempfile
        from unittest.mock import patch
        import ml.retraining_engine as re_mod
        from ml.feature_contract import FEATURE_SCHEMA_VERSION, FEATURE_COLS_V2
        from ml.feature_store import MetaLabelModel

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            db_p = td_p / "candles.db"
            meta_p = td_p / "ml_metadata.json"
            self._make_candle_db(db_p, n_futures=1200, add_spot_after=700)
            champ = MetaLabelModel(
                model_id="m1",
                feature_cols=FEATURE_COLS_V2,
                weights=[0.0] * (len(FEATURE_COLS_V2) + 1),
                means=[0.0] * len(FEATURE_COLS_V2),
                stds=[1.0] * len(FEATURE_COLS_V2),
                feature_schema_version=FEATURE_SCHEMA_VERSION,
                validation_metrics={"oos_roc_auc": 0.56},
            )
            champ.save(td_p / "models" / "meta_model_active.json")
            with patch.object(re_mod, "DATA_DIR", td_p), patch.object(re_mod, "METADATA_FILE", meta_p):
                meta_p.write_text(json.dumps({"status": "DRIFT_ALERT", "active_model_id": "m1"}))
                eng = re_mod.MLRetrainingEngine(db_path=str(db_p))
                drift = eng.calculate_feature_drift()
                self.assertIsNotNone(drift["feature_psi_24h"])
                self.assertLess(drift["feature_psi_24h"], 0.25, f"Spot candles leaked into PSI: {drift}")
                self.assertNotEqual(drift["drift_status"], "DRIFT_ALERT")

                # run_retraining_cycle clears stale DRIFT_ALERT when PSI normalizes and preserves real model_id
                updated = eng.run_retraining_cycle()
                self.assertEqual(updated["status"], "ACTIVE")
                self.assertEqual(updated["active_model_id"], "m1")
                self.assertEqual(updated["training_status"], "INSUFFICIENT_DATA")
                self.assertEqual(updated["dataset_vitals"]["total_bars_evaluated"], 1200)

    def test_drift_handles_gaps_and_flat_tape_without_crashing(self):
        import tempfile
        from unittest.mock import patch
        import ml.retraining_engine as re_mod

        with tempfile.TemporaryDirectory() as td:
            db_gap = Path(td) / "gap.db"
            meta_p = Path(td) / "meta.json"
            self._make_candle_db(db_gap, n_futures=1000, add_spot_after=None, gap_at=850)
            with patch.object(re_mod, "METADATA_FILE", meta_p):
                eng = re_mod.MLRetrainingEngine(db_path=str(db_gap))
                d1 = eng.calculate_feature_drift()
                self.assertLess(d1["feature_psi_24h"], 0.25)

                db_flat = Path(td) / "flat.db"
                self._make_candle_db(db_flat, n_futures=700, add_spot_after=None, flat=True)
                eng2 = re_mod.MLRetrainingEngine(db_path=str(db_flat))
                d2 = eng2.calculate_feature_drift()
                self.assertEqual(d2["drift_status"], "NORMAL")

    def test_drift_does_not_fabricate_0082_on_error(self):
        import sqlite3, tempfile
        from unittest.mock import patch
        import ml.retraining_engine as re_mod

        with tempfile.TemporaryDirectory() as td:
            db_bad = Path(td) / "empty.db"
            sqlite3.connect(str(db_bad)).close()  # missing crypto_candles_1m table
            meta_p = Path(td) / "meta.json"
            with patch.object(re_mod, "METADATA_FILE", meta_p):
                eng = re_mod.MLRetrainingEngine(db_path=str(db_bad))
                d = eng.calculate_feature_drift()
                self.assertEqual(d["drift_status"], "ERROR")
                self.assertIsNone(d["feature_psi_24h"])


if __name__ == "__main__":
    unittest.main()
