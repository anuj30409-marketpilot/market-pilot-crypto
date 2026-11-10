"""Capital Readiness & Promotion Gate Evaluation Service (INV-CRYPTO-001).

Evaluates whether either the Strong Quant desk or Superhuman AI desk
satisfies the 16-Gate Statistical Maturity Framework to unlock real capital trading.

Auditor Amendments Implemented:
1. Rolling Window Capital Lockout Invariant: Rolling 100-trade window is strictly diagnostic;
   ready_for_real_capital is strictly False and max_capital_allowed_usd is strictly $0.00.
2. Chronological Ordering & Walk-Forward Efficiency Bug Fix: Closed trades are sorted
   chronologically (opened_at_ms ASC) before splitting, ensuring WFE divides recent
   out-of-sample expectancy by older in-sample expectancy. Query limit expanded to 2000.
3. Strict Entry Epoch Filter: Epoch 2 filtered strictly on opened_at_ms >= 1793095000000
   (2026-10-27 09:56:40 UTC, commit 6c62475: Maker Post-Only & Alpha Pruning).
4. API Backward Compatibility: Preserves top-level quant/superhuman/overall_status keys
   for frontend-v3 CryptoCapitalReadinessBanner while exposing multi-horizon payloads.
"""
from typing import Dict, Any, List, Optional
from storage.sqlite_store import sqlite_store, EPOCH_2_START_MS, EPOCH_3_START_MS, EPOCH_4_START_MS


class CapitalReadinessService:
    """Evaluates readiness flags for Strong Quant and Superhuman AI desks across horizons."""

    def evaluate_desk(self, desk_name: str, epoch: str = "EPOCH_3") -> Dict[str, Any]:
        norm_epoch = (epoch or "EPOCH_3").strip().upper()
        if norm_epoch in ("ALL", "ALL_TIME", "ROLLING_100"):
            store_epoch = None
        elif norm_epoch in ("EPOCH_4", "EPOCH_3", "EPOCH_2", "EPOCH_1"):
            store_epoch = norm_epoch
        else:
            store_epoch = "EPOCH_3"

        # Amendment 2: Fetch with expanded limit (2000) to eliminate silent position truncation
        positions = sqlite_store.get_paper_positions(
            desk=desk_name,
            execution_mode="LIVE_PAPER",
            exclude_test=True,
            limit=2000,
            epoch=store_epoch,
        )

        closed_trades = [
            p for p in positions
            if p.get("status") in ("CLOSED", "LIQUIDATED")
            and p.get("execution_mode", "LIVE_PAPER") == "LIVE_PAPER"
            and p.get("exit_reason") not in ("TEST_CLOSE", "TEST_DISPATCH", "ADMIN_PURGE")
        ]

        # Amendment 2: Sort strictly in chronological sequence (opened_at_ms ASC)
        closed_trades.sort(key=lambda p: int(p.get("opened_at_ms") or 0))

        # Handle rolling 100-trade window
        if norm_epoch == "ROLLING_100" and len(closed_trades) > 100:
            closed_trades = closed_trades[-100:]

        return self.evaluate_trades(closed_trades, norm_epoch, desk_name)

    def evaluate_trades(self, closed_trades: List[dict], norm_epoch: str, desk_name: str) -> dict:
        """Evaluates 16 Statistical Capital Readiness Gates against an arbitrary closed trades sample."""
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

            # Drawdown Calculation
            cum = 0.0
            peak = 0.0
            max_dd = 0.0
            for p in pnls:
                cum += p
                if cum > peak:
                    peak = cum
                dd = peak - cum
                if dd > max_dd:
                    max_dd = dd
            max_dd_pct = (max_dd / 10000.0) * 100.0
            if max_dd_pct <= 8.0:
                passed_gates += 1
            else:
                unmet.append(f"Max Drawdown exceeded: {max_dd_pct:.2f}% > 8.0%")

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

            # Gate 7: Cost Stress Test (2.0x fees)
            stressed_pnls = [
                ((p.get("realised_pnl") or 0.0) + (p.get("total_fees_usdt") or 0.0)) - ((p.get("total_fees_usdt") or 0.0) * 2.0)
                for p in closed_trades
            ]
            if (sum(stressed_pnls) / total_trades) > 0:
                passed_gates += 1
            else:
                unmet.append("2.0x Fee Stress Expectancy <= $0.00")

            # Gate 8: Slippage Stress Test (2.0x round-trip entry and exit slippage)
            slip_stressed = [
                (p.get("realised_pnl") or 0.0) - (
                    (p.get("notional_usdt") or 0.0)
                    * (((p.get("entry_slippage_bps") or 0.0) + (p.get("exit_slippage_bps") or 0.0)) / 10000.0)
                )
                for p in closed_trades
            ]
            if (sum(slip_stressed) / total_trades) > 0:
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
            expected_sum = sum(abs(p.get("expected_edge_bps") or 25.0) for p in closed_trades)
            realized_bps_list = []
            for p in closed_trades:
                pnl = p.get("realised_pnl") or 0.0
                notional = p.get("notional_usdt") or 4000.0
                realized_bps_list.append((pnl / notional) * 10000.0)
            realized_sum = sum(realized_bps_list)
            prr = (realized_sum / expected_sum) if expected_sum > 0 else 0.0
            if prr >= 0.70:
                passed_gates += 1
            else:
                unmet.append(f"Paper Reality Ratio (PRR) below 0.70: {prr:.2f}")

            # Gate 13: Cross-Venue Parity (Avg entry slippage <= 5.0 bps)
            avg_slip = sum(abs(p.get("entry_slippage_bps") or 0.0) for p in closed_trades) / total_trades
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
            if not has_quarantined_orders and not has_critical_discrepancies:
                passed_gates += 1
            else:
                unmet.append(f"Operational integrity warning: {order_recovery_engine.quarantined_count} quarantined orders, {reconciliation_engine.critical_discrepancies} critical discrepancies")

        else:
            unmet.append("No closed trades yet recorded in paper ledger for this horizon")

        # ── Amendment 1: Rolling Window Capital Lockout Invariant ────────────────
        if norm_epoch == "ROLLING_100":
            ready = False
            max_capital_allowed_usd = 0.0
            badge_text = f"ROLLING OBSERVATION ({total_trades}/100 trades · {passed_gates}/{total_gates} gates)"
            badge_color = "blue"
        else:
            ready = (total_trades >= 120 and passed_gates >= 16)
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
            "max_capital_allowed_usd": max_capital_allowed_usd if norm_epoch == "ROLLING_100" else (500.0 if ready else 0.0),
            "unmet_conditions": unmet,
            "metrics": {
                "net_expectancy_usd": round(net_exp, 4),
                "profit_factor": round(pf, 2),
                "win_rate_pct": round(win_rate * 100.0, 1),
                "max_drawdown_pct": round(max_dd_pct, 2),
                "total_trades": total_trades,
            },
        }

    @staticmethod
    def _epoch_metadata(norm_epoch: str) -> Dict[str, Any]:
        """Describes the evaluated epoch (EPOCH_4 restarts the FM-5 N>=100 sample at the Nov 6 deploy)."""
        if norm_epoch == "EPOCH_4":
            return {
                "epoch_id": "EPOCH_4_COMPLETED_BAR_TREND_FILTER",
                "epoch_start_ms": EPOCH_4_START_MS,
                "epoch_start_iso": "2026-11-06T05:47:10Z",
                "trades_required": 120,
                "description": "Completed-15m-bar trend filters + Track 1-3 hardening (commit bd6f78c); FM-5 N>=100 sample restarts here",
            }
        if norm_epoch == "EPOCH_3":
            return {
                "epoch_id": "EPOCH_3_RISK_QUANTIZED",
                "epoch_start_ms": EPOCH_3_START_MS,
                "epoch_start_iso": "2026-10-29T05:30:00Z",
                "trades_required": 120,
                "description": "Floor-quantized sizing, unfloored theoretical risk, binary horizon ratchets, and immutable runner ceiling",
            }
        return {
            "epoch_id": "EPOCH_2_MAKER_POST_ONLY",
            "epoch_start_ms": EPOCH_2_START_MS,
            "epoch_start_iso": "2026-10-27T09:56:40Z",
            "trades_required": 120,
            "description": "Floor-quantized sizing, unfloored theoretical risk, binary horizon ratchets, and immutable runner ceiling",
        }

    def get_readiness_report(self, epoch: str = "EPOCH_3") -> Dict[str, Any]:
        """Returns readiness report enforcing the 4 auditor amendments (Amendment 4)."""
        norm_epoch = (epoch or "EPOCH_3").strip().upper()
        quant_eval = self.evaluate_desk("QUANT", epoch=norm_epoch)
        superhuman_eval = self.evaluate_desk("SUPERHUMAN", epoch=norm_epoch)

        any_ready = quant_eval["ready_for_real_capital"] or superhuman_eval["ready_for_real_capital"]

        report: Dict[str, Any] = {
            "overall_status": "READY_FOR_RESTRICTED_PILOT" if any_ready else "LOCKED",
            "overall_mode": "RESTRICTED_PILOT" if any_ready else "PAPER_SIMULATION_ONLY",
            "promotion_policy": "INV-CRYPTO-001 (Human Managing Partner signoff + 16 Gates required on active Epoch)",
            "active_epoch": norm_epoch,
            "epoch_metadata": self._epoch_metadata(norm_epoch),
            "quant": quant_eval,
            "superhuman": superhuman_eval,
        }

        # Embed alternate horizons for complete UI visibility
        report["rolling_100"] = {
            "quant": self.evaluate_desk("QUANT", epoch="ROLLING_100"),
            "superhuman": self.evaluate_desk("SUPERHUMAN", epoch="ROLLING_100"),
        }
        report["epoch_4"] = {
            "quant": self.evaluate_desk("QUANT", epoch="EPOCH_4"),
            "superhuman": self.evaluate_desk("SUPERHUMAN", epoch="EPOCH_4"),
        }
        report["epoch_2"] = {
            "quant": self.evaluate_desk("QUANT", epoch="EPOCH_2"),
            "superhuman": self.evaluate_desk("SUPERHUMAN", epoch="EPOCH_2"),
        }
        report["all_time"] = {
            "quant": self.evaluate_desk("QUANT", epoch="ALL_TIME"),
            "superhuman": self.evaluate_desk("SUPERHUMAN", epoch="ALL_TIME"),
        }

        return report


capital_readiness_service = CapitalReadinessService()
