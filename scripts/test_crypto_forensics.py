import json
import sqlite3
import unittest

from core.epochs import EPOCH_5_START_MS
from scripts.crypto_forensics import audit, reconcile


class ForensicsTests(unittest.TestCase):
    def setUp(self):
        self.p = dict(position_id='p', candidate_id='c', symbol='BTCUSDT',
                      strategy_id='S5', desk='QUANT', regime='RANGE', direction='SHORT',
                      status='CLOSED', execution_mode='LIVE_PAPER', exit_reason='TAKE_PROFIT',
                      opened_at_ms=EPOCH_5_START_MS, entry_price=100, notional_usdt=200,
                      exit_price=90, entry_fee_usdt=.08, exit_fee_usdt=.072, total_fees_usdt=.152,
                      funding_paid_usdt=-1, realised_pnl=20.848, exit_slippage_bps=2)
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE crypto_paper_positions (' + ','.join(self.p) + ')')
        self.db.executescript("""
            CREATE TABLE crypto_paper_entry_receipts(position_id,receipt_json);
            CREATE TABLE crypto_paper_exit_receipts(position_id,qty,notional,fee);
            CREATE TABLE crypto_paper_funding_receipts(position_id,charge_usdt);
            INSERT INTO crypto_paper_exit_receipts VALUES ('p',1,89,.0356),('p',1,91,.0364);
            INSERT INTO crypto_paper_funding_receipts VALUES ('p',-1);
        """)
        self.db.execute("INSERT INTO crypto_paper_entry_receipts VALUES('p',?)", (json.dumps(self.p),))

    def insert(self, **changes):
        row = dict(self.p, **changes)
        self.db.execute('INSERT INTO crypto_paper_positions VALUES (' + ','.join('?' for _ in row) + ')',
                        tuple(row.values()))

    def test_read_only_half_open_receipts_and_exclusions(self):
        start = EPOCH_5_START_MS
        self.insert()
        self.insert(opened_at_ms=start + 1)
        self.insert(candidate_id='TEST-DISPATCH-1')
        self.insert(execution_mode='LIVE_EXCHANGE')
        self.insert(status='OPEN')
        self.db.execute('PRAGMA query_only=ON')
        result = audit(self.db, start, start + 1)
        self.assertEqual(result['issues'], {})
        self.assertEqual(result['exclusions'], dict(synthetic=1, non_paper=1, non_terminal=1))
        self.assertEqual(len(result['attribution']), 6)
        self.assertEqual(result['attribution'][0]['rebuilt_net'], 20.848)
        self.assertEqual(result['attribution'][0]['epoch'], 'EPOCH_5')

    def test_bad_receipts_and_legacy_refusal(self):
        self.insert(entry_fee_usdt=1, funding_paid_usdt=0, exit_price=89, exit_slippage_bps=None)
        result = audit(self.db, 0, EPOCH_5_START_MS + 1)
        self.assertEqual(set(result['issues']), {'entry_receipt_mismatch','funding_receipt_mismatch',
                         'receipt_value_mismatch','net_mismatch','missing_exit_slippage','fee_total_unverified'})
        self.db.execute('ALTER TABLE crypto_paper_positions RENAME COLUMN execution_mode TO old_mode')
        with self.assertRaises(ValueError):
            audit(self.db, 0, EPOCH_5_START_MS + 1)

    def test_missing_cost_and_long_loss(self):
        self.assertIsNone(reconcile(dict(self.p, exit_fee_usdt=None), None)[0])
        values, flags = reconcile(dict(self.p, direction='LONG', realised_pnl=-19.152), None)
        self.assertEqual(flags, ['no_exit_receipts'])
        self.assertAlmostEqual(values['rebuilt_net'], -19.152)
