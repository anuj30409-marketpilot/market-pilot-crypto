"""Parquet Lake Writer for High-Throughput Crypto Events.

Implements Invariant INV-CRYPTO-017:
Raw high-volume data and normalized research data have separate storage responsibilities.
"""
import time
import hashlib
import os
import tempfile
from collections import OrderedDict
from math import isfinite
from threading import Lock
import shutil
import logging
from pathlib import Path
from typing import List, Tuple
from datetime import datetime, timezone, timedelta
try:
    import pyarrow as pa
    import pyarrow.parquet as pq
    HAS_PYARROW = True
except ImportError:
    pa = None
    pq = None
    HAS_PYARROW = False

from config.settings import settings
from core.contracts import AggTrade

logger = logging.getLogger(__name__)

RAW_IDENTITY_CACHE_SIZE = 32_768


def trade_identity(trade: AggTrade) -> Tuple[str, str, int]:
    return trade.market_type.upper(), trade.symbol.upper(), trade.trade_id


def valid_archive_trade(trade: AggTrade) -> bool:
    market, symbol, trade_id = trade_identity(trade)
    return (
        market in ("SPOT", "FUTURES") and 1 <= len(symbol) <= 32
        and symbol.isascii() and symbol.isalnum() and trade_id >= 0
        and 0 < trade.event_time_ms and -1_000 <= trade.received_at_ms - trade.event_time_ms
        and 0 < trade.price and isfinite(trade.price)
        and 0 < trade.quantity and isfinite(trade.quantity)
    )


class ParquetStore:
    def __init__(self, base_dir: Path = settings.PARQUET_BASE):
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._last_prune_ts = 0.0
        self._write_lock = Lock()
        self._recent_identities: OrderedDict = OrderedDict()

    def _mark_written(self, trades: List[AggTrade]) -> None:
        for trade in trades:
            self._recent_identities[trade_identity(trade)] = None
        while len(self._recent_identities) > RAW_IDENTITY_CACHE_SIZE:
            self._recent_identities.popitem(last=False)

    def write_agg_trades_batch(self, trades: List[AggTrade]) -> None:
        """Publish immutable parts; exact retry part IDs are stable across restarts."""
        if not trades:
            return
        if not HAS_PYARROW:
            raise RuntimeError("Parquet archive requires pyarrow; raw batch not published")
        if any(not valid_archive_trade(t) for t in trades):
            raise ValueError("Invalid raw trade batch; raw batch not published")

        with self._write_lock:
            # Preserve the existing retention policy without adding a new deletion schedule.
            now_ts = time.time()
            if now_ts - self._last_prune_ts > 21600:
                self.prune_older_than(days=7)
                self._last_prune_ts = now_ts

            groups = {}
            seen = set()
            for trade in trades:
                identity = trade_identity(trade)
                if identity in seen or identity in self._recent_identities:
                    continue
                seen.add(identity)
                market, symbol, _ = identity
                day_hour = datetime.fromtimestamp(trade.event_time_ms / 1000.0, tz=timezone.utc)
                key = (market, symbol, day_hour.strftime("%Y-%m-%d"), day_hour.strftime("%H"))
                groups.setdefault(key, []).append(trade)

            for (market, sym, date_str, hour_str), group in groups.items():
                out_dir = self.base_dir / "aggtrades" / f"symbol={sym}" / f"date={date_str}"
                out_dir.mkdir(parents=True, exist_ok=True)
                ordered = sorted(group, key=lambda t: t.trade_id)
                # Stable across identical retries, independent of local receipt clock and row ordering.
                digest = hashlib.sha256(",".join(str(t.trade_id) for t in ordered).encode("ascii")).hexdigest()
                final = out_dir / f"part_h{hour_str}_{market.lower()}_{digest}.parquet"
                if not final.exists():
                    self._publish_atomic(final, ordered)
                self._mark_written(group)

    @staticmethod
    def _publish_atomic(path: Path, trades: List[AggTrade]) -> None:
        fd, filename = tempfile.mkstemp(prefix=".raw-", suffix=".tmp", dir=path.parent)
        os.close(fd)
        temporary = Path(filename)
        try:
            rows = [{
                "trade_id": trade.trade_id,
                "symbol": trade.symbol.upper(),
                "market_type": trade.market_type.upper(),
                "price": trade.price,
                "quantity": trade.quantity,
                "is_buyer_maker": trade.is_buyer_maker,
                "event_time_ms": trade.event_time_ms,
                "received_at_ms": trade.received_at_ms,
            } for trade in trades]
            pq.write_table(pa.Table.from_pylist(rows), temporary, compression="zstd")
            with temporary.open("rb") as handle:
                os.fsync(handle.fileno())
            try:
                # A same-directory atomic link never overwrites an existing successful receipt.
                os.link(temporary, path)
            except FileExistsError:
                pass
        finally:
            temporary.unlink(missing_ok=True)

    def prune_older_than(self, days: int = 7) -> int:
        """Prunes raw Parquet lake partitions older than specified retention days.
        
        Guarantees that 1GB Oracle VM 2 disk is never exhausted by raw tick lakes.
        """
        pruned_count = 0
        cutoff_date = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
        agg_dir = self.base_dir / "aggtrades"
        if not agg_dir.exists():
            return 0

        for sym_dir in agg_dir.iterdir():
            if not sym_dir.is_dir():
                continue
            for date_dir in sym_dir.iterdir():
                if not date_dir.is_dir() or not date_dir.name.startswith("date="):
                    continue
                date_val = date_dir.name.replace("date=", "")
                if date_val < cutoff_date:
                    try:
                        shutil.rmtree(date_dir)
                        pruned_count += 1
                        logger.info("PRUNED raw parquet partition: %s", date_dir)
                    except Exception as exc:
                        logger.warning("Failed to prune parquet partition %s: %s", date_dir, exc)
        return pruned_count

parquet_store = ParquetStore()
