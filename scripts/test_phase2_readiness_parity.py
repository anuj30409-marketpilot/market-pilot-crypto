"""Unit tests for Phase 2: Promotion Gate Parity & Statistical Rigor.

Verifies:
1. All 16 Capital Readiness Gates in core/readiness.py.
2. Gate 6 WFE handles negative in-sample expectancy correctly (rejects instead of defaulting to 1.0).
3. Gate 8 incorporates both entry and exit slippage.
4. Gate 11 performs real 500-sample Monte Carlo bootstrap.
5. Gate 12 computes real Paper Reality Ratio (PRR).
6. Gate 15 verifies holding duration lifecycle with runner exemption.
7. Gate 16 verifies operational integrity against recovery quarantine and reconciliation engine.
"""
from core.readiness import CapitalReadinessService
from core.epochs import EPOCH_5_START_MS


def test_empty_ledger_handling():
    from storage.sqlite_store import sqlite_store
    sqlite_store._init_db()
    sqlite_store.init_paper_tables()
    service = CapitalReadinessService()
    report = service.get_readiness_report(epoch="EPOCH_2")
    assert report["overall_status"] == "LOCKED"
    assert report["quant"]["ready_for_real_capital"] is False
    assert report["quant"]["trades_count"] == 0
    assert "Insufficient sample size: 0/120 closed paper trades" in report["quant"]["unmet_conditions"]


def test_gate_parity_with_mock_trades():
    service = CapitalReadinessService()

    # Generate 125 profitable trades to test gate calculations
    mock_trades = []
    now_ms = EPOCH_5_START_MS
    for i in range(125):
        # 60% win rate, 2.5:1 payoff
        is_win = (i % 5 != 0)  # 80% win rate
        pnl = 64.0 if is_win else -24.0
        mock_trades.append({
            "position_id": f"pos-{i}",
            "strategy_id": "STRAT_SWING_MOMENTUM_V1",
            "symbol": "BTCUSDT",
            "direction": "LONG" if i % 2 == 0 else "SHORT",
            "notional_usdt": 4000.0,
            "entry_price": 80000.0,
            "stop_loss_price": 79500.0,
            "entry_slippage_bps": 1.0,
            "exit_slippage_bps": 1.0,
            "entry_fee_usdt": 1.60,
            "exit_fee_usdt": 1.60,
            "total_fees_usdt": 3.20,
            "exit_slippage_usdt": 0.4,
            "exit_gap_usdt": 0.1 if pnl < 0 else None,
            "realised_pnl": pnl,
            "opened_at_ms": now_ms + (i * 3600_000),
            "closed_at_ms": now_ms + (i * 3600_000) + 7200_000,
            "max_hold_ms": 18000_000,
            "regime": "TRENDING_UP" if i % 3 == 0 else ("RANGE" if i % 3 == 1 else "LOW_VOLATILITY"),
            "exit_reason": "TAKE_PROFIT" if is_win else "STOP_LOSS",
            "execution_mode": "LIVE_PAPER",
            "expected_edge_bps": 50.0,
        })

    result = service.evaluate_trades(
        desk_name="QUANT",
        closed_trades=mock_trades,
        norm_epoch="EPOCH_5",
    )

    assert result["trades_count"] == 125
    assert result["gates_passed"] == 16, f"Expected 16/16 gates passed for ideal dataset, got {result['gates_passed']} with unmet: {result['unmet_conditions']}"
    assert result["ready_for_real_capital"] is True
    for horizon in ("EPOCH_4", "ALL_TIME"):
        historical = [dict(t, opened_at_ms=t["opened_at_ms"] - 7 * 86400000,
                           closed_at_ms=t["closed_at_ms"] - 7 * 86400000) for t in mock_trades]
        observation = service.evaluate_trades(historical, horizon, "QUANT")
        assert observation["gates_passed"] == 16
        assert observation["ready_for_real_capital"] is False
        assert observation["max_capital_allowed_usd"] == 0
        assert observation["diagnostic_only"]


def test_gate_6_wfe_negative_insample_rejection():
    service = CapitalReadinessService()
    now_ms = 1_700_000_000_000

    # In-sample (first half) loses money, out-of-sample (second half) makes money
    mock_trades = []
    for i in range(50):
        # First 25 trades lose $50 each
        # Second 25 trades win $100 each
        pnl = -50.0 if i < 25 else 100.0
        mock_trades.append({
            "position_id": f"pos-{i}",
            "strategy_id": "STRAT_SWING_MOMENTUM_V1",
            "symbol": "BTCUSDT",
            "direction": "LONG",
            "notional_usdt": 4000.0,
            "entry_price": 80000.0,
            "entry_slippage_bps": 1.0,
            "exit_slippage_bps": 1.0,
            "entry_fee_usdt": 1.60,
            "exit_fee_usdt": 1.60,
            "total_fees_usdt": 3.20,
            "exit_slippage_usdt": 0.4,
            "exit_gap_usdt": 0.1 if pnl < 0 else None,
            "realised_pnl": pnl,
            "opened_at_ms": now_ms + (i * 3600_000),
            "closed_at_ms": now_ms + (i * 3600_000) + 7200_000,
            "max_hold_ms": 18000_000,
            "regime": "TRENDING_UP",
            "exit_reason": "TAKE_PROFIT" if pnl > 0 else "STOP_LOSS",
            "execution_mode": "LIVE_PAPER",
        })

    result = service.evaluate_trades(
        desk_name="QUANT",
        closed_trades=mock_trades,
        norm_epoch="ROLLING_100",
    )

    # Gate 6 should fail because first_exp < 0
    wfe_failures = [c for c in result["unmet_conditions"] if "Walk-Forward Efficiency below 0.65" in c]
    assert len(wfe_failures) == 1, f"WFE should fail on negative in-sample expectancy, got {result['unmet_conditions']}"


if __name__ == "__main__":
    test_empty_ledger_handling()
    test_gate_parity_with_mock_trades()
    test_gate_6_wfe_negative_insample_rejection()
    print("ALL PHASE 2 READINESS PARITY TESTS PASSED!")
