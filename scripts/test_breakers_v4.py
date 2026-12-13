"""Persistent paper breaker behavior across processes, restarts and unavailable evidence."""
from unittest.mock import patch

import pytest

from core.epochs import EPOCH_5_START_MS
from paper.dispatcher import PortfolioRiskController
from storage.sqlite_store import SQLiteStore

DAY = 86_400_000
NOW = (EPOCH_5_START_MS // 60000 + 1) * 60000 + 10 * DAY


@pytest.fixture
def ledger(tmp_path):
    store = SQLiteStore(tmp_path / "desk.db")
    store.init_paper_tables()
    return store


def test_verified_intraminute_loss_and_expiry_do_not_slide(ledger):
    ctl = PortfolioRiskController(ledger)
    ledger.record_verified_paper_equity("QUANT", NOW-DAY, 10250)
    ledger.record_verified_paper_equity("QUANT", NOW, 10240)
    ok, reason = ctl.observe_equity("QUANT", NOW+1, 10000)
    assert not ok and "DAILY_DD" in reason
    ctl.observe_equity("QUANT", NOW+5000, 9990)
    assert ledger.get_circuit_breakers()["QUANT"]["until_ms"] == NOW + 1 + DAY
    other = PortfolioRiskController(ledger)
    assert other.is_healthy(NOW+5000, "SUPERHUMAN")[0]
    assert not other.is_healthy(NOW+5000, "QUANT")[0]
    assert ctl.is_healthy(NOW+1+DAY, "QUANT")[0]
    assert other.is_healthy(NOW+1+DAY, "QUANT")[0]


def test_stronger_drawdown_escalates_once_and_never_replaces_manual_lock(ledger):
    ctl = PortfolioRiskController(ledger)
    ledger.record_verified_paper_equity("QUANT", NOW-DAY, 10000)
    ctl.observe_equity("QUANT", NOW, 9700)
    assert "TOTAL_DD" in ctl.observe_equity("QUANT", NOW+1, 9200)[1]
    ctl.observe_equity("QUANT", NOW+2, 9100)
    assert ledger.get_circuit_breakers()["QUANT"]["until_ms"] == NOW + 1 + 7*DAY
    ctl.set_circuit_breaker("QUANT", True, "operator hold", 0)
    ctl.observe_equity("QUANT", NOW+3, 9000)
    row = ledger.get_circuit_breakers()["QUANT"]
    assert row["reason"] == "operator hold" and row["until_ms"] == 0


def test_external_reset_and_concurrent_replacement(ledger):
    ctl = PortfolioRiskController(ledger)
    ctl.set_circuit_breaker("SUPERHUMAN", True, "old", NOW)
    other = PortfolioRiskController(ledger)
    old = ledger.get_circuit_breakers()
    ctl.set_circuit_breaker("OVERMIND", True, "new", NOW+DAY)
    latest = ledger.get_circuit_breakers()
    with patch.object(ledger, "get_circuit_breakers", side_effect=[old, latest]):
        assert not other.is_healthy(NOW, "OVERMIND")[0]
    assert ledger.get_circuit_breakers()["OVERMIND"]["reason"] == "new"
    ctl.set_circuit_breaker("OVERMIND", False)
    assert other.is_healthy(NOW, "SUPERHUMAN")[0]


def test_unavailable_evidence_and_write_failure_block_entries(ledger):
    ctl = PortfolioRiskController(ledger)
    with patch.object(ledger, "get_paper_equity_evidence", side_effect=OSError):
        assert ctl.observe_equity("QUANT", NOW, 10000) == (False, "RISK_REJECT_UNVERIFIED_EQUITY")
    with patch.object(ledger, "trip_drawdown_breaker", side_effect=OSError):
        assert not ctl.observe_equity("QUANT", NOW, 9000, realized_peak=10000)[0]
    assert not ctl.is_healthy(NOW, "OVERMIND")[0]


def test_partial_exit_loss_hits_day_limit_once(ledger):
    ctl = PortfolioRiskController(ledger)
    position = dict(position_id="partial", desk="QUANT", symbol="BTCUSDT", direction="LONG",
                    status="OPEN", execution_mode="LIVE_PAPER", entry_price=100,
                    notional_usdt=1000, mark_price=100, unrealised_pnl=0,
                    entry_fee_usdt=1, funding_paid_usdt=1, exited_qty_base=5,
                    exit_receipt_notional=250, exit_receipt_fees=.1, remaining_qty_base=5)
    ok, reason = ctl.check_portfolio_limits("ETHUSDT", "SHORT", 100, [position], [], 9747.9, NOW)
    assert not ok and "DAILY_DD" in reason
    assert "-252.10" in ledger.get_circuit_breakers()["QUANT"]["reason"]


def test_readiness_exit_order_and_desk_lock(ledger, monkeypatch):
    from core.readiness import capital_readiness_service as service
    monkeypatch.setattr("core.readiness.sqlite_store", ledger)
    ledger.set_circuit_breaker("OVERMIND", True, "hold")
    rows = [dict(execution_mode="LIVE_PAPER", opened_at_ms=NOW+i, closed_at_ms=NOW+offset,
                 realised_pnl=net, position_id=str(i), regime="TREND")
            for i, (offset, net) in enumerate([(3, -880), (2, 1000)])]
    quant = service.evaluate_trades(rows, "EPOCH_5", "QUANT")
    ai = service.evaluate_trades(rows, "EPOCH_5", "SUPERHUMAN")
    assert ai["metrics"]["max_drawdown_pct"] == 8
    assert any("Max Drawdown reached" in r for r in ai["unmet_conditions"])
    assert "Active or unverifiable circuit breaker" in ai["unmet_conditions"]
    assert "Active or unverifiable circuit breaker" not in quant["unmet_conditions"]


@pytest.mark.asyncio
async def test_failed_hydration_blocks_entry_but_allows_retry(ledger, monkeypatch):
    from paper.paper_engine import PaperEngine
    monkeypatch.setattr("paper.paper_engine.sqlite_store", ledger)
    with patch.object(ledger, "get_paper_positions", side_effect=OSError):
        engine = PaperEngine()
    res = await engine.open_position("BTCUSDT", "LONG", 100)
    assert res["error"] == "RISK_REJECT_LEDGER_NOT_HYDRATED"
    engine.hydrate_from_db()
    assert engine._ledger_hydrated


def test_legacy_desk_lock_cannot_be_hidden_by_inactive_alias(ledger):
    ledger.set_circuit_breaker("SUPERHUMAN", True, "hold")
    ledger.set_circuit_breaker("OVERMIND", False)
    ctl = PortfolioRiskController(ledger)
    assert not ctl.is_healthy(NOW, "OVERMIND_AI")[0]
    assert ctl.is_healthy(NOW, "QUANT")[0]
