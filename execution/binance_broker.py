"""Institutional Binance Futures Broker Implementation of BaseCryptoBroker.

Supports both Binance USD(M) Futures Testnet and Production endpoints:
- Default: Testnet (zero capital risk).
- Authenticated HMAC-SHA256 REST API client with recvWindow and timestamp drift protection.
- Token-bucket rate limiter tracking x-mbx-used-weight-1m HTTP response headers.
- Automatic server-side resting STOP_MARKET orders with reduceOnly=True (Auditor Amendment 3).
- Deterministic clientOrderId and Unknown-Order-State Recovery integration (Auditor Amendment 1).
- Signed base contract quantity (qty_base) tracking (Auditor Amendment 2).
- Post-Only (GTX) Maker execution with queue drift cancellation.
"""
import asyncio
import hashlib
import hmac
import logging
import os
import time
from typing import Dict, List, Optional, Any, Tuple
from urllib.parse import urlencode

import httpx

from core.clock import now_utc_ms
from execution.broker_base import (
    BaseCryptoBroker,
    OrderRequest,
    OrderExecutionResult,
    BrokerPosition,
    BrokerBalance,
    OrderStatus,
)
from execution.recovery import order_recovery_engine, OrderRecoveryState
from paper.paper_engine import normalize_desk

logger = logging.getLogger("execution.binance_broker")

# Binance USD(M) Futures Endpoints
TESTNET_REST_URL = "https://testnet.binancefuture.com"
PRODUCTION_REST_URL = "https://fapi.binance.com"
TESTNET_WS_URL = "wss://stream.binancefuture.com"
PRODUCTION_WS_URL = "wss://fstream.binance.com"

# Precision & Step Size Rules (V1 Universe)
SYMBOL_SPEC = {
    "BTCUSDT": {"qty_precision": 3, "step_size": 0.001, "price_precision": 2, "tick_size": 0.10},
    "ETHUSDT": {"qty_precision": 3, "step_size": 0.001, "price_precision": 2, "tick_size": 0.01},
}


class BinanceFuturesBroker(BaseCryptoBroker):
    """Institutional broker adapter for Binance Futures (Testnet & Production)."""
    venue: str = "BINANCE_FUTURES"
    is_live_exchange: bool = True

    def __init__(
        self,
        api_key: Optional[str] = None,
        api_secret: Optional[str] = None,
        testnet: Optional[bool] = None,
        client: Optional[httpx.AsyncClient] = None,
        user_data_stream: Optional[Any] = None,
    ):
        self.api_key = api_key or os.getenv("BINANCE_API_KEY", "")
        self.api_secret = api_secret or os.getenv("BINANCE_API_SECRET", "")
        
        # Testnet defaults to True if not explicitly disabled via env
        if testnet is not None:
            self.testnet = testnet
        else:
            self.testnet = os.getenv("BINANCE_FUTURES_TESTNET", "true").strip().lower() in ("true", "1", "yes")

        self.base_url = TESTNET_REST_URL if self.testnet else PRODUCTION_REST_URL
        self._client = client
        self.user_data_stream = user_data_stream

        # Rate Limiting & Weight Tracking
        self.used_weight_1m = 0
        self.max_weight_1m = 2400
        self.last_weight_update_ms = 0

        # Resting Stop Loss Orders registry: position_id -> exchange_order_id
        self._resting_stop_orders: Dict[str, str] = {}
        self._resting_stop_types: Dict[str, str] = {}
        self._positions_tracked: Dict[str, Dict[str, Any]] = {}
        self._dual_side_mode: Optional[bool] = None

        # Rehydrate tracked positions from persistent SQLite storage (Process Restart Recovery)
        self._hydrate_tracked_positions_from_db()

        if self.user_data_stream:
            self.attach_user_data_stream(self.user_data_stream)

        logger.info(
            "Initialized BinanceFuturesBroker (Venue: %s, BaseURL: %s, AuthConfigured: %s, StreamAttached: %s)",
            "TESTNET" if self.testnet else "PRODUCTION",
            self.base_url,
            bool(self.api_key and self.api_secret),
            bool(self.user_data_stream),
        )

    def _hydrate_tracked_positions_from_db(self) -> None:
        """Hydrates active position mapping from SQLite database on startup or restart."""
        try:
            from storage.sqlite_store import sqlite_store
            rows = sqlite_store.get_paper_positions(execution_mode="ALL", limit=2000)
            for r in rows:
                if r.get("status") in ("OPEN", "EXIT_PENDING"):
                    pid = r.get("position_id")
                    if pid:
                        entry_p = float(r.get("entry_price") or 0.0)
                        notional = float(r.get("notional_usdt") or 0.0)
                        qty = (notional / entry_p) if entry_p > 0 else 0.0
                        self._positions_tracked[pid] = {
                            "symbol": r.get("symbol", "").upper(),
                            "direction": r.get("direction", "").upper(),
                            "qty_base": qty,
                            "avg_price": entry_p,
                        }
            if self._positions_tracked:
                logger.info("Hydrated %d tracked positions from SQLite into BinanceFuturesBroker.", len(self._positions_tracked))
        except Exception as e:
            logger.debug("Notice on hydrating tracked positions: %s", e)

    async def get_dual_side_mode(self) -> bool:
        """Checks whether exchange account is in Hedge Mode (dualSidePosition=True) or One-Way Mode."""
        if self._dual_side_mode is not None:
            return self._dual_side_mode
        status_code, data, err = await self._send_request("GET", "/fapi/v1/positionSide/dual", signed=True)
        if not err and isinstance(data, dict):
            self._dual_side_mode = bool(data.get("dualSidePosition", False))
            logger.info("Binance Futures Account Mode: %s", "HEDGE MODE (Dual-Side)" if self._dual_side_mode else "ONE-WAY MODE")
        else:
            self._dual_side_mode = False  # Default standard One-Way Mode
        return self._dual_side_mode

    def attach_user_data_stream(self, stream: Any) -> None:
        """Attaches WebSocket User Data Stream and wires Snapshot-on-Reconnect gate."""
        self.user_data_stream = stream
        if hasattr(stream, "register_reconnect_snapshot_callback"):
            stream.register_reconnect_snapshot_callback(self._on_stream_reconnect_snapshot)
        logger.info("Attached BinanceUserDataStream to BinanceFuturesBroker.")

    async def _on_stream_reconnect_snapshot(self) -> None:
        """Mandatory Snapshot-on-Reconnect Gate: Audits open orders and positions on reconnect (Amendment 2)."""
        logger.info("Executing Snapshot-on-Reconnect audit pass on Binance Futures...")
        try:
            positions = await self.get_positions()
            from reconciliation.engine import reconciliation_engine
            await reconciliation_engine.reconcile_once(external_positions=positions)
        except Exception as e:
            logger.error("Error executing Snapshot-on-Reconnect pass: %s", e)

    # ── Authentication & Network Layer ───────────────────────────────────────

    def _sign_query(self, params: Dict[str, Any]) -> str:
        """Calculates HMAC-SHA256 signature for Binance API query string."""
        if not self.api_secret:
            return urlencode(params)
        query = urlencode(sorted(params.items()))
        signature = hmac.new(
            self.api_secret.encode("utf-8"),
            query.encode("utf-8"),
            hashlib.sha256
        ).hexdigest()
        return f"{query}&signature={signature}"

    async def _send_request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        signed: bool = False,
        timeout: float = 8.0,
    ) -> Tuple[int, Optional[dict], Optional[str]]:
        """Sends HTTP request to Binance Futures with weight header tracking."""
        params = dict(params or {})

        # Rate Limit Circuit Breaker (80% of 2400 weight)
        if self.used_weight_1m >= 1920:
            logger.warning("Binance API weight consumption high (%d/%d). Throttling 500ms.", self.used_weight_1m, self.max_weight_1m)
            await asyncio.sleep(0.5)

        headers = {
            "Accept": "application/json",
            "User-Agent": "MarketPilotCrypto/2.0",
        }
        if self.api_key:
            headers["X-MBX-APIKEY"] = self.api_key

        url = f"{self.base_url}{path}"
        if signed:
            params["timestamp"] = now_utc_ms()
            params["recvWindow"] = 5000
            query_str = self._sign_query(params)
            url = f"{url}?{query_str}"
            req_params = None
        else:
            req_params = params

        try:
            client_managed = self._client is None
            client = self._client or httpx.AsyncClient(timeout=timeout)

            try:
                resp = await client.request(method, url, params=req_params, headers=headers)
                
                # Update used weight from response headers
                weight_hdr = resp.headers.get("x-mbx-used-weight-1m")
                if weight_hdr and weight_hdr.isdigit():
                    self.used_weight_1m = int(weight_hdr)
                    self.last_weight_update_ms = now_utc_ms()

                try:
                    data = resp.json()
                except Exception:
                    data = None

                if resp.status_code >= 400:
                    err_msg = data.get("msg") if isinstance(data, dict) else resp.text
                    return resp.status_code, data, f"HTTP_{resp.status_code}: {err_msg}"

                return resp.status_code, data, None

            finally:
                if client_managed:
                    await client.aclose()

        except httpx.TimeoutException:
            logger.error("Timeout connecting to Binance Futures endpoint %s", path)
            return 408, None, "REQUEST_TIMEOUT"
        except Exception as e:
            logger.error("Network error on Binance Futures %s: %s", path, e)
            return 500, None, f"NETWORK_ERROR: {str(e)}"

    # ── Formatting Helpers ───────────────────────────────────────────────────

    def format_quantity(self, symbol: str, qty: float) -> float:
        spec = SYMBOL_SPEC.get(symbol.upper(), {"qty_precision": 3, "step_size": 0.001})
        precision = spec["qty_precision"]
        return round(float(qty), precision)

    def format_price(self, symbol: str, price: float) -> float:
        spec = SYMBOL_SPEC.get(symbol.upper(), {"price_precision": 2, "tick_size": 0.01})
        precision = spec["price_precision"]
        return round(float(price), precision)

    # ── Public BaseCryptoBroker Implementation ───────────────────────────────

    async def open_order(
        self,
        request: OrderRequest,
        orderbooks: Optional[Dict[str, Any]] = None,
    ) -> OrderExecutionResult:
        """Submits an order to Binance Futures with automatic resting stop-loss."""
        symbol = request.symbol.upper()
        side = "BUY" if str(request.side).upper() in ("BUY", "LONG") else "SELL"
        is_maker = request.post_only or str(request.order_type).upper() == "MAKER"
        order_type = "LIMIT" if (is_maker or request.price is not None) else "MARKET"

        # Quantity calculation
        qty = request.quantity_base
        if qty <= 0.0 and request.notional_usdt > 0.0:
            ref_price = request.price
            if not ref_price and orderbooks and symbol in orderbooks:
                ob = orderbooks[symbol]
                snap = ob.get_snapshot() if hasattr(ob, "get_snapshot") else None
                ref_price = snap.mid_price if snap else 80000.0
            ref_price = ref_price or 80000.0
            qty = request.notional_usdt / ref_price

        formatted_qty = self.format_quantity(symbol, qty)
        client_order_id = request.client_order_id or self.generate_client_order_id(request.desk, request.strategy_id, symbol)

        params: Dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "quantity": formatted_qty,
            "newClientOrderId": client_order_id,
        }

        if order_type == "LIMIT":
            limit_price = request.price or (orderbooks[symbol].get_snapshot().mid_price if orderbooks and symbol in orderbooks else 0.0)
            params["price"] = self.format_price(symbol, limit_price)
            params["timeInForce"] = "GTX" if is_maker else (request.time_in_force or "GTC")

        # Execute order via REST
        status_code, data, err = await self._send_request("POST", "/fapi/v1/order", params=params, signed=True)

        # In-flight timeout / network loss handler (Auditor Amendment 1)
        if status_code in (408, 500) or err == "REQUEST_TIMEOUT":
            ref_price = request.price or 0.0
            logger.critical("Order request timed out for %s! Registering with recovery engine.", client_order_id)
            order_recovery_engine.register_unknown_order(
                client_order_id=client_order_id,
                symbol=symbol,
                side=side,
                quantity=formatted_qty,
                price=ref_price,
                strategy_id=request.strategy_id,
            )
            return OrderExecutionResult(
                client_order_id=client_order_id,
                symbol=symbol,
                status=OrderStatus.NEW,
                side=side,
                executed_qty_base=0.0,
                error="IN_FLIGHT_ORDER_RECOVERY_REGISTERED",
                raw_response={"client_order_id": client_order_id, "status": "UNKNOWN_PENDING"},
            )

        if err or not data:
            return OrderExecutionResult(
                client_order_id=client_order_id,
                symbol=symbol,
                status=OrderStatus.REJECTED,
                side=side,
                error=err or "UNKNOWN_EXCHANGE_ERROR",
                raw_response=data,
            )

        # Parse fill response
        exchange_order_id = str(data.get("orderId", ""))
        exch_status = data.get("status", "NEW").upper()
        avg_price = float(data.get("avgPrice") or data.get("price") or 0.0)
        executed_qty = float(data.get("executedQty") or (formatted_qty if exch_status == "FILLED" else 0.0))

        # Auditor Amendment 3: Absorb early WebSocket fill from In-Flight Staging Buffer
        if self.user_data_stream and hasattr(self.user_data_stream, "has_in_flight_fill"):
            if await self.user_data_stream.has_in_flight_fill(client_order_id):
                staged = await self.user_data_stream.consume_in_flight_fill(client_order_id)
                if staged:
                    if staged.get("avg_price", 0.0) > 0.0:
                        avg_price = staged["avg_price"]
                    if staged.get("cumulative_filled_qty", 0.0) > 0.0:
                        executed_qty = staged["cumulative_filled_qty"]
                    staged_status = staged.get("order_status", "").upper()
                    if staged_status in ("FILLED", "PARTIALLY_FILLED", "CANCELED"):
                        exch_status = staged_status

        if exch_status == "FILLED":
            result_status = OrderStatus.FILLED
        elif exch_status == "PARTIALLY_FILLED":
            result_status = OrderStatus.PARTIALLY_FILLED
        elif exch_status == "NEW":
            result_status = OrderStatus.NEW
        elif exch_status in ("CANCELED", "CANCELLED"):
            result_status = OrderStatus.CANCELED
        elif exch_status == "REJECTED":
            result_status = OrderStatus.REJECTED
        elif exch_status == "EXPIRED":
            result_status = OrderStatus.EXPIRED
        else:
            result_status = OrderStatus(exch_status) if exch_status in OrderStatus.__members__ else exch_status

        remaining_qty = max(0.0, float(formatted_qty) - executed_qty)

        order_res = OrderExecutionResult(
            client_order_id=client_order_id,
            exchange_order_id=exchange_order_id,
            symbol=symbol,
            status=result_status,
            side=side,
            executed_qty_base=executed_qty,
            avg_fill_price=avg_price,
            slippage_bps=0.0,
            fee_usdt=round(executed_qty * avg_price * (0.0002 if is_maker else 0.0004), 4),
            is_maker=is_maker,
            position_id=exchange_order_id or client_order_id,
            raw_response=data,
            requested_qty_base=float(formatted_qty),
            remaining_qty_base=remaining_qty,
        )

        # Track active position mapping to guarantee exact identity
        if order_res.is_success and executed_qty > 0.0:
            pos_id = order_res.position_id or exchange_order_id or client_order_id
            self._positions_tracked[pos_id] = {
                "symbol": symbol,
                "direction": "LONG" if side == "BUY" else "SHORT",
                "qty_base": executed_qty,
                "client_order_id": client_order_id,
                "exchange_order_id": exchange_order_id,
                "avg_price": avg_price,
            }

        # Auditor P0 Fix: Place resting exchange STOP_MARKET conditional order with FAIL-CLOSED guarantee
        if order_res.is_success and request.stop_loss_price:
            sl_side = "SELL" if side == "BUY" else "BUY"
            sl_order_id = await self._place_resting_stop_loss(
                symbol=symbol,
                side=sl_side,
                stop_price=request.stop_loss_price,
                position_id=order_res.position_id,
                desk=request.desk,
                quantity=executed_qty,
            )
            if not sl_order_id:
                logger.critical(
                    "FAIL-CLOSED EMERGENCY: Protective stop-loss placement failed on exchange for %s (pos_id=%s)! "
                    "Unprotected live exposure detected. Initiating immediate emergency market close to safeguard capital.",
                    symbol, order_res.position_id
                )
                order_res.protective_stop_error = "STOP_PLACEMENT_FAILED"

                # 1. Submit emergency closing order
                close_res = await self.close_position(
                    position_id=order_res.position_id,
                    reason="FAIL_CLOSED_PROTECTIVE_STOP_FAILED",
                    exit_price=avg_price,
                )

                # 2. Reconcile actual exchange positions with authoritative snapshot proof
                is_valid, reconciled_positions, snap_err = await self.get_positions_snapshot()
                from paper.dispatcher import paper_dispatcher

                if not is_valid:
                    logger.critical(
                        "CRITICAL ESCALATION: Exchange snapshot unavailable post-emergency close for %s (%s)! "
                        "Exposure state is EXPOSURE_UNKNOWN. Locking all desks via durable circuit breaker.",
                        symbol, snap_err
                    )
                    paper_dispatcher.risk_controller.set_circuit_breaker(
                        "ALL", True, f"EMERGENCY_FLATTEN_EXPOSURE_UNKNOWN_{symbol}", until_ms=now_utc_ms() + 86400000
                    )
                    # PRESERVE ACTUAL ENTRY EXECUTION STATUS (Do not rewrite to REJECTED/CANCELED)
                    order_res.status = OrderStatus.FILLED
                    order_res.emergency_recovery_status = "EMERGENCY_FLATTEN_EXPOSURE_UNKNOWN"
                    order_res.error = "EMERGENCY_FLATTEN_EXPOSURE_UNKNOWN"
                    return order_res

                target_dir = "LONG" if side == "BUY" else "SHORT"
                remaining_matching = [
                    p for p in reconciled_positions
                    if p.symbol.upper() == symbol.upper() and p.direction == target_dir and p.qty_base > 0.0
                ]

                if remaining_matching:
                    rem_qty = sum(p.qty_base for p in remaining_matching)
                    logger.critical(
                        "CRITICAL ESCALATION: Emergency market close failed to confirm flattening for %s! "
                        "Residual exposure remaining on exchange: %.4f contracts. Locking all desks via emergency circuit breaker.",
                        symbol, rem_qty
                    )
                    paper_dispatcher.risk_controller.set_circuit_breaker(
                        "ALL", True, f"EMERGENCY_FLATTEN_RESIDUAL_REMAINS_{symbol}_{rem_qty}", until_ms=now_utc_ms() + 86400000
                    )
                    # PRESERVE ACTUAL ENTRY EXECUTION STATUS (Do not rewrite to REJECTED/CANCELED)
                    order_res.status = OrderStatus.FILLED
                    order_res.emergency_recovery_status = "EMERGENCY_FLATTEN_RESIDUAL_REMAINS"
                    order_res.error = "EMERGENCY_FLATTEN_UNCONFIRMED_EXPOSURE_REMAINS"
                    return order_res

                logger.info("Emergency flattening confirmed via exchange reconciliation: %s exposure is 0.0.", symbol)
                # PRESERVE ACTUAL ENTRY EXECUTION STATUS (Do not rewrite to REJECTED/CANCELED)
                order_res.status = OrderStatus.FILLED
                order_res.emergency_recovery_status = "EMERGENCY_CLOSED_CONFIRMED"
                order_res.error = "PROTECTIVE_STOP_FAILED_EMERGENCY_CLOSED"
                return order_res

        # Auditor Amendment 1: Macro momentum impulse Post-Only cancellation timeout (30s)
        if order_res.status == OrderStatus.NEW and is_maker and "MACRO" in (request.strategy_id or "").upper():
            asyncio.create_task(
                self._monitor_maker_timeout(
                    symbol=symbol,
                    client_order_id=client_order_id,
                    timeout_sec=30.0,
                )
            )

        return order_res

    async def _monitor_maker_timeout(
        self,
        symbol: str,
        client_order_id: str,
        timeout_sec: float = 30.0,
    ) -> None:
        """Auditor Amendment 1: Automatically cancels unfilled macro impulse post-only orders after timeout."""
        await asyncio.sleep(timeout_sec)
        try:
            status_code, data, err = await self._send_request(
                "GET", "/fapi/v1/order",
                params={"symbol": symbol.upper(), "origClientOrderId": client_order_id},
                signed=True
            )
            if not err and isinstance(data, dict):
                current_status = str(data.get("status", "")).upper()
                if current_status in ("NEW", "PARTIALLY_FILLED"):
                    logger.info(
                        "Macro impulse Maker order %s unfilled after %.0fs; cancelling to prevent adverse selection.",
                        client_order_id, timeout_sec
                    )
                    await self._send_request(
                        "DELETE", "/fapi/v1/order",
                        params={"symbol": symbol.upper(), "origClientOrderId": client_order_id},
                        signed=True
                    )
        except Exception as e:
            logger.warning("Error monitoring maker timeout for %s: %s", client_order_id, e)

    async def _place_resting_stop_loss(
        self,
        symbol: str,
        side: str,
        stop_price: float,
        position_id: str,
        desk: str,
        quantity: float = 0.0,
    ) -> Optional[str]:
        """Places a server-side resting STOP_MARKET conditional order on Binance Futures.

        Targets exclusively the modern Binance USDⓈ-M Futures conditional order endpoint:
        POST /fapi/v1/algoOrder (algoType=CONDITIONAL, type=STOP_MARKET, triggerPrice).
        Zero legacy fallback: any placement failure triggers fail-closed emergency flattening.
        Supports One-Way Mode (quantity + reduceOnly=true) and Hedge Mode (positionSide + quantity).
        """
        sl_client_id = f"SL_{desk[:3]}_{position_id[:8]}_{now_utc_ms()}"
        formatted_stop = self.format_price(symbol, stop_price)
        formatted_qty = self.format_quantity(symbol, quantity) if quantity > 0.0 else None
        is_hedge = await self.get_dual_side_mode()

        algo_params = {
            "symbol": symbol.upper(),
            "side": side.upper(),
            "algoType": "CONDITIONAL",
            "type": "STOP_MARKET",
            "triggerPrice": formatted_stop,
            "clientAlgoId": sl_client_id,
            "workingType": "MARK_PRICE",
        }

        if is_hedge:
            # In Hedge Mode, Binance requires positionSide; reduceOnly is disallowed
            algo_params["positionSide"] = "LONG" if side.upper() == "SELL" else "SHORT"
            if formatted_qty:
                algo_params["quantity"] = formatted_qty
        else:
            # In One-Way Mode, strictly lot-scoped via quantity + reduceOnly=true
            # to prevent over-closing or affecting concurrent strategy positions
            if formatted_qty:
                algo_params["quantity"] = formatted_qty
                algo_params["reduceOnly"] = "true"
            else:
                algo_params["closePosition"] = "true"

        logger.info(
            "Placing server-side resting STOP_MARKET algoOrder for %s @ $%.2f (mode=%s, qty=%s, %s)",
            symbol, formatted_stop, "HEDGE" if is_hedge else "ONE_WAY", formatted_qty, sl_client_id
        )
        status_code, data, err = await self._send_request("POST", "/fapi/v1/algoOrder", params=algo_params, signed=True)

        if not err and isinstance(data, dict) and (data.get("algoId") or data.get("clientAlgoId")):
            sl_order_id = str(data.get("algoId") or data.get("clientAlgoId", ""))
            self._resting_stop_orders[position_id] = sl_order_id
            self._resting_stop_types[position_id] = "algoOrder"
            logger.info("Resting stop-loss algoOrder placed successfully on Binance: AlgoID=%s", sl_order_id)
            return sl_order_id

        logger.error("Failed to place resting stop-loss on exchange via /fapi/v1/algoOrder: %s", err)
        return None

    async def close_position(
        self,
        position_id: str,
        reason: str,
        exit_price: Optional[float] = None,
        orderbooks: Optional[Dict[str, Any]] = None,
    ) -> Optional[OrderExecutionResult]:
        """Closes a position by cancelling resting stop orders and submitting reduceOnly market order."""
        # 1. Cancel resting stop-loss if present
        if position_id in self._resting_stop_orders:
            sl_id = self._resting_stop_orders.pop(position_id)
            sl_type = self._resting_stop_types.pop(position_id, "order")
            positions = await self.get_positions()
            matched = [p for p in positions if p.position_id == position_id]
            sl_symbol = matched[0].symbol if matched else (self._positions_tracked.get(position_id, {}).get("symbol"))
            if sl_symbol:
                await self.cancel_order(sl_id, sl_symbol, is_algo=(sl_type == "algoOrder"))

        # 2. Query open position with exact identity matching
        positions = await self.get_positions()
        matched = [p for p in positions if p.position_id == position_id]
        if not matched and position_id in self._positions_tracked:
            info = self._positions_tracked[position_id]
            matched = [p for p in positions if p.symbol == info["symbol"] and p.direction == info["direction"]]

        if not matched:
            logger.warning("Cannot close position %s: exact position not found on exchange", position_id)
            return None

        pos = matched[0]
        closing_side = "SELL" if pos.direction == "LONG" else "BUY"
        client_order_id = f"CLOSE_{position_id[:8]}_{now_utc_ms()}"
        is_hedge = await self.get_dual_side_mode()

        params = {
            "symbol": pos.symbol,
            "side": closing_side,
            "type": "MARKET",
            "quantity": self.format_quantity(pos.symbol, pos.qty_base),
            "newClientOrderId": client_order_id,
        }

        if is_hedge:
            params["positionSide"] = pos.direction.upper()
        else:
            params["reduceOnly"] = "true"

        status_code, data, err = await self._send_request("POST", "/fapi/v1/order", params=params, signed=True)
        if err or not data or not isinstance(data, dict):
            logger.error("Failed to execute closing order on exchange: %s", err)
            return None

        exch_status = str(data.get("status", "")).upper()
        executed_qty = float(data.get("executedQty") or (pos.qty_base if exch_status == "FILLED" else 0.0))
        avg_price = float(data.get("avgPrice") or data.get("price") or exit_price or 0.0)

        if exch_status == "FILLED" or (executed_qty >= pos.qty_base and executed_qty > 0.0):
            res_status = OrderStatus.FILLED
            self._positions_tracked.pop(position_id, None)
        elif exch_status == "PARTIALLY_FILLED" or (0.0 < executed_qty < pos.qty_base):
            res_status = OrderStatus.PARTIALLY_FILLED
            if position_id in self._positions_tracked:
                self._positions_tracked[position_id]["qty_base"] = max(0.0, pos.qty_base - executed_qty)
        else:
            res_status = OrderStatus.CANCELED if exch_status in ("CANCELED", "CANCELLED") else OrderStatus.REJECTED

        return OrderExecutionResult(
            client_order_id=client_order_id,
            exchange_order_id=str(data.get("orderId", "")),
            symbol=pos.symbol,
            status=res_status,
            side=closing_side,
            executed_qty_base=executed_qty,
            avg_fill_price=avg_price,
            fee_usdt=round(executed_qty * avg_price * 0.0004, 4),
            position_id=position_id,
            raw_response=data,
        )

    async def cancel_order(self, client_order_id: str, symbol: str, is_algo: bool = False) -> bool:
        """Cancels an active order on Binance Futures by clientOrderId, orderId, or algoId."""
        if is_algo:
            params = {"symbol": symbol.upper()}
            if client_order_id.isdigit():
                params["algoId"] = int(client_order_id)
            else:
                params["clientAlgoId"] = client_order_id
            status_code, data, err = await self._send_request("DELETE", "/fapi/v1/algoOrder", params=params, signed=True)
            if not err:
                return True

        params = {"symbol": symbol.upper()}
        if client_order_id.isdigit():
            params["orderId"] = int(client_order_id)
        else:
            params["origClientOrderId"] = client_order_id

        status_code, data, err = await self._send_request("DELETE", "/fapi/v1/order", params=params, signed=True)
        if err:
            logger.warning("Failed to cancel order %s on %s: %s", client_order_id, symbol, err)
            return False
        return True

    async def get_open_orders(self, symbol: Optional[str] = None) -> List[OrderExecutionResult]:
        """Fetches active resting orders on Binance Futures."""
        params = {}
        if symbol:
            params["symbol"] = symbol.upper()

        status_code, data, err = await self._send_request("GET", "/fapi/v1/openOrders", params=params, signed=True)
        if err or not isinstance(data, list):
            logger.warning("Failed to fetch open orders: %s", err)
            return []

        results = []
        for o in data:
            results.append(
                OrderExecutionResult(
                    client_order_id=o.get("clientOrderId", ""),
                    exchange_order_id=str(o.get("orderId", "")),
                    symbol=o.get("symbol", ""),
                    status=o.get("status", "NEW"),
                    side=o.get("side", ""),
                    executed_qty_base=float(o.get("executedQty", 0.0)),
                    avg_fill_price=float(o.get("avgPrice") or o.get("price") or 0.0),
                    is_maker=(o.get("timeInForce") == "GTX"),
                    raw_response=o,
                )
            )
        return results

    async def get_open_algo_orders(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        """Fetches active resting conditional/algo orders on Binance Futures."""
        params = {}
        if symbol:
            params["symbol"] = symbol.upper()
        status_code, data, err = await self._send_request("GET", "/fapi/v1/openAlgoOrders", params=params, signed=True)
        if err or not isinstance(data, list):
            return []
        return data

    async def get_positions_snapshot(self, desk: Optional[str] = None) -> Tuple[bool, List[BrokerPosition], Optional[str]]:
        """Fetches live positions on Binance Futures with authoritative validity proof.

        Returns:
            (True, positions, None) on verified 200 OK from exchange.
            (False, [], error_message) on network error, timeout, or invalid exchange response.
        """
        status_code, data, err = await self._send_request("GET", "/fapi/v1/positionRisk", signed=True)
        if err or not isinstance(data, list):
            msg = f"EXCHANGE_SNAPSHOT_UNAVAILABLE: status={status_code}, error={err}"
            logger.error(msg)
            return False, [], msg

        positions = []
        for p in data:
            amt = float(p.get("positionAmt", 0.0))
            if abs(amt) <= 0.0:
                continue

            entry = float(p.get("entryPrice", 0.0))
            mark = float(p.get("markPrice", entry))
            notional = abs(float(p.get("notional", amt * mark)))
            leverage = int(p.get("leverage", 5))
            sym = p.get("symbol", "")
            direction = "LONG" if amt > 0 else "SHORT"

            # Check if this matches a tracked position to preserve exact identity
            pos_id = None
            for tid, tinfo in self._positions_tracked.items():
                if tinfo.get("symbol") == sym and tinfo.get("direction") == direction:
                    pos_id = tid
                    break
            if not pos_id:
                pos_id = f"{sym}_{direction}"

            positions.append(
                BrokerPosition(
                    position_id=pos_id,
                    symbol=sym,
                    direction=direction,
                    qty_base=abs(amt),
                    notional_usdt=notional,
                    entry_price=entry,
                    mark_price=mark,
                    unrealised_pnl=float(p.get("unRealizedProfit", 0.0)),
                    leverage=leverage,
                    margin_usdt=(notional / leverage) if leverage > 0 else 0.0,
                    desk=normalize_desk(desk),
                    strategy_id="STRAT_BINANCE_FUTURES",
                    status="OPEN",
                    opened_at_ms=now_utc_ms(),
                )
            )
        return True, positions, None

    async def get_positions(self, desk: Optional[str] = None, execution_mode: Optional[str] = "ALL") -> List[BrokerPosition]:
        """Fetches live positions on Binance Futures filtered by nonzero quantity with exact identity."""
        is_valid, positions, err = await self.get_positions_snapshot(desk=desk)
        if not is_valid:
            logger.warning("Failed to fetch positions from exchange: %s", err)
            return []
        return positions

    async def get_balance(self, desk: Optional[str] = None) -> BrokerBalance:
        """Fetches account wallet equity and available margin from Binance Futures."""
        status_code, data, err = await self._send_request("GET", "/fapi/v1/account", signed=True)
        if err or not isinstance(data, dict):
            logger.warning("Failed to fetch balance from exchange: %s", err)
            return BrokerBalance(
                desk=normalize_desk(desk),
                total_equity_usdt=0.0,
                available_balance_usdt=0.0,
                used_margin_usdt=0.0,
                unrealised_pnl_usdt=0.0,
            )

        equity = float(data.get("totalWalletBalance", 0.0))
        avail = float(data.get("availableBalance", 0.0))
        margin_used = float(data.get("totalInitialMargin", 0.0))
        unrealised = float(data.get("totalUnrealizedProfit", 0.0))

        return BrokerBalance(
            desk=normalize_desk(desk),
            total_equity_usdt=equity,
            available_balance_usdt=avail,
            used_margin_usdt=margin_used,
            unrealised_pnl_usdt=unrealised,
        )

    async def get_rate_limit_health(self) -> Dict[str, Any]:
        """Returns Binance API weight utilization status and WebSocket stream telemetry."""
        used_pct = round((self.used_weight_1m / self.max_weight_1m) * 100.0, 2)
        status = "CRITICAL" if used_pct >= 85.0 else ("WARNING" if used_pct >= 70.0 else "NORMAL")
        res: Dict[str, Any] = {
            "venue": "BINANCE_FUTURES",
            "testnet": self.testnet,
            "status": status,
            "used_weight_1m": self.used_weight_1m,
            "max_weight_1m": self.max_weight_1m,
            "used_weight_pct": used_pct,
            "last_updated_ms": self.last_weight_update_ms,
        }
        if self.user_data_stream and hasattr(self.user_data_stream, "get_stream_health"):
            res["user_stream"] = self.user_data_stream.get_stream_health()
        return res
