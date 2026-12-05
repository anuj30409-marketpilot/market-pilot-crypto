"""REST 1m-kline fallback poller for the crypto desk.

WHY THIS EXISTS (2026-09-30 incident):
The Binance USD-M Futures combined WebSocket on Oracle VM2 began delivering
ONLY @depth20 updates while @kline_1m, @aggTrade and @markPrice produced zero
frames (verified: depth ~110 msgs/12s; kline/aggTrade/markPrice = 0). That
froze candle ingest at 2026-09-29 03:53 UTC and, with it, the derived CVD
z-score / ADX / Donchian inputs, so every strategy rejected (0 trades).
The REST endpoint /fapi/v1/klines kept returning fresh bars, so we poll REST
to keep the candle + derivatives pipeline alive regardless of WS health.

This is additive plumbing only. It does NOT change any strategy threshold or
gate logic (see CRYPTO_LOGBOOK.md FM-1).
"""
import asyncio
import logging

import httpx

from config.settings import settings
from core.clock import now_utc_ms
from core.contracts import Candle1m
from storage.sqlite_store import sqlite_store
from collectors.derivatives import derivatives_engine

logger = logging.getLogger("crypto_kline_rest")

POLL_INTERVAL_SECONDS = 20
KLINE_LIMIT = 3
BACKFILL_LIMIT = 30
MINUTE_MS = 60_000
HOUR_MS = 60 * MINUTE_MS


class KlineRestFallback:
    def __init__(self):
        self.symbols = [s.upper() for s in settings.SYMBOLS_FUTURES]
        self.spot_symbols = [s.upper() for s in settings.SYMBOLS_SPOT]
        self._http_client = None
        self._http_client_loop = None
        self._hourly_retry_after = {}

    def _get_http_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if (
            self._http_client is None
            or self._http_client.is_closed
            or self._http_client_loop is not loop
        ):
            self._http_client = httpx.AsyncClient(
                timeout=8.0,
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
            )
            self._http_client_loop = loop
        return self._http_client

    async def aclose(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
        self._http_client = None
        self._http_client_loop = None

    def _recent_kline_limit(self, symbol: str, market_type: str) -> int:
        # The latest row is usually provisional. Check for missing finals just before it.
        end = now_utc_ms() // MINUTE_MS * MINUTE_MS
        start = end - BACKFILL_LIMIT * MINUTE_MS
        count = sqlite_store.count_finalized_minutes(symbol, market_type, start, end - MINUTE_MS)
        return KLINE_LIMIT if count == BACKFILL_LIMIT - 1 else BACKFILL_LIMIT + 1

    async def _repair_hour_gaps(self) -> None:
        now = now_utc_ms()
        latest_closed = now // HOUR_MS * HOUR_MS - HOUR_MS
        expected = {latest_closed - offset * HOUR_MS for offset in range(26)}
        for symbol in self.symbols:
            tracker = derivatives_engine.trackers.get(symbol)
            if not tracker or now < self._hourly_retry_after.get(symbol, 0):
                continue
            if expected <= {bar["open_time_ms"] for bar in tracker.recent_1h_bars}:
                continue
            self._hourly_retry_after[symbol] = now + MINUTE_MS
            try:
                await derivatives_engine.refresh_authoritative_closed_hours(symbol)
            except Exception as exc:
                logger.warning("Could not repair closed 1h gaps for %s: %s", symbol, exc)

    async def _fetch(self, symbol: str):
        url = f"{settings.BINANCE_FUTURES_REST}/fapi/v1/klines"
        params = {"symbol": symbol, "interval": "1m", "limit": self._recent_kline_limit(symbol, "FUTURES")}
        try:
            client = self._get_http_client()
            resp = await client.get(url, params=params)
            if resp.status_code == 200:
                return resp.json()
            logger.warning(f"REST klines {symbol} HTTP {resp.status_code}")
        except Exception as e:
            logger.warning(f"REST klines {symbol} failed: {e}")
        return []

    async def _fetch_spot(self, symbol: str):
        url = f"{settings.BINANCE_SPOT_REST}/api/v3/klines"
        params = {"symbol": symbol, "interval": "1m", "limit": self._recent_kline_limit(symbol, "SPOT")}
        try:
            client = self._get_http_client()
            resp = await client.get(url, params=params)
            if resp.status_code == 200:
                return resp.json()
            logger.warning(f"REST spot klines {symbol} HTTP {resp.status_code}")
        except Exception as e:
            logger.warning(f"REST spot klines {symbol} failed: {e}")
        return []

    async def _poll_once(self):
        for symbol in self.symbols:
            requested_ms = now_utc_ms()
            bars = await self._fetch(symbol)
            received_ms = now_utc_ms()
            if not bars:
                continue
            tracker = derivatives_engine.trackers.get(symbol)
            for b in bars:
                try:
                    open_time = int(b[0])
                    close_time = int(b[6])
                    candle = Candle1m(
                        symbol=symbol,
                        market_type="FUTURES",
                        open_time_ms=open_time,
                        close_time_ms=close_time,
                        open=float(b[1]),
                        high=float(b[2]),
                        low=float(b[3]),
                        close=float(b[4]),
                        volume=float(b[5]),
                        quote_volume=float(b[7]),
                        trades_count=int(b[8]),
                        taker_buy_base_volume=float(b[9]),
                        taker_buy_quote_volume=float(b[10]),
                        event_time_ms=close_time,
                        received_at_ms=received_ms,
                        # A response that crosses the minute boundary might carry a provisional row.
                        is_closed=(close_time < requested_ms),
                    )
                except Exception as e:
                    logger.warning(f"Bad kline row {symbol}: {e}")
                    continue
                if sqlite_store.upsert_candle(candle, source="BINANCE_REST"):
                    if tracker and candle.open_time_ms < tracker.last_candle_time_ms:
                        derivatives_engine.handle_late_candle_final(candle)
                    else:
                        derivatives_engine.handle_candle_update(candle, "NORMAL")

        # Spot klines poll (Amendment 4: fail-safe freshness for Spot CVD)
        for symbol in self.spot_symbols:
            requested_ms = now_utc_ms()
            s_bars = await self._fetch_spot(symbol)
            received_ms = now_utc_ms()
            if not s_bars:
                continue
            tracker = derivatives_engine.trackers.get(symbol)
            for b in s_bars:
                try:
                    open_time = int(b[0])
                    close_time = int(b[6])
                    candle = Candle1m(
                        symbol=symbol,
                        market_type="SPOT",
                        open_time_ms=open_time,
                        close_time_ms=close_time,
                        open=float(b[1]),
                        high=float(b[2]),
                        low=float(b[3]),
                        close=float(b[4]),
                        volume=float(b[5]),
                        quote_volume=float(b[7]),
                        trades_count=int(b[8]),
                        taker_buy_base_volume=float(b[9]),
                        taker_buy_quote_volume=float(b[10]),
                        event_time_ms=close_time,
                        received_at_ms=received_ms,
                        # A response that crosses the minute boundary might carry a provisional row.
                        is_closed=(close_time < requested_ms),
                    )
                except Exception as e:
                    logger.warning(f"Bad spot kline row {symbol}: {e}")
                    continue
                if sqlite_store.upsert_candle(candle, source="BINANCE_REST") and (
                    not tracker or candle.open_time_ms >= tracker.last_spot_candle_time_ms
                ):
                    derivatives_engine.handle_spot_candle_update(candle)

    async def run(self):
        logger.info(
            "REST kline fallback poller started (interval=%ss, symbols=%s)",
            POLL_INTERVAL_SECONDS, self.symbols,
        )
        while True:
            try:
                await self._poll_once()
                await self._repair_hour_gaps()
            except Exception as e:
                logger.error(f"REST kline poller cycle error: {e}")
            await asyncio.sleep(POLL_INTERVAL_SECONDS)


kline_rest_fallback = KlineRestFallback()
