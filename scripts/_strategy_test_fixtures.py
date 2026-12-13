"""A real, explicitly seeded strategy registry for isolated routing fixtures."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from storage.registry import (
    LEGACY_RUNTIME_GOVERNANCE, RUNTIME_STRATEGY_POLICY, StrategyDefinition,
    StrategyRegistry, StrategyStatus,
)
from storage.sqlite_store import SQLiteStore


def seed_fresh_feeds(tracker, now_ms):
    tracker.mark_received_ms = tracker.mark_event_ms = now_ms
    tracker.mark_price = tracker.mark_price or 100.0
    close = now_ms // 60_000 * 60_000 - 1
    tracker.last_spot_candle_time_ms = tracker.last_candle_time_ms = close - 59_999
    tracker.final_observations = {k: (close, now_ms) for k in ("SPOT", "FUTURES")}


@contextmanager
def authorized_runtime_fixture(*, spot_at_ms=None):
    with TemporaryDirectory() as td:
        registry = StrategyRegistry(SQLiteStore(Path(td) / "strategy_authority.db"))
        for strategy_id, (_, version, ceiling) in RUNTIME_STRATEGY_POLICY.items():
            if ceiling == "PARKED":
                continue
            registry.register_strategy(StrategyDefinition(
                strategy_id=strategy_id, strategy_name=strategy_id,
                version=LEGACY_RUNTIME_GOVERNANCE.get(strategy_id, version),
                feature_version="1.0", parameter_version="1.0",
                hypothesis="isolation fixture", entry_rules={}, exit_rules={}, risk_profile={},
                status=StrategyStatus.PAPER_ACTIVE if ceiling == "PAPER" else StrategyStatus.PAPER_SHADOW,
                approved_by="MANAGING_PARTNER" if ceiling == "PAPER" else None,
            ))
        with ExitStack() as stack:
            stack.enter_context(patch("paper.dispatcher.strategy_registry", registry))
            from collectors.derivatives import SymbolDerivativesTracker, derivatives_engine
            from core.clock import now_utc_ms
            # Dispatch checks actual receipt time, even for synthetic historic candidates.
            fresh = {}
            for symbol in set(derivatives_engine.trackers) | {"SOLUSDT"}:
                fresh[symbol] = SymbolDerivativesTracker(symbol)
                seed_fresh_feeds(fresh[symbol], now_utc_ms())
            stack.enter_context(patch.dict(derivatives_engine.trackers, fresh))
            yield registry
