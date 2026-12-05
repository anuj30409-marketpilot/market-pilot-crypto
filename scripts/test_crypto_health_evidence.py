import sqlite3
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.server import app
from core.clock import now_utc_ms


def _observe(symbol, event, receipt, state="NORMAL"):
    return {"feed_name": "binance_futures", "symbol": symbol, "state": state,
            "last_event_time_ms": event, "last_received_time_ms": receipt}


def test_empty_feed_history_is_not_green():
    with patch("api.server._get_live_merged_feed_statuses", return_value=[]):
        body = TestClient(app).get("/health").json()
    assert body["status"] == "DEGRADED"
    assert body["active_feeds"] == []
    assert {(r["symbol"]) for r in body["missing_feeds"]} == {"BTCUSDT", "ETHUSDT"}


def test_stale_missing_or_skewed_evidence_is_not_fresh():
    now = now_utc_ms()
    rows = [_observe("BTCUSDT", now - 100_000, now),
            _observe("ETHUSDT", now + 10_000, now)]
    with patch("api.server._get_live_merged_feed_statuses", return_value=rows):
        body = TestClient(app).get("/health").json()
    assert body["status"] == "DEGRADED"
    assert [r["evidence_status"] for r in body["active_feeds"]] == ["STALE", "UNKNOWN_CLOCK"]


def test_valid_legacy_heartbeat_keeps_dashboard_contract():
    now = now_utc_ms()
    rows = [_observe("BTCUSDT", now, now), _observe("ETHUSDT", now, now)]
    with patch("api.server._get_live_merged_feed_statuses", return_value=rows):
        body = TestClient(app).get("/health").json()
    assert body["status"] == "HEALTHY"
    assert body["health_scope"] == "AGGREGATE_SYMBOL_HEARTBEAT_ONLY"
    assert not body["missing_feeds"]


def test_db_failure_is_unknown_evidence_not_health_success():
    with patch("api.server._get_live_merged_feed_statuses", side_effect=sqlite3.OperationalError("fixture")):
        body = TestClient(app).get("/health").json()
    assert body["status"] == "DEGRADED"
    assert body["heartbeat_evidence_available"] is False


def test_release_status_is_non_secret_and_validates_revision(monkeypatch):
    client = TestClient(app)
    monkeypatch.setenv("CRYPTO_RELEASE_SHA", "not-a-revision")
    monkeypatch.delenv("CRYPTO_ADMIN_TOKEN", raising=False)
    assert client.get("/release/status").json() == {
        "paper_only": True, "revision": None, "operator_auth_configured": False}
    monkeypatch.setenv("CRYPTO_RELEASE_SHA", "a" * 40)
    monkeypatch.setenv("CRYPTO_ADMIN_TOKEN", "fixture-secret")
    assert client.get("/release/status").json() == {
        "paper_only": True, "revision": "a" * 40, "operator_auth_configured": True}
