import pytest
from fastapi.testclient import TestClient
from config.release_policy import is_paper_runtime, require_paper_runtime


@pytest.mark.parametrize("env", [
    {"CRYPTO_EXECUTION_MODE": "LIVE"},
    {"CRYPTO_EXECUTION_MODE": "TESTNET"},
    {"CRYPTO_EXECUTION_MODE": "PAPER", "ALLOW_LIVE_CRYPTO_EXECUTION": "1"},
    {"CRYPTO_EXECUTION_MODE": "PAPER", "ALLOW_LIVE_CRYPTO_EXECUTION": "maybe"},
])
def test_process_rejects_nonpaper_or_unverified_configuration(env):
    assert not is_paper_runtime(env)
    with pytest.raises(RuntimeError, match="not verified paper-only"):
        require_paper_runtime(env)


def test_release_endpoint_does_not_attest_bad_configuration(monkeypatch):
    from api.server import app
    monkeypatch.setenv("CRYPTO_EXECUTION_MODE", "TESTNET")
    monkeypatch.setenv("CRYPTO_RELEASE_SHA", "a" * 40)
    assert TestClient(app).get("/release/status").json()["paper_only"] is False
    assert is_paper_runtime({"CRYPTO_EXECUTION_MODE": "PAPER", "ALLOW_LIVE_CRYPTO_EXECUTION": "0"})
