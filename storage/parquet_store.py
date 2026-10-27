"""Parquet Lake Writer for High-Throughput Crypto Events.

Implements Invariant INV-CRYPTO-017:
Raw high-volume data and normalized research data have separate storage responsibilities.
"""
import time
import shutil
import logging
from pathlib import Path
from typing import List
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

class ParquetStore:
    def __init__(self, base_dir: Path = settings.PARQUET_BASE):
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._last_prune_ts = 0.0

    def write_agg_trades_batch(self, trades: List[AggTrade]):
        """Flushes a batch of aggregated trades into partitioned Parquet part files.
        
        Zero re-reading of existing files prevents memory spikes and OOM on memory-constrained nodes.
        """
        if not HAS_PYARROW or not trades:
            return

        # Periodic retention pruning once every 6 hours
        now_ts = time.time()
        if now_ts - self._last_prune_ts > 21600:
            self.prune_older_than(days=7)
            self._last_prune_ts = now_ts

        # Group trades by symbol and date/hour
        groups = {}
        for t in trades:
            dt = datetime.fromtimestamp(t.event_time_ms / 1000.0, tz=timezone.utc)
            date_str = dt.strftime("%Y-%m-%d")
            hour_str = dt.strftime("%H")
            key = (t.symbol.upper(), date_str, hour_str)
            if key not in groups:
                groups[key] = []
            groups[key].append({
                "trade_id": t.trade_id,
                "symbol": t.symbol,
                "market_type": t.market_type,
                "price": t.price,
                "quantity": t.quantity,
                "is_buyer_maker": t.is_buyer_maker,
                "event_time_ms": t.event_time_ms,
                "received_at_ms": t.received_at_ms
            })

        for (sym, date_str, hour_str), rows in groups.items():
            out_dir = self.base_dir / "aggtrades" / f"symbol={sym}" / f"date={date_str}"
            out_dir.mkdir(parents=True, exist_ok=True)
            
            # Write independent immutable part file (Standard Big Data Lake partitioning)
            # Avoids destructive O(file_size) re-reads that spike memory on 1GB RAM instances
            first_ms = rows[0]["event_time_ms"]
            last_ms = rows[-1]["event_time_ms"]
            part_filename = f"part_h{hour_str}_{first_ms}_{last_ms}_{int(time.time()*1000)%1000000}.parquet"
            part_path = out_dir / part_filename

            table = pa.Table.from_pylist(rows)
            pq.write_table(table, part_path, compression="zstd")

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
