"""Realistic crypto paper trading engine.

Simulates perpetual futures positions with:
- Orderbook-walk slippage on entry and exit
- Taker fees (0.04%) on both legs
- 8-hour funding rate charges at real rates from derivatives engine
- Observed stop gaps and executable book costs measured separately
- Cross-margin liquidation guard (position wiped if margin < 0)

All positions stored in SQLite crypto_paper_positions table.
In-memory position cache for fast P&L updates on every mark price tick.
"""
import asyncio
import logging
import json
from math import isfinite
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any

from collectors.orderbook import BoundedOrderbook
from collectors.derivatives import derivatives_engine
from core.clock import now_utc_ms, now_utc_iso
from paper.slippage import (
    simulate_fill, get_ask_levels, get_bid_levels,
    TAKER_FEE_BPS, MAKER_FEE_BPS, FillResult
)
from storage.sqlite_store import sqlite_store
from paper.exit_ledger import exit_state, settle_exit
from paper.equity import (
    desk_equity, drawdown_basis, is_market_position, open_mark_pnl, open_net_pnl,
    partial_realised_pnl, remaining_margin, remaining_notional,
)
from paper.slippage import walk_base_quantity, walk_lotted_entry
from paper.passive_entry import observe_limit_fill
from paper.risk_commit import check_paper_entry
from paper.funding import apply_settled_funding, parse_observation

logger = logging.getLogger("paper.engine")

# Capital allocation per paper desk (USDT)
QUANT_CAPITAL_USDT = 10_000.0
OVERMIND_CAPITAL_USDT = 10_000.0
SUPERHUMAN_CAPITAL_USDT = OVERMIND_CAPITAL_USDT  # Backward compatibility alias
PAPER_CAPITAL_USDT = QUANT_CAPITAL_USDT  # Default backward compat

CANONICAL_DESKS = {"QUANT", "OVERMIND"}
DESK_ALIAS_MAP = {
    "SUPERHUMAN": "OVERMIND",
    "OVERMIND": "OVERMIND",
    "OVERMIND_AI": "OVERMIND",
    "QUANT": "QUANT",
    "ALL": "ALL",
}


def normalize_desk(desk: Optional[str]) -> str:
    """Normalizes desk strings, aliasing legacy SUPERHUMAN to OVERMIND."""
    if not desk:
        return "QUANT"
    return DESK_ALIAS_MAP.get(desk.upper(), "QUANT")


# Default leverage (5x = 20% margin requirement)
DEFAULT_LEVERAGE = 5

# Maintenance margin ratio — position liquidated below this
MAINTENANCE_MARGIN_RATIO = 0.005  # 0.5%

# Funding interval in seconds (8 hours)
FUNDING_INTERVAL_S = 8 * 3600


@dataclass
class PaperPosition:
    position_id: str
    symbol: str
    direction: str            # "LONG" or "SHORT"
    notional_usdt: float      # Total notional value
    leverage: int = DEFAULT_LEVERAGE
    entry_price: float = 0.0
    entry_slippage_bps: float = 0.0
    entry_fee_usdt: float = 0.0
    margin_usdt: float = 0.0        # notional / leverage

    # Live-updated fields
    mark_price: float = 0.0
    unrealised_pnl: float = 0.0
    funding_paid_usdt: float = 0.0
    total_fees_usdt: float = 0.0

    # Exit fields (filled on close)
    exit_price: Optional[float] = None
    exit_slippage_bps: Optional[float] = None
    exit_fee_usdt: Optional[float] = None
    realised_pnl: Optional[float] = None
    exit_reason: Optional[str] = None
    status: str = "OPEN"      # "OPEN" | "CLOSED" | "LIQUIDATED"

    # Timestamps
    opened_at_ms: int = field(default_factory=now_utc_ms)
    closed_at_ms: Optional[int] = None
    last_funding_at_ms: int = field(default_factory=now_utc_ms)

    # Risk parameters set at open
    stop_loss_price: Optional[float] = None
    take_profit_price: Optional[float] = None
    max_hold_ms: Optional[int] = None

    # Quantitative Alpha & Risk Controller Provenance
    strategy_id: str = "STRAT_UNKNOWN"
    candidate_id: str = ""
    signal_score: float = 0.0
    expected_edge_bps: float = 0.0
    regime: str = "RANGE"
    risk_loss_usd: float = 0.0
    stop_loss_distance_usd: float = 0.0
    desk: str = "QUANT"  # "QUANT" or "SUPERHUMAN"
    execution_mode: str = "LIVE_PAPER"  # "LIVE_PAPER" | "TEST_SYNTHETIC" | "BACKTEST_REPLAY"

    # Copilot Phase 2 Defensive Execution State
    defense_stress_streak_s: int = 0
    defense_tier1_applied: bool = False
    sti_stress_streak_s: int = 0

    # Adverse distance (bps of entry) between the simulated exit fill and the stop/ratchet trigger level.
    # Total stop-to-fill distance includes the gap and the book walk.
    exit_overshoot_bps: Optional[float] = None

    pending_exit_reason: Optional[str] = None
    exited_qty_base: float = 0.0
    exit_receipt_notional: float = 0.0
    exit_receipt_fees: float = 0.0
    exit_slippage_usdt: Optional[float] = None
    exit_gap_usdt: Optional[float] = None

    @property
    def remaining_qty_base(self) -> float:
        return max(0.0, self.qty_base - self.exited_qty_base)

    @property
    def partial_realised(self) -> float:
        return partial_realised_pnl(vars(self))

    def update_mark(self, mark: float):
        self.mark_price = mark
        sign = 1 if self.direction == "LONG" else -1
        self.unrealised_pnl = sign * (mark - self.entry_price) * self.remaining_qty_base

    def equity(self) -> float:
        """Collateral plus net P&L, including any partial exits exactly once."""
        if self.status in ("CLOSED", "LIQUIDATED"):
            return self.margin_usdt + (self.realised_pnl or 0.0)
        return self.margin_usdt + open_net_pnl(vars(self))

    def is_liquidated(self) -> bool:
        return self.equity() < remaining_notional(vars(self)) * MAINTENANCE_MARGIN_RATIO

    @property
    def qty_base(self) -> float:
        """Signed or unsigned base token quantity (e.g. 0.05 BTC)."""
        return (self.notional_usdt / self.entry_price) if self.entry_price > 0 else 0.0

    def to_dict(self) -> dict:
        return {
            "position_id": self.position_id,
            "symbol": self.symbol,
            "direction": self.direction,
            "qty_base": self.qty_base,
            "remaining_qty_base": self.remaining_qty_base if self.status in ("OPEN", "EXIT_PENDING") else 0.0,
            "remaining_notional_usdt": remaining_notional(vars(self)),
            "pending_exit_reason": self.pending_exit_reason,
            "exited_qty_base": self.exited_qty_base,
            "partial_realised_pnl": self.partial_realised if self.status in ("OPEN", "EXIT_PENDING") else 0.0,
            "exit_receipt_notional": self.exit_receipt_notional,
            "exit_receipt_fees": self.exit_receipt_fees,
            "notional_usdt": self.notional_usdt,
            "leverage": self.leverage,
            "entry_price": self.entry_price,
            "entry_slippage_bps": self.entry_slippage_bps,
            "entry_fee_usdt": self.entry_fee_usdt,
            "margin_usdt": self.margin_usdt,
            "mark_price": self.mark_price,
            "unrealised_pnl": self.unrealised_pnl,
            "funding_paid_usdt": self.funding_paid_usdt,
            "total_fees_usdt": self.total_fees_usdt,
            "exit_price": self.exit_price,
            "exit_slippage_bps": self.exit_slippage_bps,
            "exit_slippage_usdt": self.exit_slippage_usdt,
            "exit_gap_usdt": self.exit_gap_usdt,
            "exit_fee_usdt": self.exit_fee_usdt,
            "realised_pnl": self.realised_pnl,
            "exit_reason": self.exit_reason,
            "status": self.status,
            "stop_loss_price": self.stop_loss_price,
            "take_profit_price": self.take_profit_price,
            "opened_at_ms": self.opened_at_ms,
            "closed_at_ms": self.closed_at_ms,
            "last_funding_at_ms": self.last_funding_at_ms,
            "equity": self.equity(),
            "roe_pct": (self.unrealised_pnl / self.margin_usdt * 100) if self.margin_usdt else 0.0,
            "strategy_id": self.strategy_id,
            "candidate_id": self.candidate_id,
            "signal_score": self.signal_score,
            "expected_edge_bps": self.expected_edge_bps,
            "regime": self.regime,
            "max_hold_ms": self.max_hold_ms,
            "risk_loss_usd": self.risk_loss_usd,
            "stop_loss_distance_usd": self.stop_loss_distance_usd,
            "desk": self.desk,
            "execution_mode": self.execution_mode,
            "defense_stress_streak_s": self.defense_stress_streak_s,
            "defense_tier1_applied": self.defense_tier1_applied,
            "sti_stress_streak_s": self.sti_stress_streak_s,
            "exit_overshoot_bps": self.exit_overshoot_bps,
        }


class PaperEngine:
    """Realistic paper trading engine for crypto perpetual futures."""

    def __init__(self):
        # In-memory position store — position_id → PaperPosition
        self._positions: Dict[str, PaperPosition] = {}
        self._open_position_ids: set = set()
        self._synced_positions_len: int = 0
        self._managed_mark_events: Dict[str, int] = {}
        self._last_equity_sample_bucket = -1
        self._lock = asyncio.Lock()
        # Cold-Boot Recovery Grace Window (Auditor Amendment 3)
        self._boot_time_ms = now_utc_ms()
        self._boot_grace_until_ms = self._boot_time_ms + (15 * 60 * 1000)  # 15 minutes
        sqlite_store.init_paper_tables()
        self.hydrate_from_db()

    def _get_open_positions_unlocked(self) -> List[PaperPosition]:
        """Return currently OPEN positions in O(open) while syncing external _positions mutations."""
        if not hasattr(self, "_open_position_ids"):
            self._open_position_ids = {pid for pid, p in self._positions.items() if p.status == "OPEN"}
            self._synced_positions_len = len(self._positions)
        elif len(self._positions) != getattr(self, "_synced_positions_len", -1):
            self._open_position_ids = {pid for pid, p in self._positions.items() if p.status == "OPEN"}
            self._synced_positions_len = len(self._positions)
        open_list: List[PaperPosition] = []
        stale: List[str] = []
        for pid in list(self._open_position_ids):
            pos = self._positions.get(pid)
            if pos is not None and pos.status == "OPEN":
                open_list.append(pos)
            else:
                stale.append(pid)
        for pid in stale:
            self._open_position_ids.discard(pid)
        return open_list

    def hydrate_from_db(self):
        """Hydrates in-memory positions from SQLite database on startup or restart."""
        self._ledger_hydrated = False
        try:
            rows = sqlite_store.get_paper_positions(execution_mode="ALL", limit=-1)
            for r in rows:
                pid = r.get("position_id")
                if pid and pid not in self._positions:
                    pos = PaperPosition(
                        position_id=pid,
                        symbol=r["symbol"],
                        direction=r["direction"],
                        notional_usdt=float(r.get("notional_usdt") or 0.0),
                        leverage=int(r.get("leverage") or DEFAULT_LEVERAGE),
                        entry_price=float(r.get("entry_price") or 0.0),
                        entry_slippage_bps=float(r.get("entry_slippage_bps") or 0.0),
                        entry_fee_usdt=float(r.get("entry_fee_usdt") or 0.0),
                        margin_usdt=float(r.get("margin_usdt") or 0.0),
                        mark_price=float(r.get("mark_price") or r.get("entry_price") or 0.0),
                        unrealised_pnl=float(r.get("unrealised_pnl") or 0.0),
                        funding_paid_usdt=float(r.get("funding_paid_usdt") or 0.0),
                        total_fees_usdt=float(r.get("total_fees_usdt") or 0.0),
                        exit_price=float(r["exit_price"]) if r.get("exit_price") is not None else None,
                        exit_slippage_bps=float(r["exit_slippage_bps"]) if r.get("exit_slippage_bps") is not None else None,
                        exit_slippage_usdt=r.get("exit_slippage_usdt"),
                        exit_gap_usdt=r.get("exit_gap_usdt"),
                        exit_fee_usdt=float(r["exit_fee_usdt"]) if r.get("exit_fee_usdt") is not None else None,
                        realised_pnl=float(r["realised_pnl"]) if r.get("realised_pnl") is not None else None,
                        exit_reason=r.get("exit_reason"),
                        status=r.get("status", "OPEN"),
                        opened_at_ms=int(r.get("opened_at_ms") or 0),
                        closed_at_ms=int(r["closed_at_ms"]) if r.get("closed_at_ms") is not None else None,
                        last_funding_at_ms=int(r.get("last_funding_at_ms") or 0),
                        stop_loss_price=float(r["stop_loss_price"]) if r.get("stop_loss_price") is not None else None,
                        take_profit_price=float(r["take_profit_price"]) if r.get("take_profit_price") is not None else None,
                        strategy_id=r.get("strategy_id", "STRAT_UNKNOWN"),
                        candidate_id=r.get("candidate_id", ""),
                        signal_score=float(r.get("signal_score") or 0.0),
                        expected_edge_bps=float(r.get("expected_edge_bps") or 0.0),
                        regime=r.get("regime", "RANGE"),
                        max_hold_ms=int(r["max_hold_ms"]) if r.get("max_hold_ms") is not None else None,
                        risk_loss_usd=float(r.get("risk_loss_usd") or 0.0),
                        stop_loss_distance_usd=float(r.get("stop_loss_distance_usd") or 0.0),
                        desk=r.get("desk", "QUANT").upper(),
                        execution_mode=r.get("execution_mode", "LIVE_PAPER"),
                        defense_stress_streak_s=int(r.get("defense_stress_streak_s") or 0),
                        defense_tier1_applied=bool(r.get("defense_tier1_applied") or False),
                        exit_overshoot_bps=float(r["exit_overshoot_bps"]) if r.get("exit_overshoot_bps") is not None else None,
                    )
                    self._positions[pos.position_id] = pos
                    if pos.status in ("OPEN", "EXIT_PENDING"):
                        with sqlite_store._get_connection() as conn:
                            pos.pending_exit_reason, pos.exited_qty_base, pos.exit_receipt_notional, pos.exit_receipt_fees = exit_state(conn, pid)
                        pos.update_mark(pos.mark_price)
                        if pos.status == "OPEN":
                            self._open_position_ids.add(pos.position_id)
            self._synced_positions_len = len(self._positions)
            self._ledger_hydrated = True
            logger.info("Hydrated %d positions from SQLite into memory (%d open).", len(self._positions), len(self._open_position_ids))
        except Exception as e:
            logger.warning("Failed to hydrate positions from SQLite: %s", e)

    # ── Public API ─────────────────────────────────────────────────────────

    async def open_position(
        self,
        symbol: str,
        direction: str,          # "LONG" or "SHORT"
        notional_usdt: float,    # Size in USDT (e.g. 500)
        leverage: int = DEFAULT_LEVERAGE,
        stop_loss_price: Optional[float] = None,
        take_profit_price: Optional[float] = None,
        orderbooks: Optional[Dict[str, BoundedOrderbook]] = None,
        strategy_id: str = "STRAT_UNKNOWN",
        candidate_id: str = "",
        signal_score: float = 0.0,
        expected_edge_bps: float = 0.0,
        regime: str = "RANGE",
        max_hold_ms: Optional[int] = None,
        risk_loss_usd: float = 0.0,
        stop_loss_distance_usd: float = 0.0,
        desk: str = "QUANT",
        order_type: str = "TAKER",
        execution_mode: str = "LIVE_PAPER",
        posted_limit: Optional[float] = None,
        client_order_id: Optional[str] = None,
        requested_base: Optional[float] = None,
        lot_step: Optional[float] = None,
        risk_budget_usdt: Optional[float] = None,
    ) -> dict:
        """Open a new paper position with realistic orderbook-walk or passive maker fill."""
        symbol = symbol.upper()

        if direction.upper() not in ("LONG", "SHORT"):
            return {"error": "Trade direction is not valid"}
        if (not isfinite(notional_usdt) or notional_usdt <= 0 or not 1 <= leverage <= 20
                or execution_mode not in ("LIVE_PAPER", "TEST_SYNTHETIC", "BACKTEST_REPLAY")):
            return {"error": "Invalid paper admission size, leverage or execution mode"}
        intent = ("candidate:" + candidate_id if candidate_id else "client:" + client_order_id
                  if client_order_id else "manual:" + str(uuid.uuid4()))
        try:
            fingerprint = json.dumps([symbol, direction.upper(), normalize_desk(desk), notional_usdt, leverage,
                                      stop_loss_price, take_profit_price, order_type.upper(), posted_limit,
                                      strategy_id, execution_mode, requested_base, lot_step, risk_budget_usdt], separators=(",", ":"), allow_nan=False)
        except ValueError:
            return {"error": "Invalid paper order terms"}
        existing = sqlite_store.paper_entry_receipt(intent, fingerprint)
        if existing is not None:
            return existing
        if execution_mode == "LIVE_PAPER" and not self._ledger_hydrated:
            return {"error": "RISK_REJECT_LEDGER_NOT_HYDRATED"}
        if order_type.upper() == "MAKER":
            ob = (orderbooks or {}).get(symbol)
            if ob is None:
                return {"error": "Fresh executable book required for paper limit"}
            try:
                fill = await observe_limit_fill(ob, "BUY" if direction.upper() == "LONG" else "SELL",
                                                notional_usdt, posted_limit=posted_limit,
                                                requested_base=requested_base, lot_step=lot_step)
            except (ValueError, AttributeError) as exc:
                return {"error": str(exc) or "Executable book unavailable"}
            if fill is None:
                return {"error": "PAPER_LIMIT_EXPIRED_NO_EXECUTABLE_FILL", "execution_status": "EXPIRED"}
        else:
            fill = self._simulate_entry(symbol, direction, notional_usdt, orderbooks,
                                        requested_base=requested_base, lot_step=lot_step)
        if fill is None or fill.filled_notional <= 0:
            return {"error": "Orderbook unavailable or insufficient liquidity — cannot simulate entry"}

        actual_notional = fill.filled_notional
        if risk_budget_usdt is not None:
            if not isfinite(risk_budget_usdt) or not stop_loss_price or risk_budget_usdt <= 0:
                return {"error": "RISK_REJECT_UNVERIFIED_EXECUTABLE_RISK_BUDGET"}
            # Charge the filled quantity's stop distance plus the unchanged round-trip reserve.
            actual_risk = actual_notional / fill.avg_price * abs(fill.avg_price - stop_loss_price) + actual_notional * 0.0013
            if actual_risk > risk_budget_usdt + 0.01:
                return {"error": "RISK_REJECT_ACTUAL_FILL_RISK_BUDGET"}
            risk_loss_usd = actual_risk
        margin = actual_notional / leverage

        pos = PaperPosition(
            position_id=str(uuid.uuid4()),
            symbol=symbol,
            direction=direction.upper(),
            notional_usdt=actual_notional,
            leverage=leverage,
            entry_price=fill.avg_price,
            entry_slippage_bps=fill.slippage_bps,
            entry_fee_usdt=fill.fee_usdt,
            margin_usdt=margin,
            mark_price=fill.avg_price,
            total_fees_usdt=fill.fee_usdt,
            stop_loss_price=stop_loss_price,
            take_profit_price=take_profit_price,
            strategy_id=strategy_id,
            candidate_id=candidate_id,
            signal_score=signal_score,
            expected_edge_bps=expected_edge_bps,
            regime=regime,
            max_hold_ms=max_hold_ms,
            risk_loss_usd=risk_loss_usd,
            stop_loss_distance_usd=stop_loss_distance_usd,
            desk=normalize_desk(desk),
            execution_mode=execution_mode,
        )

        res = pos.to_dict()
        res["partial"] = fill.partial
        res["requested_notional"] = fill.requested_notional
        async with self._lock:
            equity = self.get_summary(desk=pos.desk)["equity_usdt"]
            res = sqlite_store.record_paper_open(
                intent, fingerprint, res,
                risk_check=lambda conn, entry: check_paper_entry(conn, entry, equity),
            )
            if "error" in res or res.get("replayed"):
                return res
            self._positions[pos.position_id] = pos
            self._open_position_ids.add(pos.position_id)
            self._synced_positions_len = len(self._positions)

        logger.info(
            f"[PAPER OPEN] {symbol} {direction} ${notional_usdt} "
            f"strat={strategy_id} cand={candidate_id} "
            f"entry={fill.avg_price:.2f} slippage={fill.slippage_bps:.2f}bps "
            f"fee=${fill.fee_usdt:.4f}"
        )
        return res

    async def hydrate_live_position(
        self,
        position_id: str,
        symbol: str,
        direction: str,
        notional_usdt: float,
        leverage: int = DEFAULT_LEVERAGE,
        entry_price: float = 0.0,
        entry_slippage_bps: float = 0.0,
        entry_fee_usdt: float = 0.0,
        stop_loss_price: Optional[float] = None,
        take_profit_price: Optional[float] = None,
        strategy_id: str = "STRAT_UNKNOWN",
        candidate_id: str = "",
        signal_score: float = 0.0,
        expected_edge_bps: float = 0.0,
        regime: str = "RANGE",
        max_hold_ms: Optional[int] = None,
        risk_loss_usd: float = 0.0,
        stop_loss_distance_usd: float = 0.0,
        desk: str = "QUANT",
        execution_mode: str = "LIVE_EXCHANGE",
    ) -> dict:
        """Hydrates a verified live exchange broker fill into the lifecycle supervisor."""
        margin = notional_usdt / leverage
        pos = PaperPosition(
            position_id=position_id,
            symbol=symbol.upper(),
            direction=direction.upper(),
            notional_usdt=notional_usdt,
            leverage=leverage,
            entry_price=entry_price,
            entry_slippage_bps=entry_slippage_bps,
            entry_fee_usdt=entry_fee_usdt,
            margin_usdt=margin,
            mark_price=entry_price,
            total_fees_usdt=entry_fee_usdt,
            stop_loss_price=stop_loss_price,
            take_profit_price=take_profit_price,
            strategy_id=strategy_id,
            candidate_id=candidate_id,
            signal_score=signal_score,
            expected_edge_bps=expected_edge_bps,
            regime=regime,
            max_hold_ms=max_hold_ms,
            risk_loss_usd=risk_loss_usd,
            stop_loss_distance_usd=stop_loss_distance_usd,
            desk=normalize_desk(desk),
            execution_mode=execution_mode,
        )
        async with self._lock:
            self._positions[pos.position_id] = pos
            self._open_position_ids.add(pos.position_id)
            self._synced_positions_len = len(self._positions)
            sqlite_store.upsert_paper_position(pos.to_dict())
            if candidate_id:
                sqlite_store.update_candidate_paper_execution(candidate_id, entry_price=entry_price, position_id=pos.position_id)
        logger.info(
            f"[LIVE HYDRATE] {pos.symbol} {pos.direction} notional=${pos.notional_usdt:.2f} "
            f"entry={pos.entry_price:.2f} SL={pos.stop_loss_price} TP={pos.take_profit_price} desk={pos.desk} mode={pos.execution_mode}"
        )
        return pos.to_dict()

    async def close_position(
        self,
        position_id: str,
        reason: str = "MANUAL",
        orderbooks: Optional[Dict[str, BoundedOrderbook]] = None,
        gap_risk: bool = False,
    ) -> dict:
        """Close an open position with realistic exit slippage."""
        async with self._lock:
            pos = self._positions.get(position_id)
            if pos is None:
                return {"error": f"Position {position_id} not found"}
            if pos.status != "OPEN":
                return {"error": f"Position already {pos.status}"}

            # Live Exchange Isolation (Track 1 Safety): Never close live positions locally with simulated fills
            if getattr(pos, "execution_mode", "LIVE_PAPER") == "LIVE_EXCHANGE":
                pos.status = "EXIT_PENDING"
                sqlite_store.upsert_paper_position(pos.to_dict())
                asyncio.create_task(self._execute_live_exit(pos, reason, pos.mark_price))
                return {"status": "EXIT_PENDING", "position_id": position_id, "execution_mode": "LIVE_EXCHANGE"}

            return self._settle_paper_exit(pos, reason, orderbooks)

    def get_positions(
        self,
        symbol: Optional[str] = None,
        status: str = "OPEN",
        desk: Optional[str] = None,
        version: Optional[str] = None,
        execution_mode: Optional[str] = "LIVE_PAPER",
        exclude_test: bool = True,
    ) -> List[dict]:
        v2_start = 1791268500000  # Oct 6, 2026 06:35:00 UTC
        positions = [
            p.to_dict() for p in self._positions.values()
            if p.status == status
            and (symbol is None or p.symbol == symbol.upper())
            and (desk is None or desk.upper() == "ALL" or normalize_desk(p.desk) == normalize_desk(desk))
            and (version is None or version.upper() == "ALL" or (version.upper() == "V2" and p.opened_at_ms >= v2_start) or (version.upper() == "V1" and p.opened_at_ms < v2_start))
            and (execution_mode is None or execution_mode.upper() == "ALL" or getattr(p, "execution_mode", "LIVE_PAPER") == execution_mode.upper())
            and (not exclude_test or p.exit_reason not in ("TEST_CLOSE", "TEST_DISPATCH"))
        ]
        return sorted(positions, key=lambda x: x["opened_at_ms"], reverse=True)

    def _calc_summary(self, positions_list: List[PaperPosition], capital: float, desk_label: str) -> dict:
        # Exclude synthetic test positions from production summary calculations
        sanitized = [p for p in positions_list if is_market_position(vars(p))]
        open_pos = [p for p in sanitized if p.status in ("OPEN", "EXIT_PENDING")]
        # Include LIQUIDATED trades alongside CLOSED trades so losses are never hidden
        closed_pos = [p for p in sanitized if p.status in ("CLOSED", "LIQUIDATED")]

        # Open equity nets already incurred entry fees and accrued funding
        total_unrealised = sum(open_mark_pnl(vars(p)) for p in open_pos)
        total_realised = sum(p.realised_pnl or 0.0 for p in closed_pos) + sum(p.partial_realised for p in open_pos)
        # Legacy total_fees_usdt sometimes combined funding with execution fees.
        total_fees = sum(p.entry_fee_usdt + (p.exit_fee_usdt if p.exit_fee_usdt is not None else p.exit_receipt_fees)
                         for p in sanitized)
        total_funding = sum(p.funding_paid_usdt for p in sanitized)
        margin_used = sum(remaining_margin(vars(p)) for p in open_pos)
        
        current_equity = desk_equity(capital, map(vars, open_pos), map(vars, closed_pos))
        margin_free = max(0.0, current_equity - margin_used)

        win_positions = [p for p in closed_pos if (p.realised_pnl or 0.0) > 0]
        loss_positions = [p for p in closed_pos if (p.realised_pnl or 0.0) <= 0]
        wins = len(win_positions)
        losses = len(loss_positions)
        win_rate = (wins / len(closed_pos) * 100) if closed_pos else 0.0

        net_wins = sum(p.realised_pnl or 0.0 for p in win_positions)
        net_losses = abs(sum(p.realised_pnl or 0.0 for p in loss_positions))
        avg_win = (net_wins / wins) if wins else 0.0
        avg_loss = (net_losses / losses) if losses else 0.0
        payoff_ratio = round(avg_win / avg_loss, 2) if avg_loss > 0 else (round(avg_win, 2) if avg_win > 0 else 0.0)
        profit_factor = round(net_wins / net_losses, 2) if net_losses > 0 else (round(net_wins, 2) if net_wins > 0 else 0.0)

        return {
            "desk": desk_label,
            "capital_usdt": capital,
            "equity_usdt": round(current_equity, 4),
            "margin_used_usdt": round(margin_used, 4),
            "margin_free_usdt": round(margin_free, 4),
            "open_positions": len(open_pos),
            "total_trades": len(closed_pos),
            "win_rate_pct": round(win_rate, 2),
            "profit_factor": profit_factor,
            "payoff_ratio": payoff_ratio,
            "avg_win_usdt": round(avg_win, 2),
            "avg_loss_usdt": round(avg_loss, 2),
            "total_unrealised_pnl": round(total_unrealised, 4),
            "total_realised_pnl": round(total_realised, 4),
            "total_fees_paid_usdt": round(total_fees, 4),
            "total_funding_paid_usdt": round(total_funding, 4),
            "funding_coverage": "RECORDED_ONLY_GAPS_POSSIBLE",
            "net_pnl": round(current_equity - capital, 4),
        }

    def get_summary(self, desk: str = "ALL", version: str = "ALL") -> dict:
        v2_start = 1791268500000  # Oct 6, 2026 06:35:00 UTC
        raw_positions = list(self._positions.values())

        if version and version.upper() == "V2":
            all_positions = [p for p in raw_positions if p.opened_at_ms >= v2_start]
        elif version and version.upper() == "V1":
            all_positions = [p for p in raw_positions if p.opened_at_ms < v2_start]
        else:
            all_positions = raw_positions

        quant_positions = [p for p in all_positions if p.desk == "QUANT"]
        overmind_positions = [p for p in all_positions if normalize_desk(p.desk) == "OVERMIND"]

        quant_summary = self._calc_summary(quant_positions, QUANT_CAPITAL_USDT, "QUANT")
        overmind_summary = self._calc_summary(overmind_positions, OVERMIND_CAPITAL_USDT, "OVERMIND")
        combined_summary = self._calc_summary(all_positions, QUANT_CAPITAL_USDT + OVERMIND_CAPITAL_USDT, "ALL")

        d_norm = normalize_desk(desk)
        if d_norm == "QUANT":
            res = dict(quant_summary)
        elif d_norm in ("OVERMIND", "SUPERHUMAN"):
            res = dict(overmind_summary)
        else:
            res = dict(combined_summary)

        res["version"] = version.upper() if version else "ALL"
        res["quant"] = quant_summary
        res["overmind"] = overmind_summary
        res["superhuman"] = overmind_summary  # Backward-compatibility alias
        return res

    # ── Background loops ────────────────────────────────────────────────────

    async def run_mark_price_updater(self):
        """Update unrealised PnL and check SL/TP on every mark price tick (1s)."""
        while True:
            await asyncio.sleep(1)
            async with self._lock:
                from collectors.binance_ws import collector
                now = now_utc_ms()
                for pos in self._get_open_positions_unlocked():
                    if pos.execution_mode == "LIVE_EXCHANGE":
                        continue  # this build has no exchange management authority
                    tracker = derivatives_engine.trackers.get(pos.symbol)
                    event = getattr(tracker, "mark_event_ms", 0)
                    received = getattr(tracker, "mark_received_ms", 0)
                    if (tracker and tracker.mark_price and event > self._managed_mark_events.get(pos.position_id, 0)
                            and 0 <= now - received <= 5_000 and -1000 <= now - event <= 5_000):
                        self._managed_mark_events[pos.position_id] = event
                        pos.update_mark(tracker.mark_price)
                        self._check_sl_tp(pos)
                        if pos.status == "OPEN" and pos.is_liquidated():
                            self._settle_paper_exit(pos, "LIQUIDATION_RISK", collector.orderbooks)
                    elif pos.pending_exit_reason:
                        self._settle_paper_exit(pos, pos.pending_exit_reason, collector.orderbooks)
                    elif pos.max_hold_ms:
                        grace = 15 * 60_000 if pos.opened_at_ms < self._boot_time_ms and now < self._boot_grace_until_ms else 0
                        if now - pos.opened_at_ms >= int(pos.max_hold_ms * 2.5) + grace:
                            self._settle_paper_exit(pos, "RUNNER_MAX_HOLD_CEILING", collector.orderbooks)
                    if pos.status != "OPEN":
                        self._open_position_ids.discard(pos.position_id)
                        self._managed_mark_events.pop(pos.position_id, None)

                if now // 60_000 != self._last_equity_sample_bucket:
                    try:
                        self._record_verified_equity_marks(now)
                    except Exception:
                        logger.exception("Verified paper equity sample unavailable")
                    else:
                        self._last_equity_sample_bucket = now // 60_000

    def _record_verified_equity_marks(self, now):
        from paper.dispatcher import PortfolioRiskController, paper_dispatcher
        if not self._ledger_hydrated:
            return
        controller = paper_dispatcher.risk_controller
        if controller._get_store() is not sqlite_store:
            controller = PortfolioRiskController(store=sqlite_store)
        for desk in ("QUANT", "OVERMIND"):
            def verified(p):
                tracker = derivatives_engine.trackers.get(p.symbol)
                receipt = getattr(tracker, "mark_received_ms", 0)
                event = getattr(tracker, "mark_event_ms", 0)
                return (
                    receipt > 0 and event > 0 and 0 <= now - receipt <= 5_000
                    and -1_000 <= now - event <= 5_000
                    and event == self._managed_mark_events.get(p.position_id)
                    and isfinite(p.mark_price) and p.mark_price > 0
                )
            rows = [p for p in self._positions.values()
                    if DESK_ALIAS_MAP.get(p.desk.upper()) == desk and is_market_position(vars(p))]
            if any(p.status == "EXIT_PENDING" or (p.execution_mode == "LIVE_EXCHANGE" and p.status == "OPEN")
                   for p in rows):
                continue
            desk_open = [p for p in rows if p.status == "OPEN"]
            if all(verified(p) for p in desk_open):
                closed = [vars(p) for p in rows if p.status in ("CLOSED", "LIQUIDATED")]
                if any(not p["closed_at_ms"] or p["realised_pnl"] is None for p in closed):
                    continue
                equity, peak, day = drawdown_basis(
                    PAPER_CAPITAL_USDT, map(vars, desk_open), closed, now, controller._peak_start(desk, now)
                )
                sqlite_store.record_verified_paper_equity(desk, now, equity)
                controller.observe_equity(desk, now, equity, realized_peak=peak, fallback_day=day)

    async def run_funding_charger(self):
        """Backfill recent settled public observations, never estimate missing funding."""
        import httpx
        from config.settings import settings

        lookback = 7 * 24 * 60 * 60 * 1000
        async with httpx.AsyncClient(timeout=8.0) as client:
            while True:
                await asyncio.sleep(120)
                now = now_utc_ms()
                try:
                    symbols = sqlite_store.paper_funding_symbols(now - lookback)
                except Exception:
                    logger.exception("Paper funding ledger unavailable")
                    continue
                for symbol, earliest in symbols:
                    try:
                        response = await client.get(
                            f"{settings.BINANCE_FUTURES_REST}/fapi/v1/fundingRate",
                            params={"symbol": symbol, "startTime": max(earliest, now - lookback),
                                    "endTime": now, "limit": 500},
                        )
                        response.raise_for_status()
                        rows = response.json()
                        if not isinstance(rows, list):
                            raise ValueError("Unexpected public funding response")
                        observations = [parse_observation(r, symbol, now) for r in rows]
                        async with self._lock:
                            for obs in sorted((x for x in observations if x is not None), key=lambda x: x.time_ms):
                                for pid, (charge, time_ms) in apply_settled_funding(sqlite_store, obs).items():
                                    pos = self._positions.get(pid)
                                    if pos:
                                        pos.funding_paid_usdt += charge
                                        pos.last_funding_at_ms = max(pos.last_funding_at_ms, time_ms)
                                        if pos.realised_pnl is not None:
                                            pos.realised_pnl -= charge
                    except (httpx.HTTPError, ValueError):
                        logger.warning("Settled funding unavailable for %s; no estimate booked", symbol)
                    except Exception:
                        logger.exception("Paper funding reconciliation failed for %s", symbol)

    # ── Internal helpers ────────────────────────────────────────────────────

    def _simulate_entry(
        self, symbol: str, direction: str, notional: float,
        orderbooks: Optional[Dict], *, requested_base=None, lot_step=None,
    ) -> Optional[FillResult]:
        if not orderbooks or symbol not in orderbooks:
            return None
        ob = orderbooks[symbol]
        try:
            snap = ob.get_executable_snapshot()
        except (ValueError, AttributeError):
            return None
        mid = snap.mid_price

        if direction.upper() == "LONG":
            levels = get_ask_levels(ob)
        else:
            levels = get_bid_levels(ob)
        if requested_base is None and lot_step is None:
            return simulate_fill("BUY" if direction.upper() == "LONG" else "SELL", notional, levels, mid)
        side = "BUY" if direction.upper() == "LONG" else "SELL"
        try:
            receipt = walk_lotted_entry(side, requested_base if requested_base is not None else notional / mid,
                                        levels, notional, lot_step=lot_step)
        except ValueError:
            return None
        if not receipt.filled_base:
            return None
        return FillResult(receipt.avg_price, abs(receipt.avg_price - mid) / mid * 10000, receipt.filled_notional,
                          notional, receipt.remaining_base > 1e-12, len(receipt.fills), receipt.fee_usdt)

    def _settle_paper_exit(self, pos, reason, orderbooks):
        if pos.pending_exit_reason and pos.pending_exit_reason != "TAKE_PROFIT":
            reason = pos.pending_exit_reason
        if reason == "TAKE_PROFIT" and not pos.take_profit_price:
            return {"error": "Position has no configured take-profit limit"}
        ob = (orderbooks or {}).get(pos.symbol)
        snapshot = receipt = None
        if ob is not None and pos.remaining_qty_base > 0:
            try:
                snapshot = ob.get_executable_snapshot()
                side = "SELL" if pos.direction == "LONG" else "BUY"
                receipt = walk_base_quantity(
                    side, pos.remaining_qty_base,
                    get_bid_levels(ob) if side == "SELL" else get_ask_levels(ob),
                    limit_price=pos.take_profit_price if reason == "TAKE_PROFIT" else None,
                )
            except (ValueError, AttributeError):
                snapshot = receipt = None
        state = settle_exit(sqlite_store, pos.position_id, reason, snapshot, receipt, now_utc_ms())
        if state is None:
            return {"error": "Paper position is not durably open"}
        execution = {key: state.pop(key) for key in ("last_fill_qty", "last_fill_fee", "last_fill_price")}
        for key, value in state.items():
            setattr(pos, key, value)
        if pos.status == "CLOSED":
            self._open_position_ids.discard(pos.position_id)
        else:
            pos.update_mark(pos.mark_price)
        return {**pos.to_dict(), **execution, "exit_execution_status":
                "FILLED" if pos.status == "CLOSED" else
                "PARTIALLY_FILLED" if pos.exited_qty_base > 0 else "AWAITING_EXECUTABLE_BOOK"}

    def _check_sl_tp(self, pos: PaperPosition):
        """Trigger SL/TP exits synchronously within the mark-price loop lock."""
        if pos.status != "OPEN":
            return
        mark = pos.mark_price
        hit = False
        reason = ""
        gap = False

        # Calibrated Ratchet Engine (Auditor Amendment 1 / v2.5 Specification):
        # Scalper & Short-Horizon strategies (TP <= 60 bps: S2, SH2, SH3) MUST NOT feature trailing ratchets
        # because a 30 bps noise buffer cannot be maintained without turning net profit negative under taker friction.
        # Macro and Swing strategies (TP >= 120 bps: S4, SH1, SH4, S1, S3) utilize calibrated 3-tier ratchets (+80, +95, +140 bps).
        tp_distance_bps = 0.0
        if pos.take_profit_price and pos.entry_price > 0:
            tp_distance_bps = abs(pos.take_profit_price - pos.entry_price) / pos.entry_price * 10000.0

        is_short_horizon = (
            tp_distance_bps <= 60.0 or 
            pos.strategy_id in ("STRAT_ORDERBOOK_MOMENTUM_V1", "STRAT_SUPERHUMAN_CROSS_VENUE_V1", "STRAT_SUPERHUMAN_VOLATILITY_EXPANSION_V1")
        )

        if pos.direction == "LONG":
            if not is_short_horizon:
                t1_sl = pos.entry_price * 1.0035  # Entry + 35 bps net profit lock
                t2_sl = pos.entry_price * 1.0060  # Entry + 60 bps net profit lock
                t3_sl = pos.entry_price * 1.0100  # Entry + 100 bps net profit lock

                # Tier 3 check (+140 bps)
                if mark >= pos.entry_price * 1.0140 and (not pos.stop_loss_price or pos.stop_loss_price < t3_sl):
                    pos.stop_loss_price = t3_sl
                    sqlite_store.upsert_paper_position(pos.to_dict())
                    logger.info(f"[PAPER RATCHET TIER-3] {pos.symbol} LONG SL raised to lock in +100bps profit @ {pos.stop_loss_price:.2f}")
                # Tier 2 check (+95 bps)
                elif mark >= pos.entry_price * 1.0095 and (not pos.stop_loss_price or pos.stop_loss_price < t2_sl):
                    pos.stop_loss_price = t2_sl
                    sqlite_store.upsert_paper_position(pos.to_dict())
                    logger.info(f"[PAPER RATCHET TIER-2] {pos.symbol} LONG SL raised to lock in +60bps profit @ {pos.stop_loss_price:.2f}")
                # Tier 1 check (+80 bps)
                elif mark >= pos.entry_price * 1.0080 and (not pos.stop_loss_price or pos.stop_loss_price < t1_sl):
                    pos.stop_loss_price = t1_sl
                    sqlite_store.upsert_paper_position(pos.to_dict())
                    logger.info(f"[PAPER RATCHET TIER-1] {pos.symbol} LONG SL raised to lock in +35bps profit @ {pos.stop_loss_price:.2f}")

            if pos.stop_loss_price and mark <= pos.stop_loss_price:
                is_profit_ratchet = pos.stop_loss_price > pos.entry_price
                hit, reason, gap = True, ("RATCHET_PROFIT_LOCK" if is_profit_ratchet else "STOP_LOSS"), True
            elif pos.take_profit_price and mark >= pos.take_profit_price:
                hit, reason, gap = True, "TAKE_PROFIT", False
        else:
            if not is_short_horizon:
                t1_sl = pos.entry_price * 0.9965  # Entry - 35 bps net profit lock
                t2_sl = pos.entry_price * 0.9940  # Entry - 60 bps net profit lock
                t3_sl = pos.entry_price * 0.9900  # Entry - 100 bps net profit lock

                # Tier 3 check (+140 bps short)
                if mark <= pos.entry_price * 0.9860 and (not pos.stop_loss_price or pos.stop_loss_price > t3_sl):
                    pos.stop_loss_price = t3_sl
                    sqlite_store.upsert_paper_position(pos.to_dict())
                    logger.info(f"[PAPER RATCHET TIER-3] {pos.symbol} SHORT SL lowered to lock in +100bps profit @ {pos.stop_loss_price:.2f}")
                # Tier 2 check (+95 bps short)
                elif mark <= pos.entry_price * 0.9905 and (not pos.stop_loss_price or pos.stop_loss_price > t2_sl):
                    pos.stop_loss_price = t2_sl
                    sqlite_store.upsert_paper_position(pos.to_dict())
                    logger.info(f"[PAPER RATCHET TIER-2] {pos.symbol} SHORT SL lowered to lock in +60bps profit @ {pos.stop_loss_price:.2f}")
                # Tier 1 check (+80 bps short)
                elif mark <= pos.entry_price * 0.9920 and (not pos.stop_loss_price or pos.stop_loss_price > t1_sl):
                    pos.stop_loss_price = t1_sl
                    sqlite_store.upsert_paper_position(pos.to_dict())
                    logger.info(f"[PAPER RATCHET TIER-1] {pos.symbol} SHORT SL lowered to lock in +35bps profit @ {pos.stop_loss_price:.2f}")

            if pos.stop_loss_price and mark >= pos.stop_loss_price:
                is_profit_ratchet = pos.stop_loss_price < pos.entry_price
                hit, reason, gap = True, ("RATCHET_PROFIT_LOCK" if is_profit_ratchet else "STOP_LOSS"), True
            elif pos.take_profit_price and mark <= pos.take_profit_price:
                hit, reason, gap = True, "TAKE_PROFIT", False

        elapsed_ms = now_utc_ms() - pos.opened_at_ms

        # Structural Thesis Invalidation (STI):
        # Requires persistent structural breakdown (>= 60 seconds) rather than a 1-second transient sweep.
        # Only exits early if opposing regime AND violent CVD flow momentum (>= 1.8 sigma) persist continuously.
        tracker = derivatives_engine.trackers.get(pos.symbol)
        if not hit and tracker:
            state = tracker.get_state()
            if state:
                sti_condition = (
                    (pos.direction == "LONG" and state.regime == "TRENDING_DOWN" and state.cvd_notional_usd_zscore <= -1.8) or
                    (pos.direction == "SHORT" and state.regime == "TRENDING_UP" and state.cvd_notional_usd_zscore >= 1.8)
                )
                if sti_condition:
                    pos.sti_stress_streak_s = getattr(pos, "sti_stress_streak_s", 0) + 1
                    if pos.sti_stress_streak_s >= 60:
                        hit, reason, gap = True, "STRUCTURAL_THESIS_INVALIDATION", False
                else:
                    pos.sti_stress_streak_s = 0

        # ── COPILOT PHASE 2: ACTIVE DEFENSIVE HOOK ──────────────────────────────
        # Single-Master Execution Hook (Auditor Approved with 3 Amendments)
        from config.settings import settings
        copilot_mode = getattr(settings, "COPILOT_EXECUTION_MODE", "ADVISORY").upper()

        if not hit and copilot_mode == "ACTIVE_DEFENSE" and tracker:
            try:
                from collectors.binance_ws import collector
                ob = collector.orderbooks.get(pos.symbol) if hasattr(collector, "orderbooks") else None
            except Exception:
                ob = None

            from paper.trade_copilot import evaluate_crypto_copilot, get_strategy_streak_thresholds
            copilot_state = evaluate_crypto_copilot(pos.to_dict(), tracker, ob)

            flow_align = copilot_state.flow_align
            floating_bps = copilot_state.floating_bps
            is_stressed = (copilot_state.health_score < 30) and (flow_align <= -1.2) and (floating_bps < -10.0)

            # Update streak (in seconds)
            if is_stressed:
                pos.defense_stress_streak_s = getattr(pos, "defense_stress_streak_s", 0) + 1
            elif copilot_state.health_score >= 40 or flow_align > -0.5:
                pos.defense_stress_streak_s = 0

            # Horizon-stratified thresholds (Auditor Amendment 1)
            t1_streak_s, t2_streak_s, max_scratch_bps = get_strategy_streak_thresholds(pos.strategy_id, pos.max_hold_ms)

            # Tier 1: Soft Defense SL Tighten (Executed once)
            # Clamped with mandatory 20 bps buffer from current mark price (Auditor Amendment 2)
            if pos.defense_stress_streak_s >= t1_streak_s and not getattr(pos, "defense_tier1_applied", False):
                cushion_pct = (abs(floating_bps) + 20.0) / 10000.0
                if pos.direction == "LONG":
                    new_sl = max(mark * (1.0 - 0.0020), pos.entry_price * (1.0 - cushion_pct))
                    if not pos.stop_loss_price or new_sl > pos.stop_loss_price:
                        pos.stop_loss_price = new_sl
                        pos.defense_tier1_applied = True
                        sqlite_store.upsert_paper_position(pos.to_dict())
                        logger.info(f"[COPILOT DEFENSE TIER-1] {pos.symbol} LONG SL tightened to {pos.stop_loss_price:.2f}")
                else:
                    new_sl = min(mark * (1.0 + 0.0020), pos.entry_price * (1.0 + cushion_pct))
                    if not pos.stop_loss_price or new_sl < pos.stop_loss_price:
                        pos.stop_loss_price = new_sl
                        pos.defense_tier1_applied = True
                        sqlite_store.upsert_paper_position(pos.to_dict())
                        logger.info(f"[COPILOT DEFENSE TIER-1] {pos.symbol} SHORT SL tightened to {pos.stop_loss_price:.2f}")

            # Tier 2: Defensive Scratch Exit (Auditor Amendment 3: Immediate Taker Exit with gap=False)
            if pos.defense_stress_streak_s >= t2_streak_s:
                if max_scratch_bps <= floating_bps <= -10.0:
                    hit, reason, gap = True, "COPILOT_DEFENSIVE_SCRATCH", False
                    logger.warning(
                        f"[COPILOT DEFENSIVE SCRATCH] {pos.symbol} {pos.direction} "
                        f"streak={pos.defense_stress_streak_s}s, health={copilot_state.health_score}, "
                        f"flow={flow_align:.2f}σ, pnl={floating_bps:.1f}bps"
                    )

        # Time-stop check based on strategy lifecycle (e.g. 20m, 60m, 2h, 8h)
        if not hit and pos.max_hold_ms and elapsed_ms >= pos.max_hold_ms:
            # Check Absolute Maximum Duration Ceiling: min(2.5 * max_hold, 24 hours) (Auditor Amendment 3 / v2.5)
            absolute_max_hold_ms = min(int(pos.max_hold_ms * 2.5), 24 * 3600 * 1000)
            absolute_deadline_ms = pos.opened_at_ms + absolute_max_hold_ms
            now_ms = now_utc_ms()

            if now_ms >= absolute_deadline_ms:
                # Startup Recovery Grace Window check (Auditor Amendment 3 / v2.5):
                # Defer exit only if startup grace is active, position was opened pre-boot, and within hard ceiling + 15m
                is_boot_grace_active = (now_ms < getattr(self, "_boot_grace_until_ms", 0))
                is_pre_boot_position = (pos.opened_at_ms < getattr(self, "_boot_time_ms", now_ms))
                hard_ceiling_with_grace = absolute_deadline_ms + (15 * 60 * 1000)

                if is_boot_grace_active and is_pre_boot_position and now_ms < hard_ceiling_with_grace:
                    logger.info(
                        f"[RUNNER BOOT GRACE] {pos.symbol} hold={elapsed_ms/3600000:.1f}h past deadline, "
                        f"deferring exit during startup recovery grace window"
                    )
                else:
                    hit, reason, gap = True, "RUNNER_MAX_HOLD_CEILING", False
                    logger.info(
                        f"[RUNNER MAX HOLD CEILING] {pos.symbol} hold={elapsed_ms/3600000:.1f}h reached absolute ceiling "
                        f"({absolute_max_hold_ms/3600000:.1f}h). Triggering mandatory market exit."
                    )

            if not hit:
                # Floating Time-Stop for Armored Winning Runners (Part 2 Institutional Payoff Calibration):
                # If the position has locked in guaranteed net profit via ratchets, or is floating in profit (>= +35 bps),
                # do NOT truncate the runner with a premature TIME_STOP market exit!
                # Let the runner float risk-free until it hits full Take Profit or exits at the locked profit stop.
                is_armored_profit = (
                    (pos.direction == "LONG" and pos.stop_loss_price and pos.stop_loss_price >= pos.entry_price * 1.0020) or
                    (pos.direction == "SHORT" and pos.stop_loss_price and pos.stop_loss_price <= pos.entry_price * 0.9980)
                )
                floating_pnl_bps = ((mark - pos.entry_price) / pos.entry_price * 10000.0) if pos.direction == "LONG" else ((pos.entry_price - mark) / pos.entry_price * 10000.0)

                if is_armored_profit or floating_pnl_bps >= 35.0:
                    # Runner is floating risk-free toward full +160 bps TP ($64 / ₹5,000 INR).
                    # If floating in profit >= 35 bps but stop loss not yet ratcheted to profit, lock in +20 bps now!
                    if pos.direction == "LONG" and (not pos.stop_loss_price or pos.stop_loss_price < pos.entry_price * 1.0020):
                        pos.stop_loss_price = pos.entry_price * 1.0020
                        sqlite_store.upsert_paper_position(pos.to_dict())
                        logger.info(f"[FLOATING TIME-STOP RUNNER] {pos.symbol} LONG hold={elapsed_ms/3600000:.1f}h in profit ({floating_pnl_bps:.1f}bps). SL raised to lock +20bps @ {pos.stop_loss_price:.2f}. Runner permitted to float.")
                    elif pos.direction == "SHORT" and (not pos.stop_loss_price or pos.stop_loss_price > pos.entry_price * 0.9980):
                        pos.stop_loss_price = pos.entry_price * 0.9980
                        sqlite_store.upsert_paper_position(pos.to_dict())
                        logger.info(f"[FLOATING TIME-STOP RUNNER] {pos.symbol} SHORT hold={elapsed_ms/3600000:.1f}h in profit ({floating_pnl_bps:.1f}bps). SL lowered to lock +20bps @ {pos.stop_loss_price:.2f}. Runner permitted to float.")
                else:
                    hit, reason, gap = True, "TIME_STOP", False

        if hit:
            # Live Exchange Isolation (Track 1 Safety): Never close live positions locally with simulated fills
            if getattr(pos, "execution_mode", "LIVE_PAPER") == "LIVE_EXCHANGE":
                pos.status = "EXIT_PENDING"
                sqlite_store.upsert_paper_position(pos.to_dict())
                asyncio.create_task(self._execute_live_exit(pos, reason, mark))
                return

        if pos.execution_mode != "LIVE_EXCHANGE" and (hit or pos.pending_exit_reason):
            from collectors.binance_ws import collector
            self._settle_paper_exit(pos, reason if hit else pos.pending_exit_reason, collector.orderbooks)

    async def _execute_live_exit(self, pos: PaperPosition, reason: str, mark: float) -> None:
        """Asynchronously executes an exchange exit order for a live position, awaiting real exchange fill."""
        logger.info(
            "[LIVE EXIT TRIGGER] Initiating exchange close for %s %s (pos_id=%s) due to %s @ mark %.2f",
            pos.symbol, pos.direction, pos.position_id, reason, mark
        )
        try:
            from execution.factory import get_crypto_broker
            broker = get_crypto_broker()
            if not getattr(broker, "is_live_exchange", False):
                logger.warning("Active broker is not live exchange; cannot execute live exit for %s", pos.position_id)
                pos.status = "OPEN"
                sqlite_store.upsert_paper_position(pos.to_dict())
                return

            res = await broker.close_position(
                position_id=pos.position_id,
                reason=reason,
                exit_price=mark,
            )
            if not res or not res.is_success or res.executed_qty_base <= 0.0:
                logger.critical(
                    "CRITICAL: Exchange close failed or unconfirmed for live position %s (%s)! "
                    "Result: %s. Reverting to OPEN for supervisor recovery.",
                    pos.position_id, pos.symbol, res
                )
                async with self._lock:
                    pos.status = "OPEN"
                    sqlite_store.upsert_paper_position(pos.to_dict())
                return

            async with self._lock:
                exit_price = res.avg_fill_price or mark
                exit_fee = res.fee_usdt
                exit_slippage = res.slippage_bps

                if pos.direction == "LONG":
                    gross = (exit_price - pos.entry_price) / pos.entry_price * pos.notional_usdt
                else:
                    gross = (pos.entry_price - exit_price) / pos.entry_price * pos.notional_usdt

                total_fees = pos.entry_fee_usdt + exit_fee + pos.funding_paid_usdt
                pos.exit_price = exit_price
                pos.exit_slippage_bps = exit_slippage
                pos.exit_fee_usdt = exit_fee
                pos.total_fees_usdt = total_fees
                pos.realised_pnl = gross - total_fees
                pos.exit_reason = reason
                pos.status = "CLOSED"
                pos.closed_at_ms = now_utc_ms()
                sqlite_store.upsert_paper_position(pos.to_dict())
                if pos.candidate_id:
                    sqlite_store.update_candidate_paper_execution(
                        candidate_id=pos.candidate_id,
                        exit_price=exit_price,
                        pnl=pos.realised_pnl,
                        exit_reason=reason,
                    )
            logger.info(
                "[LIVE EXIT CONFIRMED] %s %s exit=%.2f qty=%.4f pnl=$%.4f",
                pos.symbol, pos.direction, exit_price, res.executed_qty_base, pos.realised_pnl
            )
        except Exception as e:
            logger.exception("Error executing live exit for %s: %s", pos.position_id, e)
            async with self._lock:
                pos.status = "OPEN"
                sqlite_store.upsert_paper_position(pos.to_dict())

    async def recover_pending_exits(self, broker: Optional[Any] = None) -> None:
        """Audits and reconciles any unresolved EXIT_PENDING positions across process restarts."""
        pending = [p for p in list(self._positions.values()) if p.status == "EXIT_PENDING"]
        if not pending:
            return
        logger.info("Found %d EXIT_PENDING positions awaiting restart reconciliation.", len(pending))
        try:
            if broker is None:
                from execution.factory import get_crypto_broker
                broker = get_crypto_broker()

            # 1. Authoritative snapshot verification (never assume 0 exposure on network error)
            if hasattr(broker, "get_positions_snapshot"):
                is_valid, positions, snap_err = await broker.get_positions_snapshot()
                if not is_valid:
                    logger.error("Restart recovery: exchange snapshot unavailable (%s). Aborting to prevent unsafe exit action.", snap_err)
                    return
            else:
                positions = await broker.get_positions(execution_mode="ALL")

            # 2. Query open orders on exchange to prevent duplicate exit submissions
            open_orders = await broker.get_open_orders() if hasattr(broker, "get_open_orders") else []

            for pos in pending:
                matched = [
                    p for p in positions
                    if p.symbol == pos.symbol and p.direction == pos.direction and p.qty_base > 0.0
                ]
                if not matched:
                    async with self._lock:
                        pos.status = "CLOSED"
                        pos.closed_at_ms = now_utc_ms()
                        pos.exit_reason = pos.exit_reason or "RECOVERED_CLOSED"
                        sqlite_store.upsert_paper_position(pos.to_dict())
                        logger.info("Restart recovery: %s (%s) confirmed closed on exchange. Marked CLOSED.", pos.position_id, pos.symbol)
                else:
                    # Check if an exit order is already active on exchange
                    closing_side = "SELL" if pos.direction == "LONG" else "BUY"
                    active_exit_orders = [
                        o for o in open_orders
                        if o.symbol == pos.symbol and (o.side == closing_side or getattr(o, "reduce_only", False))
                    ]
                    if active_exit_orders:
                        logger.info(
                            "Restart recovery: %s (%s) already has active exit order on exchange (%s). Awaiting execution; skipping duplicate dispatch.",
                            pos.position_id, pos.symbol, active_exit_orders[0].client_order_id
                        )
                    else:
                        logger.warning("Restart recovery: %s (%s) exposure still active on exchange with no working exit. Re-dispatching live exit.", pos.position_id, pos.symbol)
                        asyncio.create_task(self._execute_live_exit(pos, pos.exit_reason or "RESTART_EXIT_RETRY", pos.mark_price))
        except Exception as e:
            logger.error("Error during restart exit recovery: %s", e)


paper_engine = PaperEngine()
