"""Parquet Lake Writer for High-Throughput Crypto Events.

Implements Invariant INV-CRYPTO-017:
Raw high-volume data and normalized research data have separate storage responsibilities.
"""
import time
import hashlib
import fcntl
import re
import errno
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
_RAW_MIN_FREE_BYTES = 512 * 1024 * 1024
_PARTITION_INDEX_SIZE = 32
_RANGE_FILENAME = re.compile(r"part_h[0-9]{2}_(futures|spot)_([0-9]+)_([0-9]+)_[0-9a-f]{64}\.parquet")
_HASH_FILENAME = re.compile(r"part_h[0-9]{2}_(futures|spot)_[0-9a-f]{64}\.parquet")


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
    def __init__(self, base_dir: Path = settings.PARQUET_BASE, *, min_free_bytes: int = _RAW_MIN_FREE_BYTES):
        if type(min_free_bytes) is not int or min_free_bytes < 0:
            raise ValueError("Raw archive free-space reserve must be a nonnegative integer")
        self._min_free_bytes = min_free_bytes
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._last_prune_ts = 0.0
        self._write_lock = Lock()
        self._recent_identities: OrderedDict = OrderedDict()
        self._partition_index: OrderedDict = OrderedDict()

    def _mark_written(self, trades: List[AggTrade]) -> None:
        for trade in trades:
            self._recent_identities[trade_identity(trade)] = None
        while len(self._recent_identities) > RAW_IDENTITY_CACHE_SIZE:
            self._recent_identities.popitem(last=False)

    def _part_ranges(self, directory: Path, hour: str, market: str):
        """Cache only scalar range summaries; refresh on any directory change."""
        key = (directory, hour, market)
        stamp = directory.stat().st_mtime_ns
        cached = self._partition_index.get(key)
        if cached is not None and cached[0] == stamp:
            self._partition_index.move_to_end(key)
            return cached[1]
        ranges = {}
        for part in directory.glob(f"part_h{hour}_*.parquet"):
            named = _RANGE_FILENAME.fullmatch(part.name)
            if named and named.group(1) != market.lower():
                continue
            old_named = _HASH_FILENAME.fullmatch(part.name)
            if old_named and old_named.group(1) != market.lower():
                continue
            if named:
                ranges[part] = (int(named.group(2)), int(named.group(3)))
                continue
            # Legacy files may mix markets. Range metadata is only a reject filter;
            # exact market and trade identity are checked on candidate overlaps below.
            metadata = pq.ParquetFile(part).metadata
            col = metadata.schema.names.index("trade_id")
            stats = [metadata.row_group(index).column(col).statistics for index in range(metadata.num_row_groups)]
            ranges[part] = (
                (min(st.min for st in stats), max(st.max for st in stats))
                if stats and all(st is not None and st.has_min_max for st in stats) else None
            )
        self._partition_index[key] = (stamp, ranges)
        self._partition_index.move_to_end(key)
        while len(self._partition_index) > _PARTITION_INDEX_SIZE:
            self._partition_index.popitem(last=False)
        return ranges

    def _existing_ids(self, directory: Path, hour: str, market: str, group: List[AggTrade]) -> set:
        wanted = {t.trade_id for t in group}
        found = set()
        low, high = min(wanted), max(wanted)
        for part, bounds in self._part_ranges(directory, hour, market).items():
            if bounds is not None and (bounds[0] > high or bounds[1] < low):
                continue
            # Read at most one small batch at a time, never all of an active hour.
            for batch in pq.ParquetFile(part).iter_batches(columns=["trade_id", "market_type"], batch_size=2048):
                for trade_id, archived_market in zip(batch.column(0).to_pylist(), batch.column(1).to_pylist()):
                    if trade_id in wanted and archived_market == market:
                        found.add(trade_id)
                if len(found) == len(wanted):
                    return found
        return found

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
                # Serialize an exact existence check with publication across processes.
                with (out_dir / ".archive.lock").open("a+b") as lock:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                    ranges = self._part_ranges(out_dir, hour_str, market)
                    seen = self._existing_ids(out_dir, hour_str, market, group)
                    ordered = sorted((t for t in group if t.trade_id not in seen), key=lambda t: t.trade_id)
                    if ordered:
                        if shutil.disk_usage(out_dir).free < self._min_free_bytes:
                            raise OSError(errno.ENOSPC, "Crypto raw archive paused to preserve disk reserve")
                        digest = hashlib.sha256(",".join(str(t.trade_id) for t in ordered).encode("ascii")).hexdigest()
                        lo, hi = ordered[0].trade_id, ordered[-1].trade_id
                        final = out_dir / f"part_h{hour_str}_{market.lower()}_{lo}_{hi}_{digest}.parquet"
                        self._publish_atomic(final, ordered)
                        ranges[final] = (lo, hi)
                        self._partition_index[(out_dir, hour_str, market)] = (out_dir.stat().st_mtime_ns, ranges)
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
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                try:
                    os.fsync(directory_fd)
                except OSError as exc:
                    if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                        raise
            finally:
                os.close(directory_fd)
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
