"""Rehearse forward startup and backward startup on an isolated SQLite copy."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile


STARTUP_PROBE = """
import sys
from pathlib import Path

def shield(event, args):
    if event in ('subprocess.Popen', 'os.system', 'socket.getaddrinfo', 'socket.gethostbyname',
                 'socket.gethostbyaddr', 'socket.connect', 'socket.sendto'):
        raise RuntimeError('Network and external processes disabled during restore rehearsal')

sys.addaudithook(shield)
from config.settings import settings
from storage.sqlite_store import sqlite_store
from paper.paper_engine import paper_engine
target = (Path.cwd() / 'data' / 'crypto_research.db').resolve()
assert Path(settings.DB_FILE).resolve() == target
assert Path(sqlite_store.db_path).resolve() == target
expected_pos = int(sys.argv[1])
# Engine hydration deliberately omits test closures. The economic fingerprint
# still covers every row, including omitted tests, before and after each startup.
with sqlite_store._get_connection() as conn:
    stored = conn.execute("SELECT position_id,exit_reason FROM crypto_paper_positions").fetchall()
assert len(stored) == expected_pos, 'Stored position count did not match backup'
expected_ids = {pid for pid, reason in stored if reason not in ('TEST_CLOSE', 'TEST_DISPATCH')}
assert set(paper_engine._positions) == expected_ids, 'Position hydration did not match eligible ledger IDs'
assert getattr(paper_engine, '_ledger_hydrated', True), 'Incomplete paper ledger hydration'
"""


def paper_economic_fingerprint(path, *, standalone=True):
    """Read ordered economic position history without revealing individual trades."""
    checksum = hashlib.sha256()
    # Standalone input has already been verified to have no sidecars. Scratch copies
    # may still be in WAL mode; SQLite can create shared-memory files there.
    mode = "mode=ro&immutable=1" if standalone else "mode=rw"
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?{mode}", uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Restore rehearsal failed SQLite quick_check")
        rows = conn.execute("""
            SELECT position_id, symbol, direction, status, execution_mode, notional_usdt,
                   entry_price, exit_price, realised_pnl, entry_fee_usdt, exit_fee_usdt,
                   total_fees_usdt, funding_paid_usdt, opened_at_ms, closed_at_ms
            FROM crypto_paper_positions ORDER BY position_id
        """)
        count = 0
        for row in rows:
            checksum.update(json.dumps(row, separators=(",", ":"), allow_nan=False).encode() + b"\n")
            count += 1
        # Forward or reverse startup may create empty additive tables. Empty and
        # absent are equivalent; loss or alteration of any booked receipt is not.
        ledgers = {
            "crypto_paper_equity_high_water": ("desk, high_water_usdt, observed_at_ms", "desk"),
            "crypto_paper_epoch_high_water": ("desk, epoch_start_ms, high_water_usdt, observed_at_ms",
                                               "desk, epoch_start_ms"),
            "crypto_paper_equity_marks": ("desk, observed_bucket_ms, equity_usdt", "desk, observed_bucket_ms"),
            "crypto_paper_entry_receipts": ("intent_id, fingerprint, position_id, receipt_json", "intent_id"),
            "crypto_paper_exit_intents": ("position_id, reason", "position_id"),
            "crypto_paper_stop_triggers": ("position_id, stop_trigger", "position_id"),
            "crypto_paper_exit_quotes": ("position_id, event_ms, update_id, mid_price, stop_trigger",
                                         "position_id, event_ms, update_id"),
            "crypto_paper_exit_receipts": ("position_id, event_ms, update_id, received_ms, qty, notional, fee, levels_json",
                                           "position_id, event_ms, update_id"),
            "crypto_paper_funding_receipts": ("position_id, funding_time_ms, symbol, qty_base, mark_price, funding_rate, charge_usdt",
                                              "position_id, funding_time_ms"),
        }
        for table, (columns, order) in ledgers.items():
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                continue
            for row in conn.execute(f"SELECT {columns} FROM {table} ORDER BY {order}"):
                checksum.update(json.dumps((table, *row), separators=(",", ":"), allow_nan=False).encode() + b"\n")
    return count, checksum.hexdigest()


def exercise_restore(extract, prior_archive, candidate_archive, backup, python_bin):
    """Mutate only scratch restores; fail if forward or reverse startup alters the ledger."""
    with tempfile.TemporaryDirectory(prefix="crypto-restore-") as raw:
        root = Path(raw)
        candidate, prior = root / "candidate", root / "prior"
        env = {"HOME": str(root), "PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1",
               "CRYPTO_EXECUTION_MODE": "PAPER", "ALLOW_LIVE_CRYPTO_EXECUTION": "0"}
        before = paper_economic_fingerprint(backup)
        for archive, target in ((candidate_archive, candidate), (prior_archive, prior)):
            target.mkdir()
            extract(archive, target)
            (target / "data").mkdir(exist_ok=True)
        candidate_db = candidate / "data" / "crypto_research.db"
        shutil.copyfile(backup, candidate_db)
        cmd = [str(python_bin.absolute()), "-c", STARTUP_PROBE, str(before[0])]
        subprocess.run(cmd, env=env, cwd=candidate, check=True, timeout=120)
        if paper_economic_fingerprint(candidate_db, standalone=False) != before:
            raise ValueError("Candidate startup altered historical position economics")
        prior_db = prior / "data" / "crypto_research.db"
        # A SQLite backup includes committed WAL frames; a plain copy may not.
        with closing(sqlite3.connect(f"{candidate_db.resolve().as_uri()}?mode=rw", uri=True)) as src:
            with closing(sqlite3.connect(prior_db)) as dst:
                src.backup(dst)
        subprocess.run(cmd, env=env, cwd=prior, check=True, timeout=120)
        if paper_economic_fingerprint(prior_db, standalone=False) != before:
            raise ValueError("Prior startup cannot preserve the migrated ledger")
        return {"verified_startups": ["candidate", "prior_on_migrated_copy"],
                "position_rows": before[0], "position_economic_sha256": before[1],
                "verified_evidence": ["position_economics", "entry_receipts", "exit_intents",
                                      "partial_exit_receipts", "funding_receipts", "verified_equity_marks",
                                      "epoch_equity_peaks"]}
