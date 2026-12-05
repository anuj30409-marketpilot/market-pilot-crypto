"""Conservative paper-only post-and-observe entry model."""
import asyncio
from math import isfinite

from core.clock import now_utc_ms
from paper.slippage import FillResult, get_ask_levels, get_bid_levels, walk_base_quantity

REST_WINDOW_SECONDS = 2.0
MIN_REST_MS = 100


async def observe_limit_fill(ob, side, notional, *, window_s=REST_WINDOW_SECONDS, posted_limit=None):
    """Return after first later executable observation or expiry; do not infer queue position."""
    posted = ob.get_executable_snapshot()
    limit = posted_limit if posted_limit is not None else (posted.best_bid if side == "BUY" else posted.best_ask)
    if not isfinite(limit) or not isfinite(notional) or limit <= 0 or notional <= 0:
        raise ValueError("Invalid paper entry limit or notional")
    if (side == "BUY" and limit >= posted.best_ask) or (side == "SELL" and limit <= posted.best_bid):
        raise ValueError("Paper post-only limit crosses the displayed market")
    placed_ms = now_utc_ms()
    deadline = asyncio.get_running_loop().time() + window_s
    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(min(0.10, max(0.0, deadline - asyncio.get_running_loop().time())))
        if asyncio.get_running_loop().time() > deadline:
            return None
        try:
            seen = ob.get_executable_snapshot()
        except ValueError:
            continue
        if (seen.event_time_ms <= posted.event_time_ms
                or seen.received_at_ms < placed_ms + MIN_REST_MS
                or seen.event_time_ms < placed_ms):
            continue
        # A subsequent crossing may support only some units. Use the default taker fee
        # as a conservative estimate because a public book does not prove maker priority.
        levels = get_ask_levels(ob) if side == "BUY" else get_bid_levels(ob)
        desired_qty = notional / limit
        # Better short sale prices still consume the available margin budget.
        budget_quantity = min(desired_qty, notional / seen.best_bid) if side == "SELL" else desired_qty
        receipt = walk_base_quantity(side, budget_quantity, levels, limit_price=limit)
        if receipt.filled_base > 0 and receipt.filled_notional <= notional + 1e-8:
            return FillResult(receipt.avg_price, abs(receipt.avg_price - posted.mid_price) / posted.mid_price * 10000,
                              receipt.filled_notional, notional, desired_qty - receipt.filled_base > 1e-12,
                              len(receipt.fills), receipt.fee_usdt)
    return None
