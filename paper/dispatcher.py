"""Institutional Autonomous Paper Dispatcher and Portfolio Risk Controller.

Implements Phase 4 of the Quantitative Alpha OS:
1. Risk defined as actual dollar loss (0.25% of equity / adverse stop-out move).
2. Strategy-specific lifecycles (S1: 8h, S2: 30m, S3: 60m).
3. Portfolio-level constraints (200% max gross notional, 100% net directional, 2% daily DD circuit breaker).
4. Orderbook-walk execution simulation with complete provenance linking to crypto_candidate_ledger.
"""
import asyncio
import logging
import math
from typing import Dict, List, Optional, Tuple, Any
from core.clock import now_utc_ms
from core.contracts import CandidateRecord
from collectors.orderbook import BoundedOrderbook
from paper.paper_engine import paper_engine, PAPER_CAPITAL_USDT, DEFAULT_LEVERAGE, normalize_desk
from execution import get_crypto_broker, OrderRequest, BaseCryptoBroker
from execution.broker_base import OrderStatus
from storage.sqlite_store import sqlite_store
from paper.risk_commit import LIMITS
from storage.registry import strategy_registry

logger = logging.getLogger("paper_dispatcher")

# ── Institutional Risk Configuration ─────────────────────────────────────────

DEFAULT_RISK_PER_TRADE_PCT = 0.50  # 0.50% of equity ($50.00 on $10,000 account)
ESTIMATED_ROUNDTRIP_FRICTION_PCT = 0.13  # 13 bps (fees + slippage)
MAX_GROSS_NOTIONAL_PCT = LIMITS["gross_ratio"] * 100  # 200% gross exposure max ($20,000 on $10k)
MAX_NET_DIRECTIONAL_PCT = LIMITS["net_ratio"] * 100  # 100% net long/short max ($10,000 on $10k)
MAX_CONCURRENT_POSITIONS = LIMITS["positions"]
MAX_POSITIONS_PER_SYMBOL = 1   # Strict Asset Mutex: Max 1 position per asset across ALL desks
MAX_POSITION_NOTIONAL_USDT = LIMITS["notional_usdt"]  # 40% max equity notional cap ($4,000 on $10k)
DAILY_DRAWDOWN_LIMIT_PCT = 2.50  # 2.50% daily DD circuit breaker ($250 on $10k)
TOTAL_DRAWDOWN_LIMIT_PCT = 8.00  # 8.00% total peak-to-trough circuit breaker ($800 on $10k per Auditor Mandate)
CONSECUTIVE_LOSS_LIMIT = 3
COOLDOWN_AFTER_LOSSES_MS = 4 * 3600 * 1000  # 4 hours

# Strategy-specific risk & lifecycle profiles
STRATEGY_PROFILES = {
    "STRAT_FUNDING_REVERSION_V1": {
        "sl_pct": 0.75,
        "tp_pct": 1.90,
        "max_hold_ms": 8 * 3600 * 1000,  # 8 hours carry horizon
        "leverage": 5,
    },
    "STRAT_ORDERBOOK_MOMENTUM_V1": {
        "sl_pct": 0.18,
        "tp_pct": 0.25,
        "max_hold_ms": 5 * 60 * 1000,  # 5 minutes (honours Invariant 3 alpha decay half-life <= 5m)
        "leverage": 5,
    },
    "STRAT_LIQUIDATION_FADER_V1": {
        "sl_pct": 0.60,
        "tp_pct": 1.20,
        "max_hold_ms": 60 * 60 * 1000,  # 60 minutes
        "leverage": 5,
    },
    "STRAT_SUPERHUMAN_MACRO_REGIME_V1": {
        "sl_pct": 0.75,
        "tp_pct": 2.00,
        "max_hold_ms": 240 * 60 * 1000,  # 4 hours (allows 200 bps macro move to develop)
        "leverage": 5,
    },
    "STRAT_SUPERHUMAN_CROSS_VENUE_V1": {
        "sl_pct": 0.15,
        "tp_pct": 0.35,
        "max_hold_ms": 30 * 60 * 1000,  # 30 minutes (Auditor Amendment 5: > 1.30:1 net payoff ratio)
        "leverage": 5,
    },
    "STRAT_SUPERHUMAN_VOLATILITY_EXPANSION_V1": {
        "sl_pct": 0.25,
        "tp_pct": 0.60,
        "max_hold_ms": 60 * 60 * 1000,  # 60 minutes (Auditor Amendment 5: 1.56:1 net payoff ratio)
        "leverage": 5,
    },
    "STRAT_SWING_MOMENTUM_V1": {
        "sl_pct": 0.60,
        "tp_pct": 1.60,
        "max_hold_ms": 300 * 60 * 1000,  # 5 hours (volatility diffusion envelope for 160 bps = ₹5,000 INR)
        "leverage": 5,
    },
    "STRAT_SUPERHUMAN_SWING_V1": {
        "sl_pct": 0.60,
        "tp_pct": 1.60,
        "max_hold_ms": 300 * 60 * 1000,  # 5 hours (volatility diffusion envelope for 160 bps = ₹5,000 INR)
        "leverage": 5,
    },
    "STRAT_QUANT_HTF_SQUEEZE_V1": {
        "sl_pct": 0.75,
        "tp_pct": 1.80,
        "max_hold_ms": 24 * 3600 * 1000,  # 24h ceiling (Gate 15 abs_max_hold cap) for 1h squeeze breakouts
        "leverage": 5,
    },
}


class PortfolioRiskController:
    """Enforces multi-level portfolio risk boundaries and circuit breakers per desk with transactional SQLite persistence."""

    def __init__(self, store: Optional[Any] = None):
        self.store = store
        self.circuit_breaker_active: Dict[str, bool] = {"QUANT": False, "OVERMIND": False, "ALL": False}
        self.circuit_breaker_reason: Dict[str, str] = {"QUANT": "", "OVERMIND": "", "ALL": ""}
        self.circuit_breaker_until_ms: Dict[str, int] = {"QUANT": 0, "OVERMIND": 0, "ALL": 0}
        self.strategy_cooldowns: Dict[str, int] = {}
        self.startup_reconciliation_completed: bool = True
        self._hydrate_circuit_breakers()

    def _get_store(self):
        if self.store is not None:
            return self.store
        from storage.sqlite_store import sqlite_store
        return sqlite_store

    def _hydrate_circuit_breakers(self) -> None:
        """Loads persisted circuit-breaker states from SQLite on boot."""
        try:
            store = self._get_store()
            persisted = store.get_circuit_breakers()
            for desk, data in persisted.items():
                if data.get("is_active"):
                    self.circuit_breaker_active[desk] = True
                    self.circuit_breaker_reason[desk] = data.get("reason", "")
                    self.circuit_breaker_until_ms[desk] = data.get("until_ms", 0)
                    logger.warning("Hydrated active circuit breaker from SQLite: desk=%s, reason=%s", desk, data.get("reason"))
        except Exception as e:
            logger.critical("FAIL-CLOSED: Failed to hydrate circuit breakers from SQLite: %s. Locking firm.", e)
            self.circuit_breaker_active["ALL"] = True
            self.circuit_breaker_reason["ALL"] = f"DB_HYDRATION_FAILED_FAIL_CLOSED: {e}"

    def set_circuit_breaker(self, desk: str, is_active: bool, reason: str = "", until_ms: int = 0) -> None:
        """Sets circuit breaker state in memory and transactionally in SQLite."""
        desk_norm = normalize_desk(desk)
        self.circuit_breaker_active[desk_norm] = is_active
        self.circuit_breaker_reason[desk_norm] = reason if is_active else ""
        self.circuit_breaker_until_ms[desk_norm] = until_ms if is_active else 0
        try:
            store = self._get_store()
            store.set_circuit_breaker(desk_norm, is_active, reason, until_ms)
        except Exception as e:
            logger.critical("FAIL-CLOSED: Failed to persist circuit breaker to SQLite: %s. Enforcing firm lockout.", e)
            self.circuit_breaker_active["ALL"] = True
            self.circuit_breaker_reason["ALL"] = f"DB_PERSISTENCE_FAILED_FAIL_CLOSED: {e}"

    def is_healthy(self, now_ms: int, desk: str = "ALL") -> Tuple[bool, str]:
        # Fail-closed transactional verification: query SQLite to ensure persistence hasn't failed
        try:
            store = self._get_store()
            persisted = store.get_circuit_breakers()
            for d, data in persisted.items():
                if data.get("is_active") and (data.get("until_ms", 0) == 0 or now_ms < data.get("until_ms", 0)):
                    self.circuit_breaker_active[d] = True
                    self.circuit_breaker_reason[d] = data.get("reason", "")
                    self.circuit_breaker_until_ms[d] = data.get("until_ms", 0)
        except Exception as e:
            logger.critical("FAIL-CLOSED: Database error during circuit breaker health check: %s", e)
            return False, f"CIRCUIT_BREAKER_DB_ERROR_FAIL_CLOSED: {e}"

        desk_norm = normalize_desk(desk)
        # 1. Firm-wide breaker check
        if self.circuit_breaker_active.get("ALL", False):
            if self.circuit_breaker_until_ms.get("ALL", 0) == 0 or now_ms < self.circuit_breaker_until_ms.get("ALL", 0):
                return False, f"CIRCUIT_BREAKER_ACTIVE_ALL: {self.circuit_breaker_reason.get('ALL', '')}"
            else:
                self.set_circuit_breaker("ALL", False, "")

        # 2. Desk-specific breaker check (INV-CRYPTO-010 complete isolation)
        if self.circuit_breaker_active.get(desk_norm, False):
            if self.circuit_breaker_until_ms.get(desk_norm, 0) == 0 or now_ms < self.circuit_breaker_until_ms.get(desk_norm, 0):
                return False, f"CIRCUIT_BREAKER_ACTIVE_{desk_norm}: {self.circuit_breaker_reason.get(desk_norm, '')}"
            else:
                self.set_circuit_breaker(desk_norm, False, "")

        return True, "HEALTHY"

    def check_portfolio_limits(
        self,
        symbol: str,
        direction: str,
        candidate_notional: float,
        open_positions: List[dict],
        closed_positions: List[dict],
        account_equity: float,
        now_ms: int,
        desk: str = "QUANT",
    ) -> Tuple[bool, str]:
        # 0. Startup reconciliation gate: entries blocked until exchange snapshot & ledger audit completes
        if not getattr(self, "startup_reconciliation_completed", True):
            return False, "RISK_REJECT_STARTUP_RECONCILIATION_PENDING (Exchange audit in progress)"

        desk_norm = normalize_desk(desk)
        healthy, reason = self.is_healthy(now_ms, desk=desk_norm)
        if not healthy:
            return False, reason

        # 1. Total concurrent positions check
        if len(open_positions) >= MAX_CONCURRENT_POSITIONS:
            return False, f"RISK_REJECT_MAX_CONCURRENT_EXCEEDED ({len(open_positions)}/{MAX_CONCURRENT_POSITIONS})"

        # 2. Cross-Desk Asset Mutex (MAX_POSITIONS_PER_SYMBOL = 1 across ALL desks)
        merged_open: Dict[str, dict] = {}
        try:
            db_open = sqlite_store.get_paper_positions(status="OPEN", desk="ALL", execution_mode="ALL", exclude_test=True)
        except Exception:
            logger.exception("Cross-desk paper exposure is unverified")
            return False, "RISK_REJECT_UNVERIFIED_CROSS_DESK_EXPOSURE"
        for idx, p in enumerate(list(db_open) + list(open_positions)):
            pid = p.get("position_id") or f"__anon_{idx}_{p.get('symbol')}_{p.get('desk')}_{p.get('direction')}"
            merged_open[pid] = p
        all_open = list(merged_open.values())

        sym_positions = [p for p in all_open if p.get("symbol") == symbol.upper()]
        if len(sym_positions) >= MAX_POSITIONS_PER_SYMBOL:
            holding_desk = sym_positions[0].get("desk", "OTHER")
            return False, f"RISK_REJECT_SYMBOL_CONCURRENCY_EXCEEDED (Symbol {symbol} already held on {holding_desk} desk: {len(sym_positions)}/{MAX_POSITIONS_PER_SYMBOL})"

        # 2b. Cross-Asset Directional Beta Mutex (BTC/ETH Correlation Protection)
        # Prevents opening BTC LONG + ETH LONG or BTC SHORT + ETH SHORT simultaneously (rho ~ 0.88).
        if symbol.upper() in ("BTCUSDT", "ETHUSDT"):
            other_sym = "ETHUSDT" if symbol.upper() == "BTCUSDT" else "BTCUSDT"
            correlated_same_dir = [
                p for p in all_open
                if p.get("symbol") == other_sym and p.get("direction") == direction
            ]
            if correlated_same_dir:
                return False, f"RISK_REJECT_CORRELATED_BETA_EXPOSURE ({symbol} {direction} blocked: {other_sym} already {direction})"

        # 3. Gross exposure check
        current_gross = sum(p["notional_usdt"] for p in open_positions)
        new_gross = current_gross + candidate_notional
        max_gross_allowed = account_equity * (MAX_GROSS_NOTIONAL_PCT / 100.0)
        if new_gross > max_gross_allowed:
            return False, f"RISK_REJECT_GROSS_NOTIONAL_EXCEEDED (${new_gross:.1f} > ${max_gross_allowed:.1f})"

        # 4. Net directional exposure check
        current_longs = sum(p["notional_usdt"] for p in open_positions if p["direction"] == "LONG")
        current_shorts = sum(p["notional_usdt"] for p in open_positions if p["direction"] == "SHORT")
        if direction == "LONG":
            new_longs = current_longs + candidate_notional
            new_net = abs(new_longs - current_shorts)
        else:
            new_shorts = current_shorts + candidate_notional
            new_net = abs(current_longs - new_shorts)
        
        max_net_allowed = account_equity * (MAX_NET_DIRECTIONAL_PCT / 100.0)
        if new_net > max_net_allowed:
            return False, f"RISK_REJECT_NET_DIRECTIONAL_EXCEEDED (${new_net:.1f} > ${max_net_allowed:.1f})"

        # 5. Daily Drawdown Circuit Breaker Check (last 24 hours, sanitized)
        one_day_ago_ms = now_ms - (24 * 3600 * 1000)
        recent_closed = [
            p for p in closed_positions
            if (p.get("closed_at_ms") or 0) >= one_day_ago_ms
            and p.get("execution_mode", "LIVE_PAPER") in ("LIVE_PAPER", "LIVE_EXCHANGE")
            and p.get("exit_reason") not in ("TEST_CLOSE", "TEST_DISPATCH", "ADMIN_PURGE")
        ]
        realised_24h = sum(p.get("realised_pnl") or 0.0 for p in recent_closed)
        unrealised_24h = sum(
            p.get("unrealised_pnl") or 0.0 for p in open_positions
            if p.get("execution_mode", "LIVE_PAPER") in ("LIVE_PAPER", "LIVE_EXCHANGE")
        )
        net_24h_pnl = realised_24h + unrealised_24h
        from storage.sqlite_store import EPOCH_5_START_MS
        dd_since_ms = EPOCH_5_START_MS if (desk_norm == "QUANT" and now_ms >= EPOCH_5_START_MS) else None
        try:
            marked = sqlite_store.get_paper_equity_evidence(desk_norm, now_ms, since_ms=dd_since_ms)
        except Exception:
            logger.warning("Persisted paper equity evidence not available for %s", desk_norm)
            marked = {"peak": None, "verified_24h_delta": None}
        if marked["verified_24h_delta"] is not None:
            # Never relax the existing stop on the basis of a lagging mark snapshot.
            net_24h_pnl = min(net_24h_pnl, marked["verified_24h_delta"])


        max_daily_loss = -(account_equity * (DAILY_DRAWDOWN_LIMIT_PCT / 100.0))
        if net_24h_pnl < max_daily_loss:
            reason = f"24h Drawdown limit hit on {desk_norm} (${net_24h_pnl:.2f} < ${max_daily_loss:.2f})"
            until_ms = now_ms + (24 * 3600 * 1000)
            self.set_circuit_breaker(desk_norm, True, reason, until_ms)
            logger.critical("PORTFOLIO CIRCUIT BREAKER TRIGGERED FOR %s: %s", desk_norm, reason)
            return False, f"RISK_REJECT_CIRCUIT_BREAKER_DAILY_DD ({reason})"

        # 5b. Total Peak-to-Trough Drawdown Circuit Breaker Check (8.0% firm limit - Auditor Mandate)
        # Calculates true peak-to-trough drawdown from high-water mark across full equity trajectory
        desk_initial_capital = PAPER_CAPITAL_USDT  # $10,000 USDT per desk
        valid_closed = [
            p for p in closed_positions
            if p.get("execution_mode", "LIVE_PAPER") in ("LIVE_PAPER", "LIVE_EXCHANGE")
            and p.get("exit_reason") not in ("TEST_CLOSE", "TEST_DISPATCH", "ADMIN_PURGE")
        ]
        chronological_closed = sorted(
            valid_closed,
            key=lambda x: (int(x.get("closed_at_ms") or 0), str(x.get("position_id") or ""))
        )

        running_equity = desk_initial_capital
        high_water_mark = desk_initial_capital
        if dd_since_ms is not None:
            # Anchor Epoch 5 high-water mark to actual realized equity at EPOCH_5_START_MS (zero phantom capital)
            for p in chronological_closed:
                if int(p.get("closed_at_ms") or 0) < dd_since_ms:
                    running_equity += (p.get("realised_pnl") or 0.0)
            high_water_mark = running_equity
            for p in chronological_closed:
                if int(p.get("closed_at_ms") or 0) >= dd_since_ms:
                    running_equity += (p.get("realised_pnl") or 0.0)
                    if running_equity > high_water_mark:
                        high_water_mark = running_equity
        else:
            for p in chronological_closed:
                running_equity += (p.get("realised_pnl") or 0.0)
                if running_equity > high_water_mark:
                    high_water_mark = running_equity

        open_unrealised = sum(
            (p.get("unrealised_pnl") or 0.0) - (p.get("entry_fee_usdt") or 0.0) - (p.get("funding_paid_usdt") or 0.0)
            for p in open_positions
            if p.get("execution_mode", "LIVE_PAPER") in ("LIVE_PAPER", "LIVE_EXCHANGE")
        )
        current_equity = running_equity + open_unrealised
        if current_equity > high_water_mark:
            high_water_mark = current_equity

        if marked["peak"] is not None:
            high_water_mark = max(high_water_mark, marked["peak"])
        peak_drawdown_usd = high_water_mark - current_equity
        peak_drawdown_pct = (peak_drawdown_usd / high_water_mark * 100.0) if high_water_mark > 0 else 0.0

        if peak_drawdown_pct >= TOTAL_DRAWDOWN_LIMIT_PCT:
            reason = (
                f"Peak-to-trough Drawdown limit hit on {desk_norm} "
                f"({peak_drawdown_pct:.2f}% >= {TOTAL_DRAWDOWN_LIMIT_PCT:.1f}%, Peak: ${high_water_mark:.2f}, Current: ${current_equity:.2f})"
            )
            until_ms = now_ms + (7 * 24 * 3600 * 1000)
            self.set_circuit_breaker(desk_norm, True, reason, until_ms)
            logger.critical("TOTAL DRAWDOWN CIRCUIT BREAKER TRIGGERED FOR %s: %s", desk_norm, reason)
            return False, f"RISK_REJECT_CIRCUIT_BREAKER_TOTAL_DD ({reason})"

        # 6. Consecutive Loss Circuit Breaker Check (Sanitized against non-market artifacts)
        valid_market_closed = [
            p for p in closed_positions
            if p.get("closed_at_ms")
            and p.get("execution_mode", "LIVE_PAPER") in ("LIVE_PAPER", "LIVE_EXCHANGE")
            and p.get("exit_reason") not in ("TEST_CLOSE", "TEST_DISPATCH", "ADMIN_PURGE")
        ]
        sorted_closed = sorted(
            valid_market_closed,
            key=lambda x: x.get("closed_at_ms", 0),
            reverse=True,
        )
        streak_losses = 0
        for p in sorted_closed:
            if (p.get("realised_pnl") or 0.0) < 0.0:
                streak_losses += 1
            else:
                break

        if streak_losses >= CONSECUTIVE_LOSS_LIMIT:
            last_loss_time = sorted_closed[0].get("closed_at_ms", 0)
            cooldown_end = last_loss_time + COOLDOWN_AFTER_LOSSES_MS
            if now_ms < cooldown_end:
                remaining_m = (cooldown_end - now_ms) / 60000.0
                return False, f"RISK_REJECT_CONSECUTIVE_LOSS_COOLDOWN ({streak_losses} consecutive losses; {remaining_m:.1f}m cooldown remaining)"

        # 7. Differentiated Post-Exit Symbol Cooldown Check (Sanitized)
        recent_sym_closed = [
            p for p in closed_positions
            if p.get("symbol") == symbol.upper()
            and p.get("closed_at_ms")
            and p.get("execution_mode", "LIVE_PAPER") in ("LIVE_PAPER", "LIVE_EXCHANGE")
            and p.get("exit_reason") not in ("TEST_CLOSE", "TEST_DISPATCH", "ADMIN_PURGE")
        ]
        if recent_sym_closed:
            latest = max(recent_sym_closed, key=lambda x: x.get("closed_at_ms", 0))
            last_exit_time = latest.get("closed_at_ms", 0)
            exit_reason = latest.get("exit_reason", "")

            # Cooldown duration based on exit reason:
            if exit_reason in ("TIME_STOP", "STAGNATION_EXIT"):
                cooldown_ms = 30 * 60 * 1000  # 30 mins for dead chop / stagnation
            elif exit_reason == "STOP_LOSS":
                cooldown_ms = 20 * 60 * 1000  # 20 mins for adverse volatility
            elif exit_reason in ("TAKE_PROFIT", "RATCHET_PROFIT_LOCK"):
                cooldown_ms = 5 * 60 * 1000   # 5 mins for active runner / profit harvest
            else:
                cooldown_ms = 15 * 60 * 1000  # 15 mins default

            elapsed_cooldown = now_ms - last_exit_time
            if 0 <= elapsed_cooldown < cooldown_ms:
                remaining_m = (cooldown_ms - elapsed_cooldown) / 60000
                return False, f"RISK_REJECT_SYMBOL_COOLDOWN ({symbol} in {exit_reason} cooldown: {remaining_m:.1f}m remaining)"

        return True, "ACCEPT"

    # Backward compatibility alias
    check_portfolio_risk = check_portfolio_limits


class PaperDispatcher:
    """Dispatches qualified candidates to paper execution desk with institutional risk controls."""

    def __init__(self):
        self.risk_controller = PortfolioRiskController()

    def calculate_position_size(
        self,
        strategy_id: str,
        equity_usd: float,
        entry_price: float,
        desk: Optional[str] = None,
        atr_1h_bps: Optional[float] = None,
    ) -> Tuple[float, float, float, int]:
        """Calculates notional size where total stopped-out dollar loss == 0.25% of equity.

        Returns:
            (notional_usdt, sl_pct, tp_pct, max_hold_ms)
        """
        import os
        exec_mode = os.getenv("CRYPTO_EXECUTION_MODE", "PAPER").strip().upper()
        if exec_mode in ("LIVE_PILOT", "RESTRICTED_PILOT"):
            # Restricted pilot mode: enforce $500 pilot capital allocation ceiling in sizing
            equity_usd = min(equity_usd, 500.0)

        profile = STRATEGY_PROFILES.get(strategy_id, {
            "sl_pct": 0.50,
            "tp_pct": 1.00,
            "max_hold_ms": 60 * 60 * 1000,
            "leverage": DEFAULT_LEVERAGE,
        })

        sl_pct = profile["sl_pct"]
        tp_pct = profile["tp_pct"]
        if (
            strategy_id == "STRAT_QUANT_HTF_SQUEEZE_V1"
            and atr_1h_bps is not None
            and math.isfinite(atr_1h_bps)
            and atr_1h_bps > 0.0
        ):
            # Walk-forward validated 1.5x / 3.5x 1h ATR(24) scaling (2026-12-05 audit: OOS 81.5% WR, PF 4.24)
            sl_pct = round(max(0.35, min(1.50, (1.5 * atr_1h_bps) / 100.0)), 4)
            tp_pct = round(max(0.80, min(4.00, (3.5 * atr_1h_bps) / 100.0)), 4)
        max_hold_ms = profile["max_hold_ms"]
        leverage = profile.get("leverage", DEFAULT_LEVERAGE)

        # Risk budget in dollars = equity * 0.25%
        risk_budget_usd = equity_usd * (DEFAULT_RISK_PER_TRADE_PCT / 100.0)

        # Total loss percent if stopped out = SL distance + round-trip friction
        total_adverse_move_pct = (sl_pct / 100.0) + (ESTIMATED_ROUNDTRIP_FRICTION_PCT / 100.0)

        # Notional = risk_budget / total_adverse_move_pct
        notional_usdt = risk_budget_usd / max(0.001, total_adverse_move_pct)

        # Guardrails: Max 40% of account equity or MAX_POSITION_NOTIONAL_USDT (Unfloored Sizing - Auditor Amendment 2)
        max_allowed_notional = min(MAX_POSITION_NOTIONAL_USDT, equity_usd * 0.40)
        notional_usdt = min(notional_usdt, max_allowed_notional)
        return notional_usdt, sl_pct, tp_pct, max_hold_ms

    def infer_direction(self, candidate: CandidateRecord) -> Optional[str]:
        """Read the strategy's typed direction; display prose is not authority."""
        return candidate.direction if candidate.direction in ("LONG", "SHORT") else None

    @staticmethod
    def _record_dispatch_rejection(candidate_id: str, reason: str) -> None:
        try:
            sqlite_store.update_candidate_rejection(candidate_id=candidate_id, rejection_reason=reason)
        except Exception as e:
            logger.debug("Candidate rejection telemetry update skipped for %s: %s", candidate_id, e)

    @staticmethod
    def _record_dispatch_status(candidate_id: str, status: str, reason: Optional[str] = None) -> None:
        try:
            sqlite_store.update_candidate_dispatch_status(candidate_id=candidate_id, dispatch_status=status, dispatch_reason=reason)
        except Exception as e:
            logger.debug("Candidate dispatch status telemetry update skipped for %s: %s", candidate_id, e)

    async def dispatch_candidate(
        self,
        candidate: CandidateRecord,
        orderbooks: Dict[str, BoundedOrderbook],
        broker: Optional[BaseCryptoBroker] = None,
    ) -> dict:
        """Evaluates risk controls and executes candidate on the paper desk."""
        if candidate.decision != "ACCEPT":
            return {"status": "SKIPPED", "reason": f"Candidate decision is {candidate.decision}"}

        # Gate: Enforce minimum net edge hurdle (10.0 bps) to prevent taker fee friction bleed (Auditor Approved)
        min_net_edge_bps = 10.0
        cand_net_edge = getattr(candidate, "expected_net_edge_bps", 0.0)
        if not math.isfinite(cand_net_edge):
            reason = "STRATEGY_NET_EDGE_UNVERIFIED"
            self._record_dispatch_rejection(candidate.candidate_id, reason)
            return {"status": "REJECTED", "reason": reason}
        if cand_net_edge < min_net_edge_bps:
            logger.warning(
                "Paper dispatcher rejected %s (%s): net edge %.2f bps < minimum %.2f bps hurdle",
                candidate.candidate_id, candidate.strategy_id, cand_net_edge, min_net_edge_bps
            )
            reason = f"INSUFFICIENT_NET_EDGE_{cand_net_edge:.1f}BPS_LT_10BPS"
            self._record_dispatch_rejection(candidate.candidate_id, reason)
            return {"status": "REJECTED", "reason": reason}

        desk = normalize_desk(candidate.origin)
        if candidate.origin.upper() not in {"QUANT", "SUPERHUMAN", "OVERMIND"}:
            reason = "STRATEGY_DESK_MISMATCH"
            self._record_dispatch_rejection(candidate.candidate_id, reason)
            return {"status": "REJECTED", "reason": reason}
        try:
            route, reason = strategy_registry.runtime_route(candidate.strategy_id, candidate.strategy_version, desk)
        except Exception:
            logger.exception("Strategy governance lookup failed for %s", candidate.candidate_id)
            reason = "STRATEGY_REGISTRY_UNAVAILABLE"
            route = "REJECTED"
        if route == "REJECTED":
            self._record_dispatch_rejection(candidate.candidate_id, reason)
            return {"status": "REJECTED", "reason": reason}
        direction = self.infer_direction(candidate)
        if direction is None:
            reason = "STRATEGY_DIRECTION_UNVERIFIED"
            self._record_dispatch_rejection(candidate.candidate_id, reason)
            return {"status": "REJECTED", "reason": reason}
        if route == "DISCOVERY":
            reason = {
                "STRAT_SUPERHUMAN_CROSS_VENUE_V1": "SH2_SHADOW_DISCOVERY_ACTIVE_PER_FM5",
                "STRAT_SUPERHUMAN_VOLATILITY_EXPANSION_V1": "SH3_SHADOW_DISCOVERY_ACTIVE_PER_FM5",
                "STRAT_SWING_MOMENTUM_V1": "S4_SHADOW_DISCOVERY_ACTIVE_PER_AUDIT_2026_11_23",
                "STRAT_SUPERHUMAN_SWING_V1": "SH4_SHADOW_DISCOVERY_ACTIVE_PER_AUDIT_2026_12_05",
            }[candidate.strategy_id]
            self._record_dispatch_status(candidate.candidate_id, "SHADOW_RECORDED", reason)
            return {"status": "SHADOW_RECORDED", "reason": reason}

        # Gate: Macro Calendar Volatility Guard (Auditor Approved)
        # Lock out new swing entries +/- 30m around high-kurtosis macro events (FOMC, CPI, NFP)
        from core.macro_calendar import is_macro_volatility_window
        in_macro_window, macro_event = is_macro_volatility_window(candidate.timestamp_ms)
        if in_macro_window:
            logger.info("Paper dispatcher rejected %s: Macro volatility window active (%s)", candidate.candidate_id, macro_event)
            reason = f"REJECT_MACRO_VOLATILITY_WINDOW_{macro_event}"
            self._record_dispatch_rejection(candidate.candidate_id, reason)
            return {"status": "REJECTED", "reason": reason}

        # Gate only new paper entries, using the dispatch clock rather than signal time.
        from collectors.derivatives import derivatives_engine
        tracker = derivatives_engine.trackers.get(candidate.symbol.upper())
        now_ms = now_utc_ms()
        reason = tracker.entry_feed_rejection(now_ms) if tracker else "REJECT_MISSING_DERIVATIVES"
        if reason:
            logger.warning("Paper dispatcher rejected %s on %s: %s", candidate.candidate_id, candidate.symbol, reason)
            self._record_dispatch_rejection(candidate.candidate_id, reason)
            return {"status": "REJECTED", "reason": reason}

        symbol = candidate.symbol.upper()
        strat_id = candidate.strategy_id

        # 1. Fetch current portfolio state (Strict Per-Desk Isolation per AGENTS.md Operating Rule 3)
        summary = paper_engine.get_summary(desk=desk)
        account_equity = summary["capital_usdt"] + summary["net_pnl"]
        # Query open positions scoped to this desk so OVERMIND and QUANT maintain independent $10,000 books
        desk_open_positions = sqlite_store.get_paper_positions(status="OPEN", desk=desk, execution_mode="ALL", exclude_test=True)
        closed_positions = sqlite_store.get_paper_positions(status="TERMINATED", desk=desk, execution_mode="ALL", exclude_test=True, limit=2000)

        # 2. Get live orderbook
        if symbol not in orderbooks:
            reason = f"Orderbook unavailable for {symbol}"
            self._record_dispatch_rejection(candidate.candidate_id, reason)
            return {"status": "REJECTED", "reason": reason}
        
        try:
            ob = orderbooks[symbol].get_snapshot()
            mid_price = ob.mid_price
        except Exception as e:
            reason = f"Orderbook snapshot error: {e}"
            self._record_dispatch_rejection(candidate.candidate_id, reason)
            return {"status": "REJECTED", "reason": reason}

        # 3. Calculate Risk-as-Loss Position Sizing (with 1h ATR(24) scaling for S5 when 1h bars exist)
        atr_1h_bps = None
        if strat_id == "STRAT_QUANT_HTF_SQUEEZE_V1" and tracker is not None:
            bars_1h = list(getattr(tracker, "recent_1h_bars", []) or [])
            if len(bars_1h) >= 25 and mid_price > 0:
                trs = []
                for idx in range(len(bars_1h) - 24, len(bars_1h)):
                    b = bars_1h[idx]
                    prev_c = bars_1h[idx - 1]["close"]
                    trs.append(max(b["high"] - b["low"], abs(b["high"] - prev_c), abs(b["low"] - prev_c)))
                atr24 = sum(trs) / len(trs) if trs else 0.0
                if atr24 > 0:
                    atr_1h_bps = (atr24 / mid_price) * 10000.0

        notional_usdt, sl_pct, tp_pct, max_hold_ms = self.calculate_position_size(
            strategy_id=strat_id,
            equity_usd=account_equity,
            entry_price=mid_price,
            atr_1h_bps=atr_1h_bps,
        )

        # Keep the approved USDT ceiling separate from the target base lots.
        # Replacing it with lots * mid strips all headroom for paying the ask.
        paper_notional_ceiling = notional_usdt
        # Auditor Amendment 2 & P0 Fix: Strict Downward Floor Lot Quantization
        # Quantize to discrete contract lots (0.001 BTC / 0.010 ETH) using floor quantization with float epsilon.
        raw_qty = notional_usdt / mid_price if mid_price > 0 else 0.0
        contract_val = 0.001 if "BTC" in symbol else (0.010 if "ETH" in symbol else 0.001)
        contracts = int(math.floor((raw_qty / contract_val) + 1e-9))

        if contracts <= 0:
            logger.warning(
                "Paper dispatcher rejected %s (%s): raw_qty %.6f < min lot %.4f (notional=$%.2f, mid=$%.2f)",
                candidate.candidate_id, strat_id, raw_qty, contract_val, notional_usdt, mid_price
            )
            sqlite_store.update_candidate_rejection(
                candidate_id=candidate.candidate_id,
                rejection_reason="RISK_REJECT_INSUFFICIENT_SIZE_FOR_MIN_LOT"
            )
            return {
                "status": "REJECTED",
                "reason": "RISK_REJECT_INSUFFICIENT_SIZE_FOR_MIN_LOT"
            }

        quantized_qty_base = round(contracts * contract_val, 6)
        notional_usdt = round(quantized_qty_base * mid_price, 2)

        # Recalculate exact post-quantization dollar risk with explicit decimal units
        risk_budget_usd = account_equity * (DEFAULT_RISK_PER_TRADE_PCT / 100.0)
        adverse_move_decimal = (sl_pct / 100.0) + (ESTIMATED_ROUNDTRIP_FRICTION_PCT / 100.0)
        risk_loss_usd = round(notional_usdt * adverse_move_decimal, 2)

        if risk_loss_usd > (risk_budget_usd + 0.01):
            if contracts > 1:
                contracts -= 1
                quantized_qty_base = round(contracts * contract_val, 6)
                notional_usdt = round(quantized_qty_base * mid_price, 2)
                risk_loss_usd = round(notional_usdt * adverse_move_decimal, 2)

            if risk_loss_usd > (risk_budget_usd + 0.01):
                logger.warning(
                    "Paper dispatcher rejected %s (%s): risk $%.2f exceeds budget $%.2f after quantization",
                    candidate.candidate_id, strat_id, risk_loss_usd, risk_budget_usd
                )
                sqlite_store.update_candidate_rejection(
                    candidate_id=candidate.candidate_id,
                    rejection_reason=f"RISK_REJECT_POST_QUANTIZATION_BUDGET_EXCEEDED (risk ${risk_loss_usd:.2f} > budget ${risk_budget_usd:.2f})"
                )
                return {
                    "status": "REJECTED",
                    "reason": f"RISK_REJECT_POST_QUANTIZATION_BUDGET_EXCEEDED (risk ${risk_loss_usd:.2f} > budget ${risk_budget_usd:.2f})"
                }


        # 4a. Cross-Desk Symbol Mutex (MAX_POSITIONS_PER_SYMBOL = 1 across ALL desks)
        # Prevents QUANT and OVERMIND from opening conflicting/overlapping positions in the same asset
        all_firm_open_positions = sqlite_store.get_paper_positions(status="OPEN", desk="ALL", execution_mode="ALL", exclude_test=True)
        for pos in all_firm_open_positions:
            pos_desk = normalize_desk(pos.get("desk", "QUANT"))
            if pos.get("symbol") == symbol:
                logger.info(
                    "Paper dispatcher rejected %s: Cross-desk symbol concurrency on %s already held by %s desk",
                    candidate.candidate_id, symbol, pos_desk
                )
                reason = f"REJECT_CROSS_DESK_SYMBOL_MUTEX ({symbol} already held by {pos_desk} desk)"
                self._record_dispatch_rejection(candidate.candidate_id, reason)
                return {
                    "status": "REJECTED",
                    "reason": reason
                }

        # 4b. Live Exchange Exposure Check: verify exchange does not already hold this symbol
        if broker is not None and hasattr(broker, "get_positions"):
            try:
                live_positions = await broker.get_positions(execution_mode="ALL") if asyncio.iscoroutinefunction(broker.get_positions) else broker.get_positions(execution_mode="ALL")
                matching_live = [p for p in live_positions if p.symbol.upper() == symbol.upper() and p.qty_base > 0.0]
                if matching_live:
                    logger.warning("Paper dispatcher rejected %s: Live exchange position already exists on %s (qty=%.4f)", candidate.candidate_id, symbol, matching_live[0].qty_base)
                    reason = f"RISK_REJECT_EXCHANGE_POSITION_ALREADY_EXISTS (Exchange already holds {matching_live[0].qty_base:.4f} contracts of {symbol})"
                    self._record_dispatch_rejection(candidate.candidate_id, reason)
                    return {
                        "status": "REJECTED",
                        "reason": reason
                    }
            except Exception as e:
                logger.warning("Could not verify live exchange positions during dispatch: %s", e)

        # 4c. Distributed Symbol Reservation lease across processes and VMs
        acquired, res_msg = sqlite_store.acquire_symbol_reservation(
            symbol=symbol,
            desk=desk,
            candidate_id=candidate.candidate_id,
            ttl_ms=30000,
        )
        if not acquired:
            logger.warning("Paper dispatcher rejected %s: Distributed symbol reservation blocked: %s", candidate.candidate_id, res_msg)
            reason = f"RISK_REJECT_SYMBOL_RESERVED ({res_msg})"
            self._record_dispatch_rejection(candidate.candidate_id, reason)
            return {
                "status": "REJECTED",
                "reason": reason
            }

        try:
            if broker is None:
                broker = get_crypto_broker()
            if not getattr(broker, "is_live_exchange", False):
                # Reserve the entire ceiling at the portfolio gate. The paper
                # book walk floors actual executable depth to lots inside it.
                # Filled stop risk and margin are rechecked before persistence.
                notional_usdt = paper_notional_ceiling
            # 4b. Check Portfolio-level Risk Limits (Isolated Per-Desk Check - Amendment 2)
            allowed, risk_reason = self.risk_controller.check_portfolio_limits(
                symbol=symbol,
                direction=direction,
                candidate_notional=notional_usdt,
                open_positions=desk_open_positions,
                closed_positions=closed_positions,
                account_equity=account_equity,
                now_ms=now_ms,
                desk=desk,
            )

            if not allowed:
                logger.warning("Paper dispatcher risk check failed for %s (%s): %s", candidate.candidate_id, strat_id, risk_reason)
                self._record_dispatch_rejection(candidate.candidate_id, risk_reason)
                return {"status": "REJECTED", "reason": risk_reason}

            # 5. Calculate SL and TP prices
            if direction == "LONG":
                sl_price = mid_price * (1.0 - (sl_pct / 100.0))
                tp_price = mid_price * (1.0 + (tp_pct / 100.0))
            else:
                sl_price = mid_price * (1.0 + (sl_pct / 100.0))
                tp_price = mid_price * (1.0 - (tp_pct / 100.0))

            sl_distance_usd = abs(mid_price - sl_price)
            risk_loss_usd = round(notional_usdt * ((sl_pct / 100.0) + (ESTIMATED_ROUNDTRIP_FRICTION_PCT / 100.0)), 2)

            # 6. Execute Order on Paper Desk
            logger.info(
                "Dispatching ACCEPTED candidate %s (%s) %s %s [%s Desk]: notional=$%.2f, risk_loss=$%.2f (%.2f%% eq)",
                candidate.candidate_id, strat_id, symbol, direction, desk, notional_usdt, risk_loss_usd, DEFAULT_RISK_PER_TRADE_PCT
            )

            # Strategy execution style (2026-12-05 Peer-Reviewed Audit):
            # High-conviction momentum breakouts (SH1 1.60z CVD impulse, S5 1h vol squeeze breakout)
            # execute as immediate TAKER orders to avoid 2.0s passive-limit adverse-selection expiry.
            MAKER_STRATEGIES = {
                "STRAT_FUNDING_REVERSION_V1",
                "STRAT_SUPERHUMAN_SWING_V1",
                "STRAT_SWING_MOMENTUM_V1",
                "STRAT_ORDERBOOK_MOMENTUM_V1",
            }
            order_type = "MAKER" if strat_id in MAKER_STRATEGIES else "TAKER"

            client_order_id = broker.generate_client_order_id(desk, strat_id, symbol)
            order_req = OrderRequest(
                client_order_id=client_order_id,
                symbol=symbol,
                side=direction,
                order_type=order_type,
                notional_usdt=notional_usdt,
                quantity_base=quantized_qty_base,
                base_lot_step=contract_val,
                risk_budget_usdt=risk_budget_usd,
                leverage=DEFAULT_LEVERAGE,
                stop_loss_price=sl_price,
                take_profit_price=tp_price,
                post_only=(order_type == "MAKER"),
                desk=desk,
                strategy_id=strat_id,
                candidate_id=candidate.candidate_id,
                signal_score=candidate.signal_score,
                expected_edge_bps=candidate.expected_edge_bps,
                regime=candidate.regime,
                max_hold_ms=max_hold_ms,
                risk_loss_usd=risk_loss_usd,
                stop_loss_distance_usd=sl_distance_usd,
                execution_mode="LIVE_EXCHANGE" if getattr(broker, "is_live_exchange", False) else "LIVE_PAPER",
            )

            res = await broker.open_order(order_req, orderbooks=orderbooks)

            if not res.is_success or res.error:
                if res.is_resting or res.status == OrderStatus.NEW:
                    logger.info(
                        "Order %s submitted and RESTING on orderbook (unfilled). Awaiting execution fill before hydration.",
                        client_order_id
                    )
                    self._record_dispatch_status(candidate.candidate_id, "RESTING", client_order_id)
                    return {
                        "status": "RESTING",
                        "order_id": res.exchange_order_id,
                        "client_order_id": res.client_order_id,
                        "symbol": symbol,
                        "side": direction,
                        "candidate_id": candidate.candidate_id,
                    }
                if res.status == OrderStatus.EXPIRED:
                    reason = res.error or "PAPER_LIMIT_EXPIRED_NO_EXECUTABLE_FILL"
                    self._record_dispatch_status(candidate.candidate_id, "EXPIRED", reason)
                    return {"status": "EXPIRED", "reason": reason, "candidate_id": candidate.candidate_id}
                err_msg = res.error or f"Order status {res.status}"
                logger.error("Broker execution error for %s: %s", candidate.candidate_id, err_msg)
                self._record_dispatch_status(candidate.candidate_id, "FAILED", err_msg)
                return {"status": "FAILED", "reason": err_msg}

            # Guaranteed: res.is_success == True and res.executed_qty_base > 0
            actual_qty = res.executed_qty_base
            actual_price = res.avg_fill_price or mid_price
            actual_notional = round(actual_qty * actual_price, 2)

            exec_result = res.raw_response or {
                "position_id": res.position_id or res.exchange_order_id or client_order_id,
                "symbol": res.symbol or symbol,
                "direction": res.side or direction,
                "entry_price": actual_price,
                "entry_slippage_bps": res.slippage_bps,
                "entry_fee_usdt": res.fee_usdt,
                "notional_usdt": actual_notional,
                "leverage": DEFAULT_LEVERAGE,
                "qty_base": actual_qty,
            }

            # Auditor P0 Fix: If executed via live real broker, hydrate position with VERIFIED executed quantity only
            if getattr(broker, "is_live_exchange", False) is True:
                pos_id = res.position_id or res.exchange_order_id or client_order_id
                await paper_engine.hydrate_live_position(
                    position_id=pos_id,
                    symbol=symbol,
                    direction=direction,
                    notional_usdt=actual_notional,
                    leverage=DEFAULT_LEVERAGE,
                    entry_price=actual_price,
                    entry_slippage_bps=res.slippage_bps or 0.0,
                    entry_fee_usdt=res.fee_usdt or 0.0,
                    stop_loss_price=sl_price,
                    take_profit_price=tp_price,
                    strategy_id=strat_id,
                    candidate_id=candidate.candidate_id,
                    signal_score=candidate.signal_score,
                    expected_edge_bps=candidate.expected_edge_bps,
                    regime=candidate.regime,
                    max_hold_ms=max_hold_ms,
                    risk_loss_usd=risk_loss_usd,
                    stop_loss_distance_usd=sl_distance_usd,
                    desk=desk,
                    execution_mode="LIVE_EXCHANGE",
                )

            # Update candidate hypothetical and actual entry
            candidate.hypothetical_entry = mid_price
            candidate.actual_paper_entry = exec_result.get("entry_price")
            sqlite_store.update_candidate_paper_execution(
                candidate_id=candidate.candidate_id,
                entry_price=exec_result.get("entry_price"),
                position_id=exec_result.get("position_id"),
            )

            # Paper execution never forwards another order to an external venue.

            return {
                "status": "EXECUTED",
                "position": exec_result,
                "candidate_id": candidate.candidate_id,
                "risk_loss_usd": exec_result.get("risk_loss_usd", risk_loss_usd),
            }
        finally:
            sqlite_store.release_symbol_reservation(symbol, candidate.candidate_id)


paper_dispatcher = PaperDispatcher()
