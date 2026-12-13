"""Exposure checks must agree before dispatch and under the entry write lock."""
import pytest

from core.clock import now_utc_ms
from paper.dispatcher import PortfolioRiskController
from paper.paper_engine import PaperEngine, PaperPosition
from paper.risk_commit import check_paper_entry, exposure_rejection
from scripts.paper_test_fixtures import fresh_book
from storage.sqlite_store import SQLiteStore


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    store = SQLiteStore(tmp_path / "exposure.db")
    store.init_paper_tables()
    monkeypatch.setattr("paper.paper_engine.sqlite_store", store)
    return store


def position(**changes):
    row = PaperPosition("holding", "BTCUSDT", "LONG", 1000, entry_price=100,
                        margin_usdt=200, mark_price=100, desk="QUANT").to_dict()
    return dict(row, **changes)


@pytest.mark.parametrize("status", ["OPEN", "EXIT_PENDING"])
@pytest.mark.parametrize("mode", ["LIVE_PAPER", "LIVE_EXCHANGE"])
def test_firm_mutex_and_cross_desk_opposite_direction(ledger, status, mode):
    ledger.upsert_paper_position(position(status=status, execution_mode=mode))
    controller = PortfolioRiskController(store=ledger)
    for symbol, direction, rejection in [
        ("BTCUSDT", "SHORT", "SYMBOL_CONCURRENCY"),
        ("ETHUSDT", "LONG", "CORRELATED_BETA"),
        ("ETHUSDT", "SHORT", None),
    ]:
        allowed, reason = controller.check_portfolio_limits(
            symbol, direction, 1000, [], [], 10000, now_utc_ms(), desk="SUPERHUMAN")
        entry = position(symbol=symbol, direction=direction, desk="OVERMIND")
        with ledger._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            error = check_paper_entry(conn, entry, 10000)
        if rejection:
            assert not allowed and rejection in reason
            assert rejection in error
        else:
            assert allowed and error is None


def test_partial_exit_reduces_hedge_but_not_reserved_margin(ledger):
    stale = position(desk="OVERMIND_AI")
    ledger.upsert_paper_position(stale)
    with ledger._get_connection() as conn:
        conn.execute("INSERT INTO crypto_paper_exit_receipts VALUES (?,?,?,?,?,?,?,?)",
                     ("holding", 1, 1, 1, 9, 900, 0.36, "[]"))
    # An old $1,000 hedge would conceal the $1,200 net short left after 90% exits.
    controller = PortfolioRiskController(store=ledger)
    allowed, reason = controller.check_portfolio_limits(
        "ETHUSDT", "SHORT", 1300, [stale], [], 1000, now_utc_ms(), desk="SUPERHUMAN")
    assert not allowed and "NET_DIRECTIONAL" in reason
    with ledger._get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        entry = position(symbol="ETHUSDT", direction="SHORT", desk="OVERMIND", notional_usdt=1300)
        assert check_paper_entry(conn, entry, 1000) == "RISK_REJECT_DIRECTIONAL_AT_COMMIT"
        # Residual $100 + new $100 fit the gross cap, but $200 collateral stays reserved.
        entry.update(notional_usdt=100, margin_usdt=20)
        assert check_paper_entry(conn, entry, 210) == "RISK_REJECT_INSUFFICIENT_PAPER_MARGIN_AT_COMMIT"
        entry["desk"] = "QUANT"
        assert check_paper_entry(conn, entry, 210) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["ALL", "QUANT"])
async def test_breaker_after_preflight_prevents_receipt_and_fill(ledger, key):
    engine = PaperEngine()
    controller = PortfolioRiskController(store=ledger)
    assert controller.check_portfolio_limits("BTCUSDT", "LONG", 500, [], [], 10000, now_utc_ms())[0]
    ledger.set_circuit_breaker(key, True, "second writer", 0)
    args = dict(symbol="BTCUSDT", direction="LONG", notional_usdt=500, candidate_id="race",
                orderbooks={"BTCUSDT": fresh_book("BTCUSDT", 99, 100)})
    result = await engine.open_position(**args)
    assert f"CIRCUIT_BREAKER_ACTIVE_{key}_AT_COMMIT" in result["error"]
    with ledger._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM crypto_paper_entry_receipts").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM crypto_paper_positions").fetchone()[0] == 0
    ledger.set_circuit_breaker(key, True, "expired", now_utc_ms() - 1)
    ledger.set_circuit_breaker("OVERMIND", True, "other desk", 0)
    assert (await engine.open_position(**args))["status"] == "OPEN"


def test_commit_uses_intervening_realized_losses_and_entry_fees(ledger):
    ledger.upsert_paper_position(position(status="LIQUIDATED", realised_pnl=-9000))
    with ledger._get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        assert check_paper_entry(conn, position(entry_fee_usdt=0.4), 10000) == "RISK_REJECT_DIRECTIONAL_AT_COMMIT"
        assert check_paper_entry(conn, position(entry_fee_usdt=0.4, desk="OVERMIND"), 10000) is None


def test_non_market_positions_do_not_consume_market_exposure():
    active = [position(execution_mode="TEST_SYNTHETIC"), position(execution_mode="BACKTEST_REPLAY")]
    assert exposure_rejection(active, "QUANT", "BTCUSDT", "LONG", 1000, 200, 10000) is None
    assert exposure_rejection([], "QUANT", "BTCUSDT", "LONG", float("nan"), 200, 10000)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["UNVERIFIED_CROSS_DESK_EXPOSURE", "CORRELATED_BETA_EXPOSURE"])
async def test_broker_snapshot_blocks_admission_before_reservation(ledger, monkeypatch, reason):
    from types import SimpleNamespace
    from core.clock import now_utc_iso
    from core.contracts import CandidateRecord
    from paper.dispatcher import PaperDispatcher
    from scripts._strategy_test_fixtures import authorized_runtime_fixture

    class Broker:
        async def get_positions(self, execution_mode):
            if reason.startswith("UNVERIFIED"):
                raise TimeoutError()
            return [SimpleNamespace(symbol="ETHUSDT", direction="LONG", qty_base=1)]

    monkeypatch.setattr("paper.dispatcher.sqlite_store", ledger)
    monkeypatch.setattr("core.macro_calendar.is_macro_volatility_window", lambda _: (False, None))
    monkeypatch.setattr(ledger, "acquire_symbol_reservation",
                        lambda **kw: pytest.fail("Unverified exposure reached reservation"))
    now = now_utc_ms()
    signal = CandidateRecord(
        candidate_id=f"v4-{reason}", timestamp_ms=now, symbol="BTCUSDT", origin="QUANT",
        strategy_id="STRAT_QUANT_HTF_SQUEEZE_V1", strategy_version="1.0.0", decision="ACCEPT",
        direction="LONG", decision_reason="Breakout", expected_edge_bps=35, estimated_cost_bps=13,
        expected_net_edge_bps=22, regime="HIGH_VOLATILITY", created_at_iso=now_utc_iso(),
    )
    with authorized_runtime_fixture(spot_at_ms=now):
        result = await PaperDispatcher().dispatch_candidate(
            signal, {"BTCUSDT": fresh_book("BTCUSDT", 95999, 96001)}, broker=Broker())
    assert result["status"] == "REJECTED" and reason in result["reason"]
