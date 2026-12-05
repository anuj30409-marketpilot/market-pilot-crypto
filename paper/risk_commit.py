"""Re-check the existing paper exposure limits under the ledger write lock."""
from math import isfinite

LIMITS = {"positions": 4, "notional_usdt": 4_000.0, "gross_ratio": 2.0, "net_ratio": 1.0}


def check_paper_entry(commit_connection, entry, balance_usdt):
    if entry["execution_mode"] != "LIVE_PAPER":
        return None
    symbol, direction, desk = entry["symbol"], entry["direction"], entry["desk"]
    price, size = entry["entry_price"], entry["notional_usdt"]
    if not all(isfinite(x) and x > 0 for x in (price, size, balance_usdt)):
        return "RISK_REJECT_UNVERIFIED_ENTRY_EQUITY"
    if size > LIMITS["notional_usdt"]:
        return "RISK_REJECT_POSITION_NOTIONAL"
    for name, side in (("stop_loss_price", -1), ("take_profit_price", 1)):
        value = entry.get(name)
        if value is not None and (not isfinite(value) or value <= 0 or
             (value - price) * side * (1 if direction == "LONG" else -1) <= 0):
            return "RISK_REJECT_INVALID_FILL_RELATIVE_STOP_OR_TARGET"
    active = commit_connection.execute("""
        SELECT position_id,symbol,direction,desk,notional_usdt,margin_usdt,execution_mode
        FROM crypto_paper_positions WHERE status IN ('OPEN', 'EXIT_PENDING')
          AND execution_mode IN ('LIVE_PAPER','LIVE_EXCHANGE')
          AND COALESCE(exit_reason,'') NOT IN ('TEST_CLOSE','TEST_DISPATCH','ADMIN_PURGE')
    """).fetchall()
    if any(p["symbol"] == symbol for p in active):
        return "RISK_REJECT_SYMBOL_CONCURRENCY_AT_COMMIT"
    pair = {"BTCUSDT": "ETHUSDT", "ETHUSDT": "BTCUSDT"}.get(symbol)
    if pair and any(p["symbol"] == pair and p["direction"] == direction for p in active):
        return "RISK_REJECT_CORRELATED_BETA_AT_COMMIT"
    aliases = {"OVERMIND", "SUPERHUMAN"} if desk == "OVERMIND" else {desk}
    desk_rows = [p for p in active if p["desk"] in aliases]
    if len(desk_rows) >= LIMITS["positions"]:
        return "RISK_REJECT_MAX_CONCURRENT_AT_COMMIT"
    if sum(p["notional_usdt"] for p in desk_rows) + size > balance_usdt * LIMITS["gross_ratio"]:
        return "RISK_REJECT_GROSS_AT_COMMIT"
    sign = 1 if direction == "LONG" else -1
    existing_net = sum(p["notional_usdt"] * (1 if p["direction"] == "LONG" else -1) for p in desk_rows)
    if abs(existing_net + sign * size) > balance_usdt * LIMITS["net_ratio"]:
        return "RISK_REJECT_DIRECTIONAL_AT_COMMIT"
    if sum(p["margin_usdt"] for p in desk_rows) + entry["margin_usdt"] > balance_usdt:
        return "RISK_REJECT_INSUFFICIENT_PAPER_MARGIN_AT_COMMIT"
    return None
