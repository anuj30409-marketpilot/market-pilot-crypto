"""Evaluate isolated paper desks. Only the active entry cohort can qualify for review."""
from math import isfinite
from datetime import datetime, timezone
from typing import Dict, Any, List
from core.clock import now_utc_ms
from core.epochs import ACTIVE_EPOCH, EPOCH_BOUNDS, normalize_horizon, is_market_paper_trade, paper_desk
from storage.sqlite_store import sqlite_store


def _numeric(value):
    return isinstance(value, (float, int)) and isfinite(value)


def _extra_execution_cost(row):
    """Incremental cost of doubling adverse execution, never charge the base fill twice."""
    entry = row.get("entry_slippage_bps")
    notional = row.get("notional_usdt")
    exit_cost = row.get("exit_slippage_usdt")
    gap = row.get("exit_gap_usdt") if row.get("exit_reason") in ("STOP_LOSS", "RATCHET_PROFIT_LOCK") else 0
    if not all(_numeric(v) for v in (entry, notional, row.get("exit_slippage_bps"), exit_cost, gap)):
        return None
    if not 0 <= entry < 10000 or notional <= 0 or row.get("direction") not in ("LONG", "SHORT"):
        return None
    # The entry fill stores absolute bps relative to the mid and the executed quote value.
    sign = 1 if row["direction"] == "LONG" else -1
    entry_cost = notional * entry / (10000 + sign * entry)
    return entry_cost + max(0, exit_cost) + max(0, gap)


class CapitalReadinessService:
    """Evaluates readiness flags for Strong Quant and Superhuman AI desks across horizons."""

    @staticmethod
    def _closed_by_desk(epoch=None):
        desks = {"QUANT": [], "SUPERHUMAN": []}
        for p in sqlite_store.get_paper_positions(
            execution_mode="LIVE_PAPER",
            exclude_test=True,
            limit=-1,  # SQLite unlimited. Never truncate a historical cohort at 2,000 entries.
            epoch=epoch,
        ):
            desk = paper_desk(p.get("desk"))
            if desk in desks and p.get("status") in ("CLOSED", "LIQUIDATED"):
                desks[desk].append(p)
        return desks

    def evaluate_desk(self, desk_name: str, epoch: str = ACTIVE_EPOCH) -> Dict[str, Any]:
        norm_epoch = normalize_horizon(epoch)
        desks = self._closed_by_desk(norm_epoch if norm_epoch in EPOCH_BOUNDS else None)
        return self.evaluate_trades(desks[paper_desk(desk_name)], norm_epoch, desk_name)

    def evaluate_trades(self, closed_trades: List[dict], norm_epoch: str, desk_name: str) -> dict:
        """Enforce identical entry boundaries for SQL-backed and supplied trade samples."""
        norm_epoch = normalize_horizon(norm_epoch)
        start, end = EPOCH_BOUNDS.get(norm_epoch, (None, None))
        closed_trades = sorted(
            (p for p in closed_trades
             if is_market_paper_trade(p)
             and (start is None or int(p.get("opened_at_ms") or 0) >= start)
             and (end is None or int(p.get("opened_at_ms") or 0) < end)),
            key=lambda p: (int(p.get("opened_at_ms") or 0), p.get("position_id") or ""),
        )
        if norm_epoch == "ROLLING_100":
            closed_trades = closed_trades[-100:]
        total_trades = len(closed_trades)

        unmet = []
        passed_gates = 0
        total_gates = 16

        # Check 1: Sample size hurdle (120 closed paper trades)
        trades_required = 100 if norm_epoch == "ROLLING_100" else 120
        if total_trades >= trades_required:
            passed_gates += 1
        else:
            unmet.append(f"Insufficient sample size: {total_trades}/{trades_required} closed paper trades")

        net_exp = 0.0
        pf = 0.0
        max_dd_pct = 0.0
        win_rate = 0.0

        if total_trades > 0:
            pnls = [float(p.get("realised_pnl", 0.0) or 0.0) for p in closed_trades]
            net_exp = sum(pnls) / total_trades
            if net_exp > 0:
                passed_gates += 1
            else:
                unmet.append(f"Negative net expectancy: ${net_exp:.4f} / trade")

            wins = [p for p in pnls if p > 0]
            losses = [p for p in pnls if p < 0]
            gross_profit = sum(wins)
            gross_loss = abs(sum(losses))
            pf = (gross_profit / gross_loss) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)
            if pf >= 1.35:
                passed_gates += 1
            else:
                unmet.append(f"Profit Factor below 1.35: {pf:.2f}")

            # Cohort P&L is realized in exit order. Marked account drawdown
            # is enforced separately by the persisted desk and firm breakers.
            from paper.paper_engine import PAPER_CAPITAL_USDT
            from paper.dispatcher import TOTAL_DRAWDOWN_LIMIT_PCT
            running = peak = PAPER_CAPITAL_USDT
            for trade in sorted(closed_trades, key=lambda p: (
                    p.get("closed_at_ms") or 0, p.get("position_id") or "")):
                running += trade.get("realised_pnl") or 0.0
                peak = max(peak, running)
                max_dd_pct = max(max_dd_pct, 100 * (peak - running) / peak)
            if max_dd_pct < TOTAL_DRAWDOWN_LIMIT_PCT:
                passed_gates += 1
            else:
                unmet.append(f"Max Drawdown reached: {max_dd_pct:.2f}% >= {TOTAL_DRAWDOWN_LIMIT_PCT:.2f}%")

            # Regime Coverage
            regimes = set(p.get("regime", "RANGE") for p in closed_trades)
            if len(regimes) >= 3:
                passed_gates += 1
            else:
                unmet.append(f"Regime coverage limited: {len(regimes)}/3 regimes ({', '.join(regimes)})")

            # Gate 6: Walk-Forward Efficiency (Amendment 2 Chronological Forward Sequence)
            # With pnls in opened_at_ms ASC:
            # first_exp = In-sample older half
            # second_exp = Out-of-sample forward walk recent half
            half = max(1, total_trades // 2)
            first_exp = sum(pnls[:half]) / half
            second_exp = sum(pnls[half:]) / max(1, total_trades - half)
            wfe = (second_exp / first_exp) if first_exp > 0 else 0.0
            if first_exp > 0 and wfe >= 0.65 and second_exp > 0:
                passed_gates += 1
            else:
                unmet.append(f"Walk-Forward Efficiency below 0.65: {wfe:.2f}")

            # Gate 7: realised P&L already contains both fee legs and funding.
            legs = [(p.get("entry_fee_usdt"), p.get("exit_fee_usdt")) for p in closed_trades]
            if not all(_numeric(v) and v > 0 for pair in legs for v in pair):
                unmet.append("Fee stress unavailable: missing or invalid fee leg")
            elif sum(pnls) > sum(a + b for a, b in legs):
                passed_gates += 1
            else:
                unmet.append("2.0x Fee Stress Expectancy <= $0.00")

            # Gate 8: missing quotes on historical fills cannot demonstrate resilience.
            extra = [_extra_execution_cost(p) for p in closed_trades]
            if None in extra:
                unmet.append("Slippage stress unavailable: incomplete execution or stop gap evidence")
            elif sum(pnls) > sum(extra):
                passed_gates += 1
            else:
                unmet.append("2.0x Slippage Stress Expectancy <= $0.00")

            # Gate 9: Parameter & Win-Rate Stability (Trend CTA calibrated)
            win_rate = len(wins) / total_trades
            if (win_rate >= 0.40 or (win_rate >= 0.33 and pf >= 1.50)) and net_exp > 0:
                passed_gates += 1
            else:
                unmet.append(f"Win rate stability below requirement ({win_rate * 100.0:.1f}%, PF {pf:.2f})")

            # Gate 10: Tail CVaR 95%
            sorted_pnls = sorted(pnls)
            tail_n = max(1, int(0.05 * len(sorted_pnls)))
            cvar_95 = abs(sum(sorted_pnls[:tail_n]) / tail_n) if sorted_pnls[0] < 0 else 0.0
            if cvar_95 <= 100.0:
                passed_gates += 1
            else:
                unmet.append(f"Tail CVaR_95 exceeded $100: ${cvar_95:.2f}")

            # Gate 11: Bootstrap 95% Confidence Lower Bound > 0 (500 Monte Carlo iterations)
            if total_trades >= 10:
                import random
                rng = random.Random(42)
                boot_means = []
                for _ in range(500):
                    sample = rng.choices(pnls, k=total_trades)
                    boot_means.append(sum(sample) / total_trades)
                boot_means.sort()
                ci_lower = boot_means[int(0.05 * len(boot_means))]
                if ci_lower > 0:
                    passed_gates += 1
                else:
                    unmet.append(f"Bootstrap 95% confidence lower bound <= $0.00 (${ci_lower:.4f})")
            else:
                unmet.append("Bootstrap 95% lower bound: Insufficient sample size (<10 trades)")

            # Gate 12: Paper Reality Ratio (PRR >= 0.70)
            if not all(_numeric(p.get(k)) and p[k] > 0 for p in closed_trades
                       for k in ("expected_edge_bps", "notional_usdt")):
                unmet.append("Paper Reality Ratio unavailable: invalid edge or notional")
            else:
                expected_sum = sum(p["expected_edge_bps"] for p in closed_trades)
                realized_sum = sum(net * 10000 / p["notional_usdt"] for net, p in zip(pnls, closed_trades))
                prr = realized_sum / expected_sum
                if prr >= 0.70:
                    passed_gates += 1
                else:
                    unmet.append(f"Paper Reality Ratio (PRR) below 0.70: {prr:.2f}")

            # Gate 13 measures entry slippage only.
            if not all(_numeric(p.get("entry_slippage_bps")) and p["entry_slippage_bps"] >= 0
                       for p in closed_trades):
                unmet.append("Entry slippage unavailable")
            else:
                avg_slip = sum(p["entry_slippage_bps"] for p in closed_trades) / total_trades
                if avg_slip <= 5.0:
                    passed_gates += 1
                else:
                    unmet.append(f"Avg entry slippage {avg_slip:.2f} bps > 5.0 bps")

            # Gate 14: Directional Balance
            long_count = sum(1 for p in closed_trades if p.get("direction") == "LONG")
            long_ratio = long_count / total_trades
            if total_trades < 10 or (0.10 <= long_ratio <= 0.90):
                passed_gates += 1
            else:
                unmet.append(f"Directional skew outside 10%-90%: {long_ratio * 100.0:.1f}% LONG")

            # Gate 15: Holding Duration Compliance (Exempts Floating Time-Stop Runners with Hard Ceiling)
            all_durations_compliant = True
            for p in closed_trades:
                opened = p.get("opened_at_ms", 0)
                closed = p.get("closed_at_ms") or opened
                hold_ms = closed - opened
                max_hold = p.get("max_hold_ms")
                exit_reason = p.get("exit_reason") or ""
                entry_p = p.get("entry_price") or 0.0
                sl_p = p.get("stop_loss_price") or 0.0
                direction = p.get("direction") or "LONG"
                is_profit_runner = (
                    exit_reason in ("RATCHET_PROFIT_LOCK", "FLOATING_RUNNER_PROFIT_EXIT", "RUNNER_MAX_HOLD_CEILING")
                    or (direction == "LONG" and entry_p > 0 and sl_p > entry_p)
                    or (direction == "SHORT" and entry_p > 0 and 0 < sl_p < entry_p)
                )
                if max_hold:
                    abs_max_hold = min(int(max_hold * 2.5), 24 * 3600 * 1000)
                    if hold_ms > (abs_max_hold + 60000):
                        all_durations_compliant = False
                        break
                    if hold_ms > (max_hold + 60000) and not is_profit_runner:
                        all_durations_compliant = False
                        break
            if all_durations_compliant:
                passed_gates += 1
            else:
                unmet.append("Holding duration breached on non-runner trade or absolute ceiling exceeded")

            # Gate 16: Zero State Loss / Operational Integrity
            from execution.recovery import order_recovery_engine
            from reconciliation.engine import reconciliation_engine
            has_quarantined_orders = order_recovery_engine.quarantined_count > 0
            has_critical_discrepancies = reconciliation_engine.critical_discrepancies > 0
            risk_blocked = False
            if norm_epoch == ACTIVE_EPOCH:
                desk = paper_desk(desk_name)
                now = now_utc_ms()
                try:
                    # Read only. A readiness query must never release a breaker.
                    records = sqlite_store.get_circuit_breakers()
                    risk_blocked = any(
                        record["is_active"] and (record["until_ms"] <= 0 or record["until_ms"] > now)
                        for key, record in records.items()
                        if key == "ALL" or paper_desk(key) == desk or desk not in ("QUANT", "SUPERHUMAN")
                    )
                except Exception:
                    risk_blocked = True
            if risk_blocked:
                unmet.append("Active or unverifiable circuit breaker")
            elif not has_quarantined_orders and not has_critical_discrepancies:
                passed_gates += 1
            else:
                unmet.append(f"Operational integrity warning: {order_recovery_engine.quarantined_count} quarantined orders, {reconciliation_engine.critical_discrepancies} critical discrepancies")

        else:
            unmet.append("No closed trades yet recorded in paper ledger for this horizon")

        if norm_epoch != ACTIVE_EPOCH:
            ready = False
            label = "ROLLING OBSERVATION" if norm_epoch == "ROLLING_100" else "HISTORICAL OBSERVATION"
            badge_text = f"{label} ({total_trades} trades · {passed_gates}/{total_gates} gates)"
            badge_color = "blue"
        else:
            ready = total_trades >= trades_required and passed_gates == total_gates
            badge_text = "READY FOR L1 PILOT ($500)" if ready else f"NOT READY ({total_trades}/120 trades · {passed_gates}/{total_gates} gates)"
            badge_color = "green" if ready else "amber"

        return {
            "desk": desk_name,
            "epoch": norm_epoch,
            "ready_for_real_capital": ready,
            "status_badge": badge_text,
            "badge_color": badge_color,
            "trades_count": total_trades,
            "trades_required": trades_required,
            "gates_passed": passed_gates,
            "gates_total": total_gates,
            "max_capital_allowed_usd": 500.0 if ready else 0.0,
            "diagnostic_only": norm_epoch != ACTIVE_EPOCH,
            "unmet_conditions": unmet,
            "metrics": {
                "net_expectancy_usd": round(net_exp, 4),
                "profit_factor": round(pf, 2),
                "win_rate_pct": round(win_rate * 100.0, 1),
                "max_drawdown_pct": round(max_dd_pct, 2),
                "drawdown_basis": "closed_cohort_exit_order",
                "total_trades": total_trades,
            },
        }

    @staticmethod
    def _epoch_metadata(norm_epoch: str) -> Dict[str, Any]:
        start, end = EPOCH_BOUNDS.get(norm_epoch, (None, None))
        epoch_id, description = {
            "EPOCH_1": ("EPOCH_1", "Legacy trades before maker routing"),
            "EPOCH_2": ("EPOCH_2_MAKER_POST_ONLY", "Maker routing and alpha pruning"),
            "EPOCH_3": ("EPOCH_3_RISK_QUANTIZED", "Floor-quantized sizing and stationary ratchets"),
            "EPOCH_4": ("EPOCH_4_COMPLETED_BAR_TREND_FILTER", "Completed 15-minute trend filters"),
            "EPOCH_5": ("EPOCH_5", "S5 ATR exits, SH4 discovery and SH1/S5 taker breakouts"),
            "ALL_TIME": ("ALL_TIME", "All paper trading cohorts"),
            "ROLLING_100": ("ROLLING_100", "Latest 100 closed paper trades by entry time"),
        }[norm_epoch]

        def iso(ms):
            return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ms is not None else None

        return {
            "epoch_id": epoch_id,
            "epoch_start_ms": start,
            "epoch_start_iso": iso(start),
            "epoch_end_ms_exclusive": end,
            "epoch_end_iso_exclusive": iso(end),
            "trades_required": 100 if norm_epoch == "ROLLING_100" else 120,
            "description": description,
        }

    def get_readiness_report(self, epoch: str = ACTIVE_EPOCH) -> Dict[str, Any]:
        norm_epoch = normalize_horizon(epoch)
        # One ledger snapshot keeps overlapping diagnostic views internally consistent.
        desks = self._closed_by_desk()
        horizons = {}
        for name in dict.fromkeys((norm_epoch, ACTIVE_EPOCH, "EPOCH_4", "EPOCH_3", "EPOCH_2", "ROLLING_100", "ALL_TIME")):
            horizons[name.lower()] = {
                "quant": self.evaluate_trades(desks["QUANT"], name, "QUANT"),
                "superhuman": self.evaluate_trades(desks["SUPERHUMAN"], name, "SUPERHUMAN"),
            }
        quant_eval = horizons[norm_epoch.lower()]["quant"]
        superhuman_eval = horizons[norm_epoch.lower()]["superhuman"]

        any_ready = quant_eval["ready_for_real_capital"] or superhuman_eval["ready_for_real_capital"]

        report: Dict[str, Any] = {
            "overall_status": "READY_FOR_RESTRICTED_PILOT" if any_ready else "LOCKED",
            "overall_mode": "RESTRICTED_PILOT" if any_ready else "PAPER_SIMULATION_ONLY",
            "promotion_policy": "INV-CRYPTO-001 (Human Managing Partner signoff + 16 Gates required on active Epoch)",
            "active_epoch": norm_epoch,  # Existing dashboard key for the requested view.
            "current_epoch": ACTIVE_EPOCH,
            "epoch_metadata": self._epoch_metadata(norm_epoch),
            "quant": quant_eval,
            "superhuman": superhuman_eval,
        }

        report.update(horizons)
        return report


capital_readiness_service = CapitalReadinessService()
