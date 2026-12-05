from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from api.server import app
from execution.factory import paper_broker
from reconciliation.engine import ReconciliationEngine


@pytest.mark.asyncio
async def test_failed_reconciliation_keeps_last_success_clock_and_reports_unknown():
    engine = ReconciliationEngine()
    assert engine.get_summary()["status"] == "UNVERIFIED"
    with patch("storage.sqlite_store.sqlite_store.get_paper_positions", return_value=[]):
        assert await engine.reconcile_once(external_positions=[]) == []
    before = engine.last_reconciled_ms
    assert before
    assert engine.get_summary()["status"] == "HEALTHY"
    with patch("storage.sqlite_store.sqlite_store.get_paper_positions", side_effect=ValueError("fixture")):
        assert await engine.reconcile_once(external_positions=[]) == []
    assert engine.last_reconciled_ms == before
    summary = engine.get_summary()
    assert summary["status"] == "UNVERIFIED"
    assert summary["evidence_scope"] == "UNVERIFIED"
    assert summary["last_attempt_status"] == "FAILED"


@pytest.mark.asyncio
async def test_empty_paper_comparison_is_not_external_evidence():
    engine = ReconciliationEngine()
    with patch("storage.sqlite_store.sqlite_store.get_paper_positions", return_value=[]) as sqlite:
        with patch.object(paper_broker, "get_positions", return_value=[]) as broker:
            assert await engine.reconcile_once() == []
    sqlite.assert_called_once_with(status="OPEN", execution_mode="LIVE_PAPER", exclude_test=True)
    broker.assert_awaited_once_with(execution_mode="LIVE_PAPER")
    assert engine.get_summary()["evidence_scope"] == "INTERNAL_PAPER_COMPARISON_ONLY"


def test_latest_comparison_separates_resolved_discrepancies_from_history():
    engine = ReconciliationEngine()
    engine.reconcile_positions([{"symbol": "BTCUSDT", "status": "OPEN", "notional_usdt": 3}], [])
    assert engine.get_summary()["status"] == "CRITICAL"
    engine.reconcile_positions([], [])
    summary = engine.get_summary()
    assert summary["status"] == "HEALTHY"
    assert summary["critical_discrepancies"] == 0
    assert len(summary["recent_discrepancies"]) == 1


def test_operator_trigger_cannot_report_completed_if_snapshot_failed(monkeypatch):
    engine = ReconciliationEngine()
    monkeypatch.setenv("CRYPTO_ADMIN_TOKEN", "fixture-admin")
    with patch("reconciliation.engine.reconciliation_engine", engine):
        with patch("storage.sqlite_store.sqlite_store.get_paper_positions", side_effect=ValueError("fixture")):
            response = TestClient(app).post(
                "/reconciliation/trigger", headers={"X-Crypto-Operator-Token": "fixture-admin"}
            )
    assert response.status_code == 503
