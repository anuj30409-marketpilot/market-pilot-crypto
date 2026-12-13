"""Paper entry sizing must preserve the approved ceiling and executable lots."""
from unittest.mock import patch

import pytest

from core.clock import now_utc_iso, now_utc_ms
from core.contracts import CandidateRecord
from execution.broker_base import OrderExecutionResult, OrderStatus
from paper.dispatcher import paper_dispatcher
from paper.paper_engine import paper_engine
from paper.slippage import walk_lotted_entry
from scripts._strategy_test_fixtures import authorized_runtime_fixture
from scripts.paper_test_fixtures import fresh_book


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
@pytest.mark.parametrize("capital,expected_qty", [(251.0, 0.001), (10000.0, 0.041)])
async def test_budget_headroom_survives_dispatch(direction, capital, expected_qty):
    # 96,000 mid. Both sides have enough budget for the same number of whole lots.
    now = now_utc_ms()
    candidate = CandidateRecord(
        candidate_id=f"TEST-SIZE-{direction}-{now}", timestamp_ms=now,
        symbol="BTCUSDT", origin="QUANT", strategy_id="STRAT_QUANT_HTF_SQUEEZE_V1",
        strategy_version="1.0.0", decision="ACCEPT", direction=direction,
        decision_reason="Breakout", expected_edge_bps=35, estimated_cost_bps=13,
        expected_net_edge_bps=22, regime="HIGH_VOLATILITY", created_at_iso=now_utc_iso(),
    )
    books = {"BTCUSDT": fresh_book("BTCUSDT", 95999.0, 96001.0)}

    class WalkBroker:
        is_live_exchange = False

        def generate_client_order_id(self, *args):
            return "test-size"

        async def open_order(self, req, orderbooks):
            assert req.notional_usdt == pytest.approx(0.4 * capital)
            assert req.quantity_base == expected_qty
            fill = paper_engine._simulate_entry(
                req.symbol, direction, req.notional_usdt, orderbooks,
                requested_base=req.quantity_base, lot_step=req.base_lot_step,
            )
            assert fill and not fill.partial
            assert fill.filled_notional <= req.notional_usdt
            assert fill.filled_notional / fill.avg_price == pytest.approx(expected_qty)
            risk = expected_qty * abs(fill.avg_price - req.stop_loss_price) + fill.filled_notional * 0.0013
            assert risk <= req.risk_budget_usdt
            return OrderExecutionResult(
                exchange_order_id="test", client_order_id=req.client_order_id,
                symbol=req.symbol, side=req.side, status=OrderStatus.FILLED,
                executed_qty_base=expected_qty, avg_fill_price=fill.avg_price, fee_usdt=fill.fee_usdt,
                raw_response={"entry_price": fill.avg_price, "risk_loss_usd": risk},
            )

    with authorized_runtime_fixture(spot_at_ms=now), patch("paper.dispatcher.sqlite_store") as store, \
            patch.object(paper_engine, "get_summary", return_value={"capital_usdt": capital, "net_pnl": 0}), \
            patch.object(paper_dispatcher.risk_controller, "check_portfolio_limits", return_value=(True, "")) as gate, \
            patch("core.macro_calendar.is_macro_volatility_window", return_value=(False, None)):
        store.get_paper_positions.return_value = []
        store.acquire_symbol_reservation.return_value = (True, "")
        outcome = await paper_dispatcher.dispatch_candidate(candidate, books, broker=WalkBroker())
    assert outcome["status"] == "EXECUTED", outcome
    assert gate.call_args.kwargs["candidate_notional"] == pytest.approx(0.4 * capital)
    assert outcome["risk_loss_usd"] == outcome["position"]["risk_loss_usd"]


def test_ask_above_true_ceiling_does_not_round_up():
    receipt = walk_lotted_entry("BUY", 0.001, [(100001, 1)], 100, lot_step=0.001)
    assert receipt.filled_base == 0
