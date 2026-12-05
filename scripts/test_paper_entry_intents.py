import sqlite3
from unittest.mock import patch

import pytest

from paper.paper_engine import PaperEngine
from scripts.paper_test_fixtures import fresh_book
from storage.sqlite_store import SQLiteStore


@pytest.mark.asyncio
async def test_candidate_replay_survives_restart_without_fresh_book(tmp_path):
    store = SQLiteStore(db_path=tmp_path / "paper.db")
    with patch("paper.paper_engine.sqlite_store", store):
        engine = PaperEngine()
        kwargs = dict(symbol="BTCUSDT", direction="LONG", notional_usdt=1000, candidate_id="signal-1")
        first = await engine.open_position(**kwargs, orderbooks={"BTCUSDT": fresh_book("BTCUSDT", 99, 100)})
        replay = await PaperEngine().open_position(**kwargs)
        assert replay["replayed"] is True and replay["position_id"] == first["position_id"]
        conflicting = await engine.open_position(**dict(kwargs, direction="SHORT"))
        assert "error" in conflicting
        assert len(store.get_paper_positions(execution_mode="ALL")) == 1


@pytest.mark.asyncio
async def test_label_failure_rolls_back_entire_entry(tmp_path):
    store = SQLiteStore(db_path=tmp_path / "paper.db")
    with patch("paper.paper_engine.sqlite_store", store):
        engine = PaperEngine()
        with patch.object(store, "update_candidate_paper_execution", side_effect=sqlite3.OperationalError("test")):
            with pytest.raises(sqlite3.OperationalError):
                await engine.open_position("BTCUSDT", "LONG", 1000, candidate_id="rollback",
                                           orderbooks={"BTCUSDT": fresh_book("BTCUSDT", 99, 100)})
        assert store.get_paper_positions(execution_mode="ALL") == []
        assert not engine.get_positions()


@pytest.mark.asyncio
async def test_commit_guard_sees_other_desk_exposure_even_with_separate_engines(tmp_path):
    store = SQLiteStore(db_path=tmp_path / "paper.db")
    with patch("paper.paper_engine.sqlite_store", store):
        quant, superhuman = PaperEngine(), PaperEngine()
        a = await quant.open_position("BTCUSDT", "LONG", 1000, desk="QUANT",
                                      orderbooks={"BTCUSDT": fresh_book("BTCUSDT", 99, 100)})
        assert a["status"] == "OPEN"
        b = await superhuman.open_position("ETHUSDT", "LONG", 1000, desk="OVERMIND",
                                            orderbooks={"ETHUSDT": fresh_book("ETHUSDT", 49, 50)})
        assert b["error"] == "RISK_REJECT_CORRELATED_BETA_AT_COMMIT"
        assert len(store.get_paper_positions(execution_mode="ALL")) == 1
