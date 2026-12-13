import json
import sqlite3
import unittest

from scripts.crypto_funnel import summarize_funnel


class FunnelTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("""CREATE TABLE crypto_candidate_ledger(
            candidate_id, timestamp_ms, strategy_id, symbol, origin, signal_decision,
            decision, dispatch_status, dispatch_reason, rejection_codes)""")

    def add(self, ident, signal="ACCEPT", status="EXECUTED", reason=None,
            codes=None, strategy="SH1", ts=10):
        final = "REJECT" if status == "REJECTED" or signal != "ACCEPT" else "ACCEPT"
        self.db.execute("INSERT INTO crypto_candidate_ledger VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (ident, ts, strategy, "BTCUSDT", "SUPERHUMAN", signal, final,
                         status, reason, codes))

    def test_verified_fill_and_overwritten_decision(self):
        self.db.executescript("""
            CREATE TABLE crypto_paper_positions(position_id,candidate_id,symbol,
                strategy_id,execution_mode,desk,qty_base,exit_reason);
            CREATE TABLE crypto_paper_entry_receipts(position_id);
            INSERT INTO crypto_paper_positions VALUES
              (1,'ok','BTCUSDT','SH1','LIVE_PAPER','OVERMIND',1,NULL),
              (2,'wrong','BTCUSDT','SH1','LIVE_PAPER','QUANT',1,NULL),
              (3,'missing','BTCUSDT','SH1','LIVE_PAPER','OVERMIND',1,NULL);
            INSERT INTO crypto_paper_entry_receipts VALUES(1),(2);
        """)
        for ident in ("ok", "wrong", "missing"):
            self.add(ident)
        self.add("low", status="REJECTED", reason="INSUFFICIENT_NET_EDGE_2.3BPS_LT_10BPS")
        self.add("no", "REJECT", "NOT_DISPATCHED", codes='["REJECT_FIRST","REJECT_SECOND"]')
        self.add("legacy", None, "REJECTED")
        self.db.execute("PRAGMA query_only=ON")
        result = json.loads(json.dumps(summarize_funnel(self.db, 10, 11)))
        t = result["total"]
        self.assertEqual(t, result["by_strategy"]["SH1"])
        self.assertEqual((t["observed"], t["accepted"], t["rejected"], t["unknown_signal"]),
                         (6, 4, 1, 1))
        self.assertEqual((t["filled"], t["accepted_without_verified_fill"]), (1, 3))
        self.assertEqual(t["signal_reasons"], {"REJECT_FIRST": 1})
        self.assertEqual(t["dispatch_reasons"], {"INSUFFICIENT_NET_EDGE": 1, "UNKNOWN": 1})

    def test_scope_and_missing_evidence(self):
        self.add("TEST-DISPATCH-123")
        self.add("CAND-TEST-1")
        self.add("before", ts=9)
        self.add("after", ts=11)
        self.add("unknown", "REJECT", "NOT_DISPATCHED", codes="malformed")
        self.add("failed", status="FAILED", reason="untrusted private error")
        s5 = "STRAT_QUANT_HTF_SQUEEZE_V1"
        self.add("CAND-S5-1H-BTCUSDT-1800000000000", strategy=s5)
        self.add("CAND-S5-HOUR-BTCUSDT-1800000000000", strategy=s5)
        result = summarize_funnel(self.db, 10, 11)
        self.assertFalse(result["receipt_tables_available"])
        self.assertEqual(result["excluded_synthetic"], 2)
        self.assertEqual(result["excluded_noncanonical_s5"], 1)
        self.assertEqual(result["total"]["observed"], 3)
        self.assertEqual(result["total"]["filled"], 0)
        self.assertEqual(result["total"]["signal_reasons"], {"UNKNOWN": 1})
        self.assertEqual(result["total"]["dispatch_reasons"], {"OTHER": 1})
        self.assertEqual(result["by_strategy"][s5]["dispatch"], {"EXECUTED": 1})
        with self.assertRaises(ValueError):
            summarize_funnel(self.db, 11, 11)
