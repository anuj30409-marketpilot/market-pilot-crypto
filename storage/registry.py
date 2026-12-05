"""Immutable Strategy Registry & Non-Self-Promoting State Machine.

Governs strategy lifecycle from initial research hypothesis to live capital.
Enforces the core rule:
- A strategy can NEVER promote itself.
- Promotion to PAPER_ACTIVE, LIVE_PILOT, and LIVE_APPROVED requires formal approval.
- Any risk breach or parity breakdown can immediately demote a strategy to SUSPENDED.
"""
from enum import Enum
from typing import Dict, List, Optional, Tuple
from pydantic import BaseModel, Field
import json
from core.clock import now_utc_ms


class StrategyStatus(str, Enum):
    RESEARCH = "RESEARCH"
    BACKTEST = "BACKTEST"
    OOS_TEST = "OOS_TEST"
    WALK_FORWARD = "WALK_FORWARD"
    PAPER_SHADOW = "PAPER_SHADOW"
    PAPER_ACTIVE = "PAPER_ACTIVE"
    LIVE_SHADOW = "LIVE_SHADOW"
    LIVE_PILOT = "LIVE_PILOT"
    LIVE_APPROVED = "LIVE_APPROVED"
    SUSPENDED = "SUSPENDED"


# Allowed state transitions
VALID_TRANSITIONS = {
    StrategyStatus.RESEARCH: {StrategyStatus.BACKTEST, StrategyStatus.SUSPENDED},
    StrategyStatus.BACKTEST: {StrategyStatus.OOS_TEST, StrategyStatus.RESEARCH, StrategyStatus.SUSPENDED},
    StrategyStatus.OOS_TEST: {StrategyStatus.WALK_FORWARD, StrategyStatus.RESEARCH, StrategyStatus.SUSPENDED},
    StrategyStatus.WALK_FORWARD: {StrategyStatus.PAPER_SHADOW, StrategyStatus.RESEARCH, StrategyStatus.SUSPENDED},
    StrategyStatus.PAPER_SHADOW: {StrategyStatus.PAPER_ACTIVE, StrategyStatus.RESEARCH, StrategyStatus.SUSPENDED},
    StrategyStatus.PAPER_ACTIVE: {StrategyStatus.LIVE_SHADOW, StrategyStatus.SUSPENDED},
    StrategyStatus.LIVE_SHADOW: {StrategyStatus.LIVE_PILOT, StrategyStatus.PAPER_ACTIVE, StrategyStatus.SUSPENDED},
    StrategyStatus.LIVE_PILOT: {StrategyStatus.LIVE_APPROVED, StrategyStatus.SUSPENDED},
    StrategyStatus.LIVE_APPROVED: {StrategyStatus.SUSPENDED},
    StrategyStatus.SUSPENDED: {StrategyStatus.RESEARCH},
}

# States requiring explicit Human Governance / Managing Partner signoff
GOVERNANCE_REQUIRED_STATES = {
    StrategyStatus.PAPER_ACTIVE,
    StrategyStatus.LIVE_PILOT,
    StrategyStatus.LIVE_APPROVED,
}


class StrategyDefinition(BaseModel):
    strategy_id: str
    strategy_name: str
    version: str
    hypothesis: str
    feature_version: str
    parameter_version: str
    entry_rules: Dict
    exit_rules: Dict
    risk_profile: Dict
    status: StrategyStatus = StrategyStatus.RESEARCH
    created_at_ms: int = Field(default_factory=now_utc_ms)
    approved_at_ms: Optional[int] = None
    approved_by: Optional[str] = None
    research_commit_hash: str = "HEAD"


# These ceilings scope the deployed signal version and its owning desk. A
# durable registry status can tighten, but never extend, the current rollout.
RUNTIME_STRATEGY_POLICY = {
    "STRAT_FUNDING_REVERSION_V1": ("QUANT", "1.0.0", "PARKED"),
    "STRAT_ORDERBOOK_MOMENTUM_V1": ("QUANT", "1.0.0", "PARKED"),
    "STRAT_LIQUIDATION_FADER_V1": ("QUANT", "1.0.0", "PARKED"),
    "STRAT_SWING_MOMENTUM_V1": ("QUANT", "2.0.0", "DISCOVERY"),
    "STRAT_QUANT_HTF_SQUEEZE_V1": ("QUANT", "1.0.0", "PAPER"),
    "STRAT_SUPERHUMAN_MACRO_REGIME_V1": ("OVERMIND", "1.0.0", "PAPER"),
    "STRAT_SUPERHUMAN_CROSS_VENUE_V1": ("OVERMIND", "1.0.0", "DISCOVERY"),
    "STRAT_SUPERHUMAN_VOLATILITY_EXPANSION_V1": ("OVERMIND", "1.0.0", "DISCOVERY"),
    "STRAT_SUPERHUMAN_SWING_V1": ("OVERMIND", "2.0.0", "DISCOVERY"),
}

# S4 and SH4 already emit v2.0.0 but use these v1.0.0 governance records in
# deployed databases. No other signal version may inherit this authority.
LEGACY_RUNTIME_GOVERNANCE = {
    "STRAT_SWING_MOMENTUM_V1": "1.0.0",
    "STRAT_SUPERHUMAN_SWING_V1": "1.0.0",
}


class StrategyRegistry:
    def __init__(self, sqlite_store):
        self.store = sqlite_store
        self._ensure_table()

    def _ensure_table(self):
        with self.store._get_connection() as conn:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS crypto_strategy_registry (
                strategy_id TEXT NOT NULL,
                strategy_name TEXT NOT NULL,
                version TEXT NOT NULL,
                hypothesis TEXT NOT NULL,
                feature_version TEXT NOT NULL,
                parameter_version TEXT NOT NULL,
                entry_rules_json TEXT NOT NULL,
                exit_rules_json TEXT NOT NULL,
                risk_profile_json TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at_ms INTEGER NOT NULL,
                approved_at_ms INTEGER,
                approved_by TEXT,
                research_commit_hash TEXT NOT NULL,
                PRIMARY KEY (strategy_id, version)
            );
            CREATE INDEX IF NOT EXISTS idx_strat_reg_status 
            ON crypto_strategy_registry(status);
            """)
            conn.commit()

    def register_strategy(self, defn: StrategyDefinition) -> bool:
        """Registers a new strategy definition in RESEARCH status."""
        with self.store._get_connection() as conn:
            conn.execute("""
            INSERT INTO crypto_strategy_registry (
                strategy_id, strategy_name, version, hypothesis,
                feature_version, parameter_version, entry_rules_json,
                exit_rules_json, risk_profile_json, status,
                created_at_ms, approved_at_ms, approved_by, research_commit_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(strategy_id, version) DO UPDATE SET
                hypothesis = excluded.hypothesis,
                feature_version = excluded.feature_version,
                parameter_version = excluded.parameter_version,
                entry_rules_json = excluded.entry_rules_json,
                exit_rules_json = excluded.exit_rules_json,
                risk_profile_json = excluded.risk_profile_json
            """, (
                defn.strategy_id, defn.strategy_name, defn.version, defn.hypothesis,
                defn.feature_version, defn.parameter_version,
                json.dumps(defn.entry_rules), json.dumps(defn.exit_rules),
                json.dumps(defn.risk_profile), defn.status.value,
                defn.created_at_ms, defn.approved_at_ms, defn.approved_by,
                defn.research_commit_hash,
            ))
            conn.commit()
            return True

    def transition_status(
        self,
        strategy_id: str,
        version: str,
        target_status: StrategyStatus,
        approver: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Transitions strategy status enforcing transition rules and governance."""
        with self.store._get_connection() as conn:
            row = conn.execute(
                "SELECT status FROM crypto_strategy_registry WHERE strategy_id = ? AND version = ?",
                (strategy_id, version),
            ).fetchone()
            if not row:
                return False, f"Strategy {strategy_id} v{version} not found in registry."

            current_status = StrategyStatus(row["status"])
            if target_status not in VALID_TRANSITIONS.get(current_status, set()):
                return False, f"Invalid transition from {current_status.value} to {target_status.value}."

            if target_status in GOVERNANCE_REQUIRED_STATES:
                if not approver or approver.upper() not in {"MANAGING_PARTNER", "QUANT_COMMITTEE"}:
                    return False, f"Transition to {target_status.value} requires Managing Partner / Quant Committee signoff."

            now_ms = now_utc_ms()
            approved_by = approver if target_status in GOVERNANCE_REQUIRED_STATES else None
            approved_at = now_ms if target_status in GOVERNANCE_REQUIRED_STATES else None

            conn.execute("""
            UPDATE crypto_strategy_registry
            SET status = ?, approved_at_ms = COALESCE(?, approved_at_ms), approved_by = COALESCE(?, approved_by)
            WHERE strategy_id = ? AND version = ?
            """, (target_status.value, approved_at, approved_by, strategy_id, version))
            conn.commit()
            return True, f"Successfully transitioned to {target_status.value}."

    def get_strategy(self, strategy_id: str, version: str) -> Optional[dict]:
        with self.store._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM crypto_strategy_registry WHERE strategy_id = ? AND version = ?",
                (strategy_id, version),
            ).fetchone()
            return dict(row) if row else None

    def runtime_route(self, strategy_id: str, version: str, desk: str) -> Tuple[str, Optional[str]]:
        """Return the authorized route and a rejection reason if denied."""
        spec = RUNTIME_STRATEGY_POLICY.get(strategy_id)
        if spec is None:
            return "REJECTED", "STRATEGY_NOT_REGISTERED_FOR_RUNTIME"
        owner, deployed_version, ceiling = spec
        if ceiling == "PARKED":
            return "REJECTED", f"STRATEGY_PARKED_{strategy_id}"
        if desk != owner:
            return "REJECTED", "STRATEGY_DESK_MISMATCH"
        if version != deployed_version:
            return "REJECTED", "STRATEGY_VERSION_MISMATCH"
        legacy_version = LEGACY_RUNTIME_GOVERNANCE.get(strategy_id, version)
        with self.store._get_connection() as conn:
            rows = conn.execute(
                "SELECT version, status, approved_by FROM crypto_strategy_registry "
                "WHERE strategy_id = ? AND version IN (?, ?)",
                (strategy_id, version, legacy_version),
            ).fetchall()
        if not rows:
            return "REJECTED", "STRATEGY_REGISTRY_AUTHORITY_MISSING"
        # A suspension remains a stop even when both records exist.
        if any(r["status"] == StrategyStatus.SUSPENDED.value for r in rows):
            return "REJECTED", "STRATEGY_SUSPENDED"
        by_version = {r["version"]: r for r in rows}
        authority = by_version.get(version) or by_version.get(legacy_version)
        status = authority["status"]
        if ceiling == "DISCOVERY":
            if status not in (StrategyStatus.PAPER_SHADOW.value, StrategyStatus.PAPER_ACTIVE.value):
                return "REJECTED", f"STRATEGY_STATUS_{status}"
            return "DISCOVERY", None
        if status != StrategyStatus.PAPER_ACTIVE.value:
            return "REJECTED", f"STRATEGY_STATUS_{status}"
        if (authority["approved_by"] or "").upper() not in {"MANAGING_PARTNER", "QUANT_COMMITTEE"}:
            return "REJECTED", "STRATEGY_PAPER_APPROVAL_MISSING"
        return "PAPER", None

    def get_active_strategies(self, status: Optional[StrategyStatus] = None) -> List[dict]:
        with self.store._get_connection() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM crypto_strategy_registry WHERE status = ?",
                    (status.value,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM crypto_strategy_registry WHERE status IN ('PAPER_ACTIVE', 'LIVE_SHADOW', 'LIVE_PILOT', 'LIVE_APPROVED')"
                ).fetchall()
            return [dict(r) for r in rows]


from storage.sqlite_store import sqlite_store
strategy_registry = StrategyRegistry(sqlite_store)

