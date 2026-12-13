"""Derivatives State Engine for Crypto Research Desk.

Calculates:
- Mark Price, Index Price, Basis (bps)
- Open Interest (periodically refreshed via REST)
- 7-Day Funding Rate Z-score
- Real-time 1m Cumulative Volume Delta (CVD) and Taker Buy Ratio
- Canonical CryptoDerivativesState record upserted into SQLite every 1m
"""
import asyncio
from bisect import bisect_left
import logging
from math import isfinite
from typing import Any, Dict, List, Optional, Tuple
import httpx
from config.settings import settings
from core.clock import now_utc_ms, ms_to_iso
from core.contracts import DerivativesState, Candle1m
from storage.sqlite_store import sqlite_store

logger = logging.getLogger("crypto_derivatives")
MINUTE_MS = 60_000
HOUR_MS = 60 * MINUTE_MS

class SymbolDerivativesTracker:
    def __init__(self, symbol: str):
        self.symbol = symbol.upper()
        self.mark_price: float = 0.0
        self.index_price: float = 0.0
        self.funding_rate: float = 0.0
        self.funding_interval_hours: int = 8
        self.next_funding_time_ms: int = 0
        self.mark_event_ms: int = 0
        self.mark_received_ms: int = 0
        self.open_interest: float = 0.0
        self.open_interest_delta: float = 0.0
        self.oi_history: List[Tuple[int, float]] = []  # (timestamp_ms, oi)
        self.last_oi_fetch_ms: int = 0
        self.recent_funding_rates: List[float] = []  # For rolling z-score
        
        # 1m flow metrics
        self.cvd_1m: float = 0.0
        self.cvd_notional_usd_1m: float = 0.0
        self.recent_cvd_notionals: List[float] = []
        self.taker_buy_ratio_1m: float = 0.5
        self.last_candle_time_ms: int = 0

        # Spot flow metrics (for Spot-Perp Divergence)
        self.spot_cvd_1m: float = 0.0
        self.spot_cvd_notional_usd_1m: float = 0.0
        self.recent_spot_cvds: List[float] = []
        self.last_spot_candle_time_ms: int = 0
        self.recent_spot_open_times: List[int] = []
        # Latest validated final (exchange close, local receipt) per independent feed.
        self.final_observations: Dict[str, Tuple[int, int]] = {}
        self._spot_final_minutes = set()
        
        # Liquidation and price history for regime classification
        self.liquidation_notional_60s: float = 0.0
        self.liquidation_events: List[Tuple[int, float]] = []  # (timestamp_ms, notional_usd)
        self.recent_liquidation_notionals: List[float] = []
        self.recent_closes: List[float] = []
        self.recent_highs: List[float] = []
        self.recent_lows: List[float] = []
        self.recent_volumes: List[float] = []
        self.recent_open_times: List[int] = []
        self.recent_taker_buy_volumes: List[float] = []
        # Separate canonical finals from provisional 1m features.
        self.recent_final_minutes: Dict[int, Tuple[float, float, float, float, int]] = {}
        # 1h completed bar ring buffer for HTF strategies (S5)
        self.recent_1h_bars: List[Dict[str, Any]] = []
        self._final_1m_by_hour: Dict[int, Dict[int, Candle1m]] = {}
        self._newest_hour_observed = 0
        self.recent_deriv_times: List[int] = []
        self.recent_deriv_basis_bps: List[float] = []
        self.recent_deriv_funding_rates: List[float] = []

    def update_open_interest(self, oi: float, now_ms: int):
        if self.open_interest > 0:
            self.open_interest_delta = oi - self.open_interest
        self.open_interest = oi
        self.last_oi_fetch_ms = now_ms
        self.oi_history.append((now_ms, oi))
        # Keep rolling 1 hour of OI snapshots (120 snapshots at 30s interval)
        if len(self.oi_history) > 120:
            self.oi_history.pop(0)

    def compute_oi_change_pct_1h(self) -> float:
        if not self.oi_history or len(self.oi_history) < 2:
            return 0.0
        oldest_oi = self.oi_history[0][1]
        current_oi = self.open_interest
        if oldest_oi > 0:
            return ((current_oi - oldest_oi) / oldest_oi) * 100.0
        return 0.0

    def update_mark_price(self, mark: float, index: float, funding_rate: float, next_funding_time: int):
        self.mark_price = mark
        self.index_price = index
        self.funding_rate = funding_rate
        self.next_funding_time_ms = next_funding_time
        
        if funding_rate != 0.0:
            self.recent_funding_rates.append(funding_rate)
            if len(self.recent_funding_rates) > 200:
                self.recent_funding_rates.pop(0)

    def entry_feed_rejection(self, now_ms: int) -> Optional[str]:
        """Entry-only checks. A fresh provisional or late backfill cannot hide a frozen final."""
        for market, limit in (("FUTURES", 90_000), ("SPOT", 120_000)):
            close, received = self.final_observations.get(market, (0, 0))
            if not (0 < close <= received <= now_ms and now_ms - close <= limit):
                return f"REJECT_{market}_TELEMETRY_STALE"
        if self.is_spot_telemetry_stale(now_ms):
            return "REJECT_SPOT_TELEMETRY_STALE"
        if not (isfinite(self.mark_price) and self.mark_price > 0
                and self.mark_received_ms > 0 and self.mark_event_ms > 0
                and 0 <= now_ms - self.mark_received_ms <= 5_000
                and -1_000 <= now_ms - self.mark_event_ms <= 5_000):
            return "REJECT_MARK_TELEMETRY_STALE"
        return None

    def _merge_flow(self, c: Candle1m) -> None:
        """Insert/replace the minute in time order without replaying prior decisions."""
        spot = c.market_type == "SPOT"
        times = self.recent_spot_open_times if spot else self.recent_open_times
        values = self.recent_spot_cvds if spot else self.recent_cvd_notionals
        minute = c.open_time_ms
        # Warmup may already know a final before the live storage writer sees it.
        if minute in (self._spot_final_minutes if spot else self.recent_final_minutes):
            return
        if c.is_closed and (c.close_time_ms == minute + MINUTE_MS - 1
                            and c.event_time_ms >= c.close_time_ms and c.received_at_ms >= c.close_time_ms
                            and c.close_time_ms > self.final_observations.get(c.market_type, (0, 0))[0]):
            self.final_observations[c.market_type] = (c.close_time_ms, c.received_at_ms)
        idx = bisect_left(times, minute)
        replace = idx < len(times) and times[idx] == minute
        if not c.is_closed and times and minute < times[-1]:
            return
        # The CVD series is the last 60 entries of the longer futures OHLC history.
        cvd_idx = idx - (len(times) - len(values))
        buy = c.taker_buy_base_volume
        flow = buy - max(0.0, c.volume - buy)
        # Match historical warmup for finals. A later mark would leak future prices
        # into recovered minutes. Preserve mark valuation on provisional updates.
        notional = flow * (c.close if c.is_closed or self.mark_price <= 0 else self.mark_price)
        if cvd_idx >= 0:
            values[cvd_idx:cvd_idx + int(replace)] = [notional]
            del values[:-60]
        stop = idx + int(replace)
        times[idx:stop] = [minute]
        if spot:
            if c.is_closed:
                self._spot_final_minutes.add(minute)
            if len(times) > 60:
                self._spot_final_minutes.discard(times.pop(0))
            if minute == times[-1]:
                self.last_spot_candle_time_ms = minute
                self.spot_cvd_1m = flow
                self.spot_cvd_notional_usd_1m = notional
            return

        del times[:-500]
        for column, value in ((self.recent_closes, c.close), (self.recent_highs, c.high),
                              (self.recent_lows, c.low), (self.recent_volumes, c.volume),
                              (self.recent_taker_buy_volumes, buy)):
            column[idx:stop] = [value]
            del column[:-500]
        if minute == times[-1]:
            self.last_candle_time_ms = minute
            self.cvd_1m = flow
            self.cvd_notional_usd_1m = notional
            self.taker_buy_ratio_1m = buy / c.volume if c.volume else 0.5
            if not self.mark_price:
                self.mark_price = c.close
            if not self.index_price:
                self.index_price = c.close

    def update_from_candle(self, c: Candle1m):
        self._merge_flow(c)
        self._update_1h_bar_from_1m(c)

    def record_final_minute(self, open_ms: int, close_ms: int, close: float, high: float,
                            low: float, volume: float, received_ms: int) -> None:
        if (
            open_ms <= 0 or open_ms % MINUTE_MS or close_ms != open_ms + MINUTE_MS - 1
            or received_ms < close_ms or not all(isfinite(v) for v in (close, high, low, volume))
            or not (0 < low <= close <= high) or volume < 0
        ):
            return
        self.recent_final_minutes.setdefault(open_ms, (close, high, low, volume, received_ms))
        if len(self.recent_final_minutes) > 500:
            self.recent_final_minutes.pop(min(self.recent_final_minutes))

    def _merge_closed_hours(self, hours: List[Dict[str, Any]]) -> None:
        existing = {bar["open_time_ms"]: bar for bar in self.recent_1h_bars}
        for bar in hours:
            # Never change an hour that may already have been used in a decision.
            existing.setdefault(bar["open_time_ms"], bar)
            self._final_1m_by_hour.pop(bar["open_time_ms"], None)
        self.recent_1h_bars = [existing[key] for key in sorted(existing)[-60:]]

    def add_authoritative_1h(self, rows: list, *, requested_ms: int) -> int:
        """Fill gaps only with official bars known closed before the request."""
        accepted: Dict[int, Dict[str, Any]] = {}
        for row in rows:
            try:
                start = int(row[0])
                if (
                    start <= 0 or start % HOUR_MS or int(row[6]) != start + HOUR_MS - 1
                    or start + HOUR_MS > requested_ms
                ):
                    continue
                op, high, low, close, volume = (float(v) for v in row[1:6])
                if not (
                    all(isfinite(v) for v in (op, high, low, close, volume))
                    and 0 < low <= min(op, close) <= max(op, close) <= high and volume >= 0
                ):
                    continue
                accepted[start] = dict(open_time_ms=start, close_time_ms=start + HOUR_MS,
                                       open=op, high=high, low=low, close=close, volume=volume,
                                       source="BINANCE_REST_1H")
            except (IndexError, KeyError, TypeError, ValueError, OverflowError):
                continue
        self._merge_closed_hours(list(accepted.values()))
        return len(accepted)

    def _update_1h_bar_from_1m(self, c: Candle1m) -> None:
        """Publish a UTC 1h rollup only when all sixty unique final minutes exist."""
        if c.market_type != "FUTURES" or c.open_time_ms <= 0 or c.open_time_ms % MINUTE_MS:
            return
        if c.is_closed and c.event_time_ms >= c.close_time_ms:
            self.record_final_minute(c.open_time_ms, c.close_time_ms, c.close, c.high,
                                     c.low, c.volume, c.received_at_ms)
        hour = c.open_time_ms - c.open_time_ms % HOUR_MS
        self._newest_hour_observed = max(self._newest_hour_observed, hour)
        retention_edge = self._newest_hour_observed - HOUR_MS
        for old_hour in tuple(self._final_1m_by_hour):
            if old_hour < retention_edge:
                self._final_1m_by_hour.pop(old_hour)
        if (
            hour < retention_edge or not c.is_closed or c.close_time_ms != c.open_time_ms + MINUTE_MS - 1
            or c.event_time_ms < c.close_time_ms or c.received_at_ms < c.close_time_ms
            or not all(isfinite(v) for v in (c.open, c.high, c.low, c.close, c.volume))
            or not (0 < c.low <= min(c.open, c.close) <= max(c.open, c.close) <= c.high)
            or c.volume < 0 or any(bar["open_time_ms"] == hour for bar in self.recent_1h_bars)
        ):
            return
        minutes = self._final_1m_by_hour.setdefault(hour, {})
        minutes.setdefault(c.open_time_ms, c)
        if len(minutes) != 60:
            return
        bars = [minutes[hour + i * MINUTE_MS] for i in range(60)]
        self._merge_closed_hours([dict(
            open_time_ms=hour, close_time_ms=hour + HOUR_MS,
            open=bars[0].open, high=max(b.high for b in bars), low=min(b.low for b in bars),
            close=bars[-1].close, volume=sum(b.volume for b in bars), source="FINAL_1M_ROLLUP",
        )])

    def update_from_spot_candle(self, c: Candle1m):
        self._merge_flow(c)

    def record_liquidation(self, notional_usd: float, timestamp_ms: Optional[int] = None):
        ts = timestamp_ms or now_utc_ms()
        self.liquidation_events.append((ts, notional_usd))
        self.recent_liquidation_notionals.append(notional_usd)
        if len(self.recent_liquidation_notionals) > 100:
            self.recent_liquidation_notionals.pop(0)

    def get_liquidation_notional_60s(self, now_ms: Optional[int] = None) -> float:
        now_ms = now_ms or now_utc_ms()
        cutoff = now_ms - 60_000
        self.liquidation_events = [(t, amt) for t, amt in self.liquidation_events if t >= cutoff]
        self.liquidation_notional_60s = sum(amt for _, amt in self.liquidation_events)
        return self.liquidation_notional_60s

    def compute_basis_bps(self) -> float:
        if self.index_price > 0:
            return ((self.mark_price - self.index_price) / self.index_price) * 10000.0
        return 0.0

    def compute_funding_zscore(self) -> float:
        if len(self.recent_funding_rates) < 10:
            return 0.0
        mean = sum(self.recent_funding_rates) / len(self.recent_funding_rates)
        variance = sum((x - mean) ** 2 for x in self.recent_funding_rates) / len(self.recent_funding_rates)
        std = variance ** 0.5
        if std > 1e-9:
            return (self.funding_rate - mean) / std
        return 0.0

    def compute_cvd_zscore(self) -> float:
        if len(self.recent_cvd_notionals) < 10:
            return 0.0
        mean = sum(self.recent_cvd_notionals) / len(self.recent_cvd_notionals)
        variance = sum((x - mean) ** 2 for x in self.recent_cvd_notionals) / len(self.recent_cvd_notionals)
        std = variance ** 0.5
        if std > 1e-9:
            return (self.cvd_notional_usd_1m - mean) / std
        return 0.0

    def compute_spot_cvd_zscore(self) -> float:
        if len(self.recent_spot_cvds) < 10:
            return 0.0
        mean = sum(self.recent_spot_cvds) / len(self.recent_spot_cvds)
        variance = sum((x - mean) ** 2 for x in self.recent_spot_cvds) / len(self.recent_spot_cvds)
        std = variance ** 0.5
        if std > 1e-9:
            return (self.spot_cvd_notional_usd_1m - mean) / std
        return 0.0

    def is_spot_telemetry_stale(self, now_ms: Optional[int] = None) -> bool:
        """Returns True if spot candle stream is stale (> 120s without update or uninitialized)."""
        now = now_ms or now_utc_ms()
        if self.last_spot_candle_time_ms <= 0:
            return True
        return not 0 <= now - self.last_spot_candle_time_ms <= 120_000

    def compute_spot_perp_divergence_z(self, now_ms: Optional[int] = None) -> float:
        """Computes Spot CVD z-score minus Perp CVD z-score.

        Positive (> +1.0) = Spot whale accumulation / absorbing perp shorts.
        Negative (< -1.0) = Leverage-driven perp pump unsupported by spot (retail trap).
        Fail-safe (Amendment 4): If spot candle is > 120s stale, defaults to 0.0 neutral.
        """
        now = now_ms or now_utc_ms()
        if self.is_spot_telemetry_stale(now):
            return 0.0
        if len(self.recent_spot_cvds) < 10 or len(self.recent_cvd_notionals) < 10:
            return 0.0
        return self.compute_spot_cvd_zscore() - self.compute_cvd_zscore()

    def compute_spot_perp_divergence_5m_z(self, now_ms: Optional[int] = None) -> float:
        """Computes fast 5-minute Spot CVD z-score minus 5-minute Perp CVD z-score.

        Used for shadow telemetry fast-impulse tracking (Amendment 3).
        Fail-safe (Amendment 4): If spot candle is > 120s stale, defaults to 0.0 neutral.
        """
        now = now_ms or now_utc_ms()
        if self.last_spot_candle_time_ms > 0 and (now - self.last_spot_candle_time_ms) > 120_000:
            return 0.0
        if len(self.recent_spot_cvds) < 15 or len(self.recent_cvd_notionals) < 15:
            return 0.0
        spot_5m = [sum(self.recent_spot_cvds[i-5:i]) for i in range(5, len(self.recent_spot_cvds) + 1)]
        perp_5m = [sum(self.recent_cvd_notionals[i-5:i]) for i in range(5, len(self.recent_cvd_notionals) + 1)]
        if len(spot_5m) < 5 or len(perp_5m) < 5:
            return 0.0
        mean_s = sum(spot_5m) / len(spot_5m)
        var_s = sum((x - mean_s) ** 2 for x in spot_5m) / len(spot_5m)
        std_s = var_s ** 0.5
        mean_p = sum(perp_5m) / len(perp_5m)
        var_p = sum((x - mean_p) ** 2 for x in perp_5m) / len(perp_5m)
        std_p = var_p ** 0.5
        z_s = (spot_5m[-1] - mean_s) / (std_s + 1e-9) if std_s > 1e-9 else 0.0
        z_p = (perp_5m[-1] - mean_p) / (std_p + 1e-9) if std_p > 1e-9 else 0.0
        return float(z_s - z_p)

    def compute_liquidation_intensity(self) -> float:
        if self.liquidation_notional_60s <= 0.0:
            return 1.0
        if not self.recent_liquidation_notionals:
            return max(1.0, self.liquidation_notional_60s / 100_000.0)
        sorted_liq = sorted(self.recent_liquidation_notionals)
        median = sorted_liq[len(sorted_liq) // 2]
        # Compare 60s cumulative liquidation notional against a 60s cascade baseline
        # (max of $100k or 5x single-order median) rather than raw single-order median
        baseline_60s = max(100_000.0, median * 5.0)
        return max(1.0, self.liquidation_notional_60s / baseline_60s)

    def get_state(self, quarantine_state: str = "NORMAL") -> Optional[DerivativesState]:
        if self.mark_price == 0.0:
            return None
        now_ms = now_utc_ms()
        from core.regime import classify_regime

        liq_60s = self.get_liquidation_notional_60s(now_ms)
        funding_z = self.compute_funding_zscore()
        cvd_z = self.compute_cvd_zscore()
        spot_z = self.compute_spot_cvd_zscore()
        spot_perp_div = self.compute_spot_perp_divergence_z(now_ms)
        spot_perp_div_5m = self.compute_spot_perp_divergence_5m_z(now_ms)
        liq_intensity = self.compute_liquidation_intensity()
        
        oi_usd = self.open_interest * self.mark_price
        liq_oi_impact = (liq_60s / oi_usd) if oi_usd > 0 else 0.0

        dist_funding_mins = max(0, (self.next_funding_time_ms - now_ms) // 60000) if self.next_funding_time_ms > now_ms else 0
        annualized = self.funding_rate * (24.0 / max(1, self.funding_interval_hours)) * 365.0 * 100.0

        # Percentile
        if self.recent_funding_rates:
            less_count = sum(1 for r in self.recent_funding_rates if r < self.funding_rate)
            pct = (less_count / len(self.recent_funding_rates)) * 100.0
        else:
            pct = 50.0

        is_spot_stale = self.is_spot_telemetry_stale(now_ms)
        effective_quarantine = "DEGRADED_SPOT_STALE" if (is_spot_stale and quarantine_state == "NORMAL") else quarantine_state

        regime_state = classify_regime(
            symbol=self.symbol,
            recent_closes=self.recent_closes,
            recent_highs=self.recent_highs,
            recent_lows=self.recent_lows,
            recent_volumes=self.recent_volumes,
            funding_zscore=funding_z,
            liquidation_intensity=liq_intensity,
            cvd_notional_zscore=cvd_z,
            feed_quarantine=(effective_quarantine != "NORMAL"),
            feed_latency_ms=0,
            timestamp_ms=now_ms,
        )

        return DerivativesState(
            symbol=self.symbol,
            mark_price=self.mark_price,
            index_price=self.index_price,
            basis_bps=self.compute_basis_bps(),
            open_interest=self.open_interest,
            open_interest_delta=self.open_interest_delta,
            oi_change_pct_1h=self.compute_oi_change_pct_1h(),
            funding_rate=self.funding_rate,
            funding_interval_hours=self.funding_interval_hours,
            annualized_funding=annualized,
            funding_zscore_7d=funding_z,
            funding_percentile=pct,
            distance_to_next_funding_mins=dist_funding_mins,
            predicted_funding=self.funding_rate,
            cvd_1m=self.cvd_1m,
            cvd_notional_usd_1m=self.cvd_notional_usd_1m,
            cvd_notional_usd_zscore=cvd_z,
            spot_cvd_1m=self.spot_cvd_1m,
            spot_cvd_zscore=spot_z,
            spot_perp_divergence_z=spot_perp_div,
            spot_perp_divergence_5m_z=spot_perp_div_5m,
            taker_buy_ratio_1m=self.taker_buy_ratio_1m,
            liquidation_notional_60s=self.liquidation_notional_60s,
            liquidation_intensity=liq_intensity,
            liquidation_oi_impact=liq_oi_impact,
            regime=regime_state.primary_regime.value,
            quarantine_state=effective_quarantine,
            state_time_ms=self.last_candle_time_ms or now_ms,
            created_at_iso=ms_to_iso(now_ms)
        )

class DerivativesEngine:
    def __init__(self):
        self.trackers: Dict[str, SymbolDerivativesTracker] = {}
        for sym in settings.SYMBOLS_FUTURES:
            upper = sym.upper()
            self.trackers[upper] = SymbolDerivativesTracker(upper)
        self._http_client = None
        self._http_client_loop = None

    def _get_http_client(self, timeout: float = 8.0) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if (
            self._http_client is None
            or self._http_client.is_closed
            or self._http_client_loop is not loop
        ):
            self._http_client = httpx.AsyncClient(
                timeout=timeout,
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            )
            self._http_client_loop = loop
        return self._http_client

    async def aclose(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
        self._http_client = None
        self._http_client_loop = None

    async def fetch_open_interest(self, symbol: str) -> float:
        """Polls Binance Futures REST for current Open Interest."""
        try:
            url = f"{settings.BINANCE_FUTURES_REST}/fapi/v1/openInterest?symbol={symbol}"
            client = self._get_http_client(timeout=5.0)
            resp = await client.get(url, timeout=5.0)
            if resp.status_code == 200:
                data = resp.json()
                return float(data.get("openInterest", 0.0))
        except Exception as e:
            logger.warning(f"Failed to fetch OI for {symbol}: {e}")
        return 0.0

    async def fetch_premium_index(self, symbol: str) -> dict:
        """Polls Binance Futures REST for Mark Price, Index Price, and Funding Rate."""
        try:
            url = f"{settings.BINANCE_FUTURES_REST}/fapi/v1/premiumIndex?symbol={symbol}"
            client = self._get_http_client(timeout=5.0)
            resp = await client.get(url, timeout=5.0)
            received_ms = now_utc_ms()
            if resp.status_code == 200:
                data = resp.json()
                upper = symbol.upper()
                if "time" in data:
                    try:
                        event_ms = int(data["time"])
                        mark = float(data.get("markPrice", 0.0))
                        index = float(data.get("indexPrice", 0.0))
                        funding = float(data.get("lastFundingRate", 0.0))
                        next_funding = int(data.get("nextFundingTime", 0))
                    except (ValueError, TypeError, OverflowError):
                        return data
                    self._record_mark_price_observation(
                        upper, event_ms, mark, index, funding, next_funding, received_ms=received_ms
                    )
                return data
        except Exception as e:
            logger.warning(f"Failed to fetch premiumIndex for {symbol}: {e}")
        return {}

    @staticmethod
    def _seed_finals(tracker: SymbolDerivativesTracker, market: str, rows: list,
                     requested_ms: int, received_ms: int) -> None:
        """Merge only closed REST history without appending duplicates from concurrent WS."""
        for row in rows:
            try:
                start, end = int(row[0]), int(row[6])
                if (start <= 0 or start % MINUTE_MS or end != start + MINUTE_MS - 1
                        or end >= requested_ms or received_ms < requested_ms):
                    continue
                op, high, low, close, volume = map(float, row[1:6])
                buy = float(row[9])
                if (not all(isfinite(v) for v in (op, high, low, close, volume, buy))
                        or not 0 < low <= min(op, close) <= max(op, close) <= high
                        or not 0 <= buy <= volume):
                    continue
                candle = Candle1m(
                    symbol=tracker.symbol, market_type=market, open_time_ms=start,
                    close_time_ms=end, open=op, high=high, low=low, close=close,
                    volume=volume, quote_volume=float(row[7]), trades_count=int(row[8]),
                    taker_buy_base_volume=buy, taker_buy_quote_volume=float(row[10]),
                    event_time_ms=end, received_at_ms=received_ms, is_closed=True,
                )
            except (IndexError, KeyError, TypeError, ValueError, OverflowError):
                continue
            if market == "SPOT":
                tracker.update_from_spot_candle(candle)
            elif start not in tracker.recent_final_minutes:
                tracker.update_from_candle(candle)

    async def warmup_historical_candles(self, symbol: str):
        """Fetches last 300 1m candles from Binance REST to warm up 15m aggregated EMA, ADX, and pullbacks."""
        try:
            url = f"{settings.BINANCE_FUTURES_REST}/fapi/v1/klines?symbol={symbol}&interval=1m&limit=300"
            client = self._get_http_client(timeout=8.0)
            requested_ms = now_utc_ms()
            resp = await client.get(url, timeout=8.0)
            received_ms = now_utc_ms()
            if resp.status_code == 200:
                bars = resp.json()
                tracker = self.trackers.get(symbol.upper())
                if tracker and bars:
                    self._seed_finals(tracker, "FUTURES", bars, requested_ms, received_ms)
                    # Seed recent closed derivatives snapshots from SQLite (read-only) for ML basis/funding parity
                    try:
                        deriv_rows = sqlite_store.get_latest_derivatives_state(symbol.upper(), limit=320)
                        for dr in deriv_rows:
                            tracker.recent_deriv_times.append(int(dr["state_time_ms"]))
                            tracker.recent_deriv_basis_bps.append(float(dr.get("basis_bps", 0.0)))
                            tracker.recent_deriv_funding_rates.append(float(dr.get("funding_rate", 0.0)))
                        if len(tracker.recent_deriv_times) > 500:
                            tracker.recent_deriv_times = tracker.recent_deriv_times[-500:]
                            tracker.recent_deriv_basis_bps = tracker.recent_deriv_basis_bps[-500:]
                            tracker.recent_deriv_funding_rates = tracker.recent_deriv_funding_rates[-500:]
                    except Exception:
                        pass
                    logger.info(f"Warmed up {len(bars)} 1m historical candles (incl. CVD & UTC timestamps) for {symbol}")

            # Warm up only authoritative final hours. Never publish a provisional REST hour.
            try:
                await self.refresh_authoritative_closed_hours(symbol)
            except Exception as exc:
                logger.warning("Failed to warm up 1h historical candles for %s: %s", symbol, exc)

            # Spot 1m klines warmup for Spot CVD baseline
            spot_url = f"{settings.BINANCE_SPOT_REST}/api/v3/klines?symbol={symbol}&interval=1m&limit=60"
            requested_ms = now_utc_ms()
            s_resp = await client.get(spot_url, timeout=8.0)
            received_ms = now_utc_ms()
            if s_resp.status_code == 200:
                s_bars = s_resp.json()
                tracker = self.trackers.get(symbol.upper())
                if tracker and s_bars:
                    self._seed_finals(tracker, "SPOT", s_bars, requested_ms, received_ms)
                    logger.info(f"Warmed up {len(s_bars)} 1m Spot candles for {symbol} (Spot-Perp CVD baseline)")
        except Exception as e:
            logger.warning(f"Failed to warmup historical candles for {symbol}: {e}")

    async def poll_stale_mark_prices(self, stale_after_ms: int = 3_500) -> int:
        """Fallback REST mark-price poll for symbols whose WS @markPrice channel is silent (FM-4)."""
        polled = 0
        now = now_utc_ms()
        for symbol, tracker in list(self.trackers.items()):
            received = getattr(tracker, "mark_received_ms", 0)
            if received <= 0 or (now - received) > stale_after_ms:
                await self.fetch_premium_index(symbol)
                polled += 1
        return polled

    async def run_oi_poller(self):
        """Polls Open Interest (30s) and falls back to REST mark-price polling (3s) when WS @markPrice is silent."""
        # Initial immediate fetch and warmup on startup
        for symbol, tracker in self.trackers.items():
            await self.warmup_historical_candles(symbol)
            await self.fetch_premium_index(symbol)
            oi = await self.fetch_open_interest(symbol)
            if oi > 0:
                tracker.update_open_interest(oi, now_utc_ms())

        tick = 0
        while True:
            await asyncio.sleep(3)
            tick += 1
            if tick % 10 == 0:
                for symbol, tracker in self.trackers.items():
                    await self.fetch_premium_index(symbol)
                    oi = await self.fetch_open_interest(symbol)
                    if oi > 0:
                        tracker.update_open_interest(oi, now_utc_ms())
            else:
                # At a 3s cadence a 3.5s threshold leaves every other poll outside the 5s gate.
                await self.poll_stale_mark_prices(stale_after_ms=2_500)

    async def refresh_authoritative_closed_hours(self, symbol: str) -> int:
        tracker = self.trackers.get(symbol.upper())
        if tracker is None:
            return 0
        requested_ms = now_utc_ms()
        response = await self._get_http_client(timeout=8.0).get(
            f"{settings.BINANCE_FUTURES_REST}/fapi/v1/klines",
            params={"symbol": symbol.upper(), "interval": "1h", "limit": 48},
            timeout=8.0,
        )
        if response.status_code != 200:
            return 0
        rows = response.json()
        return tracker.add_authoritative_1h(rows, requested_ms=requested_ms) if isinstance(rows, list) else 0

    def handle_late_candle_final(self, candle: Candle1m) -> None:
        """Repair rolling history and hourly bins without revisiting earlier decisions."""
        tracker = self.trackers.get(candle.symbol.upper())
        if tracker and candle.is_closed:
            if candle.market_type == "SPOT":
                tracker.update_from_spot_candle(candle)
            else:
                tracker.update_from_candle(candle)

    def _record_mark_price_observation(
        self,
        symbol: str,
        event_ms: int,
        mark: float,
        index: float,
        funding: float,
        next_funding: int,
        *,
        received_ms: int,
    ) -> bool:
        tracker = self.trackers.get(symbol.upper())
        if tracker is None:
            return False
        if (not all(isfinite(x) for x in (mark, index, funding))
                or mark <= 0 or index <= 0 or next_funding <= 0
                or event_ms <= tracker.mark_event_ms or received_ms - event_ms > 5_000
                or event_ms - received_ms > 1_000):
            return False
        tracker.update_mark_price(mark, index, funding, next_funding)
        tracker.mark_event_ms = event_ms
        tracker.mark_received_ms = received_ms
        return True

    def handle_mark_price_message(self, symbol: str, payload: dict, *, received_ms: int) -> bool:
        try:
            event_ms = int(payload["E"])
            mark = float(payload["p"])
            index = float(payload["i"])
            funding = float(payload["r"])
            next_funding = int(payload["T"])
        except (KeyError, ValueError, TypeError, OverflowError):
            return False
        return self._record_mark_price_observation(
            symbol, event_ms, mark, index, funding, next_funding, received_ms=received_ms
        )

    def handle_candle_update(self, candle: Candle1m, quarantine_state: str = "NORMAL"):
        upper = candle.symbol.upper()
        if upper in self.trackers:
            tracker = self.trackers[upper]
            tracker.update_from_candle(candle)
            # Write snapshot to SQLite on closed candle
            if candle.is_closed:
                state = tracker.get_state(quarantine_state)
                if state:
                    sqlite_store.upsert_derivatives_state(state)
                    if not tracker.recent_deriv_times or tracker.recent_deriv_times[-1] != state.state_time_ms:
                        tracker.recent_deriv_times.append(state.state_time_ms)
                        tracker.recent_deriv_basis_bps.append(state.basis_bps)
                        tracker.recent_deriv_funding_rates.append(state.funding_rate)
                        if len(tracker.recent_deriv_times) > 500:
                            tracker.recent_deriv_times.pop(0)
                            tracker.recent_deriv_basis_bps.pop(0)
                            tracker.recent_deriv_funding_rates.pop(0)

    def handle_spot_candle_update(self, candle: Candle1m):
        upper = candle.symbol.upper()
        if upper in self.trackers:
            self.trackers[upper].update_from_spot_candle(candle)

derivatives_engine = DerivativesEngine()
