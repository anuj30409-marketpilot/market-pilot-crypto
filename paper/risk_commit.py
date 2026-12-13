"""Shared portfolio admission rules. Recheck under the paper ledger write lock."""
from math import fsum, isfinite

from core.clock import now_utc_ms
from core.epochs import paper_desk
from paper.equity import desk_equity, is_market_position, remaining_margin, remaining_notional
from paper.exit_ledger import exit_state

LIMITS = {"positions": 4, "notional_usdt": 4_000.0, "gross_ratio": 2.0, "net_ratio": 1.0}


def correlated_pair(symbol):
    return {"BTCUSDT": "ETHUSDT", "ETHUSDT": "BTCUSDT"}.get(symbol.upper())


def exposure_rejection(active, desk, symbol, direction, size, margin, equity, *, commit=False):
    """Symbol and same-side beta are firmwide. Capital and all quantity limits are per desk."""
    def reject(preflight, settlement):
        return "RISK_REJECT_" + (settlement + "_AT_COMMIT" if commit else preflight)

    owner = paper_desk(desk)
    if (owner not in ("QUANT", "SUPERHUMAN") or direction not in ("LONG", "SHORT")
            or not all(isfinite(x) and x > 0 for x in (size, margin, equity))):
        return "RISK_REJECT_UNVERIFIED_ENTRY_EQUITY"
    if size > LIMITS["notional_usdt"]:
        return "RISK_REJECT_POSITION_NOTIONAL"

    active = [p for p in active if p.get("status", "OPEN") in ("OPEN", "EXIT_PENDING")
              and is_market_position(p)]
    if any(paper_desk(p.get("desk", desk)) not in ("QUANT", "SUPERHUMAN")
           or not p.get("symbol") or p.get("direction") not in ("LONG", "SHORT") for p in active):
        return "RISK_REJECT_UNVERIFIED_CROSS_DESK_EXPOSURE"
    rows = [p for p in active if paper_desk(p.get("desk", desk)) == owner]
    if len(rows) >= LIMITS["positions"]:
        return reject("MAX_CONCURRENT_EXCEEDED", "MAX_CONCURRENT")
    if any(p["symbol"].upper() == symbol.upper() for p in active):
        return reject("SYMBOL_CONCURRENCY_EXCEEDED", "SYMBOL_CONCURRENCY")
    pair = correlated_pair(symbol)
    if pair and any(p["symbol"].upper() == pair and p["direction"] == direction for p in active):
        return reject("CORRELATED_BETA_EXPOSURE", "CORRELATED_BETA")

    # Commit receipts are the only evidence of released exposure. A pending
    # exchange exit cannot release principal merely because remaining_qty is 0.
    notionals = [p["notional_usdt"] if p.get("status") == "EXIT_PENDING"
                 else remaining_notional(p) for p in rows]
    margins = [remaining_margin(p) for p in rows]
    if (any(not isfinite(n) or n <= 0 for n in notionals)
            or any(not isfinite(m) or m < 0 for m in margins)):
        return "RISK_REJECT_UNVERIFIED_CROSS_DESK_EXPOSURE"
    if fsum(notionals) + size > equity * LIMITS["gross_ratio"]:
        return reject("GROSS_NOTIONAL_EXCEEDED", "GROSS")
    existing_net = fsum(n if p["direction"] == "LONG" else -n for p, n in zip(rows, notionals))
    if abs(existing_net + (size if direction == "LONG" else -size)) > equity * LIMITS["net_ratio"]:
        return reject("NET_DIRECTIONAL_EXCEEDED", "DIRECTIONAL")
    if fsum(margins) + margin > equity:
        return reject("INSUFFICIENT_PAPER_MARGIN", "INSUFFICIENT_PAPER_MARGIN")
    return None


def check_paper_entry(commit_connection, entry, balance_usdt):
    """Called after BEGIN IMMEDIATE and before recording any fill or label."""
    if entry["execution_mode"] != "LIVE_PAPER":
        return None
    from paper.paper_engine import PAPER_CAPITAL_USDT

    symbol, direction, desk = entry["symbol"], entry["direction"], entry["desk"]
    price, size = entry["entry_price"], entry["notional_usdt"]
    if not all(isfinite(x) and x > 0 for x in (price, size, balance_usdt)):
        return "RISK_REJECT_UNVERIFIED_ENTRY_EQUITY"
    for name, side in (("stop_loss_price", -1), ("take_profit_price", 1)):
        value = entry.get(name)
        if value is not None and (not isfinite(value) or value <= 0 or
             (value - price) * side * (1 if direction == "LONG" else -1) <= 0):
            return "RISK_REJECT_INVALID_FILL_RELATIVE_STOP_OR_TARGET"

    owner = paper_desk(desk)
    now_ms = now_utc_ms()
    for key, deadline in commit_connection.execute(
        "SELECT desk,until_ms FROM crypto_risk_circuit_breakers WHERE is_active<>0"
    ):
        if paper_desk(key) in ("ALL", owner) and (deadline <= 0 or deadline > now_ms):
            return f"RISK_REJECT_CIRCUIT_BREAKER_ACTIVE_{key}_AT_COMMIT"

    active = [dict(row) for row in commit_connection.execute("""
        SELECT * FROM crypto_paper_positions WHERE status IN ('OPEN', 'EXIT_PENDING')
          AND execution_mode IN ('LIVE_PAPER','LIVE_EXCHANGE')
    """)]
    desk_active = [p for p in active if paper_desk(p["desk"]) == owner]
    for p in desk_active:
        if p["status"] == "OPEN":
            (_, p["exited_qty_base"], p["exit_receipt_notional"],
             p["exit_receipt_fees"]) = exit_state(commit_connection, p["position_id"])
    settled = (dict(row) for row in commit_connection.execute("""
        SELECT desk,execution_mode,realised_pnl,exit_reason FROM crypto_paper_positions
        WHERE status IN ('CLOSED','LIQUIDATED') AND execution_mode IN ('LIVE_PAPER','LIVE_EXCHANGE')
    """) if paper_desk(row["desk"]) == owner)
    try:
        ledger_equity = desk_equity(PAPER_CAPITAL_USDT, desk_active, settled)
        if not isfinite(ledger_equity):
            return "RISK_REJECT_UNVERIFIED_ENTRY_EQUITY"
        # The ledger can have newer settlements and memory can have newer marks.
        equity = min(balance_usdt, ledger_equity) - entry["entry_fee_usdt"]
        return exposure_rejection(active, desk, symbol, direction, size,
                                  entry["margin_usdt"], equity, commit=True)
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return "RISK_REJECT_UNVERIFIED_CROSS_DESK_EXPOSURE"
