"""Realistic slippage simulator using live L2 orderbook depth.

Walks the actual bid/ask levels to compute a weighted average fill price
for a given notional size. Returns slippage in bps vs the mid price.

No external dependencies — uses the in-memory BoundedOrderbook already
maintained by the WebSocket collector.
"""
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
from typing import List, Tuple, Optional
import logging
from math import fsum, isfinite

logger = logging.getLogger("paper.slippage")

# Binance USD-M Futures taker fee (bps)
TAKER_FEE_BPS = 4.0  # 0.04%

# Binance USD-M Futures maker fee (bps) — cuts fee friction by 50%
MAKER_FEE_BPS = 2.0  # 0.02%

# Adverse selection drift penalty for passive maker fills (AFML institutional standard)
ADVERSE_SELECTION_HAIRCUT_BPS = 1.0

# Extra gap-risk multiplier applied to SL/forced exits
# (fast market assumption: actual fill is worse than model)
GAP_RISK_MULTIPLIER = 1.5


def taker_round_trip_bps(spread_bps: float) -> float:
    """Projected taker fees, two half spreads and SH1's existing 2 bps impact allowance.

    Actual P&L uses executed prices and incurred fees. Stop gaps are separate.
    """
    if not isfinite(spread_bps) or spread_bps < 0:
        raise ValueError("Invalid spread")
    return 2 * TAKER_FEE_BPS + spread_bps + 2.0


@dataclass
class FillResult:
    avg_price: float          # Weighted average fill price
    slippage_bps: float       # (avg_price - mid) / mid * 10000 (positive = worse for buyer)
    filled_notional: float    # USDT actually filled
    requested_notional: float
    partial: bool             # True if book was too thin to fill in full
    levels_consumed: int      # How many orderbook levels were walked
    fee_usdt: float           # Taker/maker fee in USDT


@dataclass(frozen=True)
class BaseQuantityReceipt:
    """Simulated execution evidence, expressed in instrument base units."""
    requested_base: float
    fills: Tuple[Tuple[float, float], ...]
    fee_bps: float

    @property
    def filled_base(self) -> float:
        return fsum(quantity for _, quantity in self.fills)

    @property
    def remaining_base(self) -> float:
        return max(0.0, self.requested_base - self.filled_base)

    @property
    def filled_notional(self) -> float:
        return fsum(price * quantity for price, quantity in self.fills)

    @property
    def avg_price(self) -> Optional[float]:
        return self.filled_notional / self.filled_base if self.filled_base else None

    @property
    def fee_usdt(self) -> float:
        return self.filled_notional * self.fee_bps / 10_000.0


def walk_base_quantity(
    side: str,
    requested_base: float,
    levels: List[Tuple[float, float]],
    *,
    limit_price: Optional[float] = None,
    fee_bps: float = TAKER_FEE_BPS,
    notional_ceiling: Optional[float] = None,
) -> BaseQuantityReceipt:
    """Return exact per-level displayed fills; never substitute a mark for missing size."""
    if side not in ("BUY", "SELL"):
        raise ValueError("Unsupported execution side")
    if not isfinite(requested_base) or requested_base <= 0:
        raise ValueError("Requested base quantity must be positive and finite")
    if not isfinite(fee_bps) or fee_bps < 0:
        raise ValueError("Fee must be finite and nonnegative")
    if limit_price is not None and (not isfinite(limit_price) or limit_price <= 0):
        raise ValueError("Limit must be positive and finite")

    if notional_ceiling is not None and (not isfinite(notional_ceiling) or notional_ceiling <= 0):
        raise ValueError("Notional ceiling must be positive and finite")
    budget = notional_ceiling
    parsed = [(float(price), float(quantity)) for price, quantity in levels]
    if any(
        not isfinite(price) or price <= 0 or not isfinite(quantity) or quantity <= 0
        or not isfinite(price * min(requested_base, quantity))
        for price, quantity in parsed
    ):
        raise ValueError("Invalid displayed level")
    if len({price for price, _ in parsed}) != len(parsed):
        raise ValueError("Duplicate displayed price")
    parsed.sort(key=lambda level: level[0], reverse=side == "SELL")
    fills = []
    remaining = requested_base
    for price, available_base in parsed:
        if remaining <= 0:
            break
        if limit_price is not None and (
            (side == "BUY" and price > limit_price) or (side == "SELL" and price < limit_price)
        ):
            break
        filled = min(remaining, available_base, budget / price if budget is not None else remaining)
        if filled <= 0:
            break
        fills.append((price, filled))
        remaining -= filled
        if budget is not None:
            budget = max(0.0, budget - filled * price)
    return BaseQuantityReceipt(requested_base, tuple(fills), fee_bps)


def walk_lotted_entry(side, requested_base, levels, notional_ceiling, *, lot_step=None, limit_price=None):
    receipt = walk_base_quantity(side, requested_base, levels, limit_price=limit_price,
                                 notional_ceiling=notional_ceiling)
    if lot_step is None:
        return receipt
    if not isfinite(lot_step) or lot_step <= 0:
        raise ValueError("Invalid base lot step")
    step = Decimal(str(lot_step))
    lots = (Decimal(str(receipt.filled_base)) / step).to_integral_value(rounding=ROUND_DOWN)
    usable = float(lots * step)
    if usable <= 0:
        return BaseQuantityReceipt(requested_base, (), receipt.fee_bps)
    exact = walk_base_quantity(side, usable, levels, limit_price=limit_price,
                               notional_ceiling=notional_ceiling)
    if not abs(exact.filled_base - usable) <= 1e-12 * max(usable, lot_step):
        return BaseQuantityReceipt(requested_base, (), receipt.fee_bps)
    return BaseQuantityReceipt(requested_base, exact.fills, exact.fee_bps)


def simulate_maker_fill(
    side: str,                          # "BUY" or "SELL"
    notional_usdt: float,               # How much USDT to buy/sell
    best_price: float,                  # Best bid (for BUY) or best ask (for SELL)
    mid_price: float,
    adverse_selection_bps: float = ADVERSE_SELECTION_HAIRCUT_BPS,
    opposite_best_price: Optional[float] = None,
) -> FillResult:
    """Simulates a non-optimistic passive Maker fill at top-of-book.

    Captures the passive limit price with zero book-walk slippage, earns maker fee tier (2.0 bps),
    and applies an institutional adverse selection penalty (1.0 - 2.0 bps) to ensure paper rigor.
    Enforces post-only boundary against crossing the spread.
    """
    if best_price <= 0.0:
        best_price = mid_price

    # Post-only check: if maker limit order crosses opposite best price, clamp to preserve passive queue
    if opposite_best_price and opposite_best_price > 0.0:
        if side == "BUY" and best_price >= opposite_best_price:
            best_price = opposite_best_price - 0.01
        elif side == "SELL" and best_price <= opposite_best_price:
            best_price = opposite_best_price + 0.01

    # Adverse selection penalty: buyer fills slightly higher than un-shocked limit, seller slightly lower
    if side == "BUY":
        fill_price = best_price * (1.0 + (adverse_selection_bps / 10_000))
    else:
        fill_price = best_price * (1.0 - (adverse_selection_bps / 10_000))

    slippage_bps = abs((fill_price - mid_price) / mid_price * 10_000)
    fee_usdt = notional_usdt * (MAKER_FEE_BPS / 10_000)

    return FillResult(
        avg_price=fill_price,
        slippage_bps=slippage_bps,
        filled_notional=notional_usdt,
        requested_notional=notional_usdt,
        partial=False,
        levels_consumed=1,
        fee_usdt=fee_usdt,
    )



def simulate_fill(
    side: str,                          # "BUY" or "SELL"
    notional_usdt: float,               # How much USDT to buy/sell
    levels: List[Tuple[float, float]],  # [(price, qty_base), ...] — already sorted best-first
    mid_price: float,
    gap_risk: bool = False,             # True for SL/forced exits
) -> FillResult:
    """Walk the orderbook levels and compute realistic fill price."""
    remaining = notional_usdt
    total_cost = 0.0
    total_base = 0.0
    levels_used = 0

    for price, qty_base in levels:
        if remaining <= 0:
            break
        available_notional = price * qty_base
        fill_notional = min(remaining, available_notional)
        fill_base = fill_notional / price

        total_cost += fill_notional
        total_base += fill_base
        remaining -= fill_notional
        levels_used += 1

    if total_base == 0:
        # Empty book — return mid with large slippage
        logger.warning(f"Empty orderbook on {side} side, returning mid price")
        return FillResult(
            avg_price=mid_price,
            slippage_bps=50.0,
            filled_notional=0.0,
            requested_notional=notional_usdt,
            partial=True,
            levels_consumed=0,
            fee_usdt=0.0,
        )

    avg_price = total_cost / total_base
    filled_notional = total_cost
    partial = remaining > 0.01  # More than $0.01 unfilled

    # Slippage: positive = paid more (worse for buyer), negative = received less (worse for seller)
    raw_slippage_bps = (avg_price - mid_price) / mid_price * 10_000
    if side == "SELL":
        raw_slippage_bps = -raw_slippage_bps  # Seller gets less than mid

    if gap_risk:
        raw_slippage_bps *= GAP_RISK_MULTIPLIER
        # Re-derive avg_price to reflect adverse gap slippage
        if side == "BUY":
            avg_price = mid_price * (1.0 + raw_slippage_bps / 10_000)
        else:
            avg_price = mid_price * (1.0 - raw_slippage_bps / 10_000)
        filled_notional = total_base * avg_price

    fee_usdt = filled_notional * (TAKER_FEE_BPS / 10_000)

    return FillResult(
        avg_price=avg_price,
        slippage_bps=abs(raw_slippage_bps),
        filled_notional=filled_notional,
        requested_notional=notional_usdt,
        partial=partial,
        levels_consumed=levels_used,
        fee_usdt=fee_usdt,
    )


def get_ask_levels(orderbook) -> List[Tuple[float, float]]:
    """Extract canonically sorted ask levels from BoundedOrderbook (best/lowest ask first)."""
    try:
        snap = orderbook.asks
        return sorted(
            ((float(p), float(q)) for p, q in snap.items() if float(q) > 0.0),
            key=lambda x: x[0],
        )
    except Exception:
        return []


def get_bid_levels(orderbook) -> List[Tuple[float, float]]:
    """Extract canonically sorted bid levels from BoundedOrderbook (best/highest bid first)."""
    try:
        snap = orderbook.bids
        return sorted(
            ((float(p), float(q)) for p, q in snap.items() if float(q) > 0.0),
            key=lambda x: x[0],
            reverse=True,
        )
    except Exception:
        return []
