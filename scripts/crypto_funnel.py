"""Read-only attribution for observed candidate rows. Never infer unseen opportunities."""
import json
import re
from collections import Counter


def _counts():
    return dict(observed=0, accepted=0, rejected=0, unknown_signal=0, filled=0,
                accepted_without_verified_fill=0, dispatch=Counter(), final_decisions=Counter(),
                signal_reasons=Counter(), dispatch_reasons=Counter())


def _reason(value):
    # Never export free-form broker errors, quantities, client IDs or stack traces.
    if not isinstance(value, str) or not value.strip():
        return "UNKNOWN"
    if value.startswith("INSUFFICIENT_NET_EDGE_"):
        return "INSUFFICIENT_NET_EDGE"
    if value.startswith("Orderbook "):
        return "ORDERBOOK_UNAVAILABLE"
    token = value.split()[0]
    return token if re.fullmatch(r"[A-Z][A-Z_0-9]{1,95}", token) else "OTHER"


def _signal_reason(raw):
    try:
        codes = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return "UNKNOWN"
    return _reason(codes[0]) if isinstance(codes, list) and codes else "UNKNOWN"


def _canonical_hour(ident, symbol):
    prefix = f"CAND-S5-HOUR-{symbol}-"
    hour = ident[len(prefix):]
    return (ident.startswith(prefix) and len(hour) == 13 and hour.isascii()
            and hour.isdecimal() and int(hour) % 3600000 == 0)


def summarize_funnel(conn, start_ms, end_ms):
    """Group by candidate timestamp [start, end), using outcomes at snapshot time.

    Primary rejection only, so each stage reconciles. A missing receipt does not
    prove a missed fill. Legacy final REJECT can overwrite the original decision.
    """
    if end_ms <= start_ms:
        raise ValueError("empty or reversed candidate window")
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    receipts = {"crypto_paper_entry_receipts", "crypto_paper_positions"} <= tables
    verified = """EXISTS (
        SELECT 1 FROM crypto_paper_positions p
        JOIN crypto_paper_entry_receipts r ON r.position_id=p.position_id
        WHERE p.candidate_id=c.candidate_id AND p.symbol=c.symbol
          AND p.strategy_id=c.strategy_id AND p.execution_mode='LIVE_PAPER'
          AND ((c.origin='QUANT' AND p.desk='QUANT') OR
               (c.origin IN ('SUPERHUMAN','OVERMIND','OVERMIND_AI')
                AND p.desk IN ('SUPERHUMAN','OVERMIND','OVERMIND_AI')))
          AND COALESCE(p.exit_reason,'') NOT IN ('TEST_CLOSE','TEST_DISPATCH','ADMIN_PURGE')
          AND p.qty_base>0
    )""" if receipts else "0"
    columns = {r[1] for r in conn.execute("PRAGMA table_info(crypto_candidate_ledger)")}
    if not columns:
        return {"available": False, "reason": "no_candidate_ledger"}
    optional = ("signal_decision", "dispatch_status", "dispatch_reason", "rejection_codes")
    signal_col, status_col, reason_col, codes_col = [
        "c." + name if name in columns else "NULL" for name in optional
    ]
    rows = conn.execute(f"""
        SELECT c.candidate_id,c.strategy_id,c.symbol,{signal_col},c.decision,
               {status_col},{reason_col},{codes_col},{verified}
        FROM crypto_candidate_ledger c
        WHERE c.timestamp_ms>=? AND c.timestamp_ms<?
    """, (start_ms, end_ms))
    total, strategies = _counts(), {}
    synthetic = diagnostic = 0
    for ident, strategy, symbol, signal, final, status, reason, codes, filled in rows:
        ident = ident or ""
        if ident.upper().startswith(("TEST", "CAND-TEST", "SYNTHETIC", "CAND-SYNTHETIC")):
            synthetic += 1
            continue
        if strategy == "STRAT_QUANT_HTF_SQUEEZE_V1" and not _canonical_hour(ident, symbol):
            diagnostic += 1
            continue
        status = status if status in {
            "NOT_DISPATCHED", "PENDING", "REJECTED", "SHADOW_RECORDED",
            "RESTING", "EXPIRED", "FAILED", "EXECUTED"
        } else "UNKNOWN"
        if not signal and (final == "ACCEPT" or status == "NOT_DISPATCHED"):
            signal = final
        field = {"ACCEPT": "accepted", "REJECT": "rejected"}.get(signal, "unknown_signal")
        primary = _signal_reason(codes) if signal == "REJECT" else None
        key = strategy or "STRAT_UNKNOWN"
        if key not in strategies:
            strategies[key] = _counts()
        for bucket in (total, strategies[key]):
            bucket["observed"] += 1
            bucket[field] += 1
            bucket["final_decisions"][final if final in ("ACCEPT", "REJECT") else "UNKNOWN"] += 1
            bucket["dispatch"][status] += 1
            if primary:
                bucket["signal_reasons"][primary] += 1
            if status in {"REJECTED", "FAILED", "EXPIRED", "SHADOW_RECORDED"}:
                bucket["dispatch_reasons"][_reason(reason)] += 1
            if signal == "ACCEPT":
                bucket["filled" if filled else "accepted_without_verified_fill"] += 1
    return {
        "missing_columns": sorted(set(optional) - columns),
        "start_ms": start_ms, "end_ms": end_ms, "receipt_tables_available": receipts,
        "scope": "Observed candidates, first rejection code, accepted fills verified by paper receipt at snapshot",
        "excluded_synthetic": synthetic, "excluded_noncanonical_s5": diagnostic,
        "total": total, "by_strategy": strategies,
    }
