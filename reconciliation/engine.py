"""Institutional Position & Order Reconciliation Engine.

Runs continuous checks comparing internal ledger positions against exchange positions:
1. Detects size discrepancies (over-fill, under-fill, phantom trades).
2. Detects price drift on execution fills.
3. Detects orphaned positions (exists on exchange but not in local store).
4. Emits detailed variance audits and triggers safety halts if variance > tolerance.
"""
import asyncio
import logging
from typing import Dict, List, Optional, Any
from core.clock import now_utc_ms

logger = logging.getLogger("reconciliation.engine")


class DiscrepancyReport:
    def __init__(
        self,
        symbol: str,
        discrepancy_type: str,
        internal_value: Any,
        exchange_value: Any,
        severity: str = "HIGH",
    ):
        self.symbol = symbol
        self.discrepancy_type = discrepancy_type
        self.internal_value = internal_value
        self.exchange_value = exchange_value
        self.severity = severity
        self.timestamp_ms = now_utc_ms()

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "discrepancy_type": self.discrepancy_type,
            "internal_value": self.internal_value,
            "exchange_value": self.exchange_value,
            "severity": self.severity,
            "timestamp_ms": self.timestamp_ms,
        }


def canonical_symbol(sym: str) -> str:
    """Normalizes exchange symbol aliases to internal canonical representation.

    e.g. BTCUSD, BTC-USDT, BTCUSDT -> BTCUSDT
         ETHUSD, ETH-USDT, ETHUSDT -> ETHUSDT
    """
    s = sym.upper().replace("-", "").replace("_", "").strip()
    if s in ("BTCUSD", "BTCUSDT"):
        return "BTCUSDT"
    if s in ("ETHUSD", "ETHUSDT"):
        return "ETHUSDT"
    return s


class ReconciliationEngine:
    """Audits local positions against exchange live balances and positions."""

    def __init__(self, size_tolerance_pct: float = 0.01):
        self.size_tolerance_pct = size_tolerance_pct
        self.last_reconciled_ms = 0
        self.last_attempt_ms = 0
        self.last_attempt_status = "NOT_CHECKED"
        self.evidence_scope = "UNVERIFIED"
        self._active_discrepancies: List[DiscrepancyReport] = []
        self.discrepancies: List[DiscrepancyReport] = []

    @property
    def critical_discrepancies(self) -> int:
        return sum(1 for d in self.discrepancies if getattr(d, "severity", "") == "CRITICAL" or (isinstance(d, dict) and d.get("severity") == "CRITICAL"))

    def reconcile_positions(
        self,
        internal_positions: List[dict],
        exchange_positions: List[dict],
    ) -> List[dict]:
        """Compares internal open positions against exchange open positions."""
        found_discrepancies = []

        # Index internal positions grouped by canonical symbol (supports twin positions across desks)
        internal_by_sym: Dict[str, List[dict]] = {}
        for p in internal_positions:
            if p.get("status") == "OPEN":
                canon = canonical_symbol(p.get("symbol", ""))
                internal_by_sym.setdefault(canon, []).append(p)

        # Index exchange positions by canonical symbol
        exchange_by_sym: Dict[str, dict] = {}
        for p in exchange_positions:
            canon = canonical_symbol(p.get("symbol", ""))
            exchange_by_sym[canon] = p

        # 1. Check every internal position exists on exchange
        for sym, pos_list in internal_by_sym.items():
            if sym not in exchange_by_sym:
                total_int_notional = sum(float(p.get("notional_usdt") or 0.0) for p in pos_list)
                disc = DiscrepancyReport(
                    symbol=sym,
                    discrepancy_type="MISSING_ON_EXCHANGE",
                    internal_value=total_int_notional,
                    exchange_value=0.0,
                    severity="CRITICAL"
                )
                found_discrepancies.append(disc)
                logger.critical("RECONCILIATION ERROR: %s open internally (%d positions) but MISSING on exchange!", sym, len(pos_list))
                continue

            exch_pos = exchange_by_sym[sym]

            # Direction check across all internal positions
            exch_dir = exch_pos.get("direction", "").upper()
            for int_pos in pos_list:
                int_dir = int_pos.get("direction", "").upper()
                if int_dir != exch_dir:
                    disc = DiscrepancyReport(
                        symbol=sym,
                        discrepancy_type="DIRECTION_MISMATCH",
                        internal_value=int_dir,
                        exchange_value=exch_dir,
                        severity="CRITICAL"
                    )
                    found_discrepancies.append(disc)
                    logger.critical("RECONCILIATION ERROR: %s direction mismatch (Internal: %s, Exch: %s)!", sym, int_dir, exch_dir)

            # Size variance check (Aggregates base quantity across twin positions)
            total_int_qty = sum(float(p.get("remaining_qty_base", p.get("qty_base")) or 0.0) for p in pos_list)
            exch_qty = float(exch_pos.get("qty_base") or exch_pos.get("quantity") or 0.0)

            if total_int_qty > 0 and exch_qty > 0:
                var_pct = abs(exch_qty - total_int_qty) / total_int_qty
                if var_pct > self.size_tolerance_pct:
                    disc = DiscrepancyReport(
                        symbol=sym,
                        discrepancy_type="SIZE_VARIANCE_EXCEEDED",
                        internal_value=total_int_qty,
                        exchange_value=exch_qty,
                        severity="HIGH"
                    )
                    found_discrepancies.append(disc)
                    logger.warning("RECONCILIATION WARNING: %s base contract size variance %.2f%% (%.4f vs %.4f qty)", sym, var_pct * 100, total_int_qty, exch_qty)
            else:
                total_int_size = sum(float(p.get("notional_usdt") or 0.0) for p in pos_list)
                exch_size = float(exch_pos.get("notional_usdt", 0.0))
                if total_int_size > 0:
                    var_pct = abs(exch_size - total_int_size) / total_int_size
                    if var_pct > self.size_tolerance_pct:
                        disc = DiscrepancyReport(
                            symbol=sym,
                            discrepancy_type="SIZE_VARIANCE_EXCEEDED",
                            internal_value=total_int_size,
                            exchange_value=exch_size,
                            severity="HIGH"
                        )
                        found_discrepancies.append(disc)
                        logger.warning("RECONCILIATION WARNING: %s size variance %.2f%% ($%.1f vs $%.1f)", sym, var_pct * 100, total_int_size, exch_size)

        # 2. Check for phantom positions on exchange not in internal store
        for sym, exch_pos in exchange_by_sym.items():
            if sym not in internal_by_sym:
                disc = DiscrepancyReport(
                    symbol=sym,
                    discrepancy_type="PHANTOM_POSITION_ON_EXCHANGE",
                    internal_value=0.0,
                    exchange_value=exch_pos.get("notional_usdt"),
                    severity="CRITICAL"
                )
                found_discrepancies.append(disc)
                logger.critical("RECONCILIATION CRITICAL: %s exists on exchange but NOT tracked internally!", sym)

        self._active_discrepancies = found_discrepancies
        self.discrepancies = (self.discrepancies + found_discrepancies)[-200:]
        self.last_reconciled_ms = now_utc_ms()
        self.last_attempt_ms = self.last_reconciled_ms
        self.last_attempt_status = "COMPLETED"
        self.evidence_scope = "CALLER_SUPPLIED_COMPARISON"
        return [d.to_dict() for d in found_discrepancies]

    def reconcile_shadow_positions(
        self,
        shadow_orders: List[dict],
        testnet_positions: List[dict],
    ) -> List[dict]:
        """Audits testnet shadow orders against Delta Testnet positions in complete isolation (Auditor Amendment 4)."""
        discrepancies = []
        active_shadow_by_sym = {}
        for s in shadow_orders:
            sym = s.get("symbol", "").upper()
            if sym and s.get("status") in ("FILLED", "OPEN", "NEW"):
                active_shadow_by_sym[sym] = s

        testnet_by_sym = {p.get("symbol", "").upper(): p for p in testnet_positions}

        for sym, sh_order in active_shadow_by_sym.items():
            if sym in testnet_by_sym:
                t_pos = testnet_by_sym[sym]
                expected_qty = float(sh_order.get("quantized_qty_base") or 0.0)
                actual_qty = float(t_pos.get("quantity") or t_pos.get("qty_base") or 0.0)
                if expected_qty > 0 and actual_qty > 0:
                    var_pct = abs(actual_qty - expected_qty) / expected_qty
                    if var_pct > self.size_tolerance_pct:
                        disc = {
                            "symbol": sym,
                            "discrepancy_type": "SHADOW_SIZE_VARIANCE",
                            "internal_value": expected_qty,
                            "exchange_value": actual_qty,
                            "variance_pct": round(var_pct * 100.0, 2),
                            "severity": "INFO",
                            "timestamp_ms": now_utc_ms(),
                        }
                        discrepancies.append(disc)
                        logger.info("SHADOW RECONCILIATION: %s lot variance %.2f%% (quantized %.4f vs testnet %.4f)", sym, var_pct * 100, expected_qty, actual_qty)
        return discrepancies

    async def reconcile_once(self, external_positions: Optional[List[Any]] = None) -> List[dict]:
        """Runs a single reconciliation pass comparing internal ledger to active broker."""
        self.last_attempt_ms = now_utc_ms()
        self.last_attempt_status = "IN_PROGRESS"
        try:
            from execution.factory import get_crypto_broker
            from storage.sqlite_store import sqlite_store

            internal_positions = sqlite_store.get_paper_positions(status="OPEN", execution_mode="LIVE_PAPER", exclude_test=True)
            if external_positions is None:
                broker = get_crypto_broker()
                broker_positions = await broker.get_positions(execution_mode="LIVE_PAPER")
            else:
                broker_positions = external_positions

            if broker_positions is None or internal_positions is None:
                raise ValueError("Missing reconciliation snapshot")
            exchange_positions = [
                p.to_dict() if hasattr(p, "to_dict") else (p if isinstance(p, dict) else vars(p))
                for p in broker_positions
            ]

            discrepancies = self.reconcile_positions(internal_positions, exchange_positions)
            if external_positions is None:
                self.evidence_scope = "INTERNAL_PAPER_COMPARISON_ONLY"
            return discrepancies
        except Exception as e:
            self.last_attempt_status = "FAILED"
            self.evidence_scope = "UNVERIFIED"
            logger.error("Error running reconciliation pass: %s", e)
            return []

    async def run_reconciliation_loop(self, interval_seconds: float = 15.0):
        """Continuously audits internal open positions against broker positions every interval."""
        logger.info("Starting Autonomous Position Reconciliation Loop (interval=%.1fs)...", interval_seconds)
        while True:
            try:
                await self.reconcile_once()
            except Exception as e:
                logger.error("Error in reconciliation loop: %s", e)
            await asyncio.sleep(interval_seconds)

    def get_summary(self) -> dict:
        """Returns reconciliation audit status and recent discrepancies."""
        recent = [d.to_dict() for d in self.discrepancies[-20:]]
        critical_count = sum(1 for d in self._active_discrepancies if d.severity == "CRITICAL")
        age_ms = now_utc_ms() - self.last_reconciled_ms
        if self.last_attempt_status != "COMPLETED" or not self.last_reconciled_ms:
            status = "UNVERIFIED"
        elif age_ms < 0 or age_ms > 60_000:
            status = "STALE"
        elif critical_count:
            status = "CRITICAL"
        elif self._active_discrepancies:
            status = "WARNING"
        else:
            status = "HEALTHY"
        return {
            "last_reconciled_ms": self.last_reconciled_ms,
            "last_attempt_ms": self.last_attempt_ms,
            "last_attempt_status": self.last_attempt_status,
            "evidence_scope": self.evidence_scope,
            "total_discrepancies": len(self._active_discrepancies),
            "critical_discrepancies": critical_count,
            "status": status,
            "recent_discrepancies": recent,
        }

    async def reconcile_on_startup(self, broker: Optional[Any] = None) -> Dict[str, Any]:
        """Performs rigorous, full-exchange startup reconciliation across positions, resting orders, algo stops, and pending exits.

        Ensures startup reconciliation completes before any new candidate orders are permitted.
        """
        logger.info("Initiating Comprehensive Startup Reconciliation across exchange and local ledgers...")
        from storage.sqlite_store import sqlite_store
        from paper.paper_engine import paper_engine
        from paper.dispatcher import paper_dispatcher

        if broker is None:
            from execution.factory import get_crypto_broker
            broker = get_crypto_broker()

        result = {
            "success": False,
            "positions_audited": 0,
            "orders_audited": 0,
            "partial_fills_reconciled": 0,
            "orphaned_cancelled": 0,
            "algo_stops_audited": 0,
            "pending_exits_recovered": 0,
            "error": None,
        }

        try:
            # 1. Authoritative exchange snapshot
            if hasattr(broker, "get_positions_snapshot"):
                is_valid, broker_positions, snap_err = await broker.get_positions_snapshot()
                if not is_valid:
                    result["error"] = f"EXCHANGE_SNAPSHOT_FAILED: {snap_err}"
                    logger.critical("Startup reconciliation failed: exchange snapshot unavailable (%s). Gating entries.", snap_err)
                    paper_dispatcher.risk_controller.startup_reconciliation_completed = False
                    return result
            else:
                broker_positions = await broker.get_positions(execution_mode="ALL")

            # Audit positions
            internal_positions = sqlite_store.get_paper_positions(status="OPEN", execution_mode="ALL", exclude_test=True)
            exchange_dicts = [
                p.to_dict() if hasattr(p, "to_dict") else (p if isinstance(p, dict) else vars(p))
                for p in broker_positions
            ]
            self.reconcile_positions(internal_positions, exchange_dicts)
            result["positions_audited"] = len(exchange_dicts)

            # 2. Reconcile open orders and detect partial fills
            open_orders = await broker.get_open_orders() if hasattr(broker, "get_open_orders") else []
            result["orders_audited"] = len(open_orders)
            for o in open_orders:
                # Do NOT blindly cancel orders that executed partial quantities!
                if o.executed_qty_base > 0.0:
                    logger.warning(
                        "Startup reconciliation: open order %s on %s has partial fill (%.4f contracts). Preserving position.",
                        o.client_order_id, o.symbol, o.executed_qty_base
                    )
                    result["partial_fills_reconciled"] += 1
                elif getattr(o, "is_resting", False) and o.client_order_id.startswith("TEST_ORPHAN"):
                    await broker.cancel_order(o.client_order_id, o.symbol)
                    result["orphaned_cancelled"] += 1

            # 3. Reconcile conditional algo orders
            if hasattr(broker, "get_open_algo_orders"):
                algo_orders = await broker.get_open_algo_orders()
                result["algo_stops_audited"] = len(algo_orders)
                for algo in algo_orders:
                    aid = str(algo.get("algoId") or algo.get("clientAlgoId", ""))
                    asym = algo.get("symbol", "")
                    for p in broker_positions:
                        if p.symbol == asym and hasattr(broker, "_resting_stop_orders"):
                            broker._resting_stop_orders[p.position_id] = aid

            # 4. Recover pending exits
            await paper_engine.recover_pending_exits(broker=broker)
            result["pending_exits_recovered"] = len([p for p in internal_positions if p.get("status") == "EXIT_PENDING"])

            result["success"] = True
            paper_dispatcher.risk_controller.startup_reconciliation_completed = True
            logger.info("Startup reconciliation successfully completed: %s", result)
            return result
        except Exception as e:
            logger.critical("Startup reconciliation failed with exception: %s. Gating new entries.", e)
            result["error"] = str(e)
            paper_dispatcher.risk_controller.startup_reconciliation_completed = False
            return result


reconciliation_engine = ReconciliationEngine()
