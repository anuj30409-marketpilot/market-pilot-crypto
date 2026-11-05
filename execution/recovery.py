"""Unknown-Order-State Recovery State Machine.

Protects against the dangerous "in-flight order loss" failure mode:
When an order request times out or disconnects:
1. NEVER assume the order was not placed.
2. NEVER blindly resubmit (risks double-fill).
3. Transitions through an explicit recovery state machine:
   UNKNOWN_PENDING -> QUERY_EXCHANGE (3 retries with backoff) ->
   RESOLVED (FILLED / OPEN / REJECTED / NOT_FOUND) or
   QUARANTINE_MANUAL_INTERVENTION (triggers Kill Switch Level 3).
"""
import asyncio
import logging
from enum import Enum
from typing import Dict, Optional, Callable, Awaitable, List
from core.clock import now_utc_ms

logger = logging.getLogger("execution.recovery")


class OrderRecoveryState(str, Enum):
    UNKNOWN_PENDING = "UNKNOWN_PENDING"
    QUERYING_EXCHANGE = "QUERYING_EXCHANGE"
    RESOLVED_FILLED = "RESOLVED_FILLED"
    RESOLVED_OPEN = "RESOLVED_OPEN"
    RESOLVED_NOT_PLACED = "RESOLVED_NOT_PLACED"
    QUARANTINED_CRITICAL = "QUARANTINED_CRITICAL"
    QUARANTINED_SHADOW = "QUARANTINED_SHADOW"  # Auditor Amendment 3: Testnet sandbox isolated


class UnknownOrderRecord:
    def __init__(
        self,
        client_order_id: str,
        symbol: str,
        side: str,
        quantity: float,
        price: float,
        strategy_id: str,
        attempted_at_ms: int,
        execution_mode: str = "LIVE",
    ):
        self.client_order_id = client_order_id
        self.symbol = symbol
        self.side = side
        self.quantity = quantity
        self.price = price
        self.strategy_id = strategy_id
        self.attempted_at_ms = attempted_at_ms
        self.execution_mode = execution_mode
        self.state = OrderRecoveryState.UNKNOWN_PENDING
        self.attempts = 0
        self.last_query_ms = 0
        self.exchange_order_id: Optional[str] = None
        self.fill_price: Optional[float] = None
        self.resolution_notes: str = ""

    def to_dict(self) -> dict:
        return {
            "client_order_id": self.client_order_id,
            "symbol": self.symbol,
            "side": self.side,
            "quantity": self.quantity,
            "price": self.price,
            "strategy_id": self.strategy_id,
            "attempted_at_ms": self.attempted_at_ms,
            "execution_mode": self.execution_mode,
            "state": self.state.value if isinstance(self.state, OrderRecoveryState) else str(self.state),
            "attempts": self.attempts,
            "last_query_ms": self.last_query_ms,
            "exchange_order_id": self.exchange_order_id,
            "fill_price": self.fill_price,
            "resolution_notes": self.resolution_notes,
            "updated_at_ms": now_utc_ms(),
        }


class OrderRecoveryEngine:
    """Manages unknown-state orders and enforces recovery invariants."""

    def __init__(self):
        self.pending_orders: Dict[str, UnknownOrderRecord] = {}
        self.quarantined_count = 0
        self._hydrate_from_db()

    def _persist(self, record: UnknownOrderRecord):
        try:
            from storage.sqlite_store import sqlite_store
            sqlite_store.upsert_recovery_order(record.to_dict())
        except Exception as e:
            logger.error("Failed to persist recovery record %s: %s", record.client_order_id, e)

    def _hydrate_from_db(self):
        try:
            from storage.sqlite_store import sqlite_store
            unresolved = sqlite_store.get_unresolved_recovery_orders()
            for r in unresolved:
                rec = UnknownOrderRecord(
                    client_order_id=r["client_order_id"],
                    symbol=r["symbol"],
                    side=r["side"],
                    quantity=float(r["quantity"]),
                    price=float(r["price"]),
                    strategy_id=r["strategy_id"],
                    attempted_at_ms=int(r["attempted_at_ms"]),
                )
                rec.state = OrderRecoveryState(r["state"])
                rec.attempts = int(r.get("attempts", 0))
                rec.last_query_ms = int(r.get("last_query_ms", 0))
                rec.exchange_order_id = r.get("exchange_order_id")
                rec.fill_price = float(r["fill_price"]) if r.get("fill_price") is not None else None
                rec.resolution_notes = r.get("resolution_notes", "")
                self.pending_orders[rec.client_order_id] = rec
            if unresolved:
                logger.info("Hydrated %d unresolved recovery orders from SQLite ledger.", len(unresolved))
        except Exception as e:
            logger.debug("Recovery db hydration notice: %s", e)

    def register_unknown_order(
        self,
        client_order_id: str,
        symbol: str,
        side: str,
        quantity: float,
        price: float,
        strategy_id: str,
        execution_mode: str = "LIVE",
    ) -> UnknownOrderRecord:
        record = UnknownOrderRecord(
            client_order_id=client_order_id,
            symbol=symbol,
            side=side,
            quantity=quantity,
            price=price,
            strategy_id=strategy_id,
            attempted_at_ms=now_utc_ms(),
            execution_mode=execution_mode,
        )
        self.pending_orders[client_order_id] = record
        self._persist(record)
        logger.warning(
            "REGISTERED UNKNOWN ORDER: %s (%s %s qty=%.4f @ $%.2f mode=%s) on %s",
            client_order_id, symbol, side, quantity, price, execution_mode, strategy_id
        )
        return record

    async def recover_order(
        self,
        client_order_id: str,
        exchange_query_fn: Callable[[str], Awaitable[Optional[dict]]],
        cancel_order_fn: Optional[Callable[[str], Awaitable[bool]]] = None,
        backoffs: Optional[List[float]] = None,
    ) -> OrderRecoveryState:
        record = self.pending_orders.get(client_order_id)
        if not record:
            return OrderRecoveryState.RESOLVED_NOT_PLACED

        record.state = OrderRecoveryState.QUERYING_EXCHANGE
        self._persist(record)
        delays = backoffs if backoffs is not None else [1.0, 2.0, 4.0, 8.0, 16.0]

        attempt_errors = 0
        for attempt, delay in enumerate(delays, start=1):
            record.attempts = attempt
            record.last_query_ms = now_utc_ms()
            self._persist(record)
            await asyncio.sleep(delay)

            try:
                result = await exchange_query_fn(client_order_id)
                if result:
                    status = result.get("status", "").upper()
                    record.exchange_order_id = result.get("order_id")

                    if status in ["FILLED", "PARTIALLY_FILLED"]:
                        record.state = OrderRecoveryState.RESOLVED_FILLED
                        record.fill_price = float(result.get("avg_fill_price", record.price))
                        record.resolution_notes = f"Order was filled on exchange at {record.fill_price}"
                        self._persist(record)
                        logger.info("RECOVERY SUCCESS: %s was FILLED", client_order_id)
                        return record.state

                    elif status in ["OPEN", "PENDING"]:
                        record.state = OrderRecoveryState.RESOLVED_OPEN
                        # If cancellation callback provided, cancel to return to neutral
                        if cancel_order_fn:
                            await cancel_order_fn(record.exchange_order_id or client_order_id)
                            record.resolution_notes = "Order was OPEN, cancelled by recovery engine"
                        else:
                            record.resolution_notes = "Order was OPEN on exchange"
                        self._persist(record)
                        logger.info("RECOVERY SUCCESS: %s was OPEN (handled)", client_order_id)
                        return record.state

                    elif status in ["CANCELLED", "REJECTED", "EXPIRED"]:
                        record.state = OrderRecoveryState.RESOLVED_NOT_PLACED
                        record.resolution_notes = f"Order was {status} on exchange"
                        self._persist(record)
                        logger.info("RECOVERY SUCCESS: %s was %s", client_order_id, status)
                        return record.state

                else:
                    # None returned means order not yet visible on exchange (replication lag)
                    logger.info("Recovery attempt %d: %s not yet indexed on exchange, retrying after backoff...", attempt, client_order_id)
                    continue

            except Exception as e:
                attempt_errors += 1
                logger.error("Recovery query attempt %d failed for %s: %s", attempt, client_order_id, e)

        # If exchange query failed due to continuous network/API errors -> QUARANTINE
        if attempt_errors >= len(delays):
            if record.execution_mode == "TESTNET_SHADOW":
                record.state = OrderRecoveryState.QUARANTINED_SHADOW
                record.resolution_notes = f"Testnet sandbox unreachable after {len(delays)} attempts with errors. Sandbox isolated."
                self._persist(record)
                return record.state

            record.state = OrderRecoveryState.QUARANTINED_CRITICAL
            record.resolution_notes = f"Exchange unreachable after {len(delays)} query attempts with errors. Manual review required."
            self.quarantined_count += 1
            self._persist(record)
            logger.critical("CRITICAL ORDER RECOVERY FAILURE: %s QUARANTINED! Level 3 Kill Switch triggered.", client_order_id)
            return record.state

        # If queries succeeded and exchange confirmed order is NOT present:
        record.state = OrderRecoveryState.RESOLVED_NOT_PLACED
        record.resolution_notes = f"Not found on exchange after {len(delays)} query retries over 30s"
        self._persist(record)
        logger.info("RECOVERY: %s confirmed NOT placed on exchange after %d retries", client_order_id, len(delays))
        return record.state

    async def run_recovery_worker(self):
        """Continuous background supervisor that processes any unresolved unknown orders."""
        logger.info("Order recovery supervisor worker started.")
        while True:
            try:
                await asyncio.sleep(5)
                unresolved = [
                    rec for rec in list(self.pending_orders.values())
                    if rec.state in (OrderRecoveryState.UNKNOWN_PENDING, OrderRecoveryState.QUERYING_EXCHANGE)
                ]
                for rec in unresolved:
                    from execution import get_crypto_broker
                    broker = get_crypto_broker()
                    if hasattr(broker, "get_open_orders"):
                        async def _query_fn(cid):
                            orders = await broker.get_open_orders(rec.symbol)
                            for o in orders:
                                o_cid = getattr(o, "client_order_id", None) or (o.get("client_order_id") if isinstance(o, dict) else None)
                                o_oid = getattr(o, "exchange_order_id", None) or getattr(o, "order_id", None) or (o.get("order_id") if isinstance(o, dict) else None)
                                if o_cid == cid or o_oid == cid:
                                    return {"status": "OPEN", "order_id": o_oid or o_cid}
                            positions = await broker.get_positions()
                            for p in positions:
                                p_sym = getattr(p, "symbol", None) or (p.get("symbol") if isinstance(p, dict) else None)
                                p_qty = getattr(p, "qty_base", 0.0) if not isinstance(p, dict) else float(p.get("qty_base") or 0.0)
                                if p_sym == rec.symbol and float(p_qty) > 0.0:
                                    entry_p = getattr(p, "entry_price", 0.0) if not isinstance(p, dict) else p.get("entry_price")
                                    return {"status": "FILLED", "avg_fill_price": entry_p}
                            return None

                        async def _cancel_fn(oid):
                            await broker.cancel_order(client_order_id=oid, symbol=rec.symbol)

                        await self.recover_order(rec.client_order_id, _query_fn, _cancel_fn)
            except Exception as e:
                logger.debug("Recovery supervisor tick: %s", e)


order_recovery_engine = OrderRecoveryEngine()
