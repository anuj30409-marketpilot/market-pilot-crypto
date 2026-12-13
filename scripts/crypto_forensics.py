"""Read-only paper audit. Run python -m scripts.crypto_forensics DATABASE.

Select entries and candidate decisions in [start_ms, end_ms). Outcomes are as
of the database snapshot, including later exits. This is not an as-of replay.
"""
import argparse
import json
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing
from math import isclose, isfinite
from pathlib import Path

from core.epochs import EPOCH_STARTS, is_market_paper_trade, paper_desk
from scripts.crypto_funnel import summarize_funnel


def epoch_at(ms):
    return max((name for name, start in EPOCH_STARTS.items() if start <= ms),
               key=EPOCH_STARTS.get, default="EPOCH_1")


def reconcile(p, receipts):
    """Rebuild from executed prices. Spread, gap and book impact are embedded."""
    issues = []
    fields = ('entry_price', 'exit_price', 'notional_usdt', 'entry_fee_usdt',
              'exit_fee_usdt', 'funding_paid_usdt', 'realised_pnl')
    if (any(not isinstance(p.get(k), (int, float)) or not isfinite(p[k]) for k in fields)
            or min(p['entry_price'], p['exit_price'], p['notional_usdt']) <= 0
            or min(p['entry_fee_usdt'], p['exit_fee_usdt']) < 0
            or p['direction'] not in ('LONG', 'SHORT')):
        return None, ['invalid_accounting_inputs']
    qty = p['notional_usdt'] / p['entry_price']
    gross = (1 if p['direction'] == 'LONG' else -1) * qty * (p['exit_price'] - p['entry_price'])
    fees = p['entry_fee_usdt'] + p['exit_fee_usdt']
    net = gross - fees - p['funding_paid_usdt']
    if abs(net - p['realised_pnl']) > 0.01:
        issues.append('net_mismatch')
    if p.get('total_fees_usdt') is None or abs(fees - p['total_fees_usdt']) > 0.01:
        issues.append('fee_total_unverified')
    if not receipts:
        issues.append('no_exit_receipts')
    else:
        q, value, cost = receipts
        if not isclose(q, qty, abs_tol=1e-12, rel_tol=1e-12):
            issues.append('receipt_quantity_mismatch')
        if abs(value - qty * p['exit_price']) > 0.01:
            issues.append('receipt_value_mismatch')
        if abs(cost - p['exit_fee_usdt']) > 0.01:
            issues.append('receipt_fee_mismatch')
    if p.get('exit_slippage_bps') is None:
        issues.append('missing_exit_slippage')
    return dict(gross=gross, fees=fees, funding=p['funding_paid_usdt'],
                rebuilt_net=net, recorded_net=p['realised_pnl'],
                wins=int(p['realised_pnl'] > 0)), issues


def receipt_flags(conn, p, tables):
    flags = []
    entry = None
    if 'crypto_paper_entry_receipts' in tables:
        entry = conn.execute("SELECT receipt_json FROM crypto_paper_entry_receipts WHERE position_id=?",
                             (p['position_id'],)).fetchone()
    if not entry:
        flags.append('no_entry_receipt')
    else:
        try:
            record = json.loads(entry[0])
            fields = ('position_id', 'candidate_id', 'symbol', 'direction', 'strategy_id',
                      'entry_price', 'entry_fee_usdt', 'notional_usdt')
            if any(record[k] != p[k] for k in fields):
                flags.append('entry_receipt_mismatch')
        except (ValueError, KeyError, TypeError):
            flags.append('invalid_entry_receipt')
    if 'crypto_paper_funding_receipts' in tables:
        charge = conn.execute("SELECT SUM(charge_usdt) FROM crypto_paper_funding_receipts WHERE position_id=?",
                              (p['position_id'],)).fetchone()[0]
        if p['funding_paid_usdt'] is None or abs((charge or 0) - p['funding_paid_usdt']) > 0.01:
            flags.append('funding_receipt_mismatch')
    else:
        flags.append('no_funding_table')
    return flags


def audit(conn, start, end, *, legacy=False):
    if not 0 <= start < end:
        raise ValueError('Require 0 <= start_ms < end_ms')
    columns = {c[1] for c in conn.execute('PRAGMA table_info(crypto_paper_positions)')}
    if not columns:
        raise ValueError('No paper ledger')
    unverified = 'execution_mode' not in columns
    if unverified and not legacy:
        raise ValueError('No execution_mode. Use --legacy-unverified only for historical diagnostics.')
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    versions = {}
    if 'crypto_candidate_ledger' in tables:
        versions = dict(conn.execute("""SELECT c.candidate_id, c.engine_version
            FROM crypto_paper_positions p JOIN crypto_candidate_ledger c ON p.candidate_id=c.candidate_id
            WHERE p.opened_at_ms>=? AND p.opened_at_ms<?""", (start, end)))
    groups = defaultdict(Counter)
    exclusions, issues = Counter(), Counter()
    exceptions = []
    query = """SELECT * FROM crypto_paper_positions WHERE opened_at_ms >= ?
               AND opened_at_ms < ? ORDER BY opened_at_ms, position_id"""
    cursor = conn.execute(query, (start, end))
    names = [c[0] for c in cursor.description]
    for row in cursor:
        p = dict(zip(names, row))
        if not unverified and p['execution_mode'] != 'LIVE_PAPER':
            exclusions['non_paper'] += 1
            continue
        if not is_market_paper_trade(dict(p, execution_mode='LIVE_PAPER') if unverified else p):
            exclusions['synthetic'] += 1
            continue
        if p['status'] not in ('CLOSED', 'LIQUIDATED'):
            exclusions['non_terminal'] += 1
            continue
        receipts = None
        if 'crypto_paper_exit_receipts' in tables:
            receipts = conn.execute("""SELECT SUM(qty),SUM(notional),SUM(fee)
                FROM crypto_paper_exit_receipts WHERE position_id=? GROUP BY position_id""",
                                    (p['position_id'],)).fetchone()
        amounts, flags = reconcile(p, receipts)
        flags.extend(receipt_flags(conn, p, tables))
        if flags:
            issues.update(flags)
            exceptions.append(dict(position_id=p['position_id'], issues=flags))
        desk = paper_desk(p['desk'])
        prefix = (epoch_at(p['opened_at_ms']), desk, p['strategy_id'])
        p['engine_version'] = versions.get(p.get('candidate_id'))
        for field in ('overall', 'symbol', 'direction', 'regime', 'exit_reason', 'engine_version'):
            bucket = groups[(*prefix, field, 'ALL' if field == 'overall' else (p.get(field) or 'UNKNOWN'))]
            bucket['closed'] += 1
            if amounts:
                bucket['accounted'] += 1
                bucket.update(amounts)
    rows = []
    for (epoch, desk, strategy, field, value), totals in groups.items():
        rows.append(dict(epoch=epoch, desk=desk, strategy=strategy, dimension=field, value=value,
                         **{k: round(v, 8) for k, v in totals.items()}))
    return dict(window_ms=[start, end], execution_mode_verified=not unverified,
                epoch_starts_ms=EPOCH_STARTS, exclusions=exclusions,
                issues=issues, exceptions=exceptions, attribution=rows,
                funnel=summarize_funnel(conn, start, end))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--start-ms', type=int, default=0)
    parser.add_argument('--end-ms', type=int, default=int(time.time() * 1000))
    parser.add_argument('--legacy-unverified', action='store_true')
    args = parser.parse_args()
    uri = args.database.resolve(strict=True).as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        result = audit(conn, args.start_ms, args.end_ms, legacy=args.legacy_unverified)
    print(json.dumps(result, allow_nan=False, indent=2))


if __name__ == '__main__':
    main()
