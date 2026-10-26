"""Binance Futures WebSocket User Data Stream Client.

Implements institutional low-latency execution telemetry for Binance USD(M) Futures:
- Proactive 25-minute listenKey renewal & dynamic re-generation (Auditor Amendment 1).
- Mandatory Snapshot-on-Reconnect Gate (Auditor Amendment 2).
- In-Flight Fill Staging & Idempotent State Machine (Auditor Amendment 3).
- Deterministic Multi-Desk Demultiplexing (Auditor Amendment 4 / INV-CRYPTO-010).
- 60-Second Silent Freeze Watchdog (Logbook FM-4).
- Safe Testnet default (INV-CRYPTO-001).
"""
import asyncio
import logging
import os
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Any, Callable, Awaitable

import httpx
import websockets

try:
    import orjson
    def json_dumps(obj: Any) -> str:
        return orjson.dumps(obj).decode("utf-8")
    json_loads = orjson.loads
except ImportError:
    import json
    json_dumps = json.dumps
    json_loads = json.loads

from core.clock import now_utc_ms
from paper.paper_engine import normalize_desk

logger = logging.getLogger("execution.binance_ws_user")

# Binance Futures Endpoints
TESTNET_REST_URL = "https://testnet.binancefuture.com"
PRODUCTION_REST_URL = "https://fapi.binance.com"
TESTNET_WS_URL = "wss://stream.binancefuture.com"
PRODUCTION_WS_URL = "wss://fstream.binance.com"

# Monotonic status ranks for idempotent progression
STATUS_RANK = {
    "NEW": 1,
    "PARTIALLY_FILLED": 2,
    "FILLED": 3,
    "CANCELED": 3,
    "EXPIRED": 3,
    "REJECTED": 3,
}


@dataclass
class OrderTradeUpdate:
    """Parsed fields from ORDER_TRADE_UPDATE event."""
    event_time_ms: int
    symbol: str
    client_order_id: str
    side: str
    order_type: str
    order_status: str
    last_filled_qty: float
    cumulative_filled_qty: float
    last_filled_price: float
    avg_price: float
    commission: float
    commission_asset: str
    trade_id: int
    order_id: int
    is_maker: bool
    desk: str
    raw: Dict[str, Any]


@dataclass
class AccountUpdate:
    """Parsed fields from ACCOUNT_UPDATE event."""
    event_time_ms: int
    event_reason: str
    balances: List[Dict[str, Any]]
    positions: List[Dict[str, Any]]
    raw: Dict[str, Any]


class BinanceUserDataStream:
    """Manages Binance Futures User Data Stream with high-resiliency connection guarantees."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        testnet: Optional[bool] = None,
        client: Optional[httpx.AsyncClient] = None,
        rest_url: Optional[str] = None,
        ws_base_url: Optional[str] = None,
    ):
        self.api_key = api_key or os.getenv("BINANCE_API_KEY", "")

        if testnet is not None:
            self.testnet = testnet
        else:
            self.testnet = os.getenv("BINANCE_FUTURES_TESTNET", "true").strip().lower() in ("true", "1", "yes")

        self.rest_url = rest_url or (TESTNET_REST_URL if self.testnet else PRODUCTION_REST_URL)
        self.ws_base_url = ws_base_url or (TESTNET_WS_URL if self.testnet else PRODUCTION_WS_URL)
        self._client = client

        # Connection & Key State
        self.listen_key: Optional[str] = None
        self.listen_key_acquired_ms: int = 0
        self.listen_key_last_keepalive_ms: int = 0
        self.connected: bool = False
        self.reconnect_count: int = 0
        self.last_event_time_ms: int = 0
        self.running: bool = False

        # In-Flight Staging Buffer & State History (Amendment 3)
        self._in_flight_fills: Dict[str, Dict[str, Any]] = {}
        self._order_status_history: Dict[str, str] = {}
        self._buffer_lock = asyncio.Lock()

        # Callbacks
        self._order_callbacks: List[Callable[[OrderTradeUpdate], Awaitable[None]]] = []
        self._account_callbacks: List[Callable[[AccountUpdate], Awaitable[None]]] = []
        self._reconnect_snapshot_callbacks: List[Callable[[], Awaitable[None]]] = []
        self._desk_handlers: Dict[str, List[Callable[[OrderTradeUpdate], Awaitable[None]]]] = {
            "QUANT": [],
            "OVERMIND": [],
        }

        # Background Task Handles
        self._ws_task: Optional[asyncio.Task] = None
        self._keepalive_task: Optional[asyncio.Task] = None
        self._watchdog_task: Optional[asyncio.Task] = None

        logger.info(
            "Initialized BinanceUserDataStream (Venue: %s, RestURL: %s, WSBase: %s)",
            "TESTNET" if self.testnet else "PRODUCTION",
            self.rest_url,
            self.ws_base_url,
        )

    # ── Registration & Configuration Primitives ──────────────────────────────

    def register_order_callback(self, callback: Callable[[OrderTradeUpdate], Awaitable[None]]) -> None:
        """Registers a global callback for all ORDER_TRADE_UPDATE events."""
        self._order_callbacks.append(callback)

    def register_account_callback(self, callback: Callable[[AccountUpdate], Awaitable[None]]) -> None:
        """Registers a callback for ACCOUNT_UPDATE events."""
        self._account_callbacks.append(callback)

    def register_reconnect_snapshot_callback(self, callback: Callable[[], Awaitable[None]]) -> None:
        """Registers a callback invoked immediately upon socket connect/reconnect (Amendment 2)."""
        self._reconnect_snapshot_callbacks.append(callback)

    def register_desk_handler(
        self, desk: str, callback: Callable[[OrderTradeUpdate], Awaitable[None]]
    ) -> None:
        """Registers a desk-specific order callback (Amendment 4 / INV-CRYPTO-010)."""
        norm_desk = normalize_desk(desk)
        if norm_desk not in self._desk_handlers:
            self._desk_handlers[norm_desk] = []
        self._desk_handlers[norm_desk].append(callback)

    # ── In-Flight Staging Buffer (Amendment 3) ────────────────────────────────

    async def stage_in_flight_fill(self, client_order_id: str, fill_data: Dict[str, Any]) -> None:
        """Buffers an early WebSocket execution event before the REST call completes."""
        async with self._buffer_lock:
            self._in_flight_fills[client_order_id] = fill_data
            status = fill_data.get("order_status", "FILLED")
            self._order_status_history[client_order_id] = status

    async def has_in_flight_fill(self, client_order_id: str) -> bool:
        """Checks if a fill was already staged for the given client_order_id."""
        async with self._buffer_lock:
            return client_order_id in self._in_flight_fills

    async def consume_in_flight_fill(self, client_order_id: str) -> Optional[Dict[str, Any]]:
        """Pops and returns staged execution data for the given client_order_id."""
        async with self._buffer_lock:
            return self._in_flight_fills.pop(client_order_id, None)

    def is_monotonic_advance(self, current_status: str, new_status: str) -> bool:
        """Ensures order status transitions are strictly monotonic and idempotent."""
        c_rank = STATUS_RANK.get(current_status.upper(), 0)
        n_rank = STATUS_RANK.get(new_status.upper(), 0)
        return n_rank >= c_rank

    # ── ListenKey Lifecycle Management (Amendment 1) ─────────────────────────

    async def acquire_listen_key(self) -> Optional[str]:
        """Requests a new listenKey from Binance Futures REST API."""
        headers = {"X-MBX-APIKEY": self.api_key} if self.api_key else {}
        url = f"{self.rest_url}/fapi/v1/listenKey"

        client_managed = self._client is None
        client = self._client or httpx.AsyncClient(timeout=8.0)
        try:
            resp = await client.post(url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                key = data.get("listenKey")
                if key:
                    self.listen_key = key
                    self.listen_key_acquired_ms = now_utc_ms()
                    self.listen_key_last_keepalive_ms = self.listen_key_acquired_ms
                    logger.info("Acquired fresh Binance Futures listenKey: %s...", key[:8])
                    return key
            logger.error("Failed to acquire listenKey: HTTP %d: %s", resp.status_code, resp.text)
            return None
        except Exception as e:
            logger.error("Exception acquiring listenKey: %s", e)
            return None
        finally:
            if client_managed:
                await client.aclose()

    async def keep_alive_listen_key(self) -> bool:
        """Renews listenKey validity. Dynamically re-acquires on HTTP 400 or code -1125."""
        if not self.listen_key:
            return bool(await self.acquire_listen_key())

        headers = {"X-MBX-APIKEY": self.api_key} if self.api_key else {}
        url = f"{self.rest_url}/fapi/v1/listenKey"

        client_managed = self._client is None
        client = self._client or httpx.AsyncClient(timeout=8.0)
        try:
            resp = await client.put(url, headers=headers)
            if resp.status_code == 200:
                self.listen_key_last_keepalive_ms = now_utc_ms()
                logger.info("Successfully renewed listenKey keep-alive.")
                return True

            logger.warning(
                "ListenKey keep-alive failed with HTTP %d (%s). Initiating dynamic re-generation.",
                resp.status_code,
                resp.text,
            )
            # Dynamic re-generation on failure (Amendment 1)
            new_key = await self.acquire_listen_key()
            return bool(new_key)
        except Exception as e:
            logger.error("Exception during listenKey keep-alive: %s", e)
            return False
        finally:
            if client_managed:
                await client.aclose()

    async def close_listen_key(self) -> bool:
        """Deletes the listenKey on clean shutdown."""
        if not self.listen_key:
            return True
        headers = {"X-MBX-APIKEY": self.api_key} if self.api_key else {}
        url = f"{self.rest_url}/fapi/v1/listenKey"

        client_managed = self._client is None
        client = self._client or httpx.AsyncClient(timeout=5.0)
        try:
            resp = await client.delete(url, headers=headers)
            return resp.status_code == 200
        except Exception as e:
            logger.warning("Error deleting listenKey on shutdown: %s", e)
            return False
        finally:
            if client_managed:
                await client.aclose()

    # ── Background Supervisors & Keep-Alive Loop ─────────────────────────────

    async def _keepalive_loop(self) -> None:
        """Proactive 25-minute listenKey renewal loop (Amendment 1)."""
        logger.info("Started listenKey keep-alive supervisor (Cadence: 25 minutes).")
        while self.running:
            try:
                # 25 minutes = 1,500 seconds (providing 35m buffer before 60m expiry)
                await asyncio.sleep(1500)
                if not self.running:
                    break
                success = await self.keep_alive_listen_key()
                if not success:
                    logger.warning("ListenKey renewal attempt failed; will retry in 30s.")
                    await asyncio.sleep(30)
                    await self.keep_alive_listen_key()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Unexpected error in keep-alive loop: %s", e)
                await asyncio.sleep(60)

    async def _watchdog_loop(self) -> None:
        """60-second silent freeze watchdog (Logbook FM-4)."""
        while self.running:
            try:
                await asyncio.sleep(15)
                if not self.running:
                    break
                if self.connected and self.last_event_time_ms > 0:
                    silence_sec = (now_utc_ms() - self.last_event_time_ms) / 1000.0
                    # If socket has been completely silent for > 60 seconds
                    if silence_sec > 60.0:
                        logger.warning(
                            "Watchdog detected silent WebSocket freeze (%.1fs silence > 60s). Triggering socket recycle.",
                            silence_sec,
                        )
                        # Setting connected to False will cause socket context to exit or reconnect
                        self.connected = False
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Error in WebSocket watchdog loop: %s", e)

    # ── Message Parsing & Dispatch ───────────────────────────────────────────

    def _extract_desk(self, client_order_id: str) -> str:
        """Extracts desk tag from deterministic clientOrderId (Amendment 4)."""
        cid_upper = (client_order_id or "").upper()
        if "OVERMIND" in cid_upper or "SUPERHUMAN" in cid_upper:
            return "OVERMIND"
        if "QUANT" in cid_upper:
            return "QUANT"
        return "UNKNOWN"

    async def _handle_message(self, raw_msg: str) -> None:
        """Decodes frame, checks monotonicity, updates staging buffer, and dispatches callbacks."""
        self.last_event_time_ms = now_utc_ms()
        try:
            data = json_loads(raw_msg)
        except Exception as e:
            logger.error("Failed to parse WebSocket JSON payload: %s", e)
            return

        event_type = data.get("e")

        # 1. ORDER_TRADE_UPDATE (Execution Telemetry)
        if event_type == "ORDER_TRADE_UPDATE":
            o = data.get("o", {})
            symbol = (o.get("s") or "").upper()
            client_order_id = o.get("c", "")
            side = o.get("S", "")
            order_type = o.get("o", "")
            order_status = o.get("X", "")
            last_filled_qty = float(o.get("l", 0.0))
            cumulative_filled_qty = float(o.get("z", 0.0))
            last_filled_price = float(o.get("L", 0.0))
            avg_price = float(o.get("ap", last_filled_price))
            commission = float(o.get("n", 0.0))
            commission_asset = o.get("N", "USDT")
            trade_id = int(o.get("t", 0))
            order_id = int(o.get("i", 0))
            is_maker = bool(o.get("m", False))
            desk = self._extract_desk(client_order_id)

            # Idempotency & Monotonicity check (Amendment 3)
            async with self._buffer_lock:
                prev_status = self._order_status_history.get(client_order_id, "NONE")
                if prev_status != "NONE" and not self.is_monotonic_advance(prev_status, order_status):
                    logger.info(
                        "Ignoring duplicate/out-of-order event for %s (Prev: %s, Current: %s)",
                        client_order_id,
                        prev_status,
                        order_status,
                    )
                    return
                self._order_status_history[client_order_id] = order_status

            update = OrderTradeUpdate(
                event_time_ms=int(data.get("E", self.last_event_time_ms)),
                symbol=symbol,
                client_order_id=client_order_id,
                side=side,
                order_type=order_type,
                order_status=order_status,
                last_filled_qty=last_filled_qty,
                cumulative_filled_qty=cumulative_filled_qty,
                last_filled_price=last_filled_price,
                avg_price=avg_price,
                commission=commission,
                commission_asset=commission_asset,
                trade_id=trade_id,
                order_id=order_id,
                is_maker=is_maker,
                desk=desk,
                raw=data,
            )

            # Stage in buffer for in-flight REST coordination (Amendment 3)
            await self.stage_in_flight_fill(client_order_id, {
                "order_status": order_status,
                "cumulative_filled_qty": cumulative_filled_qty,
                "avg_price": avg_price,
                "commission": commission,
                "commission_asset": commission_asset,
                "timestamp_ms": update.event_time_ms,
                "desk": desk,
            })

            # Desk Demultiplexing Dispatch (Amendment 4)
            if desk in self._desk_handlers:
                for handler in self._desk_handlers[desk]:
                    try:
                        await handler(update)
                    except Exception as e:
                        logger.error("Error in desk handler for %s: %s", desk, e)

            # Global Order Callbacks
            for cb in self._order_callbacks:
                try:
                    await cb(update)
                except Exception as e:
                    logger.error("Error in order callback: %s", e)

        # 2. ACCOUNT_UPDATE (Position & Balance Telemetry)
        elif event_type == "ACCOUNT_UPDATE":
            a = data.get("a", {})
            event_reason = a.get("m", "")
            balances = a.get("B", [])
            positions = a.get("P", [])

            acct_update = AccountUpdate(
                event_time_ms=int(data.get("E", self.last_event_time_ms)),
                event_reason=event_reason,
                balances=balances,
                positions=positions,
                raw=data,
            )

            for cb in self._account_callbacks:
                try:
                    await cb(acct_update)
                except Exception as e:
                    logger.error("Error in account callback: %s", e)

        # 3. ListenKey Expired Event
        elif event_type == "listenKeyExpired":
            logger.warning("Received listenKeyExpired event from Binance. Forcing immediate renewal.")
            await self.acquire_listen_key()

    # ── Connection Lifecycle & WebSocket Worker ──────────────────────────────

    async def _run_ws(self) -> None:
        """Manages the persistent WebSocket connection with exponential backoff and snapshot triggers."""
        backoff_sec = 1.0

        while self.running:
            if not self.listen_key:
                logger.info("Acquiring listenKey before connecting WebSocket...")
                await self.acquire_listen_key()
                if not self.listen_key:
                    logger.error("Failed to obtain listenKey; waiting %.1fs before retry...", backoff_sec)
                    await asyncio.sleep(backoff_sec)
                    backoff_sec = min(backoff_sec * 2.0, 30.0)
                    continue

            ws_url = f"{self.ws_base_url}/ws/{self.listen_key}"
            logger.info("Connecting to Binance User Data Stream: %s/ws/%s...", self.ws_base_url, self.listen_key[:8])

            try:
                async with websockets.connect(
                    ws_url,
                    ping_interval=20,
                    ping_timeout=10,
                    max_size=10 * 1024 * 1024,
                ) as ws:
                    self.connected = True
                    self.reconnect_count += 1
                    self.last_event_time_ms = now_utc_ms()
                    backoff_sec = 1.0
                    logger.info("Binance User Data Stream CONNECTED (Session #%d).", self.reconnect_count)

                    # Trigger Mandatory Snapshot-on-Reconnect Gate (Amendment 2)
                    for snapshot_cb in self._reconnect_snapshot_callbacks:
                        try:
                            asyncio.create_task(snapshot_cb())
                        except Exception as e:
                            logger.error("Error executing reconnect snapshot callback: %s", e)

                    while self.running and self.connected:
                        try:
                            msg = await asyncio.wait_for(ws.recv(), timeout=30.0)
                            await self._handle_message(msg)
                        except asyncio.TimeoutError:
                            # Periodic socket heartbeat check
                            continue

            except (websockets.exceptions.ConnectionClosedError, websockets.exceptions.ConnectionClosedOK) as e:
                self.connected = False
                if self.running:
                    logger.warning("WebSocket connection closed: %s. Reconnecting in %.1fs...", e, backoff_sec)
                    await asyncio.sleep(backoff_sec)
                    backoff_sec = min(backoff_sec * 2.0, 30.0)

            except Exception as e:
                self.connected = False
                if self.running:
                    logger.error("WebSocket exception: %s. Re-verifying listenKey and reconnecting in %.1fs...", e, backoff_sec)
                    # Key might be stale; refresh proactively
                    await self.keep_alive_listen_key()
                    await asyncio.sleep(backoff_sec)
                    backoff_sec = min(backoff_sec * 2.0, 30.0)

    # ── Public Lifecycle Control ─────────────────────────────────────────────

    async def start(self) -> None:
        """Starts the user data stream, keep-alive supervisor, and watchdog."""
        if self.running:
            return
        self.running = True

        # Acquire initial listenKey
        await self.acquire_listen_key()

        # Launch background tasks
        self._ws_task = asyncio.create_task(self._run_ws())
        self._keepalive_task = asyncio.create_task(self._keepalive_loop())
        self._watchdog_task = asyncio.create_task(self._watchdog_loop())
        logger.info("Binance User Data Stream engine started.")

    async def stop(self) -> None:
        """Cleanly stops background supervisors and closes listenKey."""
        if not self.running:
            return
        self.running = False
        self.connected = False

        for task in (self._ws_task, self._keepalive_task, self._watchdog_task):
            if task and not task.done():
                task.cancel()

        await self.close_listen_key()
        logger.info("Binance User Data Stream engine stopped.")

    def get_stream_health(self) -> Dict[str, Any]:
        """Returns observable telemetry on the User Data Stream."""
        age_sec = round((now_utc_ms() - self.listen_key_acquired_ms) / 1000.0, 1) if self.listen_key_acquired_ms > 0 else 0.0
        silence_sec = round((now_utc_ms() - self.last_event_time_ms) / 1000.0, 1) if self.last_event_time_ms > 0 else None

        return {
            "venue": "BINANCE_FUTURES_USER_WS",
            "testnet": self.testnet,
            "connected": self.connected,
            "reconnect_count": self.reconnect_count,
            "listen_key_active": bool(self.listen_key),
            "listen_key_age_sec": age_sec,
            "silence_sec": silence_sec,
            "in_flight_staged_count": len(self._in_flight_fills),
            "last_event_time_ms": self.last_event_time_ms,
        }
