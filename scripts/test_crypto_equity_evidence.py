import pytest

from storage.sqlite_store import SQLiteStore


def test_equity_high_water_survives_restart_and_desk_isolation(tmp_path):
    path = tmp_path / "risk.db"
    first = SQLiteStore(path)
    first.init_paper_tables()
    t = 1_796_000_000_000 // 60_000 * 60_000
    first.record_verified_paper_equity("QUANT", t, 10300)
    first.record_verified_paper_equity("OVERMIND", t, 10100)
    second = SQLiteStore(path)
    second.record_verified_paper_equity("QUANT", t + 86_400_000, 9600)
    assert second.get_paper_equity_evidence("QUANT", t + 86_400_000) == {
        "peak": 10300, "verified_24h_delta": -700,
    }
    assert second.get_paper_equity_evidence("OVERMIND", t + 86_400_000) == {
        "peak": 10100, "verified_24h_delta": None,
    }
    with pytest.raises(ValueError):
        second.record_verified_paper_equity("QUANT", t, float("nan"))
