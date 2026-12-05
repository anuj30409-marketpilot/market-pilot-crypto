"""Paper Broker Implementation of BaseCryptoBroker.

Wraps the existing PaperEngine (paper/paper_engine.py) to provide:
1. BaseCryptoBroker contract compliance.
2. Signed base asset contract tracking (qty_base).
3. Realistic orderbook-walk and passive maker queue fills.
4. Seamless compatibility with existing dispatcher and strategy flows.
"""
import logging
from typing import Dict, List, Optional, Any

from execution.broker_base import (
    BaseCryptoBroker,
    OrderRequest,
    OrderExecutionResult,
    BrokerPosition,
    BrokerBalance,
    OrderStatus,
)
from paper.paper_engine import (
    paper_engine,
    PaperEngine,
    PaperPosition,
    normalize_desk,
)

logger = logging.getLogger("execution.paper_broker")


class PaperBroker(BaseCryptoBroker):
    """Paper execution broker backed by realistic paper_engine."""
    venue: str = "PAPER_SIMULATOR"
    is_live_exchange: bool = False

    def __init__(self, engine: Optional[PaperEngine] = None):
        self.engine = engine or paper_engine

    async def open_order(
        self,
        request: OrderRequest,
        orderbooks: Optional[Dict[str, Any]] = None,
    ) -> OrderExecutionResult:
        """Translates OrderRequest into PaperEngine.open_position."""
        direction = "LONG" if str(request.side).upper() in ("BUY", "LONG") else "SHORT"
        order_type = "MAKER" if (request.post_only or str(request.order_type).upper() == "MAKER") else "TAKER"

        # If quantity_base is provided but not notional, compute notional from price
        notional = request.notional_usdt
        if notional <= 0.0 and request.quantity_base > 0 and request.price:
            notional = request.quantity_base * request.price

        pos_dict = await self.engine.open_position(
            symbol=request.symbol,
            direction=direction,
            notional_usdt=notional,
            leverage=request.leverage,
            stop_loss_price=request.stop_loss_price,
            take_profit_price=request.take_profit_price,
            orderbooks=orderbooks,
            strategy_id=request.strategy_id,
            candidate_id=request.candidate_id,
            signal_score=request.signal_score,
            expected_edge_bps=request.expected_edge_bps,
            regime=request.regime,
            max_hold_ms=request.max_hold_ms,
            risk_loss_usd=request.risk_loss_usd,
            stop_loss_distance_usd=request.stop_loss_distance_usd,
            desk=request.desk,
            order_type=order_type,
            execution_mode=request.execution_mode,
            posted_limit=request.price if order_type == "MAKER" else None,
            client_order_id=request.client_order_id,
            requested_base=request.quantity_base if request.quantity_base > 0 else None,
            lot_step=request.base_lot_step,
            risk_budget_usdt=request.risk_budget_usdt,
        )

        if "error" in pos_dict:
            return OrderExecutionResult(
                client_order_id=request.client_order_id,
                symbol=request.symbol,
                status=OrderStatus.EXPIRED if pos_dict.get("execution_status") == "EXPIRED" else OrderStatus.REJECTED,
                side=request.side,
                error=pos_dict["error"],
                raw_response=pos_dict,
            )

        entry_price = float(pos_dict.get("entry_price", 0.0))
        actual_notional = float(pos_dict.get("notional_usdt", notional))
        qty_base = (actual_notional / entry_price) if entry_price > 0 else 0.0
        requested_qty = request.quantity_base if request.quantity_base > 0 else ((notional / entry_price) if entry_price > 0 else 0.0)
        is_partial = bool(pos_dict.get("partial", False))
        order_status = OrderStatus.PARTIALLY_FILLED if is_partial else OrderStatus.FILLED

        return OrderExecutionResult(
            client_order_id=request.client_order_id,
            exchange_order_id=pos_dict.get("position_id"),
            symbol=request.symbol,
            status=order_status,
            side=direction,
            executed_qty_base=qty_base,
            requested_qty_base=requested_qty,
            remaining_qty_base=max(0.0, requested_qty - qty_base),
            avg_fill_price=entry_price,
            slippage_bps=float(pos_dict.get("entry_slippage_bps", 0.0)),
            fee_usdt=float(pos_dict.get("entry_fee_usdt", 0.0)),
            is_maker=False,  # paper depth crossing does not prove maker execution
            position_id=pos_dict.get("position_id"),
            raw_response=pos_dict,
        )

    async def close_position(
        self,
        position_id: str,
        reason: str,
        exit_price: Optional[float] = None,
        orderbooks: Optional[Dict[str, Any]] = None,
    ) -> Optional[OrderExecutionResult]:
        """Closes an open paper position through PaperEngine."""
        # Caller-provided marks are not executable paper evidence.
        res_dict = await self.engine.close_position(
            position_id=position_id,
            reason=reason,
            orderbooks=orderbooks,
        )
        if not res_dict or "error" in res_dict:
            return None

        qty_base = float(res_dict.get("last_fill_qty") or 0.0)
        status = (
            OrderStatus.FILLED if res_dict.get("status") == "CLOSED" and qty_base > 0.0
            else OrderStatus.PARTIALLY_FILLED if qty_base > 0.0
            else OrderStatus.NEW
        )
        return OrderExecutionResult(
            client_order_id=f"CLOSE_{position_id[:8]}",
            exchange_order_id=position_id,
            symbol=res_dict.get("symbol", ""),
            status=status,
            side="SELL" if res_dict.get("direction") == "LONG" else "BUY",
            executed_qty_base=qty_base,
            avg_fill_price=float(res_dict.get("last_fill_price") or 0.0),
            slippage_bps=0.0,
            fee_usdt=float(res_dict.get("last_fill_fee") or 0.0),
            position_id=position_id,
            raw_response=res_dict,
        )

    async def cancel_order(self, client_order_id: str, symbol: str) -> bool:
        """Paper orders execute synchronously; cancellations of pending simulated orders succeed."""
        logger.debug("Paper order cancel requested for %s (%s)", client_order_id, symbol)
        return True

    async def get_open_orders(self, symbol: Optional[str] = None) -> List[OrderExecutionResult]:
        """Paper engine has no separate resting order queue; returns empty list."""
        return []

    async def get_positions(self, desk: Optional[str] = None, execution_mode: Optional[str] = "ALL") -> List[BrokerPosition]:
        """Returns active open positions as typed BrokerPosition objects."""
        raw_positions = self.engine.get_positions(status="OPEN", desk=desk, execution_mode=execution_mode)
        broker_positions = []
        for p in raw_positions:
            entry = float(p.get("entry_price") or 0.0)
            notional = float(p.get("notional_usdt") or 0.0)
            qty_base = float(p["remaining_qty_base"] if "remaining_qty_base" in p else (p.get("qty_base") or ((notional / entry) if entry > 0 else 0.0)))

            broker_positions.append(
                BrokerPosition(
                    position_id=p.get("position_id", ""),
                    symbol=p.get("symbol", ""),
                    direction=p.get("direction", "LONG"),
                    qty_base=qty_base,
                    notional_usdt=notional,
                    entry_price=entry,
                    mark_price=float(p.get("mark_price") or entry),
                    unrealised_pnl=float(p.get("unrealised_pnl") or 0.0),
                    leverage=int(p.get("leverage") or 5),
                    margin_usdt=float(p.get("margin_usdt") or 0.0),
                    desk=normalize_desk(p.get("desk")),
                    strategy_id=p.get("strategy_id", "STRAT_UNKNOWN"),
                    stop_loss_price=p.get("stop_loss_price"),
                    take_profit_price=p.get("take_profit_price"),
                    status=p.get("status", "OPEN"),
                    opened_at_ms=int(p.get("opened_at_ms") or 0),
                    candidate_id=p.get("candidate_id", ""),
                    total_fees_usdt=float(p.get("total_fees_usdt") or 0.0),
                )
            )
        return broker_positions

    async def get_balance(self, desk: Optional[str] = None) -> BrokerBalance:
        """Calculates equity, margin, and available balances for the desk."""
        target_desk = normalize_desk(desk)
        summary = self.engine.get_summary(desk=target_desk)

        equity = float(summary["equity_usdt"])
        margin_used = float(summary["margin_used_usdt"])
        avail = float(summary["margin_free_usdt"])
        unrealised = float(summary["total_unrealised_pnl"])

        return BrokerBalance(
            desk=target_desk,
            total_equity_usdt=equity,
            available_balance_usdt=avail,
            used_margin_usdt=margin_used,
            unrealised_pnl_usdt=unrealised,
        )

    async def get_rate_limit_health(self) -> Dict[str, Any]:
        return {
            "venue": "PAPER_SIMULATOR",
            "status": "NORMAL",
            "used_weight_1m": 0,
            "max_weight_1m": 2400,
            "used_weight_pct": 0.0,
        }


paper_broker = PaperBroker()
