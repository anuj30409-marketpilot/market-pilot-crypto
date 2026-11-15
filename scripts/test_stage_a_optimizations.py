#!/usr/bin/env python3
"""Stage A optimization verification tests for market-pilot-crypto."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from api.server import _get_live_merged_feed_statuses
from collectors.binance_ws import BinanceStreamCollector
from collectors.derivatives import DerivativesEngine
from collectors.kline_rest_fallback import KlineRestFallback
from core.clock import now_utc_ms
from core.contracts import CandidateRecord
from core.state_machine import FeedState
from execution.parity import CrossVenueParityEngine
import ml.retraining_engine as re_mod
from ml.feature_contract import FEATURE_SCHEMA_VERSION, FEATURE_COLS_V2
from ml.feature_store import MetaLabelModel
from paper.paper_engine import PaperEngine, PaperPosition
from storage.sqlite_store import SQLiteStore


def _make_candidate(cid: str, ts_ms: int, decision: str = "REJECT") -> CandidateRecord:
    return CandidateRecord(
        candidate_id=cid,
        timestamp_ms=ts_ms,
        symbol="BTCUSDT",
        origin="QUANT",
        strategy_id="STRAT_SWING_MOMENTUM_V1",
        strategy_version="1.0.0",
        feature_version="1.0",
        parameter_version="1.0",
        engine_version="v1",
        model_version="m1",
        signal_version="s1",
        decision=decision,
        decision_reason="ACCEPT_SIGNAL" if decision == "ACCEPT" else "REJECT_TEST",
        signal_score=0.75 if decision == "ACCEPT" else 0.1,
        expected_edge_bps=12.0 if decision == "ACCEPT" else 0.0,
        estimated_cost_bps=8.0,
        expected_net_edge_bps=4.0 if decision == "ACCEPT" else -8.0,
        regime="TREND",
        rejection_codes=[] if decision == "ACCEPT" else ["REJECT_TEST"],
        conversion_rate_applied=89.5,
        research_venue="BINANCE",
        execution_venue="DELTA_INDIA",
        created_at_iso="2026-11-15T00:00:00+00:00",
    )


class TestStageACryptoOptimizations(unittest.TestCase):

    def test_indexes_eliminate_full_table_sort_scans(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "idx.db"
            st = SQLiteStore(db_path=db_path)
            st.init_paper_tables()
            with st._get_connection() as conn:
                q1 = [
                    r["detail"]
                    for r in conn.execute(
                        "EXPLAIN QUERY PLAN SELECT * FROM crypto_candidate_ledger ORDER BY timestamp_ms DESC LIMIT 50"
                    ).fetchall()
                ]
                q2 = [
                    r["detail"]
                    for r in conn.execute(
                        "EXPLAIN QUERY PLAN SELECT * FROM crypto_paper_positions WHERE status='OPEN' ORDER BY opened_at_ms DESC"
                    ).fetchall()
                ]
            self.assertFalse(any("TEMP B-TREE" in d for d in q1), q1)
            self.assertFalse(any("TEMP B-TREE" in d for d in q2), q2)

    def test_batch_candidate_insert_matches_single_insert_rows(self):
        with tempfile.TemporaryDirectory() as td:
            st_single = SQLiteStore(db_path=Path(td) / "single.db")
            st_batch = SQLiteStore(db_path=Path(td) / "batch.db")
            cands = [
                _make_candidate("C-1", 1794000000000, "REJECT"),
                _make_candidate("C-2", 1794000060000, "ACCEPT"),
                _make_candidate("C-3", 1794000120000, "REJECT"),
            ]
            for c in cands:
                st_single.insert_candidate(c)
            st_batch.insert_candidates_batch(cands)

            r_single = st_single.get_candidates(limit=10)
            r_batch = st_batch.get_candidates(limit=10)
            self.assertEqual(r_single, r_batch)

    def test_feed_status_transitions_immediate_and_ticks_batched(self):
        with tempfile.TemporaryDirectory() as td:
            st = SQLiteStore(db_path=Path(td) / "feeds.db")
            col = BinanceStreamCollector()
            with patch("collectors.binance_ws.sqlite_store", st), patch("api.server.sqlite_store", st), patch(
                "api.server.collector", col
            ):
                base_ms = now_utc_ms()
                # First event hits state change (None -> (NORMAL, 0)), flushing immediately
                col._record_feed_activity("BTCUSDT", base_ms, base_ms + 5)
                rows = st.get_all_feed_statuses()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["last_event_time_ms"], base_ms)

                # Subsequent tick buffers cleanly and is visible immediately in live /feeds merge
                col._record_feed_activity("BTCUSDT", base_ms + 1000, base_ms + 1005)
                self.assertIn("BTCUSDT", col._dirty_feeds)
                live_merged = _get_live_merged_feed_statuses()
                btc_row = next(r for r in live_merged if r["symbol"] == "BTCUSDT")
                self.assertEqual(btc_row["last_event_time_ms"], base_ms + 1000)

                # Batch flush persists buffered tick and clears dirty set
                flushed = col.flush_feed_statuses_sync()
                self.assertEqual(flushed, 1)
                self.assertEqual(len(col._dirty_feeds), 0)
                db_btc = next(r for r in st.get_all_feed_statuses() if r["symbol"] == "BTCUSDT")
                self.assertEqual(db_btc["last_event_time_ms"], base_ms + 1000)

                # Gap jump triggers immediate transition persistence
                col.feed_statuses["BTCUSDT"].state = FeedState.DEGRADED
                col._record_feed_activity("BTCUSDT", base_ms + 2000, base_ms + 2005)
                self.assertNotIn("BTCUSDT", col._dirty_feeds)
                db_btc2 = next(r for r in st.get_all_feed_statuses() if r["symbol"] == "BTCUSDT")
                self.assertEqual(db_btc2["state"], "DEGRADED")

    def test_paper_engine_open_index_syncs_external_mutations(self):
        eng = PaperEngine.__new__(PaperEngine)
        eng._positions = {}
        eng._open_position_ids = set()
        eng._synced_positions_len = 0

        for idx in range(50):
            eng._positions[f"CLOSED-{idx}"] = PaperPosition(
                position_id=f"CLOSED-{idx}",
                symbol="BTCUSDT",
                direction="LONG",
                notional_usdt=1000.0,
                entry_price=80000.0,
                margin_usdt=200.0,
                status="CLOSED",
                closed_at_ms=1794000000000,
                realised_pnl=1.0,
            )
        open_pos = PaperPosition(
            position_id="OPEN-EXT-1",
            symbol="BTCUSDT",
            direction="LONG",
            notional_usdt=1000.0,
            entry_price=80000.0,
            margin_usdt=200.0,
            status="OPEN",
        )
        eng._positions["OPEN-EXT-1"] = open_pos
        active = eng._get_open_positions_unlocked()
        self.assertEqual([p.position_id for p in active], ["OPEN-EXT-1"])

        open_pos.status = "CLOSED"
        self.assertEqual(eng._get_open_positions_unlocked(), [])

    def test_persistent_http_clients_are_loop_safe(self):
        parity = CrossVenueParityEngine()
        fallback = KlineRestFallback()
        deriv = DerivativesEngine()

        async def _use_and_close():
            c1 = parity._get_http_client()
            c2 = parity._get_http_client()
            self.assertIs(c1, c2)
            f1 = fallback._get_http_client()
            d1 = deriv._get_http_client()
            self.assertFalse(f1.is_closed)
            self.assertFalse(d1.is_closed)
            await parity.aclose()
            await fallback.aclose()
            await deriv.aclose()

        asyncio.run(_use_and_close())
        asyncio.run(_use_and_close())

    def test_ml_inprocess_retrain_optout_preserves_active_champion(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            meta_p = td_p / "ml_metadata.json"
            champ = MetaLabelModel(
                model_id="champ_keep",
                feature_cols=FEATURE_COLS_V2,
                weights=[0.0] * (len(FEATURE_COLS_V2) + 1),
                means=[0.0] * len(FEATURE_COLS_V2),
                stds=[1.0] * len(FEATURE_COLS_V2),
                feature_schema_version=FEATURE_SCHEMA_VERSION,
                validation_metrics={"oos_roc_auc": 0.58},
            )
            champ.save(td_p / "models" / "meta_model_active.json")
            with patch.dict(os.environ, {"CRYPTO_ALLOW_INPROCESS_RETRAIN": "false"}), patch.object(
                re_mod, "DATA_DIR", td_p
            ), patch.object(re_mod, "METADATA_FILE", meta_p):
                eng = re_mod.MLRetrainingEngine(db_path=str(td_p / "missing.db"))
                res = eng.run_retraining_cycle(trigger_source="TEST")
                self.assertEqual(res["training_status"], "DEFERRED_OFFBOX")
                self.assertEqual(res["active_model_id"], "champ_keep")


if __name__ == "__main__":
    unittest.main()
