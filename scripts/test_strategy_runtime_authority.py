"""Isolated admission tests; no test identifier can authorize strategy dispatch."""
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from core.contracts import CandidateRecord
from paper.dispatcher import paper_dispatcher
from storage.registry import StrategyDefinition, StrategyRegistry, StrategyStatus
from storage.sqlite_store import SQLiteStore


S1 = "STRAT_FUNDING_REVERSION_V1"
S2 = "STRAT_ORDERBOOK_MOMENTUM_V1"
S3 = "STRAT_LIQUIDATION_FADER_V1"
S4 = "STRAT_SWING_MOMENTUM_V1"
S5 = "STRAT_QUANT_HTF_SQUEEZE_V1"
SH1 = "STRAT_SUPERHUMAN_MACRO_REGIME_V1"
SH2 = "STRAT_SUPERHUMAN_CROSS_VENUE_V1"
SH3 = "STRAT_SUPERHUMAN_VOLATILITY_EXPANSION_V1"
SH4 = "STRAT_SUPERHUMAN_SWING_V1"


def strategy(strategy_id, version="1.0.0", status=StrategyStatus.PAPER_ACTIVE, approver="MANAGING_PARTNER"):
    return StrategyDefinition(
        strategy_id=strategy_id, version=version, strategy_name=strategy_id,
        hypothesis="isolated fixture", feature_version="1", parameter_version="1",
        entry_rules={}, exit_rules={}, risk_profile={}, status=status, approved_by=approver,
    )


@pytest.fixture
def registry(tmp_path):
    return StrategyRegistry(SQLiteStore(tmp_path / "authority.db"))


@pytest.mark.parametrize("sid,version,desk,route", [
    (S1, "1.0.0", "QUANT", "REJECTED"),
    (S2, "1.0.0", "QUANT", "REJECTED"),
    (S3, "1.0.0", "QUANT", "REJECTED"),
    (S4, "2.0.0", "QUANT", "DISCOVERY"),
    (S5, "1.0.0", "QUANT", "PAPER"),
    (SH1, "1.0.0", "OVERMIND", "PAPER"),
    (SH2, "1.0.0", "OVERMIND", "DISCOVERY"),
    (SH3, "1.0.0", "OVERMIND", "DISCOVERY"),
    (SH4, "2.0.0", "OVERMIND", "DISCOVERY"),
])
def test_existing_routes_are_ceiling_not_grant(registry, sid, version, desk, route):
    assert registry.runtime_route(sid, version, desk)[0] == "REJECTED"
    registry.register_strategy(strategy(sid))
    assert registry.runtime_route(sid, version, desk)[0] == route
    assert registry.runtime_route(sid, "99.0.0", desk)[0] == "REJECTED"
    assert registry.runtime_route(sid, version, "QUANT" if desk == "OVERMIND" else "OVERMIND")[0] == "REJECTED"


def test_suspend_survives_resync_and_blocks_alias(registry):
    registry.register_strategy(strategy(SH4))
    registry.register_strategy(strategy(SH4, version="2.0.0"))
    assert registry.transition_status(SH4, "1.0.0", StrategyStatus.SUSPENDED)[0]
    registry.register_strategy(strategy(SH4))
    assert registry.runtime_route(SH4, "2.0.0", "OVERMIND") == ("REJECTED", "STRATEGY_SUSPENDED")


def test_paper_status_without_operator_approval_is_denied(registry):
    registry.register_strategy(strategy(S5, approver=None))
    assert registry.runtime_route(S5, "1.0.0", "QUANT") == ("REJECTED", "STRATEGY_PAPER_APPROVAL_MISSING")


def candidate(sid=S5, direction=None, candidate_id="TEST-DISPATCH-NO-BYPASS"):
    return CandidateRecord(
        candidate_id=candidate_id, strategy_id=sid, strategy_version="1.0.0",
        timestamp_ms=1, symbol="BTCUSDT", decision="ACCEPT", direction=direction,
        decision_reason="Display narrative claims LONG, then cites SHORT",
        expected_net_edge_bps=15, created_at_iso="1970-01-01T00:00:00Z",
    )


@pytest.mark.asyncio
async def test_dispatch_blocks_forged_prefix_parked_and_missing_side(registry, monkeypatch):
    registry.register_strategy(strategy(S1))
    registry.register_strategy(strategy(S5))
    monkeypatch.setattr("paper.dispatcher.strategy_registry", registry)
    broker = AsyncMock()
    parked = await paper_dispatcher.dispatch_candidate(candidate(sid=S1, direction="LONG"), {}, broker=broker)
    assert parked["reason"].startswith("STRATEGY_PARKED")
    unknown = await paper_dispatcher.dispatch_candidate(candidate(), {}, broker=broker)
    assert unknown["reason"] == "STRATEGY_DIRECTION_UNVERIFIED"
    broker.open_order.assert_not_awaited()


def test_direction_is_typed_and_persists_in_both_writers(registry):
    assert paper_dispatcher.infer_direction(candidate()) is None
    short = candidate(direction="SHORT", candidate_id="direction-single")
    assert paper_dispatcher.infer_direction(short) == "SHORT"
    registry.store.insert_candidate(short)
    registry.store.insert_candidates_batch([candidate(direction="LONG", candidate_id="direction-batch")])
    assert registry.store.get_candidate_by_id("direction-single")["direction"] == "SHORT"
    assert registry.store.get_candidate_by_id("direction-batch")["direction"] == "LONG"
    with pytest.raises(ValidationError):
        candidate(direction="BUY")
