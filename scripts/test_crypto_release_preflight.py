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


def test_economic_fingerprint_changes_when_booked_trade_is_rewritten(tmp_path):
    from deploy.rehearse_crypto_restore import paper_economic_fingerprint

    db = tmp_path / "history.db"
    with sqlite3.connect(db) as conn:
        conn.execute("""
            CREATE TABLE crypto_paper_positions (
                position_id, symbol, direction, status, execution_mode, notional_usdt,
                entry_price, exit_price, realised_pnl, entry_fee_usdt, exit_fee_usdt,
                total_fees_usdt, funding_paid_usdt, opened_at_ms, closed_at_ms
            )
        """)
        conn.execute("""
            INSERT INTO crypto_paper_positions VALUES
            ('old','BTCUSDT','LONG','CLOSED','LIVE_PAPER',100,1,1.5,49,0.5,0.5,1,0,10,11)
        """)
    original_count, original = paper_economic_fingerprint(db)
    assert original_count == 1
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE crypto_paper_positions SET realised_pnl=50")
    count, new = paper_economic_fingerprint(db)
    assert count == 1 and new != original


def test_restore_fingerprint_catches_changes_in_receipts_but_allows_empty_schema(tmp_path):
    from deploy.rehearse_crypto_restore import paper_economic_fingerprint
    from storage.sqlite_store import SQLiteStore
    from contextlib import closing

    live = SQLiteStore(tmp_path / "temporary.db")
    live.init_paper_tables()
    backup = tmp_path / "standalone.db"

    def snapshot():
        with closing(live._get_connection()) as src, closing(sqlite3.connect(backup)) as dst:
            src.backup(dst)
        return paper_economic_fingerprint(backup)

    baseline = snapshot()
    with closing(live._get_connection()) as conn, conn:
        conn.execute("DROP TABLE crypto_paper_funding_receipts")
    assert snapshot() == baseline  # legacy lacks the additive table
    # Restore the empty schema in the same isolated fixture, then add receipt evidence.
    with closing(live._get_connection()) as conn, conn:
        conn.execute("""
            CREATE TABLE crypto_paper_funding_receipts (
                position_id, funding_time_ms, symbol, qty_base, mark_price, funding_rate, charge_usdt
            )
        """)
        conn.execute("INSERT INTO crypto_paper_funding_receipts VALUES (?,?,?,?,?,?,?)",
                     ("p", 10, "BTCUSDT", 4, 100, .001, .4))
    booked = snapshot()
    assert booked != baseline
    with closing(live._get_connection()) as conn, conn:
        conn.execute("UPDATE crypto_paper_funding_receipts SET charge_usdt=.8")
    assert snapshot() != booked


def test_vm2_gate_needs_operator_boundary_as_well_as_paper_identity():
    from deploy.vm2_crypto_readiness import validate_runtime_attestation

    sha = "a" * 40
    with pytest.raises(SystemExit, match="operator boundary"):
        validate_runtime_attestation({"revision": sha, "paper_only": True}, sha)
    with pytest.raises(SystemExit, match="running revision"):
        validate_runtime_attestation({"revision": "b" * 40, "paper_only": True,
                                      "operator_auth_configured": True}, sha)
    validate_runtime_attestation({"revision": sha, "paper_only": True,
                                  "operator_auth_configured": True}, sha)
