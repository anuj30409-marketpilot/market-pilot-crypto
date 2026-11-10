#!/usr/bin/env python3
"""Read-only research: stop-path excursion replay, completed-bar entry timing, HTF-trend direction skew.

EXPLORATORY & IN-SAMPLE. Output informs hypotheses only. Per FM-5 no strategy parameter may change before
N >= 100 closed trades in the active epoch; per FM-1 nothing here is a licence to loosen gates.

Stdlib only (runs locally or piped to VM2):
  python3 scripts/research_excursion_replay.py --db data/crypto_research.db
  ssh ubuntu@VM2 'python3 - --db /home/ubuntu/market-pilot-crypto/data/crypto_research.db' < scripts/research_excursion_replay.py

Sections
  1. MFE/MAE of closed trades (1m OHLC path between open and close) incl. "round-trip losers" (stopped trades that
     were once +X bps in profit) and continuation left on the table after ratchet locks.
  2. Counterfactual replay of the SL / TP / time-stop / ratchet path on 1m candles (CURRENT vs NO_RATCHET vs variants).
     Fidelity check: replayed-CURRENT vs actual PnL is reported. Conservative intrabar ordering: stop first.
  3. Entry timing within the 15m bar, pre vs post EPOCH_4 (completed-bar filter delays signals to bar boundaries).
  4. Direction x HTF trend (4h EMA9 vs EMA21 on 1m-derived bars) outcome table.
"""
import argparse
import math
import sqlite3
import statistics
from collections import defaultdict
from typing import Dict, List, Optional, Tuple

EPOCH_2_START_MS = 1793095000000
EPOCH_4_START_MS = 1793944030000
TAKER_BPS = 4.0
MAKER_BPS = 2.0

# Production ratchet tiers (paper/paper_engine.py): (trigger_bps, lock_bps)
CURRENT_TIERS = [(80.0, 35.0), (95.0, 60.0), (140.0, 100.0)]
VARIANTS = {
    "CURRENT(+80/35,+95/60,+140/100)": CURRENT_TIERS,
    "NO_RATCHET": [],
    "TIER1_AT_+100/50": [(100.0, 50.0), (120.0, 70.0), (140.0, 100.0)],
    "TIER1_AT_+120/60": [(120.0, 60.0), (140.0, 100.0)],
}
SHORT_HORIZON = {"STRAT_ORDERBOOK_MOMENTUM_V1", "STRAT_SUPERHUMAN_CROSS_VENUE_V1", "STRAT_SUPERHUMAN_VOLATILITY_EXPANSION_V1"}


def wilson(k: int, n: int, z: float = 1.96) -> Tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (100 * (c - h), 100 * (c + h))


def load_candles(conn, symbol: str, start_ms: int, end_ms: int) -> List[Tuple[int, float, float, float, float]]:
    rows = conn.execute(
        "SELECT open_time_ms, open, high, low, close FROM crypto_candles_1m "
        "WHERE symbol=? AND market_type='FUTURES' AND open_time_ms>=? AND open_time_ms<=? ORDER BY open_time_ms",
        (symbol, start_ms, end_ms),
    ).fetchall()
    return [(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in rows]


def favorable_bps(direction: str, entry: float, px: float) -> float:
    return ((px - entry) / entry * 1e4) if direction == "LONG" else ((entry - px) / entry * 1e4)


def excursion(direction: str, entry: float, candles) -> Tuple[float, float]:
    mfe, mae = 0.0, 0.0
    for _, o, h, l, c in candles:
        best = favorable_bps(direction, entry, h if direction == "LONG" else l)
        worst = favorable_bps(direction, entry, l if direction == "LONG" else h)
        mfe = max(mfe, best)
        mae = min(mae, worst)
    return mfe, mae


def replay(trade: dict, candles, tiers, sl_bps: float) -> Optional[Tuple[float, str]]:
    """Returns (net_pnl_usd, reason) for one trade under a ratchet-tier variant. None if no candle path."""
    if not candles:
        return None
    d, entry, notional = trade["direction"], trade["entry_price"], trade["notional_usdt"]
    tp_bps = abs(trade["take_profit_price"] - entry) / entry * 1e4 if trade["take_profit_price"] else 160.0
    max_hold_ms = int(trade["max_hold_ms"] or 5 * 3600 * 1000)
    ceiling_ms = min(int(max_hold_ms * 2.5), 24 * 3600 * 1000)
    ratchets_on = bool(tiers) and trade["strategy_id"] not in SHORT_HORIZON and tp_bps > 60.0
    stop_bps = -sl_bps  # signed favorable-bps level of the stop
    entry_fee = trade["entry_fee_usdt"] or 0.0
    t0 = trade["opened_at_ms"]

    def pnl(exit_bps: float, fee_bps: float) -> float:
        return notional * exit_bps / 1e4 - entry_fee - notional * fee_bps / 1e4

    for ts, o, h, l, c in candles:
        elapsed = ts - t0
        worst = favorable_bps(d, entry, l if d == "LONG" else h)
        best = favorable_bps(d, entry, h if d == "LONG" else l)
        # 1) stop first (conservative)
        if worst <= stop_bps:
            reason = "RATCHET_PROFIT_LOCK" if stop_bps > 0 else "STOP_LOSS"
            return pnl(stop_bps, TAKER_BPS), reason
        # 2) take-profit
        if best >= tp_bps:
            return pnl(tp_bps, MAKER_BPS), "TAKE_PROFIT"
        # 3) ratchets from favorable extreme
        if ratchets_on:
            for trig, lock in tiers:
                if best >= trig and stop_bps < lock:
                    stop_bps = lock
        # 4) time stop with floating-runner exemption
        if elapsed >= max_hold_ms:
            fl = favorable_bps(d, entry, c)
            armored = ratchets_on and (stop_bps >= 20.0 or fl >= 35.0)
            if armored:
                if stop_bps < 20.0:
                    stop_bps = 20.0
                if elapsed >= ceiling_ms:
                    return pnl(fl, TAKER_BPS), "RUNNER_MAX_HOLD_CEILING"
            else:
                return pnl(fl, TAKER_BPS), "TIME_STOP"
    return None  # path ended (still open at data end)


def build_htf_trend(conn, symbol: str, lo_ms: int, hi_ms: int):
    """4h bars from 1m candles; returns sorted list of (bar_close_ms, ema9, ema21) using completed bars only."""
    bars: Dict[int, float] = {}
    for ts, o, h, l, c in load_candles(conn, symbol, lo_ms - 8 * 24 * 3600 * 1000, hi_ms):
        bars[ts // (4 * 3600 * 1000)] = c  # last 1m close in the bucket
    ids = sorted(bars)
    out = []
    e9 = e21 = None
    for i in ids:
        px = bars[i]
        e9 = px if e9 is None else e9 + (px - e9) * 2 / 10
        e21 = px if e21 is None else e21 + (px - e21) * 2 / 22
        out.append(((i + 1) * 4 * 3600 * 1000, e9, e21))
    return out


def htf_state_at(trend, ts_ms: int) -> Optional[str]:
    state = None
    for close_ms, e9, e21 in trend:
        if close_ms <= ts_ms:
            state = "UP" if e9 > e21 else "DOWN"
        else:
            break
    return state


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/crypto_research.db")
    ap.add_argument("--since-ms", type=int, default=EPOCH_2_START_MS)
    args = ap.parse_args()

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    trades = [dict(r) for r in conn.execute(
        "SELECT * FROM crypto_paper_positions WHERE status='CLOSED' AND execution_mode='LIVE_PAPER' AND opened_at_ms>=? "
        "AND (exit_reason IS NULL OR exit_reason NOT IN ('TEST_CLOSE','TEST_DISPATCH','ADMIN_PURGE')) ORDER BY opened_at_ms",
        (args.since_ms,),
    )]
    print(f"Loaded {len(trades)} closed LIVE_PAPER trades since {args.since_ms}")
    if not trades:
        return

    # Load each trade's path out to its hold ceiling (min(2.5 x max_hold, 24h)) so counterfactual variants that hold
    # longer than the actual exit are not truncated at the actual close.
    path: Dict[str, list] = {}
    for t in trades:
        hold = int(t["max_hold_ms"] or 5 * 3600 * 1000)
        ceil_ms = min(int(hold * 2.5), 24 * 3600 * 1000)
        end_ms = max(t["closed_at_ms"], t["opened_at_ms"] + ceil_ms) + 60_000
        path[t["position_id"]] = load_candles(conn, t["symbol"], t["opened_at_ms"] - 60_000, end_ms)

    # Per-strategy planned stop distance (median of untouched STOP_LOSS exits)
    sl_by_strat: Dict[str, float] = {}
    tmp = defaultdict(list)
    for t in trades:
        if t["exit_reason"] == "STOP_LOSS" and t["stop_loss_price"]:
            tmp[t["strategy_id"]].append(abs(t["stop_loss_price"] - t["entry_price"]) / t["entry_price"] * 1e4)
    for k, v in tmp.items():
        sl_by_strat[k] = statistics.median(v)
    default_sl = statistics.median([x for v in tmp.values() for x in v]) if tmp else 61.0

    # ---- 1. Excursions ----------------------------------------------------------------------------------------
    print("\n=== 1. MFE / MAE (bps, 1m OHLC path while open) ===")
    ex = {}
    for t in trades:
        ex[t["position_id"]] = excursion(t["direction"], t["entry_price"], [c for c in path[t["position_id"]] if t["opened_at_ms"] - 60_000 <= c[0] <= t["closed_at_ms"]])
    by_reason = defaultdict(list)
    for t in trades:
        by_reason[t["exit_reason"]].append(ex[t["position_id"]])
    print(f"{'exit_reason':<34}{'n':>4}{'avgMFE':>9}{'avgMAE':>9}")
    for r, v in sorted(by_reason.items(), key=lambda kv: -len(kv[1])):
        print(f"{r:<34}{len(v):>4}{statistics.mean(x[0] for x in v):>9.1f}{statistics.mean(x[1] for x in v):>9.1f}")
    stops = [t for t in trades if t["exit_reason"] == "STOP_LOSS"]
    print(f"\nStopped trades: {len(stops)}  (round-trip losers = once in profit before the stop)")
    for thr in (20, 40, 60, 80):
        k = sum(1 for t in stops if ex[t["position_id"]][0] >= thr)
        print(f"  MFE >= +{thr:>3} bps before stop: {k:>3}/{len(stops)} ({100*k/max(1,len(stops)):.0f}%)")
    locks = [t for t in trades if t["exit_reason"] == "RATCHET_PROFIT_LOCK"]
    left = []
    for t in locks:
        after = [c for c in path[t["position_id"]] if c[0] > t["closed_at_ms"]]
        end = t["opened_at_ms"] + int((t["max_hold_ms"] or 5 * 3600 * 1000))
        after = [c for c in after if c[0] <= end]
        if after:
            left.append(excursion(t["direction"], t["entry_price"], after)[0])
    if left:
        tp_n = sum(1 for t, m in zip(locks, left) if m >= abs(t["take_profit_price"] - t["entry_price"]) / t["entry_price"] * 1e4)
        print(f"\nRatchet-locked exits: {len(locks)}; price later reached the original TP (within max_hold) in {tp_n} "
              f"({100*tp_n/len(left):.0f}%); median later MFE {statistics.median(left):.0f} bps")

    # ---- 2. Replay ---------------------------------------------------------------------------------------------
    print("\n=== 2. Counterfactual replay (1m path; stop-first; no STI/Copilot/funding/stop-overshoot) ===")
    # Resolve every variant for every trade, then compare on the COMMON resolved set only (no survivorship skew).
    resolved: Dict[str, Dict[str, Tuple[float, str]]] = {name: {} for name in VARIANTS}
    for name, tiers in VARIANTS.items():
        for t in trades:
            r = replay(t, path[t["position_id"]], tiers, sl_by_strat.get(t["strategy_id"], default_sl))
            if r:
                resolved[name][t["position_id"]] = r
    common = set(t["position_id"] for t in trades)
    for name in VARIANTS:
        common &= set(resolved[name])
    sti_ids = {t["position_id"] for t in trades if t["exit_reason"] == "STRUCTURAL_THESIS_INVALIDATION"}
    act = {t["position_id"]: t["realised_pnl"] for t in trades}
    print(f"Common resolved set: {len(common)}/{len(trades)} trades (excluded: path ended before any exit in some variant)")
    print(f"Actual net on this set: ${sum(act[i] for i in common):+.2f}  "
          f"(of which STI-exited trades in set: {len(common & sti_ids)} = ${sum(act[i] for i in common & sti_ids):+.2f})")
    print(f"{'variant':<34}{'n':>4}{'net$':>10}{'WR%':>7}{'TP':>4}{'SL':>4}{'RATCH':>6}{'TIME':>5}")
    for name in VARIANTS:
        res = [resolved[name][i] for i in common]
        wins = sum(1 for p, _ in res if p > 0)
        cnt = defaultdict(int)
        for _, why in res:
            cnt[why] += 1
        print(f"{name:<34}{len(res):>4}{sum(p for p,_ in res):>10.2f}{100*wins/len(res):>7.1f}"
              f"{cnt['TAKE_PROFIT']:>4}{cnt['STOP_LOSS']:>4}{cnt['RATCHET_PROFIT_LOCK']:>6}{cnt['TIME_STOP']+cnt['RUNNER_MAX_HOLD_CEILING']:>5}")
    cur = [n for n in VARIANTS if n.startswith("CURRENT")][0]
    non_sti = common - sti_ids
    gap = sum(resolved[cur][i][0] for i in non_sti) - sum(act[i] for i in non_sti)
    print(f"\nFidelity (non-STI trades, n={len(non_sti)}): replay CURRENT ${sum(resolved[cur][i][0] for i in non_sti):+.2f} vs "
          f"actual ${sum(act[i] for i in non_sti):+.2f}  -> replay optimistic by ${gap:+.2f} (${gap/max(1,len(non_sti)):+.2f}/trade; "
          f"unmodelled stop overshoot, tick-level ordering, funding).")
    print("STI effect (same trades): actual STI exits vs replay-CURRENT letting them run: "
          f"${sum(act[i] for i in common & sti_ids):+.2f} vs ${sum(resolved[cur][i][0] for i in common & sti_ids):+.2f}")
    print("Rank variants only by DIFFERENCES vs CURRENT on the common set; absolute levels are optimistic.")

    # ---- 3. Entry timing within 15m bar ------------------------------------------------------------------------
    print("\n=== 3. Entry minute-in-15m-bar (completed-bar filter => clustering just after :00/:15/:30/:45) ===")
    for label, subset in (("PRE  EPOCH_4", [t for t in trades if t["opened_at_ms"] < EPOCH_4_START_MS]),
                          ("POST EPOCH_4", [t for t in trades if t["opened_at_ms"] >= EPOCH_4_START_MS])):
        if not subset:
            continue
        mins = [int((t["opened_at_ms"] // 60000) % 15) for t in subset]
        buckets = [sum(1 for m in mins if lo <= m <= hi) for lo, hi in ((0, 2), (3, 5), (6, 8), (9, 11), (12, 14))]
        first3 = buckets[0]
        print(f"{label:<13} n={len(subset):<4} minutes[0-2,3-5,6-8,9-11,12-14]={buckets}  share in first 3 min={100*first3/len(subset):.0f}% (uniform=20%)")
    print("Note: a uniform pattern means the filter is NOT delaying entries to bar boundaries; N is small, treat as indicative.")

    # ---- 4. Direction x HTF trend ------------------------------------------------------------------------------
    print("\n=== 4. Direction x 4h trend (EMA9 vs EMA21 of completed 4h bars) ===")
    trend = {s: build_htf_trend(conn, s, args.since_ms, max(t["closed_at_ms"] for t in trades)) for s in {t["symbol"] for t in trades}}
    grid = defaultdict(list)
    for t in trades:
        st = htf_state_at(trend[t["symbol"]], t["opened_at_ms"]) or "NA"
        grid[(t["direction"], st)].append(t["realised_pnl"])
    print(f"{'direction':<10}{'4h trend':<9}{'n':>4}{'net$':>10}{'avg$':>8}{'WR%':>7}   95% Wilson WR")
    for (d, st), v in sorted(grid.items()):
        k = sum(1 for x in v if x > 0)
        lo, hi = wilson(k, len(v))
        print(f"{d:<10}{st:<9}{len(v):>4}{sum(v):>10.2f}{statistics.mean(v):>8.2f}{100*k/len(v):>7.1f}   [{lo:.0f}-{hi:.0f}]")
    print("\nCaveat: cells are small; overlapping intervals mean no statistically supported gate. Hypothesis generation only.")


if __name__ == "__main__":
    main()
