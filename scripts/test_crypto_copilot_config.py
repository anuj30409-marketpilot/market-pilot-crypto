import json
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.server import app
from config.settings import settings


def test_mode_is_persisted_before_publish_and_failed_update_keeps_previous(monkeypatch, tmp_path):
    config = tmp_path / "copilot.json"
    monkeypatch.setattr("config.settings.COPILOT_CONFIG_FILE", config)
    monkeypatch.setattr(settings, "COPILOT_EXECUTION_MODE", "ADVISORY")
    monkeypatch.setenv("CRYPTO_ADMIN_TOKEN", "fixture-admin")
    client = TestClient(app)
    headers = {"X-Crypto-Operator-Token": "fixture-admin"}
    mode_route = "/paper/copilot/mode"

    response = client.post(mode_route, headers=headers, json={"mode": "ACTIVE_DEFENSE"})
    assert response.status_code == 200
    assert client.get(mode_route).json()["mode"] == "ACTIVE_DEFENSE"
    saved = config.read_bytes()
    assert json.loads(saved)["mode"] == "ACTIVE_DEFENSE"

    with patch("api.server.os.replace", side_effect=OSError("fixture: can't publish")):
        response = client.post(mode_route, headers=headers, json={"mode": "ADVISORY"})
    assert response.status_code == 503
    assert config.read_bytes() == saved
    assert client.get(mode_route).json()["mode"] == "ACTIVE_DEFENSE"
    assert list(tmp_path.iterdir()) == [config]


def test_invalid_mode_never_changes_disk(monkeypatch, tmp_path):
    config = tmp_path / "copilot.json"
    monkeypatch.setattr("config.settings.COPILOT_CONFIG_FILE", config)
    monkeypatch.setenv("CRYPTO_ADMIN_TOKEN", "fixture-admin")
    response = TestClient(app).post(
        "/paper/copilot/mode",
        headers={"X-Crypto-Operator-Token": "fixture-admin"},
        json={"mode": "UNSUPPORTED"},
    )
    assert response.status_code == 400
    assert not config.exists()
