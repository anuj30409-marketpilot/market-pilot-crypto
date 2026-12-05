from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from api.server import app
from execution import factory
from execution.paper_broker import paper_broker


OPERATOR_ROUTES = (
    "/candidates",
    "/paper/positions",
    "/paper/positions/example/close",
    "/paper/copilot/mode",
    "/reconciliation/trigger",
    "/ml/retrain",
)


@pytest.mark.parametrize("path", OPERATOR_ROUTES)
def test_mutation_requires_a_configured_operator_credential(monkeypatch, path):
    monkeypatch.delenv("CRYPTO_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("ML_RETRAIN_ADMIN_TOKEN", raising=False)
    client = TestClient(app)
    assert client.post(path, json={}).status_code == 503


@pytest.mark.parametrize("path", OPERATOR_ROUTES)
def test_incorrect_credential_never_admits_mutation(monkeypatch, path):
    monkeypatch.setenv("CRYPTO_ADMIN_TOKEN", "fixture-admin")
    monkeypatch.setenv("ML_RETRAIN_ADMIN_TOKEN", "fixture-ml")
    client = TestClient(app)
    assert client.post(path, headers={"Authorization": "Bearer fixture-wrong"}, json={}).status_code == 403


def test_dashboard_read_contract_and_authorized_paper_request(monkeypatch):
    monkeypatch.delenv("CRYPTO_ADMIN_TOKEN", raising=False)
    client = TestClient(app)
    assert client.get("/paper/copilot/mode").status_code == 200
    monkeypatch.setenv("CRYPTO_ADMIN_TOKEN", "fixture-admin")
    with patch("api.server.paper_engine.close_position", return_value={"status": "AWAITING_BOOK"}) as settle:
        response = client.post(
            "/paper/positions/example/close",
            headers={"X-Crypto-Operator-Token": "fixture-admin"},
        )
    assert response.status_code == 200
    assert response.json() == {"status": "AWAITING_BOOK"}
    settle.assert_awaited_once()


def test_ml_credential_is_separate_and_confirmation_still_required(monkeypatch):
    monkeypatch.setenv("CRYPTO_ADMIN_TOKEN", "fixture-admin")
    monkeypatch.setenv("ML_RETRAIN_ADMIN_TOKEN", "fixture-ml")
    client = TestClient(app)
    assert client.post("/ml/retrain", headers={"Authorization": "Bearer fixture-admin"}, json={}).status_code == 403
    assert client.post("/ml/retrain", headers={"X-ML-Admin-Token": "fixture-ml"}, json={}).status_code == 400
    assert client.post("/paper/positions/example/close", headers={"Authorization": "Bearer fixture-ml"}).status_code == 403


@pytest.mark.parametrize("desk", [None, "QUANT", "OVERMIND", "SUPERHUMAN"])
def test_build_remains_paper_even_with_live_flags(monkeypatch, desk):
    monkeypatch.setenv("CRYPTO_EXECUTION_MODE", "LIVE")
    monkeypatch.setenv("ALLOW_LIVE_CRYPTO_EXECUTION", "true")
    monkeypatch.setenv("CRYPTO_LIVE_VENUE", "DELTA_INDIA")
    assert factory.get_crypto_broker(desk) is paper_broker
    assert factory.get_crypto_broker(desk, force_refresh=True) is paper_broker
