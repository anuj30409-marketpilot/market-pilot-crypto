#!/usr/bin/env python3
"""Market Pilot Crypto: Live Soak & Forensic Telemetry Watchdog.

Performs read-only forensic audits of post-deployment trade execution against
the live Oracle VM 2 database (or local mirror):
1. Verifies two-leg Maker fee reduction (2.0 bps Maker vs 4.0 bps Taker on entry AND take-profit exit).
2. Audits exit reasons (verifying STAGNATION_EXIT is 0 and observing STI).
3. Tracks isolated desk metrics for Strong Quant ($10k) and Overmind AI ($10k).
4. Integrates with the 16 Capital Readiness Gates (core/readiness.py) across entry cohorts.

Usage:
    python scripts/soak_telemetry_watchdog.py [--remote] [--epoch 5] [--gates] [--json]
"""
import os
import sys
import json
import sqlite3
import argparse
import datetime
import subprocess
from pathlib import Path
from typing import Dict, List, Any, Optional

# Set safe stdout encoding
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.epochs import (
    ACTIVE_EPOCH, EPOCH_BOUNDS, EPOCH_2_START_MS, EPOCH_3_START_MS,
    EPOCH_4_START_MS, EPOCH_5_START_MS, is_market_paper_trade, paper_desk,
)

# Epoch 1 Deploy: Mon 2026-10-12 13:50:00 UTC
EPOCH_1_START_MS = 1791813000000

DEFAULT_VM2_IP = "129.154.244.236"
DEFAULT_REMOTE_DB = "/home/ubuntu/market-pilot-crypto/data/crypto_research.db"


def ms_to_utc_str(ms: Optional[int]) -> str:
    if not ms:
        return "—"
    try:
        dt = datetime.datetime.fromtimestamp(ms / 1000.0, tz=datetime.timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return str(ms)


def load_trades_from_db(db_path: str, since_ms: int) -> List[Dict[str, Any]]:
    """Reads paper positions opened at or after since_ms."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    query = """
        SELECT * FROM crypto_paper_positions
        WHERE opened_at_ms >= ?
        ORDER BY opened_at_ms DESC
    """
    rows = c.execute(query, (since_ms,)).fetchall()
    trades = [dict(r) for r in rows]
    conn.close()
    return trades


def load_trades_remote(ip: str, remote_db: str, since_ms: int) -> List[Dict[str, Any]]:
    """Executes a read-only query over SSH to Oracle VM 2 and parses JSON output."""
    ssh_key = Path.home() / ".ssh" / "market-pilot-oracle"
    if not ssh_key.exists():
        raise FileNotFoundError(f"SSH private key not found at {ssh_key}")

    python_snippet = f"""
import sqlite3, json
conn = sqlite3.connect('{remote_db}')
conn.row_factory = sqlite3.Row
c = conn.cursor()
rows = c.execute('SELECT * FROM crypto_paper_positions WHERE opened_at_ms >= ? ORDER BY opened_at_ms DESC', ({since_ms},)).fetchall()
trades = [dict(r) for r in rows]
conn.close()
print(json.dumps(trades))
"""
    cmd = [
        "ssh",
        "-i", str(ssh_key),
        "-o", "StrictHostKeyChecking=no",
        f"ubuntu@{ip}",
        "python3 -"
    ]
    res = subprocess.run(cmd, input=python_snippet, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
    trades = json.loads(res.stdout.strip())
    return trades


def load_readiness_remote(ip: str, epoch: str = ACTIVE_EPOCH) -> Dict[str, Any]:
    """Fetches the Capital Readiness report from VM 2 via SSH."""
    ssh_key = Path.home() / ".ssh" / "market-pilot-oracle"
    if not ssh_key.exists():
        return {}

    python_snippet = f"""
import sys, json
sys.path.insert(0, '/home/ubuntu/market-pilot-crypto')
try:
    from core.readiness import capital_readiness_service
    report = capital_readiness_service.get_readiness_report(epoch='{epoch}')
    print(json.dumps(report))
except Exception as e:
    print(json.dumps({{"error": str(e)}}))
"""
    cmd = [
        "ssh",
        "-i", str(ssh_key),
        "-o", "StrictHostKeyChecking=no",
        f"ubuntu@{ip}",
        "python3 -"
    ]
    try:
        res = subprocess.run(cmd, input=python_snippet, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
        return json.loads(res.stdout.strip())
    except Exception:
        return {}


def analyze_soak_telemetry(trades: List[Dict[str, Any]], since_ms: int, readiness_report: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Computes comprehensive institutional telemetry on post-deploy trades with two-leg fee savings."""
    trades = [
        t for t in trades
        if is_market_paper_trade(t) and paper_desk(t.get("desk")) in ("QUANT", "SUPERHUMAN")
    ]
    closed_trades = [t for t in trades if t.get("status") in ("CLOSED", "LIQUIDATED")]
    open_trades = [t for t in trades if t.get("status") == "OPEN"]

    desks = {"QUANT": [], "OVERMIND": []}
    for t in closed_trades:
        if paper_desk(t["desk"]) == "SUPERHUMAN":
            desks["OVERMIND"].append(t)
        else:
            desks["QUANT"].append(t)

    # Auditor Amendment 6: Two-Leg Fee Savings Model
    # Leg 1: Entry fee savings (Taker counterfactual 4.0 bps vs realized entry fee)
    # Leg 2: Exit fee savings on TAKE_PROFIT exits (Taker counterfactual 4.0 bps vs resting Maker limit 2.0 bps)
    total_entry_fees = 0.0
    total_exit_fees = 0.0
    total_notional = 0.0
    maker_entries = 0
    taker_entries = 0
    maker_tp_exits = 0
    entry_bps_list = []
    entry_savings_usd = 0.0
    exit_savings_usd = 0.0

    for t in closed_trades:
        n = float(t.get("notional_usdt") or 0.0)
        e_fee = float(t.get("entry_fee_usdt") or 0.0)
        x_fee = float(t.get("exit_fee_usdt") or 0.0)
        exit_reason = t.get("exit_reason") or "UNKNOWN"

        if n > 0:
            total_notional += n
            total_entry_fees += e_fee
            total_exit_fees += x_fee

            # Leg 1: Entry calculation
            entry_bps = (e_fee / n) * 10_000.0
            entry_bps_list.append(entry_bps)
            counterfactual_entry_fee = n * 0.0004
            entry_savings_usd += max(0.0, counterfactual_entry_fee - e_fee)

            if entry_bps <= 2.5:
                maker_entries += 1
            else:
                taker_entries += 1

            # Leg 2: Exit calculation (TAKE_PROFIT resting limits save 2.0 bps)
            if exit_reason == "TAKE_PROFIT":
                counterfactual_exit_fee = n * 0.0004
                if x_fee > 0:
                    exit_savings = max(0.0, counterfactual_exit_fee - x_fee)
                    exit_savings_usd += exit_savings
                    exit_bps = (x_fee / n) * 10_000.0
                    if exit_bps <= 2.5:
                        maker_tp_exits += 1

    avg_entry_bps = sum(entry_bps_list) / len(entry_bps_list) if entry_bps_list else 0.0
    total_fee_savings_usd = entry_savings_usd + exit_savings_usd

    # Exit Reasons Breakdown & Invariant Audit
    exit_counts = {}
    exit_pnl = {}
    for t in closed_trades:
        reason = t.get("exit_reason") or "UNKNOWN"
        pnl = float(t.get("realised_pnl") or 0.0)
        exit_counts[reason] = exit_counts.get(reason, 0) + 1
        exit_pnl[reason] = exit_pnl.get(reason, 0.0) + pnl

    # S2 Scalper specific metrics
    s2_trades = [t for t in closed_trades if "ORDERBOOK" in (t.get("strategy_id") or "")]
    s2_hold_times_sec = []
    s2_exit_reasons = {}
    for t in s2_trades:
        o = t.get("opened_at_ms") or 0
        c = t.get("closed_at_ms") or 0
        if c > o:
            s2_hold_times_sec.append((c - o) / 1000.0)
        r = t.get("exit_reason") or "UNKNOWN"
        s2_exit_reasons[r] = s2_exit_reasons.get(r, 0) + 1

    # Edge-structure diagnostics: payoff, direction/strategy attribution, stop overshoot
    def _bucket_stats(items: List[Dict[str, Any]]) -> Dict[str, Any]:
        pnls = [float(t.get("realised_pnl") or 0.0) for t in items]
        w = [x for x in pnls if x > 0]
        l = [x for x in pnls if x <= 0]
        gross = sum(float(t.get("realised_pnl") or 0.0) + float(t.get("total_fees_usdt") or 0.0) for t in items)
        return {
            "n": len(items),
            "net": sum(pnls),
            "gross": gross,
            "win_rate_pct": (len(w) / len(items) * 100.0) if items else 0.0,
            "avg_win": (sum(w) / len(w)) if w else 0.0,
            "avg_loss": (sum(l) / len(l)) if l else 0.0,
        }

    by_direction: Dict[str, List[Dict[str, Any]]] = {}
    by_strategy: Dict[str, List[Dict[str, Any]]] = {}
    for t in closed_trades:
        by_direction.setdefault(f"{t.get('symbol', '?')} {t.get('direction', '?')}", []).append(t)
        by_strategy.setdefault(t.get("strategy_id") or "UNKNOWN", []).append(t)

    all_stats = _bucket_stats(closed_trades)
    payoff_ratio = (all_stats["avg_win"] / abs(all_stats["avg_loss"])) if all_stats["avg_loss"] else 0.0
    breakeven_wr_pct = (100.0 / (1.0 + payoff_ratio)) if payoff_ratio > 0 else 0.0

    stop_over = [
        float(t["exit_overshoot_bps"]) for t in closed_trades
        if t.get("exit_reason") in ("STOP_LOSS", "RATCHET_PROFIT_LOCK") and t.get("exit_overshoot_bps") is not None
    ]
    edge_structure = {
        "overall": all_stats,
        "payoff_ratio": payoff_ratio,
        "breakeven_win_rate_pct": breakeven_wr_pct,
        "fees_to_gross_pct": (sum(float(t.get("total_fees_usdt") or 0.0) for t in closed_trades) / all_stats["gross"] * 100.0) if all_stats["gross"] > 0 else None,
        "by_direction": {k: _bucket_stats(v) for k, v in sorted(by_direction.items())},
        "by_strategy": {k: _bucket_stats(v) for k, v in sorted(by_strategy.items())},
        "stop_overshoot": {
            "samples": len(stop_over),
            "avg_bps": (sum(stop_over) / len(stop_over)) if stop_over else None,
            "max_bps": max(stop_over) if stop_over else None,
        },
    }

    desk_stats = {}
    for desk_name, d_trades in desks.items():
        wins = [t for t in d_trades if (t.get("realised_pnl") or 0.0) >= 0.005]
        losses = [t for t in d_trades if (t.get("realised_pnl") or 0.0) <= -0.005]
        bes = [t for t in d_trades if abs(t.get("realised_pnl") or 0.0) < 0.005]

        realised_pnl = sum(t.get("realised_pnl") or 0.0 for t in d_trades)
        fees_paid = sum(t.get("total_fees_usdt") or 0.0 for t in d_trades)
        gross_pnl = realised_pnl + fees_paid

        win_rate = (len(wins) / len(d_trades) * 100.0) if d_trades else 0.0
        gross_wins = sum(t.get("realised_pnl") or 0.0 for t in wins)
        gross_loss_abs = abs(sum(t.get("realised_pnl") or 0.0 for t in losses))
        pf = (gross_wins / gross_loss_abs) if gross_loss_abs > 0 else (1.0 if gross_wins > 0 else 0.0)

        desk_stats[desk_name] = {
            "total_trades": len(d_trades),
            "wins": len(wins),
            "losses": len(losses),
            "bes": len(bes),
            "win_rate_pct": win_rate,
            "realised_pnl": realised_pnl,
            "fees_paid": fees_paid,
            "gross_pnl": gross_pnl,
            "profit_factor": pf,
        }

    return {
        "since_ms": since_ms,
        "since_utc": ms_to_utc_str(since_ms),
        "total_opened": len(trades),
        "open_count": len(open_trades),
        "closed_count": len(closed_trades),
        "desk_stats": desk_stats,
        "fee_analytics": {
            "avg_entry_bps": avg_entry_bps,
            "maker_entries": maker_entries,
            "taker_entries": taker_entries,
            "maker_tp_exits": maker_tp_exits,
            "maker_entry_ratio_pct": (maker_entries / len(closed_trades) * 100.0) if closed_trades else 0.0,
            "entry_savings_usd": entry_savings_usd,
            "exit_savings_usd": exit_savings_usd,
            "total_fee_savings_usd": total_fee_savings_usd,
            "total_fees_paid": total_entry_fees + total_exit_fees,
        },
        "exit_distribution": {
            "counts": exit_counts,
            "pnl": exit_pnl,
            "stagnation_exits": exit_counts.get("STAGNATION_EXIT", 0),
            "sti_exits": exit_counts.get("STRUCTURAL_THESIS_INVALIDATION", 0),
        },
        "edge_structure": edge_structure,
        "s2_scalper": {
            "trade_count": len(s2_trades),
            "avg_hold_sec": sum(s2_hold_times_sec) / len(s2_hold_times_sec) if s2_hold_times_sec else 0.0,
            "exit_reasons": s2_exit_reasons,
        },
        "readiness_report": readiness_report,
    }


def print_report(res: Dict[str, Any]):
    print("=" * 76)
    print("MARKET PILOT CRYPTO: LIVE SOAK & READINESS MONITOR REPORT")
    print("=" * 76)
    print(f"Deployment Horizon:   {res['since_utc']} (Epoch ts: {res['since_ms']})")
    if res.get("until_ms_exclusive") is not None:
        print(f"Entries before:       {ms_to_utc_str(res['until_ms_exclusive'])}")
    print(f"Total Trades Logged:  {res['total_opened']} (Closed: {res['closed_count']}, Active Open: {res['open_count']})")
    print("-" * 76)

    # 1. Desk Performance Breakdown
    print("1. DUAL-DESK ISOLATED PERFORMANCE:")
    for d_name, s in res["desk_stats"].items():
        print(f"  [{d_name} DESK ($10,000 Capital)]")
        print(f"    Trades: {s['total_trades']} | Wins: {s['wins']} | Losses: {s['losses']} | BE: {s['bes']}")
        wr_flag = "[GOOD]" if s["win_rate_pct"] >= 45.0 else ("[WATCH]" if s["win_rate_pct"] >= 35.0 else "[LOW]")
        print(f"    Win Rate:      {wr_flag} {s['win_rate_pct']:.1f}%")
        pnl_flag = "[POS]" if s["realised_pnl"] >= 0 else "[NEG]"
        print(f"    Gross P&L:     ${s['gross_pnl']:+.2f}")
        print(f"    Fees Paid:     ${s['fees_paid']:.2f}")
        print(f"    Net Realised:  {pnl_flag} ${s['realised_pnl']:+.2f}")
        print(f"    Profit Factor: {s['profit_factor']:.2f}x")
        print()

    # 2. Fee Friction & Two-Leg Maker Execution (Auditor Amendment 6)
    fa = res["fee_analytics"]
    print("2. MICROSTRUCTURE & TWO-LEG MAKER FEE FRICTION SAVINGS:")
    maker_flag = "[EXCELLENT]" if fa["maker_entry_ratio_pct"] >= 50.0 else "[MONITORING]"
    print(f"  Maker Entry Ratio:    {maker_flag} {fa['maker_entry_ratio_pct']:.1f}% ({fa['maker_entries']} Maker / {fa['taker_entries']} Taker)")
    print(f"  Avg Entry Friction:   {fa['avg_entry_bps']:.2f} bps (Target: ~2.0 bps Maker vs 4.0 bps Taker)")
    print(f"  Entry Maker Savings:  ${fa['entry_savings_usd']:.2f}")
    print(f"  TP Exit Maker Savings:${fa['exit_savings_usd']:.2f} ({fa['maker_tp_exits']} resting TP limits)")
    print(f"  Total Saved vs Taker: ${fa['total_fee_savings_usd']:.2f} preserved from exchange taker drag")
    print(f"  Total Fees Incurred:  ${fa['total_fees_paid']:.2f}")
    print()

    # 3. Exit Invariant Audit
    ed = res["exit_distribution"]
    print("3. STRATEGY EXIT DISTRIBUTION & INVARIANT AUDIT:")
    stag_alert = "[VIOLATION] Stagnation exits detected!" if ed["stagnation_exits"] > 0 else "[CLEAN] Zero Stagnation Exits (Noise Invariant Protected)"
    print(f"  STAGNATION_EXIT Check:    {stag_alert}")
    print(f"  STI (Structural Thesis):  {ed['sti_exits']} trades cleanly invalidated on regime/flow inversion")
    print("  Exit Reasons Detail:")
    if ed["counts"]:
        for reason, count in sorted(ed["counts"].items(), key=lambda x: x[1], reverse=True):
            pnl = ed["pnl"].get(reason, 0.0)
            pnl_str = f"${pnl:+.2f}"
            print(f"    * {reason:<30} Count: {count:<4} Net P&L: {pnl_str}")
    else:
        print("    * No closed trades yet in active horizon.")
    print()

    # 3b. Edge structure (payoff, direction skew, stop overshoot)
    es = res.get("edge_structure")
    if es and es["overall"]["n"]:
        o = es["overall"]
        print("3b. EDGE STRUCTURE (PAYOFF, DIRECTION SKEW, STOP OVERSHOOT):")
        print(f"  Avg Win / Avg Loss:   ${o['avg_win']:+.2f} / ${o['avg_loss']:+.2f}  (payoff {es['payoff_ratio']:.2f}:1, break-even WR {es['breakeven_win_rate_pct']:.1f}% vs actual {o['win_rate_pct']:.1f}%)")
        if es["fees_to_gross_pct"] is not None:
            print(f"  Fees / Gross Edge:    {es['fees_to_gross_pct']:.0f}%")
        print("  By Symbol/Direction:")
        for k, b in es["by_direction"].items():
            print(f"    * {k:<14} n={b['n']:<4} WR={b['win_rate_pct']:5.1f}% Net=${b['net']:+.2f}")
        print("  By Strategy:")
        for k, b in es["by_strategy"].items():
            print(f"    * {k:<40} n={b['n']:<4} WR={b['win_rate_pct']:5.1f}% Net=${b['net']:+.2f}")
        so = es["stop_overshoot"]
        if so["samples"]:
            print(f"  Stop Overshoot:       avg {so['avg_bps']:.2f} bps / max {so['max_bps']:.2f} bps over {so['samples']} stop exits")
        else:
            print("  Stop Overshoot:       no samples yet (column populated for exits after this release)")
        print()

    # 4. 16 Capital Readiness Gates (if present)
    rr = res.get("readiness_report")
    if rr:
        print("4. CAPITAL READINESS & PROMOTION GATES (INV-CRYPTO-001):")
        print(f"  Overall Status:   {rr.get('overall_status', 'UNKNOWN')} ({rr.get('overall_mode', '')})")
        print(f"  Promotion Policy: {rr.get('promotion_policy', '')}")
        for desk_k in ("quant", "superhuman"):
            d_rep = rr.get(desk_k, {})
            if d_rep:
                badge = d_rep.get("status_badge", "UNKNOWN")
                print(f"  [{desk_k.upper()} DESK]: {badge}")
                metrics = d_rep.get("metrics", {})
                print(f"    Trades: {d_rep.get('trades_count', 0)}/{d_rep.get('trades_required', 120)} | Gates Passed: {d_rep.get('gates_passed', 0)}/{d_rep.get('gates_total', 16)}")
                print(f"    Net Expectancy: ${metrics.get('net_expectancy_usd', 0.0):.4f}/trade | PF: {metrics.get('profit_factor', 0.0):.2f} | WR: {metrics.get('win_rate_pct', 0.0):.1f}%")
        print()

    print("=" * 76)


def main():
    parser = argparse.ArgumentParser(description="Live Soak & Readiness Telemetry Watchdog for Market Pilot Crypto")
    parser.add_argument("--remote", action="store_true", help="Query Oracle VM 2 directly via SSH")
    parser.add_argument("--ip", default=DEFAULT_VM2_IP, help="VM 2 IP address")
    parser.add_argument("--db-path", default=None, help="Local path to crypto_research.db")
    parser.add_argument("--epoch", choices=["1", "2", "3", "4", "5", "all"],
                        default=ACTIVE_EPOCH.split("_")[-1], help="Entry cohort (default 5)")
    parser.add_argument("--since-ms", type=int, default=None, help="Explicit epoch ms override")
    parser.add_argument("--since-hours", type=float, default=None, help="Look back N hours instead of epoch default")
    parser.add_argument("--gates", action="store_true", help="Include live Capital Readiness Gates evaluation")
    parser.add_argument("--json", action="store_true", help="Output raw JSON instead of report")
    parser.add_argument("--output", default=None, help="Atomic output destination path (writes .tmp then renames per Amendment 4)")
    args = parser.parse_args()

    horizon = "ALL_TIME" if args.epoch == "all" else f"EPOCH_{args.epoch}"
    start, end = EPOCH_BOUNDS.get(horizon, (None, None))
    if args.since_ms is not None or args.since_hours is not None:
        end = None
        if args.gates:
            parser.error("--gates requires a named cohort, not a custom lookback")
    if args.since_ms is not None:
        since_ms = args.since_ms
    elif args.since_hours is not None:
        since_ms = int((datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=args.since_hours)).timestamp() * 1000)
    else:
        since_ms = start or 0

    trades = []
    readiness_report = None

    if args.remote:
        trades = load_trades_remote(args.ip, DEFAULT_REMOTE_DB, since_ms)
        if args.gates:
            readiness_report = load_readiness_remote(args.ip, epoch=horizon)
    else:
        db_path = args.db_path
        if not db_path:
            candidates = [
                Path("data/crypto_research.db"),
                Path("data/crypto_research_vm2.db"),
                Path(DEFAULT_REMOTE_DB),
            ]
            for c in candidates:
                if c.exists():
                    db_path = str(c)
                    break
        if not db_path or not os.path.exists(db_path):
            print(f"Local database not found. Defaulting to remote Oracle VM 2 query ({args.ip})...", file=sys.stderr)
            trades = load_trades_remote(args.ip, DEFAULT_REMOTE_DB, since_ms)
            if args.gates:
                readiness_report = load_readiness_remote(args.ip, epoch=horizon)
        else:
            trades = load_trades_from_db(db_path, since_ms)
            if args.gates:
                try:
                    from config.settings import settings
                    if Path(db_path).resolve() != Path(settings.DB_FILE).resolve():
                        parser.error("--gates requires the configured ledger to avoid mixing databases")
                    from core.readiness import capital_readiness_service
                    readiness_report = capital_readiness_service.get_readiness_report(epoch=horizon)
                except Exception:
                    readiness_report = None

    if end is not None:
        trades = [t for t in trades if t["opened_at_ms"] < end]
    res = analyze_soak_telemetry(trades, since_ms, readiness_report=readiness_report)
    res["until_ms_exclusive"] = end

    if args.output:
        out_p = Path(args.output)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        tmp_p = out_p.with_suffix(f".tmp.{os.getpid()}")
        with open(tmp_p, "w") as f:
            json.dump(res, f, indent=2)
        os.replace(tmp_p, out_p)
        print(f"Atomic telemetry snapshot saved to {out_p}")

    if args.json:
        print(json.dumps(res, indent=2))
    elif not args.output:
        print_report(res)


if __name__ == "__main__":
    main()
