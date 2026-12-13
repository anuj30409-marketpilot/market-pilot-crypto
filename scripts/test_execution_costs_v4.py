"""Cost projections and additional execution stress on top of actual net P&L."""
import pytest

from core.epochs import EPOCH_5_START_MS
from core.readiness import CapitalReadinessService, _extra_execution_cost
from paper.slippage import taker_round_trip_bps
from scripts.test_htf_vol_squeeze import _make_deriv, _make_ob
from collectors.derivatives import SymbolDerivativesTracker
from strategies.htf_vol_squeeze import evaluate_htf_vol_squeeze
from strategies.superhuman_evaluator import evaluate_superhuman_macro_regime


def test_breakout_costs_shared():
    book = _make_ob(spread=8)
    d = _make_deriv()
    tracker = SymbolDerivativesTracker(d.symbol)
    for evaluator in (evaluate_htf_vol_squeeze, evaluate_superhuman_macro_regime):
        assert evaluator(d, book, tracker).estimated_cost_bps == 11
    for invalid in (-1, float("inf"), float("nan")):
        with pytest.raises(ValueError):
            taker_round_trip_bps(invalid)


@pytest.mark.parametrize("direction,executed", [("LONG", 10001), ("SHORT", 9999)])
def test_stress_charges_only_incremental_cost(direction, executed):
    row = dict(direction=direction, notional_usdt=executed, entry_slippage_bps=1,
               exit_slippage_bps=2, exit_slippage_usdt=2, exit_gap_usdt=3,
               exit_reason="STOP_LOSS")
    assert _extra_execution_cost(row) == pytest.approx(6)
    assert _extra_execution_cost(dict(row, exit_gap_usdt=-3)) == pytest.approx(3)
    assert _extra_execution_cost(dict(row, exit_gap_usdt=None)) is None
    assert _extra_execution_cost(dict(row, exit_reason="TAKE_PROFIT")) == pytest.approx(3)


def test_historical_missing_costs_never_count_as_zero():
    row = dict(execution_mode="LIVE_PAPER", opened_at_ms=EPOCH_5_START_MS,
               realised_pnl=10, total_fees_usdt=1, direction="LONG", notional_usdt=1000,
               entry_slippage_bps=1, exit_slippage_bps=None)
    result = CapitalReadinessService().evaluate_trades([row], "EPOCH_5", "QUANT")
    reasons = result["unmet_conditions"]
    for text in ("Fee stress unavailable", "Slippage stress unavailable", "Paper Reality Ratio unavailable"):
        assert any(text in reason for reason in reasons)
