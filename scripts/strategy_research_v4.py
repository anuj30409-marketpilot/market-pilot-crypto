"""Offline crypto research. Run as python -m scripts.strategy_research_v4 SNAPSHOT.

The input is read-only. This is a matched-event sensitivity study, not a
portfolio or execution replay. No data-driven choice of parameters or promotion.
"""
import argparse
import json
import math
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from statistics import median
from types import SimpleNamespace
from unittest.mock import patch

from core.epochs import is_market_paper_trade
from scripts.crypto_forensics import reconcile
from scripts.research_excursion_replay import CURRENT_TIERS, favorable_bps

M = 60_000
H = 60 * M
D = 24 * H
SYMBOLS = ("BTCUSDT", "ETHUSDT")
IDS = dict(zip(("S1", "S2", "S3", "S4", "S5", "SH1", "SH2", "SH3", "SH4"), (
    "STRAT_FUNDING_REVERSION_V1", "STRAT_ORDERBOOK_MOMENTUM_V1",
    "STRAT_LIQUIDATION_FADER_V1", "STRAT_SWING_MOMENTUM_V1", "STRAT_QUANT_HTF_SQUEEZE_V1",
    "STRAT_SUPERHUMAN_MACRO_REGIME_V1", "STRAT_SUPERHUMAN_CROSS_VENUE_V1",
    "STRAT_SUPERHUMAN_VOLATILITY_EXPANSION_V1", "STRAT_SUPERHUMAN_SWING_V1")))
NAMES = {v: k for k, v in IDS.items()}


def minutes(db, symbol, start, end, provenance):
    evidence = """JOIN crypto_candle_provenance AS p USING(symbol, market_type, open_time_ms)
                  """ if provenance else ""
    require = "AND p.is_closed=1" if provenance else ""
    rows = db.execute(f"""SELECT c.open_time_ms,c.close_time_ms,c.open,c.high,c.low,c.close,
        c.volume,c.taker_buy_base_volume,c.event_time_ms,c.received_at_ms
        FROM crypto_candles_1m c {evidence}
        WHERE c.symbol=? AND c.market_type='FUTURES' AND c.open_time_ms>=?
        AND c.open_time_ms<? {require} ORDER BY c.open_time_ms""", (symbol, start, end))
    bars = {}
    for t, last, o, h, l, c, v, buy, event, receipt in rows:
        if (t % M or last != t+M-1 or min(receipt, event) < last or max(event, receipt) >= end
                or not all(map(math.isfinite, (o, h, l, c, v, buy)))
                or not 0 < l <= min(o, c) <= max(o, c) <= h or not 0 <= buy <= v):
            continue
        bars[t] = (o, h, l, c, v, max(receipt, event))
    return bars


def hourly(bars):
    result = {}
    for t in sorted(k for k in bars if k % H == 0):
        window = [bars.get(i) for i in range(t, t+H, M)]
        if None in window:
            continue
        result[t] = dict(open_time_ms=t, close_time_ms=t+H, open=window[0][0],
                         high=max(x[1] for x in window), low=min(x[2] for x in window),
                         close=window[-1][3], volume=sum(x[4] for x in window),
                         available=max(x[5] for x in window))
    return result


def replay(bars, t, side, sl, tp, hold):
    """One unit of entry notional. Stop first, gaps at worse open, next-bar ratchet."""
    if t not in bars or side not in ("LONG", "SHORT"):
        return None
    entry = bars[t][0]
    stop = -sl
    for i in range(hold):
        bar = bars.get(t+i*M)
        if bar is None:
            return None
        o, h, l, c = bar[:4]
        best, worst = (h, l) if side == "LONG" else (l, h)
        adverse = favorable_bps(side, entry, worst)
        favorable = favorable_bps(side, entry, best)
        if adverse <= stop:
            gross = min(stop, favorable_bps(side, entry, o))
            reason = "lock" if stop > 0 else "stop"
        elif favorable >= tp:
            gross, reason = tp, "target"
        elif i+1 == hold:
            gross, reason = favorable_bps(side, entry, c), "time"
        else:
            for threshold, floor in CURRENT_TIERS:
                if favorable >= threshold:
                    stop = max(stop, floor)
            continue
        ratio = 1 + (1 if side == "LONG" else -1) * gross / 10000
        # 4 bps per leg on entry and exit value + assumed 1.5 bps each for
        # half-spread and impact. Funding is a separate adverse scenario.
        cost = (4 + 1.5) * (1 + ratio)
        exit_ms = t + (i+1)*M
        funding_events = exit_ms // (8*H) - t // (8*H)
        return dict(net=gross-cost, stress=gross-2*cost-5*funding_events,
                    exit_ms=exit_ms, reason=reason, minutes=i+1)


def next_open(timestamp):
    return (timestamp // M + 1) * M


def compare(events, bars_by_symbol, fixed=False):
    """Pair complete observations, report overlap and never convert a missing path into a win."""
    excluded = Counter()
    pairs = []
    busy_until = 0
    for ts, symbol, side, first, second in sorted(events):
        if next_open(ts) < busy_until:
            excluded["overlap"] += 1
            continue
        paths = [replay(bars_by_symbol[symbol], next_open(ts)+delay*M, side, sl, tp, hold)
                 for delay, sl, tp, hold in (first, second)]
        if None in paths:
            excluded["missing_path"] += 1
            # An unresolved fill cannot free capacity earlier than its maximum horizon.
            busy_until = next_open(ts) + max(cfg[0]+cfg[3] for cfg in (first, second))*M
            continue
        busy_until = max(x["exit_ms"] for x in paths)
        if fixed:
            busy_until = next_open(ts) + max(cfg[0]+cfg[3] for cfg in (first, second))*M
        pairs.append(paths)
    out = dict(events=len(events), paired=len(pairs), excluded=excluded)
    for idx, label in enumerate(("baseline", "alternative")):
        observations = [p[idx] for p in pairs]
        if observations:
            out[label] = dict(mean_net_bps=round(sum(r["net"] for r in observations)/len(pairs), 3),
                              mean_stress_bps=round(sum(r["stress"] for r in observations)/len(pairs), 3),
                              median_hold_min=median(r["minutes"] for r in observations),
                              exits=Counter(r["reason"] for r in observations))
    return out


def s5_events(symbol, bars):
    # Isolated CLI only. The runtime imports initialize a sandbox database.
    require_sandbox()
    from strategies import htf_vol_squeeze as s5
    from paper.dispatcher import PaperDispatcher
    hours = hourly(bars)
    counts = Counter(complete_hours=len(hours))
    result = []
    for t in hours:
        history = []
        deadline = t+H+s5.FRESH_CLOSE_WINDOW_MS
        for k in range(t, t-60*H, -H):
            if k not in hours or hours[k]["available"] > deadline:
                break
            history.append(hours[k])
        if len(history) < s5.MIN_1H_BARS:
            continue
        history.reverse()
        now = max(t+H, max(b["available"] for b in history[-s5.MIN_1H_BARS:]))
        while any(b["available"] > now for b in history):
            history.pop(0)
        counts["eligible"] += 1
        close = history[-1]["close"]
        tracker = SimpleNamespace(recent_1h_bars=history)
        state = SimpleNamespace(symbol=symbol, regime="UNKNOWN", quarantine_state="NORMAL")
        book = SimpleNamespace(spread_bps=1.0, mid_price=close,
                               best_ask=close*1.00005, best_bid=close*.99995)
        with patch.object(s5, "now_utc_ms", return_value=now):
            signal = s5.evaluate_htf_vol_squeeze(state, book, tracker, durable_runtime=True)
        if signal.decision != "ACCEPT":
            counts[signal.rejection_codes[0]] += 1
            continue
        counts[signal.direction] += 1
        atr = sum(s5._compute_true_ranges(history)[-24:])/24/close*10000
        def profile(value):
            _, sl, tp, hold = PaperDispatcher.calculate_position_size(
                None, s5.STRATEGY_ID, 10000, close, atr_1h_bps=value)
            return 0, sl*100, tp*100, hold//M
        result.append((now, symbol, signal.direction, profile(atr), profile(None)))
    return counts, result


def summary(rows):
    if not rows:
        return {"n": 0}
    days = Counter()
    for row in rows:
        days[(row["opened_at_ms"]+330*M)//D] += row["realised_pnl"]
    net = sum(days.values())
    fees = sum(p["entry_fee_usdt"]+p["exit_fee_usdt"] for p in rows)
    return dict(n=len(rows), wins=sum(p["realised_pnl"] > 0 for p in rows),
                net=round(net, 2), fees=round(fees, 2), double_fees=round(net-fees, 2),
                entry_days=len(days), excluding_best_day=round(net-max(days.values()), 2),
                median_hold_min=round(median((p["closed_at_ms"]-p["opened_at_ms"])/M for p in rows), 1))


def require_sandbox():
    if os.getenv("MARKET_PILOT_ENV") != "test" and "pytest" not in sys.modules:
        raise RuntimeError("Run the research CLI in a fresh process")
    from storage.sqlite_store import sqlite_store
    if not getattr(sqlite_store, "is_test_mode", False):
        raise RuntimeError("Research requires an isolated runtime")


def portfolio_screen(s5, sh1, bars, single=False):
    """Offline capacity diagnostic. Fixed unit size, separate collateral, no promotion."""
    from paper.risk_commit import exposure_rejection
    size = 1000.0
    desks = {"S5": "QUANT", "SH1": "SUPERHUMAN"}
    rows = {desk: dict(events=0, complete=0, missing=0, excluded=Counter(),
                       observed_usdt=0., stressed_usdt=0.) for desk in desks.values()}
    queue = sorted((ts, symbol, key, side, cfg) for key, events in (("S5", s5), ("SH1", sh1))
                   for ts, symbol, side, cfg, _ in events)
    active = []
    for ts, symbol, key, side, cfg in queue:
        desk = desks[key]
        row = rows[desk]
        row["events"] += 1
        delay, sl, tp, hold = cfg
        if (delay != 0 or symbol not in SYMBOLS or side not in ("LONG", "SHORT")
                or not all(math.isfinite(v) and v > 0 for v in (sl, tp, hold))):
            raise ValueError("Invalid portfolio event")
        t = next_open(ts)
        active = [p for p in active if p["until"] > t]
        # Static collateral budget. Outcomes never supply capacity or ranking inputs.
        reason = exposure_rejection(active, desk, symbol, side, size, size, 10000.)
        if reason or (single and active):
            row["excluded"][reason or "SINGLE_SLOT"] += 1
            continue
        path = replay(bars[symbol], t, side, sl, tp, hold)
        until = t + hold*M
        if path is None:
            row["missing"] += 1
        else:
            until = path["exit_ms"]
            row["complete"] += 1
            row["observed_usdt"] += size*path["net"]/10000
            row["stressed_usdt"] += size*path["stress"]/10000
        active.append(dict(symbol=symbol, direction=side, desk=desk, until=until,
                           notional_usdt=size, margin_usdt=size, status="OPEN"))
    for row in rows.values():
        for field in ("observed_usdt", "stressed_usdt"):
            row[field] = round(row[field], 2) if row["complete"] else None
    return rows


def diagnostic(db, end, legacy):
    require_sandbox()
    from paper.dispatcher import STRATEGY_PROFILES
    start = end - 30*D
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    prov = "crypto_candle_provenance" in tables
    modes = any(r[1] == "execution_mode" for r in db.execute("PRAGMA table_info(crypto_paper_positions)"))
    if not legacy and not (prov and modes):
        raise ValueError("Legacy evidence requires --legacy-unverified")
    bars = {s: minutes(db, s, start, end, prov) for s in SYMBOLS}
    coverage = {}
    s5 = []
    for symbol, series in bars.items():
        counts, events = s5_events(symbol, series)
        s5.extend(events)
        coverage[symbol] = dict(valid_minutes=len(series), expected_minutes=43200,
                                full_utc_days=sum(n == 1440 for n in Counter(t//D for t in series).values()),
                                s5=counts)
    grouped = defaultdict(list)
    conflicts = Counter()
    excluded = Counter()
    mapped = {r[0] for r in db.execute(
        "SELECT candidate_id FROM crypto_paper_positions WHERE opened_at_ms<? AND candidate_id IS NOT NULL", (end,))}
    side_column = "c.direction" if any(r[1] == "direction" for r in db.execute(
        "PRAGMA table_info(crypto_candidate_ledger)")) else "NULL"
    cursor = db.execute(f"""SELECT p.*, c.decision_reason AS signal_text, {side_column} AS typed_side
        FROM crypto_paper_positions p LEFT JOIN crypto_candidate_ledger c USING(candidate_id)
        WHERE p.opened_at_ms>=? AND p.closed_at_ms<? AND p.status IN ('CLOSED','LIQUIDATED')""",
                        (start, end))
    fields = [c[0] for c in cursor.description]
    for raw in cursor:
        p = dict(zip(fields, raw))
        if not modes:
            p["execution_mode"] = "LIVE_PAPER"
        if not is_market_paper_trade(p):
            excluded["nonmarket"] += 1
            continue
        key = NAMES.get(p["strategy_id"])
        amounts, flags = reconcile(p, None)
        if not key or not amounts or "net_mismatch" in flags or p["closed_at_ms"] < p["opened_at_ms"]:
            excluded["unreconciled"] += 1
            continue
        match = re.search(r"\b(LONG|SHORT)\b", p["signal_text"] or "")
        side = p["typed_side"] or (match[1] if match else None)
        if side and side != p["direction"]:
            conflicts[key] += 1
        grouped[key].append(p)
    report = {}
    for name in IDS:
        rows = grouped[name]
        result = dict(actual=summary(rows), side_conflicts=conflicts[name])
        for field in ("direction", "symbol", "exit_reason", "regime"):
            result[field] = {k: summary([r for r in rows if r[field] == k]) for k in sorted({r[field] for r in rows}, key=str)}
        report[name] = result
    sh = []
    for p in grouped["SH1"]:
        if p["symbol"] not in bars:
            continue
        profile = STRATEGY_PROFILES[IDS["SH1"]]
        params = (profile["sl_pct"]*100, profile["tp_pct"]*100, profile["max_hold_ms"]//M)
        sh.append((p["opened_at_ms"], p["symbol"], p["direction"], (0, *params), (1, *params)))
    missed = defaultdict(list)
    counts = Counter()
    for cid, strategy, ts, symbol, typed, text in db.execute(f"""
        SELECT c.candidate_id,c.strategy_id,c.timestamp_ms,c.symbol,{side_column},c.decision_reason
        FROM crypto_candidate_ledger c WHERE c.timestamp_ms>=? AND c.timestamp_ms<?
        AND c.decision='ACCEPT' AND c.engine_version NOT LIKE '%PARKED%'""", (start, end)):
        if str(cid).upper().startswith(("TEST", "CAND-TEST", "SYNTHETIC", "CAND-SYNTHETIC")):
            continue
        key = NAMES.get(strategy)
        if not key or symbol not in bars:
            continue
        counts[key] += 1
        if cid in mapped or key not in ("S4", "SH4"):
            continue
        # Legacy text is diagnostic only. Never infer unknown or rejected directions.
        match = re.match(r"^(?:S4|SH4) (?:15m )?(LONG|SHORT)\b", text or "")
        direction = typed or (match[1] if match else None)
        if direction in ("LONG", "SHORT"):
            policy = STRATEGY_PROFILES[IDS[key]]
            base = (0, policy["sl_pct"]*100, policy["tp_pct"]*100, policy["max_hold_ms"]//M)
            missed[key].append((ts, symbol, direction, base, (*base[:3], 120)))
    return dict(window_ms=[start,end], promotion=False, classification="EXPLORATORY",
                provenance_table=prov, execution_mode_column=modes, coverage=coverage,
                exclusions=excluded, strategies=report, final_accepts=counts,
                portfolio_capacity=dict(no_trade_usdt_per_desk=0,
                                        quant_alone=portfolio_screen(s5, [], bars)["QUANT"],
                                        sh1_alone=portfolio_screen([], sh, bars)["SUPERHUMAN"],
                                        exposure_only=portfolio_screen(s5, sh, bars),
                                        single_slot=portfolio_screen(s5, sh, bars, single=True)),
                fixed_spacing={k: compare(v, bars, fixed=True) for k, v in
                               {"S5": s5, "SH1": sh, **missed}.items()},
                s5_atr_vs_fixed=compare(s5, bars), sh1_next_vs_delayed=compare(sh, bars),
                unmatched_accepts_300_vs_120={k: compare(events, bars) for k, events in missed.items()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--end-ms", type=int, required=True, help="Exclusive UTC cutoff, aligned to a minute")
    parser.add_argument("--legacy-unverified", action="store_true")
    args = parser.parse_args()
    if args.end_ms % M:
        parser.error("Use a minute boundary")
    os.environ.update(MARKET_PILOT_ENV="test", CRYPTO_EXECUTION_MODE="PAPER", ALLOW_LIVE_CRYPTO_EXECUTION="0")
    with closing(sqlite3.connect(args.snapshot.resolve(strict=True).as_uri()+"?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Snapshot integrity failure")
        print(json.dumps(diagnostic(db, args.end_ms, args.legacy_unverified), allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
