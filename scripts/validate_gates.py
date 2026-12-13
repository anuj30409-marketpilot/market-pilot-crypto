"""Institutional 16-Gate Statistical Validation Suite (Canonical).

Consumes core.readiness.CapitalReadinessService as the single source of truth
for evaluating the 16 Research-to-Capital Promotion Gates (INV-CRYPTO-001).
"""
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from typing import Dict, List, Any
from storage.sqlite_store import sqlite_store
from core.readiness import capital_readiness_service
from core.epochs import ACTIVE_EPOCH, EPOCH_BOUNDS, normalize_horizon


class StatisticalGateValidator:
    """Evaluates candidate and trade logs against institutional maturity gates using core.readiness."""

    def __init__(self, strategy_id: str):
        self.strategy_id = strategy_id

    def run_validation(self, epoch: str = ACTIVE_EPOCH) -> Dict[str, Any]:
        epoch = normalize_horizon(epoch)
        positions = sqlite_store.get_paper_positions(
            epoch=epoch if epoch in EPOCH_BOUNDS else None,
            execution_mode="LIVE_PAPER",
            exclude_test=True,
            limit=-1,
        )
        strat_positions = [
            p for p in positions 
            if p.get("strategy_id") == self.strategy_id 
            and p.get("status") in ("CLOSED", "LIQUIDATED")
            and p.get("exit_reason") not in ("TEST_CLOSE", "TEST_DISPATCH", "ADMIN_PURGE")
        ]
        strat_positions.sort(key=lambda p: int(p.get("opened_at_ms") or 0))

        eval_result = capital_readiness_service.evaluate_trades(
            closed_trades=strat_positions,
            norm_epoch=epoch,
            desk_name=self.strategy_id,
        )

        return {
            "strategy_id": self.strategy_id,
            "total_trades": eval_result["trades_count"],
            "trades_required": eval_result["trades_required"],
            "passed_gates": f"{eval_result['gates_passed']}/{eval_result['gates_total']}",
            "ready_for_promotion": eval_result["ready_for_real_capital"],
            "unmet_conditions": eval_result["unmet_conditions"],
            "metrics": eval_result["metrics"],
            "status_badge": eval_result["status_badge"],
        }


def print_validation_report(strategy_id: str):
    validator = StatisticalGateValidator(strategy_id)
    report = validator.run_validation()
    print("=" * 65)
    print(f"16-GATE STATISTICAL MATURITY AUDIT: {strategy_id}")
    print("=" * 65)
    print(f"Total Paper Trades Evaluated: {report['total_trades']}")
    print(f"Passed Gates: {report.get('passed_gates', '0')}")
    print(f"Promotion Eligibility: {'ELIGIBLE FOR LEVEL 1 PILOT' if report.get('ready_for_promotion') else 'INELIGIBLE (ACCUMULATING EVIDENCE)'}")
    print(f"Status Badge: {report.get('status_badge', '')}")
    print("-" * 65)
    metrics = report.get("metrics", {})
    print(f"Net Expectancy: ${metrics.get('net_expectancy_usd', 0.0):.4f}")
    print(f"Profit Factor:  {metrics.get('profit_factor', 0.0):.2f}")
    print(f"Win Rate:       {metrics.get('win_rate_pct', 0.0):.1f}%")
    print(f"Max Drawdown:   {metrics.get('max_drawdown_pct', 0.0):.2f}%")
    if report.get("unmet_conditions"):
        print("-" * 65)
        print("Unmet Conditions:")
        for unmet in report["unmet_conditions"]:
            print(f"  - {unmet}")
    print("=" * 65)


def print_desk_report():
    print("=" * 65)
    print("DESK-LEVEL CAPITAL READINESS REPORT (Single Canonical Engine)")
    print("=" * 65)
    report = capital_readiness_service.get_readiness_report()
    print(f"Active Epoch: {report['active_epoch']}")
    print(f"Overall Status: {report['overall_status']} ({report['overall_mode']})")
    print("-" * 65)
    for desk in ("quant", "superhuman"):
        d_eval = report.get(desk, {})
        print(f"Desk: {desk.upper()}")
        print(f"  Badge: {d_eval.get('status_badge')}")
        print(f"  Trades: {d_eval.get('trades_count')}/{d_eval.get('trades_required')}")
        print(f"  Gates: {d_eval.get('gates_passed')}/{d_eval.get('gates_total')}")
        print(f"  Ready: {d_eval.get('ready_for_real_capital')}")
    print("=" * 65)


if __name__ == "__main__":
    print_desk_report()
    print()
    for strat in [
        "STRAT_SWING_REGIME_BREAKOUT_V1",
        "STRAT_SUPERHUMAN_MACRO_REGIME_V1",
        "STRAT_SUPERHUMAN_ORDERFLOW_IMBALANCE_V1",
    ]:
        print_validation_report(strat)
        print()
