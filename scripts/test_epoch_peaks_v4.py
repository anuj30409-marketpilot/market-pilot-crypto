"""Epoch peaks preserve verified ledger evidence without changing the lifetime anchor."""
import pytest

from core.epochs import EPOCH_5_START_MS as START
from deploy.rehearse_crypto_restore import paper_economic_fingerprint
from paper.paper_engine import PaperPosition
from storage.sqlite_store import SQLiteStore


DAY = 86400000


@pytest.fixture
def store(tmp_path):
    db = SQLiteStore(tmp_path / "paper.db")
    db.init_paper_tables()
    return db


def test_exact_boundary_and_intraminute_peak_survive_pruning_and_restart(store):
    for offset, value in ((-1, 11000), (0, 9100), (2, 9600), (5, 9300), (9 * DAY, 8800)):
        store.record_verified_paper_equity("QUANT", START + offset, value)
    store.record_verified_paper_equity("SUPERHUMAN", START + 2, 12000)
    other = SQLiteStore(store.db_path)
    now = START + 9 * DAY
    assert other.get_paper_equity_evidence("QUANT", now)["peak"] == 11000
    assert other.get_paper_equity_evidence("QUANT", now, START)["peak"] == 9600
    assert other.get_paper_equity_evidence("QUANT", now, START + DAY)["peak"] == 8800
    assert other.get_paper_equity_evidence("OVERMIND_AI", now, START)["peak"] == 12000
    assert other.get_paper_equity_evidence("QUANT", START - 1, START)["peak"] is None


def test_legacy_peak_archived_before_first_prune_and_restore_protected(store):
    t = (START // 60000 + 1) * 60000
    with store._get_connection() as conn:
        conn.execute("DROP TABLE crypto_paper_epoch_high_water")
        conn.execute("INSERT INTO crypto_paper_equity_high_water VALUES ('QUANT',11000,?)", (START - 1,))
        conn.execute("INSERT INTO crypto_paper_equity_marks VALUES ('QUANT',?,9700)", (t,))
    before = paper_economic_fingerprint(store.db_path, standalone=False)
    store.init_paper_tables()
    assert paper_economic_fingerprint(store.db_path, standalone=False) == before
    assert store.get_paper_equity_evidence("QUANT", t, START)["peak"] == 9700
    now = t + 9 * DAY
    store.record_verified_paper_equity("QUANT", now, 9100)
    assert store.get_paper_equity_evidence("QUANT", now, START)["peak"] == 9700
    preserved = paper_economic_fingerprint(store.db_path, standalone=False)
    with store._get_connection() as conn:
        assert not conn.execute("SELECT 1 FROM crypto_paper_equity_marks WHERE observed_bucket_ms=?", (t,)).fetchone()
        conn.execute("DELETE FROM crypto_paper_epoch_high_water")
    assert paper_economic_fingerprint(store.db_path, standalone=False) != preserved


def test_current_equity_uses_same_anchor_without_overwriting_evidence(store):
    t = (START // 60000 + 1) * 60000
    store.record_verified_paper_equity("QUANT", t, 10000)
    store.record_verified_paper_equity("QUANT", t + DAY, 9900)
    get = store.get_paper_equity_evidence
    assert get("QUANT", t + DAY + 1, START, current_equity=9700) == {"peak": 10000, "verified_24h_delta": -300}
    assert get("QUANT", t + DAY + 1, START)["verified_24h_delta"] == -100
    assert get("QUANT", t + 2 * DAY + 180000, START, current_equity=9000)["verified_24h_delta"] is None
    with pytest.raises(ValueError):
        get("QUANT", t, current_equity=float("nan"))


@pytest.mark.parametrize("status", ["OPEN", "EXIT_PENDING"])
def test_receipts_for_active_overmind_alias(store, status):
    pos = PaperPosition("p", "BTCUSDT", "LONG", 1000, entry_price=100, desk="OVERMIND_AI", status=status)
    store.upsert_paper_position(pos.to_dict())
    with store._get_connection() as conn:
        conn.executemany("INSERT INTO crypto_paper_exit_receipts VALUES ('p',?,1,1,?,?,?,'[]')",
                         [(1, 2, 194, .08), (2, 3, 300, .12)])
    row, = store.get_paper_positions(desk="SUPERHUMAN", limit=-1)
    assert row["exited_qty_base"] == row["remaining_qty_base"] == 5
    assert row["exit_receipt_notional"] == 494
    assert row["exit_receipt_fees"] == pytest.approx(.20)
    assert not store.get_paper_positions(desk="QUANT")
