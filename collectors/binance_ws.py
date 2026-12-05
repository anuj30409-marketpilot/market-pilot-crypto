"""High-Performance Binance WebSocket Ingestion Engine.

Connects to Binance Spot and USD-M Futures combined multiplex streams.
Consumes:
- 1m Kline (@kline_1m)
- Aggregated Trades (@aggTrade)
- Top 20 Depth (@depth20@100ms)
- Mark Price & Funding (@markPrice@1s)
- Liquidations (!forceOrder@arr)

Designed for ultra-low memory usage (<150 MB RAM) and CPU efficiency on 1 GB VMs.
"""
import asyncio
import logging
from collections import deque
from itertools import islice
from typing import Deque, Dict, Optional
import websockets
try:
    import orjson
except ImportError:
    import json as orjson
from config.settings import settings
from core.clock import now_utc_ms
from core.contracts import Candle1m, AggTrade
from core.state_machine import FeedStatus, FeedState
from collectors.orderbook import BoundedOrderbook
from collectors.derivatives import derivatives_engine
from storage.sqlite_store import sqlite_store
from storage.parquet_store import parquet_store, valid_archive_trade

logger = logging.getLogger("binance_ws")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

FEED_FLUSH_INTERVAL_SECONDS = 5.0
RAW_BATCH_SIZE = 256
RAW_QUEUE_LIMIT = 4_096
RAW_FLUSH_INTERVAL_SECONDS = 5.0
RAW_DRAIN_TIMEOUT_SECONDS = 5.0

class BinanceStreamCollector:
    def __init__(self):
        self.running = False
        self.orderbooks: Dict[str, BoundedOrderbook] = {}
        self.feed_statuses: Dict[str, FeedStatus] = {}
        self._channel_observed: Dict[tuple, int] = {}
        self.trade_batch: Deque[AggTrade] = deque()
        self._raw_batch_ready: Optional[asyncio.Event] = None
        self.raw_trade_dropped_count = 0
        self.raw_trade_invalid_count = 0
        self.raw_trade_failed_flushes = 0
        self.raw_trade_last_success_ms = 0
        self._dirty_feeds: set = set()
        self._last_flushed_states: Dict[str, tuple] = {}
        
        # Initialize orderbooks and statuses
        for sym in settings.SYMBOLS_FUTURES:
            upper_sym = sym.upper()
            self.orderbooks[upper_sym] = BoundedOrderbook(upper_sym, market_type="FUTURES", max_levels=settings.MAX_DEPTH_LEVELS)
            self.feed_statuses[upper_sym] = FeedStatus(
                feed_name="binance_futures",
                symbol=upper_sym,
                state=FeedState.NORMAL
            )

    def get_channel_evidence(self, now_ms: int) -> list:
        limits = {"depth": 3_000, "mark": 5_000, "futures_candle": 90_000}
        return [
            {"symbol": symbol, "channel": channel,
             "last_received_ms": self._channel_observed.get((symbol, channel)),
             "status": "MISSING" if (symbol, channel) not in self._channel_observed
             else "FRESH" if 0 <= now_ms - self._channel_observed[(symbol, channel)] <= max_age
             else "STALE"}
            for symbol in self.orderbooks for channel, max_age in limits.items()
        ]

    @property
    def raw_batch_ready(self) -> asyncio.Event:
        if self._raw_batch_ready is None:
            self._raw_batch_ready = asyncio.Event()
        return self._raw_batch_ready

    def get_raw_archive_status(self) -> dict:
        return {
            "buffered": len(self.trade_batch),
            "buffer_limit": RAW_QUEUE_LIMIT,
            "dropped": self.raw_trade_dropped_count,
            "invalid": self.raw_trade_invalid_count,
            "failed_flushes": self.raw_trade_failed_flushes,
            "last_success_ms": self.raw_trade_last_success_ms,
        }

    def _queue_raw_trade(self, trade: AggTrade) -> None:
        if not valid_archive_trade(trade):
            self.raw_trade_invalid_count += 1
            return
        if len(self.trade_batch) >= RAW_QUEUE_LIMIT:
            # Degrade only the raw research archive, not market/risk/control messages.
            self.raw_trade_dropped_count += 1
            if self.raw_trade_dropped_count == 1 or self.raw_trade_dropped_count % 1000 == 0:
                logger.error("Raw archive buffer full; dropped count=%s", self.raw_trade_dropped_count)
            return
        self.trade_batch.append(trade)
        if len(self.trade_batch) >= RAW_BATCH_SIZE:
            self.raw_batch_ready.set()

    async def _flush_raw_once(self) -> None:
        if not self.trade_batch:
            return
        batch = list(islice(self.trade_batch, RAW_BATCH_SIZE))
        # A single writer holds the FIFO prefix until the executor acknowledges publication.
        await asyncio.get_running_loop().run_in_executor(None, parquet_store.write_agg_trades_batch, batch)
        for _ in batch:
            self.trade_batch.popleft()
        self.raw_trade_last_success_ms = now_utc_ms()

    async def _run_raw_archive(self) -> None:
        while self.running or self.trade_batch:
            if self.running and len(self.trade_batch) < RAW_BATCH_SIZE:
                try:
                    await asyncio.wait_for(self.raw_batch_ready.wait(), RAW_FLUSH_INTERVAL_SECONDS)
                except asyncio.TimeoutError:
                    pass
                self.raw_batch_ready.clear()
            try:
                await self._flush_raw_once()
            except Exception:
                self.raw_trade_failed_flushes += 1
                if self.raw_trade_failed_flushes == 1 or self.raw_trade_failed_flushes % 10 == 0:
                    logger.exception("Raw archive write failed; retaining %s buffered records", len(self.trade_batch))
                await asyncio.sleep(1)

    def _record_feed_activity(self, symbol: str, event_time_ms: int, received_ms: int) -> None:
        """Update in-memory feed status every tick; flush SQLite on transition or batch cadence."""
        fs = self.feed_statuses.get(symbol)
        if fs is None:
            return
        fs.mark_event(event_time_ms, received_ms)
        cur_sig = (fs.state.value, fs.gap_count)
        prev_sig = self._last_flushed_states.get(symbol)
        if prev_sig != cur_sig:
            sqlite_store.update_feed_status(fs)
            self._last_flushed_states[symbol] = cur_sig
            self._dirty_feeds.discard(symbol)
        else:
            self._dirty_feeds.add(symbol)

    def flush_feed_statuses_sync(self) -> int:
        """Flush all dirty in-memory feed statuses in one SQLite batch commit."""
        if not self._dirty_feeds:
            return 0
        symbols = list(self._dirty_feeds)
        self._dirty_feeds.clear()
        batch = []
        for sym in symbols:
            fs = self.feed_statuses.get(sym)
            if fs is not None and fs.last_event_time_ms > 0:
                batch.append(fs)
                self._last_flushed_states[sym] = (fs.state.value, fs.gap_count)
        if not batch:
            return 0
        sqlite_store.update_feed_statuses_batch(batch)
        return len(batch)

    def _build_futures_stream_url(self) -> str:
        """Constructs multiplex stream URL for all configured symbols."""
        streams = []
        for sym in settings.SYMBOLS_FUTURES:
            s = sym.lower()
            streams.append(f"{s}@kline_1m")
            streams.append(f"{s}@aggTrade")
            streams.append(f"{s}@depth20@100ms")
            streams.append(f"{s}@markPrice@1s")
        # Global liquidation stream (case-sensitive)
        streams.append("!forceOrder@arr")
        stream_path = "/".join(streams)
        return f"{settings.BINANCE_FUTURES_WS}/stream?streams={stream_path}"

    def _build_spot_stream_url(self) -> str:
        """Constructs multiplex stream URL for configured spot symbols (1m klines for Spot CVD)."""
        streams = [f"{sym.lower()}@kline_1m" for sym in settings.SYMBOLS_SPOT]
        stream_path = "/".join(streams)
        return f"{settings.BINANCE_SPOT_WS}/stream?streams={stream_path}"

    async def _handle_message(self, raw_bytes: bytes, is_spot: bool = False):
        try:
            received_ms = now_utc_ms()
            data = orjson.loads(raw_bytes)
            stream_name = data.get("stream", "")
            stream_lower = stream_name.lower()
            payload = data.get("data", {})

            if not payload:
                return

            # 1. Kline stream
            if "@kline" in stream_lower:
                k = payload.get("k", {})
                symbol = (payload.get("s") or k.get("s") or (stream_name.split("@")[0] if "@" in stream_name else "")).upper()
                event_time_ms = payload.get("E")
                if type(event_time_ms) is not int or type(k.get("x")) is not bool:
                    return

                market_type = "SPOT" if is_spot else "FUTURES"
                candle = Candle1m(
                    symbol=symbol,
                    market_type=market_type,
                    open_time_ms=k.get("t"),
                    close_time_ms=k.get("T"),
                    open=float(k.get("o")),
                    high=float(k.get("h")),
                    low=float(k.get("l")),
                    close=float(k.get("c")),
                    volume=float(k.get("v")),
                    quote_volume=float(k.get("q")),
                    trades_count=int(k.get("n")),
                    taker_buy_base_volume=float(k.get("V")),
                    taker_buy_quote_volume=float(k.get("Q")),
                    event_time_ms=event_time_ms,
                    received_at_ms=received_ms,
                    is_closed=bool(k.get("x"))
                )
                if not sqlite_store.upsert_candle(candle, source="BINANCE_WS"):
                    return
                tracker = derivatives_engine.trackers.get(symbol)
                last_open = (tracker.last_spot_candle_time_ms if is_spot else tracker.last_candle_time_ms) if tracker else 0
                # Retain a late final in storage, but never rewind the live indicators.
                if candle.open_time_ms < last_open:
                    if not is_spot:
                        derivatives_engine.handle_late_candle_final(candle)
                    return

                if is_spot:
                    derivatives_engine.handle_spot_candle_update(candle)
                else:
                    # Update derivatives flow (CVD, taker buy ratio, snapshot on close)
                    feed_state_val = self.feed_statuses[symbol].state.value if symbol in self.feed_statuses else "NORMAL"
                    derivatives_engine.handle_candle_update(candle, feed_state_val)
                    if candle.is_closed:
                        self._channel_observed[(symbol, "futures_candle")] = received_ms

                    if symbol in self.feed_statuses:
                        self._record_feed_activity(symbol, event_time_ms, received_ms)

            # 2. Aggregated Trade stream
            elif "@aggtrade" in stream_lower:
                trade = AggTrade(
                    symbol=(payload.get("s") or (stream_name.split("@")[0] if "@" in stream_name else "")).upper(),
                    market_type="FUTURES",
                    trade_id=payload.get("a"),
                    price=float(payload.get("p")),
                    quantity=float(payload.get("q")),
                    is_buyer_maker=bool(payload.get("m")),
                    event_time_ms=payload.get("E", 0),
                    received_at_ms=received_ms
                )
                self._queue_raw_trade(trade)

            # 3. Depth snapshot / diff
            elif "@depth" in stream_lower:
                symbol = (payload.get("s") or (stream_name.split("@")[0] if "@" in stream_name else "")).upper()
                if symbol in self.orderbooks:
                    bids = payload.get("b", [])
                    asks = payload.get("a", [])
                    update_id = payload.get("u", 0)
                    event_time_ms = payload.get("E")
                    if not self.orderbooks[symbol].apply_snapshot(
                        bids, asks, update_id, event_time_ms, received_at_ms=received_ms,
                    ):
                        return
                    self._channel_observed[(symbol, "depth")] = received_ms
                    if symbol in self.feed_statuses:
                        self._record_feed_activity(symbol, event_time_ms, received_ms)
                    # Update Cross-Venue Parity Engine
                    try:
                        from execution.parity import parity_engine
                        snap = self.orderbooks[symbol].get_executable_snapshot()
                        if snap.mid_price > 0:
                            parity_engine.update_binance_price(symbol, snap.mid_price, snap.best_bid, snap.best_ask, event_time_ms)
                    except Exception:
                        pass

            # 4. Mark Price & Funding stream
            elif "@markprice" in stream_lower:
                symbol = (payload.get("s") or (stream_name.split("@")[0] if "@" in stream_name else "")).upper()
                if derivatives_engine.handle_mark_price_message(symbol, payload, received_ms=received_ms):
                    self._channel_observed[(symbol, "mark")] = received_ms
                    if symbol in self.feed_statuses:
                        self._record_feed_activity(symbol, int(payload["E"]), received_ms)

            # 5. Global Liquidation Stream (!forceOrder@arr)
            elif "forceorder" in stream_lower:
                orders = payload if isinstance(payload, list) else [payload]
                for item in orders:
                    order_data = item.get("o", item) if isinstance(item, dict) else {}
                    symbol = (order_data.get("s") or "").upper()
                    price = float(order_data.get("p", 0.0) or order_data.get("ap", 0.0))
                    qty = float(order_data.get("q", 0.0) or order_data.get("l", 0.0) or order_data.get("z", 0.0))
                    notional = price * qty
                    event_time_ms = int(order_data.get("T", received_ms))
                    if symbol in derivatives_engine.trackers and notional > 0:
                        derivatives_engine.trackers[symbol].record_liquidation(notional, event_time_ms)
        except Exception as e:
            logger.error(f"Error handling message: {e}")

    async def _flush_periodically(self):
        """Flush dirty feed statuses independently of the raw archive writer."""
        while self.running:
            await asyncio.sleep(FEED_FLUSH_INTERVAL_SECONDS)
            loop = asyncio.get_running_loop()
            if self._dirty_feeds:
                try:
                    await loop.run_in_executor(None, self.flush_feed_statuses_sync)
                except Exception as e:
                    logger.warning(f"Feed status batch flush error: {e}")

    async def _run_futures_stream(self):
        url = self._build_futures_stream_url()
        logger.info(f"Connecting to Binance Futures stream: {url}")
        while self.running:
            try:
                # Proactive rotation: close connection after 23 hours to prevent exchange force kill
                async with websockets.connect(
                    url,
                    ping_interval=settings.WS_HEARTBEAT_SECONDS,
                    ping_timeout=10,
                    max_size=10 * 1024 * 1024
                ) as ws:
                    logger.info("Connected to Binance Futures WebSocket stream.")
                    while self.running:
                        msg = await ws.recv()
                        await self._handle_message(msg, is_spot=False)
            except Exception as e:
                # Invalidate before the reconnect delay.
                for book in self.orderbooks.values():
                    book.invalidate()
                if self.running:
                    logger.error(f"Futures WebSocket error: {e}. Reconnecting in 5 seconds...")
                    await asyncio.sleep(5)
            finally:
                for book in self.orderbooks.values():
                    book.invalidate()
                for symbol in self.orderbooks:
                    self._channel_observed.pop((symbol, "depth"), None)
                    self._channel_observed.pop((symbol, "mark"), None)
                    tracker = derivatives_engine.trackers.get(symbol)
                    if tracker:
                        tracker.mark_received_ms = 0

    async def _run_spot_stream(self):
        url = self._build_spot_stream_url()
        logger.info(f"Connecting to Binance Spot stream: {url}")
        while self.running:
            try:
                async with websockets.connect(
                    url,
                    ping_interval=settings.WS_HEARTBEAT_SECONDS,
                    ping_timeout=10,
                    max_size=5 * 1024 * 1024
                ) as ws:
                    logger.info("Connected to Binance Spot WebSocket stream.")
                    while self.running:
                        msg = await ws.recv()
                        await self._handle_message(msg, is_spot=True)
            except Exception as e:
                if self.running:
                    logger.error(f"Spot WebSocket error: {e}. Reconnecting in 5 seconds...")
                    await asyncio.sleep(5)

    async def run(self):
        self.running = True
        flush_task = asyncio.create_task(self._flush_periodically())
        raw_task = asyncio.create_task(self._run_raw_archive())
        try:
            await asyncio.gather(
                self._run_futures_stream(),
                self._run_spot_stream(),
            )
        finally:
            self.running = False
            self.raw_batch_ready.set()
            flush_task.cancel()
            await asyncio.gather(flush_task, return_exceptions=True)
            try:
                await asyncio.wait_for(asyncio.shield(raw_task), RAW_DRAIN_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                logger.error("Raw archive drain timed out; %s records not acknowledged", len(self.trade_batch))
                raw_task.cancel()
                await asyncio.gather(raw_task, return_exceptions=True)
            self.flush_feed_statuses_sync()

collector = BinanceStreamCollector()

if __name__ == "__main__":
    asyncio.run(collector.run())
