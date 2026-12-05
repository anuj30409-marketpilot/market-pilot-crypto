import io
from pathlib import Path
import sqlite3
import tarfile

import pytest

from deploy import verify_crypto_release as preflight
from deploy import vm2_crypto_readiness as ready


def create_ledger(path):
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE crypto_paper_positions (status TEXT, execution_mode TEXT);
            CREATE TABLE crypto_candidate_ledger (candidate_id TEXT);
            CREATE TABLE crypto_candles_1m (symbol TEXT);
            CREATE TABLE crypto_order_recovery_ledger (state TEXT);
        """)


def test_standalone_rollback_digest_and_validation(tmp_path):
    db = tmp_path / "backup.db"
    create_ledger(db)
    sha = preflight.sha256_file(db)
    assert preflight.verify_rollback_backup(db, sha) == sha
    with pytest.raises(ValueError, match="does not match"):
        preflight.verify_rollback_backup(db, "a" * 64)
    Path(f"{db}-wal").touch()
    with pytest.raises(ValueError, match="standalone"):
        preflight.verify_rollback_backup(db, sha)


@pytest.mark.parametrize("status,mode", [("OPEN", "LIVE_PAPER"), ("EXIT_PENDING", "LIVE_PAPER"),
                                          ("UNRECOGNIZED", "LIVE_PAPER"), ("CLOSED", "LIVE_EXCHANGE")])
def test_live_or_nonterminal_position_holds_release(tmp_path, status, mode):
    db = tmp_path / "paper.db"
    create_ledger(db)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO crypto_paper_positions VALUES (?,?)", (status, mode))
    with pytest.raises(SystemExit, match="active positions"):
        ready.audit_ledger(db)


def test_pending_recovery_holds_release(tmp_path):
    db = tmp_path / "paper.db"
    create_ledger(db)
    assert ready.audit_ledger(db) == {
        "open_or_unclassified_positions": 0, "live_execution_rows": 0, "unresolved_recovery": 0,
    }
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO crypto_order_recovery_ledger VALUES ('RESOLVED_NOT_PLACED')")
    assert ready.audit_ledger(db)["unresolved_recovery"] == 0
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO crypto_order_recovery_ledger VALUES ('RESOLVED_OPEN')")
    with pytest.raises(SystemExit, match="unresolved recovery"):
        ready.audit_ledger(db)


def test_git_pin_not_branch_name(tmp_path):
    with pytest.raises(ValueError, match="40-character"):
        preflight.archive_candidate(tmp_path, "main")


@pytest.mark.parametrize("name,kind", [("../outside", tarfile.REGTYPE), ("meaningless", tarfile.SYMTYPE)])
def test_archive_must_stay_inside_release_directory(tmp_path, name, kind):
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as stage:
        item = tarfile.TarInfo(name)
        item.type = kind
        stage.addfile(item)
    with pytest.raises(ValueError, match="archive"):
        preflight.extract_pinned_archive(archive.getvalue(), tmp_path)
