"""Shared paper ledger arithmetic for position dictionaries and dataclass vars."""
from math import fsum, isfinite


def is_market_position(row):
    return (row.get("execution_mode", "LIVE_PAPER") in ("LIVE_PAPER", "LIVE_EXCHANGE")
            and row.get("exit_reason") not in ("TEST_CLOSE", "TEST_DISPATCH", "ADMIN_PURGE"))


def _amount(row, name):
    value = float(row.get(name) or 0)
    if not isfinite(value):
        raise ValueError(f"Non-finite {name} in paper ledger")
    return value


def remaining_notional(row):
    """Residual entry-basis exposure. Keep initial principal immutable."""
    if row.get("status") in ("CLOSED", "LIQUIDATED"):
        return 0.0
    original = _amount(row, "notional_usdt")
    price = _amount(row, "entry_price")
    if row.get("remaining_qty_base") is not None and price > 0:
        return min(original, max(0.0, _amount(row, "remaining_qty_base") * price))
    return max(0.0, original - price * _amount(row, "exited_qty_base"))


def remaining_margin(row):
    """Reserve full collateral through the last exit receipt."""
    return 0.0 if row.get("status") in ("CLOSED", "LIQUIDATED") else _amount(row, "margin_usdt")


def partial_realised_pnl(row):
    """Executed exits less their fees. Entry fee and funding stay on the open leg."""
    if row.get("exit_receipt_notional") is None:
        return _amount(row, "partial_realised_pnl")
    qty = _amount(row, "exited_qty_base")
    sign = 1 if row.get("direction") == "LONG" else -1
    return sign * (_amount(row, "exit_receipt_notional") - qty * _amount(row, "entry_price")) - _amount(row, "exit_receipt_fees")


def open_mark_pnl(row):
    # A receipt may have committed after the last persisted unrealised figure.
    gross = _amount(row, "unrealised_pnl")
    if _amount(row, "exited_qty_base") > 0:
        price = _amount(row, "entry_price")
        mark = _amount(row, "mark_price")
        if price <= 0 or mark <= 0 or row.get("direction") not in ("LONG", "SHORT"):
            raise ValueError("Partial exit requires a valid basis, mark and direction")
        sign = 1 if row["direction"] == "LONG" else -1
        gross = sign * (mark - price) * (remaining_notional(row) / price)
    return gross - _amount(row, "entry_fee_usdt") - _amount(row, "funding_paid_usdt")


def open_net_pnl(row):
    return partial_realised_pnl(row) + open_mark_pnl(row)


def desk_equity(capital, open_positions, closed_positions):
    """Terminal realised P&L already includes all execution fees and funding."""
    active = fsum(open_net_pnl(p) for p in open_positions if is_market_position(p))
    settled = fsum(_amount(p, "realised_pnl") for p in closed_positions if is_market_position(p))
    return fsum((capital, active, settled))


def drawdown_basis(capital, open_positions, closed_positions, now_ms, since):
    """Return equity, realised high water and fallback day P&L for the same ledger."""
    active = [p for p in open_positions if is_market_position(p)]
    settled = sorted(
        (p for p in closed_positions if is_market_position(p) and p.get("closed_at_ms")),
        key=lambda p: (p["closed_at_ms"], str(p.get("position_id") or "")),
    )
    running = peak = capital
    day = fsum(open_net_pnl(p) for p in active)
    for row in settled:
        pnl = float(row["realised_pnl"])
        if not isfinite(pnl):
            raise ValueError("Invalid closed P&L")
        running += pnl
        if row["closed_at_ms"] >= now_ms - 86_400_000:
            day += pnl
        # Prior realised P&L remains capital even at a peak cutover.
        peak = running if since and row["closed_at_ms"] < since else max(peak, running)
    return desk_equity(capital, active, settled), peak, day
