from unittest.mock import patch

import pytest

from core.clock import now_utc_ms
from paper.funding import FundingObservation, apply_settled_funding, parse_observation
from paper.paper_engine import PaperEngine, PaperPosition
from scripts.paper_test_fixtures import fresh_book
from storage.sqlite_store import SQLiteStore


@pytest.mark.asyncio
async def test_funding_books_on_exact_held_qty_and_is_idempotent(tmp_path):
    store = SQLiteStore(db_path=tmp_path / "paper.db")
    with patch("paper.paper_engine.sqlite_store", store):
        engine = PaperEngine()
        a = await engine.open_position("BTCUSDT", "LONG", 1000, candidate_id="new-book",
                                       orderbooks={"BTCUSDT": fresh_book("BTCUSDT", 99, 100)})
        old = PaperPosition("legacy", "BTCUSDT", "LONG", 1000, entry_price=100, opened_at_ms=1000)
        store.upsert_paper_position(old.to_dict())
        epoch = max(a["opened_at_ms"], now_utc_ms()) + 3
        obs = FundingObservation("BTCUSDT", epoch, 0.001, 110)
        first = apply_settled_funding(store, obs)
        assert set(first) == {a["position_id"]}
        assert first[a["position_id"]][0] == pytest.approx(1.10)
        assert apply_settled_funding(store, obs) == {}
        assert {r["position_id"]: r["funding_paid_usdt"] for r in store.get_paper_positions()}["legacy"] == 0


def test_missing_price_or_future_settlement_never_becomes_zero_fill():
    assert parse_observation({"symbol": "BTCUSDT", "fundingTime": 10, "fundingRate": 0.1}, "BTCUSDT", 20) is None
    assert parse_observation({"symbol": "BTCUSDT", "fundingTime": 30, "fundingRate": 0.1, "markPrice": 99}, "BTCUSDT", 20) is None
