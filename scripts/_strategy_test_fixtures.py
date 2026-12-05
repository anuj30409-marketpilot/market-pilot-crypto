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
            if spot_at_ms is not None:
                from collectors.derivatives import derivatives_engine
                for tracker in derivatives_engine.trackers.values():
                    stack.enter_context(patch.object(tracker, "last_spot_candle_time_ms", spot_at_ms))
            yield registry
