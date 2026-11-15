"""Test-only isolation fixtures for combined pytest runs (zero production side effects)."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import Iterator

import pytest


@pytest.fixture(scope="module", autouse=True)
def _isolate_module_globals(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    """Give each test module an isolated SQLite sandbox and clean singleton state."""
    from collectors.derivatives import derivatives_engine
    from config.settings import settings
    from paper import dispatcher as dispatcher_mod
    from paper import paper_engine as engine_mod
    from paper.dispatcher import paper_dispatcher
    from paper.paper_engine import paper_engine
    from storage import sqlite_store as store_mod
    from storage.sqlite_store import sqlite_store

    orig_store_path = sqlite_store.db_path
    orig_disp_store = dispatcher_mod.sqlite_store
    orig_eng_store = engine_mod.sqlite_store
    orig_trackers = dict(derivatives_engine.trackers)
    orig_copilot_mode = settings.COPILOT_EXECUTION_MODE
    orig_recon = paper_dispatcher.risk_controller.startup_reconciliation_completed

    mod_slug = request.module.__name__.replace(".", "_")
    sandbox_dir: Path = tmp_path_factory.mktemp(f"mod_{mod_slug}")
    module_db = sandbox_dir / f"{mod_slug}.db"

    sqlite_store.db_path = module_db
    sqlite_store.is_test_mode = True
    sqlite_store._wal_configured_paths.discard(str(module_db))
    sqlite_store._init_db()
    sqlite_store.init_paper_tables()
    store_mod.sqlite_store = sqlite_store
    dispatcher_mod.sqlite_store = sqlite_store
    engine_mod.sqlite_store = sqlite_store

    from strategies.evaluator import strategy_evaluator
    strategy_evaluator._bootstrap_registry()

    paper_engine._positions.clear()
    paper_engine._open_position_ids.clear()
    paper_engine._synced_positions_len = 0
    paper_dispatcher.risk_controller.startup_reconciliation_completed = True
    for desk_key in ("QUANT", "OVERMIND", "ALL"):
        paper_dispatcher.risk_controller.set_circuit_breaker(desk_key, is_active=False)

    try:
        yield
    finally:
        paper_engine._positions.clear()
        paper_engine._open_position_ids.clear()
        paper_engine._synced_positions_len = 0
        derivatives_engine.trackers.clear()
        derivatives_engine.trackers.update(orig_trackers)
        settings.COPILOT_EXECUTION_MODE = orig_copilot_mode
        paper_dispatcher.risk_controller.startup_reconciliation_completed = orig_recon
        store_mod.sqlite_store = sqlite_store
        dispatcher_mod.sqlite_store = orig_disp_store
        engine_mod.sqlite_store = orig_eng_store
        sqlite_store.db_path = orig_store_path


@pytest.fixture(autouse=True)
def _ensure_event_loop_for_sync_tests(request: pytest.FixtureRequest) -> Iterator[None]:
    """Provide a clean MainThread event loop for sync tests on Python 3.9 after async tests."""
    test_obj = getattr(request, "function", None)
    if test_obj is not None and inspect.iscoroutinefunction(test_obj):
        yield
        return

    created_loop: asyncio.AbstractEventLoop | None = None
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed():
            raise RuntimeError("closed loop")
    except RuntimeError:
        created_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(created_loop)

    try:
        yield
    finally:
        if created_loop is not None:
            try:
                if not created_loop.is_closed():
                    created_loop.close()
            finally:
                asyncio.set_event_loop(None)
