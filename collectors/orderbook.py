"""Orderbook Tracker and Microstructure Calculator.

Maintains bounded top-20 bid/ask levels in-memory to keep RAM bounded (<30 MB).
Computes Microprice, spread bps, and multi-tier depth imbalances.
"""
from math import isfinite
from typing import Dict, List, Optional
from core.contracts import OrderbookSnapshot
from core.clock import now_utc_ms

class BoundedOrderbook:
    def __init__(self, symbol: str, market_type: str = "FUTURES", max_levels: int = 20):
        self.symbol = symbol.upper()
        self.market_type = market_type.upper()
        self.max_levels = max_levels
        
        # Internal dictionaries: price -> quantity
        self.bids: Dict[float, float] = {}
        self.asks: Dict[float, float] = {}
        self.last_update_id: int = 0
        self.last_event_time_ms: int = 0
        self.last_received_at_ms: int = 0
        self._verified_exchange_snapshot = False

    def invalidate(self) -> None:
        """Drop liquidity, retaining the last accepted clock/ID watermark."""
        self.bids.clear()
        self.asks.clear()
        self.last_received_at_ms = 0
        self._verified_exchange_snapshot = False

    @staticmethod
    def _parse_levels(levels: List[List[str]]) -> Dict[float, float]:
        parsed: Dict[float, float] = {}
        for raw_price, raw_qty in levels:
            price, qty = float(raw_price), float(raw_qty)
            if not isfinite(price) or not isfinite(qty) or price <= 0 or qty < 0:
                raise ValueError("Invalid book level")
            if qty > 0:
                if price in parsed:
                    raise ValueError("Duplicate price in book side")
                parsed[price] = qty
        return parsed

    def apply_snapshot(
        self, bids: List[List[str]], asks: List[List[str]], last_update_id: int,
        event_time_ms: int = 0, *, received_at_ms: Optional[int] = None,
    ) -> bool:
        """Replace the bounded book atomically; explicit receipt requires exchange evidence."""
        verified = received_at_ms is not None
        if verified and (
            type(event_time_ms) is not int or event_time_ms <= 0
            or type(received_at_ms) is not int or received_at_ms <= 0
            or type(last_update_id) is not int or last_update_id <= 0
        ):
            self.invalidate()
            return False
        received = received_at_ms if verified else now_utc_ms()
        if last_update_id <= self.last_update_id or (
            self.last_event_time_ms and event_time_ms < self.last_event_time_ms
        ):
            return False
        if verified and not -1_000 <= received - event_time_ms <= 3_000:
            self.invalidate()
            return False
        try:
            parsed_bids, parsed_asks = self._parse_levels(bids), self._parse_levels(asks)
            if not parsed_bids or not parsed_asks or max(parsed_bids) >= min(parsed_asks):
                raise ValueError("Empty, locked or crossed book")
        except (TypeError, ValueError, OverflowError):
            self.invalidate()
            return False

        self.bids, self.asks = parsed_bids, parsed_asks
        self.last_update_id = last_update_id
        self.last_event_time_ms = event_time_ms
        self.last_received_at_ms = received
        self._verified_exchange_snapshot = verified
        self._prune()
        return True

    def get_executable_snapshot(
        self, *, now_ms: Optional[int] = None, max_age_ms: int = 3_000,
    ) -> OrderbookSnapshot:
        """Fail closed when exchange or local receipt time is absent or stale."""
        current = now_ms if now_ms is not None else now_utc_ms()
        if not self._verified_exchange_snapshot or not (
            0 <= current - self.last_received_at_ms <= max_age_ms
            and -1_000 <= current - self.last_event_time_ms <= max_age_ms
        ):
            raise ValueError(f"Orderbook {self.symbol} lacks fresh exchange evidence")
        return self.get_snapshot()

    def apply_diff(self, bids: List[List[str]], asks: List[List[str]], final_update_id: int, event_time_ms: int):
        """Apply a diagnostic-only incremental update, never executable liquidity."""
        if final_update_id <= self.last_update_id or event_time_ms < self.last_event_time_ms:
            return
        self._verified_exchange_snapshot = False
        self.last_received_at_ms = now_utc_ms()
        for p_str, q_str in bids:
            price = float(p_str)
            qty = float(q_str)
            if qty == 0.0:
                self.bids.pop(price, None)
            else:
                self.bids[price] = qty

        for p_str, q_str in asks:
            price = float(p_str)
            qty = float(q_str)
            if qty == 0.0:
                self.asks.pop(price, None)
            else:
                self.asks[price] = qty

        self.last_update_id = final_update_id
        self.last_event_time_ms = event_time_ms
        self._prune()

    def _prune(self):
        """Keeps only top max_levels bids and asks to bound memory footprint."""
        if len(self.bids) > self.max_levels * 2:
            sorted_bids = sorted(self.bids.items(), key=lambda x: x[0], reverse=True)[:self.max_levels]
            self.bids = dict(sorted_bids)

        if len(self.asks) > self.max_levels * 2:
            sorted_asks = sorted(self.asks.items(), key=lambda x: x[0])[:self.max_levels]
            self.asks = dict(sorted_asks)

    def get_snapshot(self) -> OrderbookSnapshot:
        """Computes current orderbook metrics including microprice and depth imbalance."""
        if not self.bids or not self.asks:
            raise ValueError(f"Orderbook {self.symbol} is uninitialized")

        sorted_bids = sorted(self.bids.items(), key=lambda x: x[0], reverse=True)[:self.max_levels]
        sorted_asks = sorted(self.asks.items(), key=lambda x: x[0])[:self.max_levels]

        best_bid, best_bid_qty = sorted_bids[0]
        best_ask, best_ask_qty = sorted_asks[0]
        if best_bid >= best_ask:
            raise ValueError(f"Orderbook {self.symbol} is locked or crossed")
        mid_price = (best_bid + best_ask) / 2.0
        spread = best_ask - best_bid
        spread_bps = (spread / mid_price) * 10000.0 if mid_price > 0 else 0.0

        # Microprice calculation: weighted by opposite top-level size
        denom = best_bid_qty + best_ask_qty
        microprice = ((best_bid_qty * best_ask) + (best_ask_qty * best_bid)) / denom if denom > 0 else mid_price
        microprice_edge_bps = ((microprice - mid_price) / mid_price * 10000.0) if mid_price > 0 else 0.0

        # Helper for tier imbalance
        def calc_imbalance(bids_tier, asks_tier):
            b_vol = sum(q for _, q in bids_tier)
            a_vol = sum(q for _, q in asks_tier)
            tot = b_vol + a_vol
            imb = (b_vol - a_vol) / tot if tot > 0 else 0.0
            return b_vol, a_vol, imb

        bid_depth_1, ask_depth_1, imbalance_1 = calc_imbalance(sorted_bids[:1], sorted_asks[:1])
        bid_depth_3, ask_depth_3, imbalance_3 = calc_imbalance(sorted_bids[:3], sorted_asks[:3])
        bid_depth_5, ask_depth_5, imbalance_5 = calc_imbalance(sorted_bids[:5], sorted_asks[:5])
        bid_depth_10, ask_depth_10, imbalance_10 = calc_imbalance(sorted_bids[:10], sorted_asks[:10])

        # Notional depth for 5 levels
        bid_notional_5 = sum(p * q for p, q in sorted_bids[:5])
        ask_notional_5 = sum(p * q for p, q in sorted_asks[:5])
        tot_notional_5 = bid_notional_5 + ask_notional_5
        notional_imbalance_5 = (bid_notional_5 - ask_notional_5) / tot_notional_5 if tot_notional_5 > 0 else 0.0

        bid_depth_20 = sum(q for _, q in sorted_bids[:20])
        ask_depth_20 = sum(q for _, q in sorted_asks[:20])
        d20_total = bid_depth_20 + ask_depth_20
        imbalance_20 = (bid_depth_20 - ask_depth_20) / d20_total if d20_total > 0 else 0.0

        return OrderbookSnapshot(
            symbol=self.symbol,
            market_type=self.market_type,
            best_bid=best_bid,
            best_ask=best_ask,
            mid_price=mid_price,
            microprice=microprice,
            spread=spread,
            spread_bps=spread_bps,
            microprice_edge_bps=microprice_edge_bps,
            bid_depth_5=bid_depth_5,
            ask_depth_5=ask_depth_5,
            imbalance_1=imbalance_1,
            imbalance_3=imbalance_3,
            imbalance_5=imbalance_5,
            imbalance_10=imbalance_10,
            bid_notional_5=bid_notional_5,
            ask_notional_5=ask_notional_5,
            notional_imbalance_5=notional_imbalance_5,
            bid_depth_20=bid_depth_20,
            ask_depth_20=ask_depth_20,
            imbalance_20=imbalance_20,
            update_id=self.last_update_id,
            event_time_ms=self.last_event_time_ms,
            received_at_ms=self.last_received_at_ms
        )
