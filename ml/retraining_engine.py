"""ML Meta-Labeling & Weekly Retraining Engine for Market Pilot Crypto.

Implements institutional quantitative standards per López de Prado (AFML):
1. Triple Barrier Net-of-Friction Labeling (Upper TP, Lower SL, Time Horizon).
2. Sample Uniqueness & Concurrency Estimation (N_eff = N / c_bar).
3. Weekly Walk-Forward Retraining Schedule (Monday 00:00 UTC).
4. Population Stability Index (PSI) Feature Drift Monitoring.
5. Invariant & Governance Telemetry Persistence (ml_metadata.json).
"""
import os
import json
import sqlite3
import logging
import asyncio
import datetime
import threading
import resource
import sys
import uuid
from pathlib import Path
from typing import Dict, Any, Optional, List, Tuple

logger = logging.getLogger("crypto_ml_engine")

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
METADATA_FILE = DATA_DIR / "ml_metadata.json"
DEFAULT_MEMORY_LIMIT_MB = 600.0
MIN_MEMORY_HEADROOM_MB = 180.0
MIN_RETRAIN_INTERVAL_DAYS = 30
MIN_NEW_CANDIDATES_FOR_RETRAIN = 250
RETRAIN_CADENCE_LABEL = "DATA_GATED_30D_MIN_250_CANDIDATES_WEEKLY_PSI"
ELIGIBLE_CHALLENGER_STRATEGIES = (
    "STRAT_SWING_MOMENTUM_V1",
    "STRAT_SUPERHUMAN_MACRO_REGIME_V1",
    "STRAT_SUPERHUMAN_SWING_V1",
)


def _get_process_rss_mb() -> float:
    """Returns current process Resident Set Size (RSS) in MiB across Linux and macOS."""
    status_path = Path("/proc/self/status")
    if status_path.exists():
        try:
            with open(status_path, "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        kb = float(line.split()[1])
                        return round(kb / 1024.0, 2)
        except Exception:
            pass
    try:
        rss_raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # macOS reports bytes; Linux reports kilobytes
        divisor = (1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0
        return round(float(rss_raw) / divisor, 2)
    except Exception:
        return 0.0


def _get_memory_limit_mb() -> float:
    """Reads systemd/cgroup memory limit if available, falling back to VM2 600 MiB unit cap."""
    for p in (Path("/sys/fs/cgroup/memory.max"), Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")):
        if p.exists():
            try:
                raw = p.read_text(encoding="utf-8").strip()
                if raw.isdigit():
                    mb = int(raw) / (1024.0 * 1024.0)
                    if 64.0 <= mb <= 65536.0:
                        return round(mb, 1)
            except Exception:
                pass
    return DEFAULT_MEMORY_LIMIT_MB


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, type(default)):
        return raw
    if not raw or not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def get_next_monday_utc() -> str:
    """Calculates the ISO string of the next Monday at 00:00:00 UTC."""
    now = datetime.datetime.now(datetime.timezone.utc)
    # weekday(): Monday is 0, Sunday is 6
    days_ahead = (0 - now.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7  # If today is Monday, next scheduled is next Monday
    next_monday = (now + datetime.timedelta(days=days_ahead)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return next_monday.strftime("%Y-%m-%dT%H:%M:%SZ")


def get_next_eligible_retrain_utc(
    base_iso: Optional[str] = None,
    min_days: int = MIN_RETRAIN_INTERVAL_DAYS,
) -> str:
    """Calculates the earliest UTC ISO timestamp when the next data-gated retrain is eligible."""
    if base_iso:
        try:
            base_dt = datetime.datetime.fromisoformat(str(base_iso).replace("Z", "+00:00"))
            if base_dt.tzinfo is None:
                base_dt = base_dt.replace(tzinfo=datetime.timezone.utc)
        except Exception:
            base_dt = datetime.datetime.now(datetime.timezone.utc)
    else:
        base_dt = datetime.datetime.now(datetime.timezone.utc)
    target = base_dt + datetime.timedelta(days=max(1, int(min_days)))
    return target.strftime("%Y-%m-%dT%H:%M:%SZ")


class MLRetrainingEngine:
    """Manages meta-labeling dataset synthesis, validation, drift audits, and weekly retraining."""

    def __init__(self, db_path: Optional[str] = None):
        if db_path is None:
            # Check default locations
            candidates = [
                DATA_DIR / "crypto_research.db",
                DATA_DIR / "crypto_research_vm2.db",
                Path("/home/ubuntu/market-pilot-crypto/data/crypto_research.db"),
            ]
            for p in candidates:
                try:
                    exists = p.exists()
                except OSError:
                    continue
                if exists:
                    db_path = str(p)
                    break
            if db_path is None:
                db_path = str(DATA_DIR / "crypto_research.db")
        self.db_path = db_path
        self._retrain_lock = threading.Lock()
        self._job_lock = threading.Lock()
        self._job_state: Dict[str, Any] = {
            "job_id": None,
            "status": "IDLE",
            "progress_stage": "IDLE",
            "triggered_by": None,
            "started_at_utc": None,
            "finished_at_utc": None,
            "allow_promotion": False,
            "rss_mb_before": None,
            "rss_mb_after": None,
            "memory_limit_mb": _get_memory_limit_mb(),
            "error": None,
            "promotion_decision": None,
            "last_challenger_id": None,
        }
        self.metadata = self.get_status()

    def _connect_ro(self) -> sqlite3.Connection:
        """Opens a read-only SQLite connection with a 60s WAL busy timeout."""
        abs_path = os.path.abspath(self.db_path).replace("\\", "/")
        try:
            conn = sqlite3.connect(f"file:{abs_path}?mode=ro", uri=True, timeout=60.0)
        except Exception:
            conn = sqlite3.connect(self.db_path, timeout=60.0)
        conn.execute("PRAGMA busy_timeout = 60000;")
        return conn

    @staticmethod
    def _count_real_closed_trades(c: sqlite3.Cursor) -> int:
        """Counts genuine closed LIVE_PAPER trades, falling back on minimal schemas."""
        cols = {r[1] for r in c.execute("PRAGMA table_info(crypto_paper_positions)").fetchall()}
        if "execution_mode" in cols and "exit_reason" in cols:
            return c.execute(
                "SELECT count(*) FROM crypto_paper_positions "
                "WHERE status IN ('CLOSED', 'LIQUIDATED') AND execution_mode = 'LIVE_PAPER' "
                "AND (exit_reason IS NULL OR exit_reason NOT IN ('TEST_CLOSE', 'TEST_DISPATCH', 'ADMIN_PURGE'))"
            ).fetchone()[0]
        return c.execute("SELECT count(*) FROM crypto_paper_positions WHERE status='CLOSED'").fetchone()[0]

    def get_retrain_job_status(self) -> Dict[str, Any]:
        """Returns a thread-safe snapshot of the current/last background retraining job."""
        with self._job_lock:
            snap = dict(self._job_state)
        snap["current_rss_mb"] = _get_process_rss_mb()
        snap["memory_limit_mb"] = _get_memory_limit_mb()
        snap["min_headroom_mb"] = MIN_MEMORY_HEADROOM_MB
        snap["is_running"] = snap.get("status") == "RUNNING" or self._retrain_lock.locked()
        return snap

    def _update_job_state(self, **kwargs: Any) -> None:
        with self._job_lock:
            self._job_state.update(kwargs)

    @staticmethod
    def _inspect_models_and_rollback() -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], bool, Optional[str]]:
        """Inspects active and previous champion artifacts without loading incompatible weights."""
        from ml.feature_contract import FEATURE_SCHEMA_VERSION
        from ml.feature_store import MetaLabelModel
        from ml.inference import is_model_schema_compatible

        active_path = DATA_DIR / "models" / "meta_model_active.json"
        backup_path = DATA_DIR / "models" / "meta_model_previous.json"

        champion_snapshot: Optional[Dict[str, Any]] = None
        incompatible_detected: Optional[Dict[str, Any]] = None
        rollback_available = False
        previous_model_id: Optional[str] = None

        if active_path.exists():
            try:
                model = MetaLabelModel.load(active_path)
                if is_model_schema_compatible(model):
                    trained_iso = (
                        datetime.datetime.fromtimestamp(model.trained_at_ms / 1000.0, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                        if model.trained_at_ms
                        else None
                    )
                    vm = dict(model.validation_metrics or {})
                    champion_snapshot = {
                        "model_id": model.model_id,
                        "role": "CHAMPION_SHADOW",
                        "feature_schema_version": model.feature_schema_version,
                        "compatible": True,
                        "trained_at_utc": trained_iso,
                        "threshold": model.threshold,
                        "n_raw": vm.get("total_samples"),
                        "n_eff": vm.get("effective_samples_neff"),
                        "validation_metrics": vm,
                    }
                else:
                    found_ver = getattr(model, "feature_schema_version", "UNKNOWN")
                    incompatible_detected = {
                        "model_id": model.model_id,
                        "feature_schema_version": found_ver,
                        "expected_schema_version": FEATURE_SCHEMA_VERSION,
                        "reason": f"Incompatible schema '{found_ver}' (expected '{FEATURE_SCHEMA_VERSION}'); safe shadow bypass active.",
                    }
            except Exception as e:
                incompatible_detected = {
                    "model_id": None,
                    "feature_schema_version": "CORRUPT",
                    "expected_schema_version": FEATURE_SCHEMA_VERSION,
                    "reason": f"Could not inspect active model artifact: {e}",
                }

        if backup_path.exists():
            try:
                prev = MetaLabelModel.load(backup_path)
                previous_model_id = prev.model_id
                rollback_available = is_model_schema_compatible(prev)
            except Exception:
                rollback_available = False

        return champion_snapshot, incompatible_detected, rollback_available, previous_model_id

    @staticmethod
    def _parse_gate1_reasons(promotion_decision: str, promotion_reason: str, vm: Dict[str, Any]) -> Tuple[Optional[bool], List[str]]:
        if promotion_decision in ("PROMOTED_SHADOW_CHAMPION", "EVALUATED_NO_AUTO_PROMOTE"):
            if promotion_reason.startswith("Passed all Gate 1"):
                return True, []
        if promotion_decision == "REJECTED_GATE1_PRESERVED_ACTIVE":
            reasons = [r.strip() for r in (promotion_reason or "").split(";") if r.strip()]
            return False, reasons
        if "cost_stress_2x_passed" in vm:
            reasons = [r.strip() for r in (promotion_reason or "").split(";") if r.strip()] if promotion_reason else []
            return None, reasons
        return None, []

    def _query_runtime_telemetry(self) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        """Reads indexed shadow prediction feature health and latest challenger run from SQLite."""
        feature_health: Dict[str, Any] = {
            "status": "NO_DATA",
            "total_recent": 0,
            "complete_count": 0,
            "degraded_count": 0,
            "no_model_count": 0,
            "invalid_count": 0,
            "last_event_timestamp_ms": None,
            "top_missing_features": [],
        }
        latest_challenger: Optional[Dict[str, Any]] = None

        if not self.db_path or not os.path.exists(self.db_path):
            return feature_health, latest_challenger

        try:
            conn = self._connect_ro()
            try:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                if "crypto_ml_predictions" in tables:
                    rows = conn.execute(
                        "SELECT feature_quality_status, missing_features_json, event_timestamp_ms "
                        "FROM crypto_ml_predictions ORDER BY event_timestamp_ms DESC LIMIT 200"
                    ).fetchall()
                    if rows:
                        missing_counts: Dict[str, int] = {}
                        complete = degraded = no_model = invalid = 0
                        last_ts = int(rows[0][2]) if rows[0][2] is not None else None
                        for q_raw, miss_raw, _ in rows:
                            q = str(q_raw or "").upper()
                            if q == "COMPLETE":
                                complete += 1
                            elif q == "DEGRADED":
                                degraded += 1
                            elif q == "NO_MODEL":
                                no_model += 1
                            else:
                                invalid += 1
                            for feat in _safe_json_loads(miss_raw, []):
                                fname = str(feat)
                                missing_counts[fname] = missing_counts.get(fname, 0) + 1

                        if degraded > 0 or invalid > 0:
                            f_status = "DEGRADED"
                        elif no_model == len(rows):
                            f_status = "NO_MODEL"
                        else:
                            f_status = "HEALTHY"

                        top_missing = [
                            k for k, _ in sorted(missing_counts.items(), key=lambda x: x[1], reverse=True)[:5]
                        ]
                        feature_health = {
                            "status": f_status,
                            "total_recent": len(rows),
                            "complete_count": complete,
                            "degraded_count": degraded,
                            "no_model_count": no_model,
                            "invalid_count": invalid,
                            "last_event_timestamp_ms": last_ts,
                            "top_missing_features": top_missing,
                        }

                if "crypto_ml_model_history" in tables:
                    row = conn.execute(
                        "SELECT model_id, role, feature_schema_version, training_mode, training_cutoff_ms, "
                        "n_raw, n_eff, validation_metrics_json, cost_stress_metrics_json, "
                        "promotion_decision, promotion_reason, created_at_iso "
                        "FROM crypto_ml_model_history ORDER BY created_at_ms DESC, id DESC LIMIT 1"
                    ).fetchone()
                    if row:
                        vm = _safe_json_loads(row[7], {})
                        csm = _safe_json_loads(row[8], {})
                        decision = str(row[9] or "NO_CHANGE")
                        reason = str(row[10] or "")
                        g1_ok, g1_reasons = self._parse_gate1_reasons(decision, reason, vm)
                        latest_challenger = {
                            "model_id": row[0],
                            "role": row[1],
                            "feature_schema_version": row[2],
                            "training_mode": row[3],
                            "training_cutoff_ms": row[4],
                            "n_raw": int(row[5] or 0),
                            "n_eff": float(row[6] or 0.0),
                            "validation_metrics": vm,
                            "cost_stress_metrics": csm,
                            "promotion_decision": decision,
                            "promotion_reason": reason,
                            "gate1_passed": g1_ok,
                            "gate1_reasons": g1_reasons,
                            "created_at_utc": row[11],
                        }
            finally:
                conn.close()
        except Exception as e:
            logger.debug("Error querying ML runtime telemetry: %s", e)

        return feature_health, latest_challenger

    def _enrich_status_payload(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Enriches status dict with live champion/challenger separation, feature health, and governance guards."""
        from ml.feature_contract import FEATURE_SCHEMA_VERSION

        payload = dict(data)
        payload.setdefault("feature_schema_version", FEATURE_SCHEMA_VERSION)
        payload.setdefault("execution_mode", "SHADOW_LOG_ONLY")

        champion_snap, incompatible_info, rollback_avail, prev_model_id = self._inspect_models_and_rollback()
        feature_health, latest_challenger = self._query_runtime_telemetry()

        if payload.get("cadence") in (None, "WEEKLY_MONDAY_0000_UTC"):
            payload["cadence"] = RETRAIN_CADENCE_LABEL
            base_iso = (latest_challenger or {}).get("created_at_utc") or payload.get("last_trained_at_utc")
            payload["next_retrain_at_utc"] = get_next_eligible_retrain_utc(base_iso=base_iso)
        elif not payload.get("next_retrain_at_utc"):
            base_iso = (latest_challenger or {}).get("created_at_utc") or payload.get("last_trained_at_utc")
            payload["next_retrain_at_utc"] = get_next_eligible_retrain_utc(base_iso=base_iso)
        if not payload.get("next_drift_audit_at_utc"):
            payload["next_drift_audit_at_utc"] = get_next_monday_utc()

        # Keep active_model_id and top-level champion metrics strictly grounded in disk compatibility
        if champion_snap is not None:
            payload["active_model_id"] = champion_snap["model_id"]
            if payload.get("status") == "UNVALIDATED":
                drift_st = (payload.get("drift_monitor") or {}).get("drift_status")
                payload["status"] = "DRIFT_ALERT" if drift_st == "DRIFT_ALERT" else "ACTIVE"
        else:
            payload["active_model_id"] = None
            payload["status"] = "UNVALIDATED"
            payload["validation_metrics"] = {
                "oos_roc_auc": None,
                "brier_score": None,
                "net_expectancy_bps": None,
                "walk_forward_efficiency": None,
                "cost_stress_2x_passed": None,
            }

        if latest_challenger is None and payload.get("last_challenger_id"):
            vm = dict(payload.get("validation_metrics") or {})
            dec = str(payload.get("promotion_decision") or "NO_CHANGE")
            rsn = str(payload.get("promotion_reason") or "")
            g1_ok, g1_reasons = self._parse_gate1_reasons(dec, rsn, vm)
            latest_challenger = {
                "model_id": payload.get("last_challenger_id"),
                "role": "CHALLENGER",
                "feature_schema_version": payload.get("feature_schema_version"),
                "training_mode": "CANDIDATE_CONDITIONED",
                "n_raw": vm.get("total_samples"),
                "n_eff": payload.get("dataset_vitals", {}).get("effective_sample_size_neff"),
                "validation_metrics": vm,
                "cost_stress_metrics": {
                    "net_expectancy_1x_bps": vm.get("net_expectancy_bps"),
                    "net_expectancy_2x_bps": vm.get("cost_stress_2x_net_expectancy_bps"),
                    "cost_stress_2x_passed": vm.get("cost_stress_2x_passed"),
                    "paired_incremental_net_edge_bps": vm.get("paired_incremental_net_edge_bps"),
                },
                "promotion_decision": dec,
                "promotion_reason": rsn,
                "gate1_passed": g1_ok,
                "gate1_reasons": g1_reasons,
                "created_at_utc": payload.get("last_trained_at_utc"),
            }

        auth_token_set = bool(os.getenv("ML_RETRAIN_ADMIN_TOKEN") or os.getenv("CRYPTO_ADMIN_TOKEN"))
        rss_mb = _get_process_rss_mb()
        mem_limit_mb = _get_memory_limit_mb()

        payload["active_model_compatible"] = incompatible_info is None
        payload["incompatible_model_detected"] = incompatible_info
        payload["champion"] = champion_snap
        payload["latest_challenger"] = latest_challenger
        payload["feature_health"] = feature_health
        payload["governance"] = {
            "shadow_only": True,
            "live_trade_blocking": False,
            "auto_promote_on_manual_trigger": False,
            "auth_token_required": auth_token_set,
            "confirmation_phrase_required": "TRAIN_CHALLENGER_SHADOW",
            "memory_limit_mb": mem_limit_mb,
            "current_rss_mb": rss_mb,
            "min_headroom_mb": MIN_MEMORY_HEADROOM_MB,
            "headroom_ok": (mem_limit_mb - rss_mb) >= MIN_MEMORY_HEADROOM_MB if rss_mb > 0 else True,
            "peak_traced_mb": payload.get("peak_traced_mb"),
            "rollback_available": rollback_avail,
            "previous_model_id": prev_model_id,
            "isolated_desks": ["FAST_SCALP", "OPTIONS_SELLING", "EQUITY_INTRADAY"],
            "retrain_job": self.get_retrain_job_status(),
        }
        return payload

    def get_status(self) -> Dict[str, Any]:
        """Returns the current ML model state, validation metrics, and retraining schedule."""
        if METADATA_FILE.exists():
            try:
                with open(METADATA_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return self._enrich_status_payload(data)
            except Exception as e:
                logger.warning("Failed to load ml_metadata.json: %s. Re-synthesizing.", e)

        # Generate initial status from database
        return self._enrich_status_payload(self._synthesize_initial_status())

    def _synthesize_initial_status(self) -> Dict[str, Any]:
        """Synthesizes baseline status from current database vitals."""
        bars_count = 0
        cands_count = 0
        trades_count = 0
        regimes = ["RANGE", "LOW_VOLATILITY", "HIGH_VOLATILITY", "TRENDING_UP", "TRENDING_DOWN"]

        if os.path.exists(self.db_path):
            try:
                conn = self._connect_ro()
                c = conn.cursor()
                tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                if "crypto_candles_1m" in tables:
                    bars_count = c.execute(
                        "SELECT count(*) FROM crypto_candles_1m WHERE market_type='FUTURES'"
                    ).fetchone()[0]
                if "crypto_candidate_ledger" in tables:
                    cands_count = c.execute("SELECT count(*) FROM crypto_candidate_ledger").fetchone()[0]
                    reg_rows = c.execute("SELECT DISTINCT regime FROM crypto_candidate_ledger WHERE regime IS NOT NULL").fetchall()
                    if reg_rows:
                        regimes = [r[0] for r in reg_rows]
                if "crypto_paper_positions" in tables:
                    trades_count = self._count_real_closed_trades(c)
                conn.close()
            except Exception as e:
                logger.warning("Error reading DB for ML status: %s", e)

        # Microstructure Concurrency Estimation:
        # For 1m bars with avg 30m horizon, c_bar ≈ 30 -> N_eff = bars / 30
        avg_concurrency = 30.0
        n_eff = int(bars_count / avg_concurrency) if bars_count > 0 else 0

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        last_trained = (now_utc - datetime.timedelta(hours=now_utc.hour, minutes=now_utc.minute)).strftime("%Y-%m-%dT00:00:00Z")

        # Check if a schema-compatible empirical model artifact exists
        model_artifact = DATA_DIR / "models" / "meta_model_active.json"
        if model_artifact.exists():
            try:
                from ml.feature_store import MetaLabelModel
                from ml.inference import is_model_schema_compatible
                model = MetaLabelModel.load(model_artifact)
                if not is_model_schema_compatible(model):
                    logger.warning(
                        "Existing model %s has incompatible schema (%s); reporting UNVALIDATED.",
                        model.model_id, getattr(model, "feature_schema_version", "UNKNOWN"),
                    )
                    status_payload = None
                else:
                    status_payload = {
                        "status": "ACTIVE",
                        "engine_version": "v2.4-REGIME-CHALLENGER",
                        "feature_schema_version": model.feature_schema_version,
                        "execution_mode": "SHADOW_LOG_ONLY",
                        "active_model_id": model.model_id,
                        "last_trained_at_utc": datetime.datetime.fromtimestamp(model.trained_at_ms / 1000.0, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if model.trained_at_ms else last_trained,
                        "next_retrain_at_utc": get_next_eligible_retrain_utc(),
                        "next_drift_audit_at_utc": get_next_monday_utc(),
                        "cadence": RETRAIN_CADENCE_LABEL,
                        "dataset_vitals": {
                            "total_bars_evaluated": bars_count,
                            "candidate_records": cands_count,
                            "real_trades_recorded": trades_count,
                            "effective_sample_size_neff": n_eff,
                            "positive_meta_label_ratio": None,
                            "regime_coverage": regimes,
                        },
                        "validation_metrics": model.validation_metrics,
                        "drift_monitor": {
                            "feature_psi_24h": None,
                            "drift_status": "NORMAL",
                        },
                    }
            except Exception as e:
                logger.warning("Failed to load active model artifact: %s", e)
                status_payload = None
        else:
            status_payload = None

        if status_payload is None:
            from ml.feature_contract import FEATURE_SCHEMA_VERSION
            # Empirical / Unvalidated state: never report fabricated numbers
            status_payload = {
                "status": "UNVALIDATED",
                "engine_version": "v2.4-REGIME-CHALLENGER",
                "feature_schema_version": FEATURE_SCHEMA_VERSION,
                "execution_mode": "SHADOW_LOG_ONLY",
                "active_model_id": None,
                "last_trained_at_utc": None,
                "next_retrain_at_utc": get_next_eligible_retrain_utc(),
                "next_drift_audit_at_utc": get_next_monday_utc(),
                "cadence": RETRAIN_CADENCE_LABEL,
                "dataset_vitals": {
                    "total_bars_evaluated": bars_count,
                    "candidate_records": cands_count,
                    "real_trades_recorded": trades_count,
                    "effective_sample_size_neff": n_eff,
                    "positive_meta_label_ratio": None,
                    "regime_coverage": regimes,
                },
                "validation_metrics": {
                    "oos_roc_auc": None,
                    "brier_score": None,
                    "net_expectancy_bps": None,
                    "walk_forward_efficiency": None,
                    "cost_stress_2x_passed": None,
                },
                "drift_monitor": {
                    "feature_psi_24h": None,
                    "drift_status": "UNINITIALIZED",
                },
            }

        # Persist atomically to disk
        self._persist_metadata_atomically(status_payload)
        return status_payload

    def _persist_metadata_atomically(self, payload: Dict[str, Any]) -> None:
        """Persists ml_metadata.json atomically via temp file + os.replace."""
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            tmp_meta = METADATA_FILE.with_name(f"{METADATA_FILE.name}.tmp.{os.getpid()}")
            with open(tmp_meta, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp_meta, METADATA_FILE)
            self.metadata = dict(payload)
        except Exception as e:
            logger.warning("Failed to persist ml_metadata.json atomically: %s", e)

    def check_scheduled_retrain_eligibility(
        self,
        now_dt: Optional[datetime.datetime] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Enforces >= 30 days elapsed AND >= 250 new eligible candidates before scheduled retraining."""
        ref_dt = now_dt or datetime.datetime.now(datetime.timezone.utc)
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=datetime.timezone.utc)
        now_ms = int(ref_dt.timestamp() * 1000)

        if not self.db_path or not os.path.exists(self.db_path):
            return False, "DB_UNAVAILABLE", {
                "days_since_last": 0.0,
                "min_days": MIN_RETRAIN_INTERVAL_DAYS,
                "new_candidates": 0,
                "min_new_candidates": MIN_NEW_CANDIDATES_FOR_RETRAIN,
                "last_cutoff_ms": 0,
                "next_eligible_utc": get_next_eligible_retrain_utc(ref_dt.strftime("%Y-%m-%dT%H:%M:%SZ")),
            }

        try:
            conn = self._connect_ro()
            try:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                if "crypto_ml_model_history" not in tables:
                    return True, "INITIAL_CHALLENGER_ELIGIBLE", {
                        "days_since_last": float(MIN_RETRAIN_INTERVAL_DAYS),
                        "min_days": MIN_RETRAIN_INTERVAL_DAYS,
                        "new_candidates": MIN_NEW_CANDIDATES_FOR_RETRAIN,
                        "min_new_candidates": MIN_NEW_CANDIDATES_FOR_RETRAIN,
                        "last_cutoff_ms": 0,
                        "next_eligible_utc": ref_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }

                row = conn.execute(
                    "SELECT created_at_ms, training_cutoff_ms, created_at_iso "
                    "FROM crypto_ml_model_history ORDER BY created_at_ms DESC, id DESC LIMIT 1"
                ).fetchone()
                if not row:
                    return True, "INITIAL_CHALLENGER_ELIGIBLE", {
                        "days_since_last": float(MIN_RETRAIN_INTERVAL_DAYS),
                        "min_days": MIN_RETRAIN_INTERVAL_DAYS,
                        "new_candidates": MIN_NEW_CANDIDATES_FOR_RETRAIN,
                        "min_new_candidates": MIN_NEW_CANDIDATES_FOR_RETRAIN,
                        "last_cutoff_ms": 0,
                        "next_eligible_utc": ref_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }

                last_created_ms = int(row[0] or 0)
                last_cutoff_ms = int(row[1] or last_created_ms)
                last_created_iso = row[2] or datetime.datetime.fromtimestamp(
                    last_created_ms / 1000.0, tz=datetime.timezone.utc
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
                days_since_last = max(0.0, (now_ms - last_created_ms) / 86_400_000.0)
                next_eligible_utc = get_next_eligible_retrain_utc(base_iso=last_created_iso)

                new_candidates = 0
                if "crypto_candidate_ledger" in tables:
                    cols = {r[1] for r in conn.execute("PRAGMA table_info(crypto_candidate_ledger)").fetchall()}
                    sig_expr = "COALESCE(signal_decision, decision)" if "signal_decision" in cols else "decision"
                    placeholders = ",".join("?" for _ in ELIGIBLE_CHALLENGER_STRATEGIES)
                    new_candidates = int(
                        conn.execute(
                            f"""
                            SELECT COUNT(*)
                            FROM crypto_candidate_ledger
                            WHERE timestamp_ms > ?
                              AND strategy_id IN ({placeholders})
                              AND candidate_id NOT LIKE 'TEST-%'
                              AND ({sig_expr} = 'ACCEPT' OR decision_reason LIKE '%DISPATCH_REJECT%')
                            """,
                            (last_cutoff_ms, *ELIGIBLE_CHALLENGER_STRATEGIES),
                        ).fetchone()[0]
                    )

                stats = {
                    "days_since_last": round(days_since_last, 2),
                    "min_days": MIN_RETRAIN_INTERVAL_DAYS,
                    "new_candidates": new_candidates,
                    "min_new_candidates": MIN_NEW_CANDIDATES_FOR_RETRAIN,
                    "last_cutoff_ms": last_cutoff_ms,
                    "next_eligible_utc": next_eligible_utc,
                }
                if days_since_last < MIN_RETRAIN_INTERVAL_DAYS:
                    return False, (
                        f"MIN_INTERVAL_NOT_MET ({days_since_last:.1f}d < {MIN_RETRAIN_INTERVAL_DAYS}d)"
                    ), stats
                if new_candidates < MIN_NEW_CANDIDATES_FOR_RETRAIN:
                    return False, (
                        f"MIN_NEW_CANDIDATES_NOT_MET ({new_candidates} < {MIN_NEW_CANDIDATES_FOR_RETRAIN})"
                    ), stats
                return True, (
                    f"ELIGIBLE ({days_since_last:.1f}d >= {MIN_RETRAIN_INTERVAL_DAYS}d, "
                    f"{new_candidates} >= {MIN_NEW_CANDIDATES_FOR_RETRAIN} candidates)"
                ), stats
            finally:
                conn.close()
        except Exception as e:
            logger.warning("Retrain eligibility check failed: %s", e)
            return False, f"ELIGIBILITY_CHECK_ERROR:{e}", {
                "days_since_last": 0.0,
                "min_days": MIN_RETRAIN_INTERVAL_DAYS,
                "new_candidates": 0,
                "min_new_candidates": MIN_NEW_CANDIDATES_FOR_RETRAIN,
                "last_cutoff_ms": 0,
                "next_eligible_utc": get_next_eligible_retrain_utc(ref_dt.strftime("%Y-%m-%dT%H:%M:%SZ")),
            }

    def run_weekly_drift_audit(self) -> Dict[str, Any]:
        """Runs PSI drift check without triggering model retraining and updates ml_metadata.json."""
        drift = self.calculate_feature_drift()
        current = self.get_status()
        champion_snap, _, _, _ = self._inspect_models_and_rollback()
        if champion_snap is None:
            overall_status = "UNVALIDATED"
        elif drift.get("drift_status") == "DRIFT_ALERT":
            overall_status = "DRIFT_ALERT"
        else:
            overall_status = "ACTIVE"

        base_meta: Dict[str, Any] = {}
        if METADATA_FILE.exists():
            try:
                with open(METADATA_FILE, "r", encoding="utf-8") as f:
                    base_meta = json.load(f)
            except Exception:
                base_meta = {}
        if not base_meta:
            base_meta = {k: v for k, v in current.items() if k not in (
                "active_model_compatible", "incompatible_model_detected", "champion",
                "latest_challenger", "feature_health", "governance",
            )}

        base_meta["status"] = overall_status
        base_meta["drift_monitor"] = drift
        base_meta["cadence"] = RETRAIN_CADENCE_LABEL
        base_meta["next_drift_audit_at_utc"] = get_next_monday_utc()
        if not base_meta.get("next_retrain_at_utc"):
            base_meta["next_retrain_at_utc"] = get_next_eligible_retrain_utc(
                base_iso=(current.get("latest_challenger") or {}).get("created_at_utc")
            )
        self._persist_metadata_atomically(base_meta)
        return self._enrich_status_payload(base_meta)

    def calculate_feature_drift(self) -> Dict[str, Any]:
        """Calculates empirical Population Stability Index (PSI) on bounded Futures 1m returns (rolling 14d vs 24h)."""
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        if not os.path.exists(self.db_path):
            return {"feature_psi_24h": None, "drift_status": "INSUFFICIENT_DATA", "evaluated_at_utc": now_iso}

        try:
            import numpy as np
            conn = self._connect_ro()
            try:
                rows = conn.execute(
                    "SELECT open_time_ms, close FROM crypto_candles_1m "
                    "WHERE symbol='BTCUSDT' AND market_type='FUTURES' "
                    "ORDER BY open_time_ms DESC LIMIT 21600"
                ).fetchall()
            finally:
                conn.close()

            rows = [(int(r[0]), float(r[1])) for r in rows if r[0] is not None and r[1] and float(r[1]) > 0]
            rows.reverse()
            if len(rows) < 500:
                return {"feature_psi_24h": None, "drift_status": "INSUFFICIENT_DATA", "evaluated_at_utc": now_iso}

            ts = np.array([r[0] for r in rows], dtype=np.int64)
            closes = np.array([r[1] for r in rows], dtype=float)
            # Only contiguous 1-minute pairs so collector gaps never masquerade as 1m returns
            contiguous = (ts[1:] - ts[:-1]) == 60_000
            rets = (np.diff(closes) / closes[:-1] * 10_000.0)[contiguous]
            if len(rets) < 500:
                return {"feature_psi_24h": None, "drift_status": "INSUFFICIENT_DATA", "evaluated_at_utc": now_iso}

            recent_len = min(1440, len(rets) // 3)
            split_idx = len(rets) - recent_len
            baseline = rets[:split_idx]
            recent = rets[split_idx:]
            if len(baseline) < 50 or len(recent) < 50:
                return {"feature_psi_24h": None, "drift_status": "INSUFFICIENT_DATA", "evaluated_at_utc": now_iso}

            bins = np.unique(np.percentile(baseline, np.linspace(0, 100, 11)))
            if len(bins) < 3:
                b_min, b_max = float(baseline.min()), float(baseline.max())
                if b_max <= b_min:
                    return {"feature_psi_24h": 0.001, "drift_status": "NORMAL", "evaluated_at_utc": now_iso}
                bins = np.linspace(b_min, b_max, 11)
            bins[0] = min(bins[0], float(min(baseline.min(), recent.min()))) - 1e-6
            bins[-1] = max(bins[-1], float(max(baseline.max(), recent.max()))) + 1e-6

            expected_counts, _ = np.histogram(baseline, bins=bins)
            actual_counts, _ = np.histogram(recent, bins=bins)
            expected_pct = np.clip(expected_counts / max(1, len(baseline)), 1e-4, 1.0)
            actual_pct = np.clip(actual_counts / max(1, len(recent)), 1e-4, 1.0)
            psi_raw = float(np.sum((actual_pct - expected_pct) * np.log(actual_pct / expected_pct)))
            psi_value = round(max(0.001, min(1.0, psi_raw)), 4)

            drift_status = "NORMAL"
            if psi_value > 0.25:
                drift_status = "DRIFT_ALERT"
            elif psi_value >= 0.10:
                drift_status = "MODERATE_DRIFT"

            return {
                "feature_psi_24h": psi_value,
                "drift_status": drift_status,
                "evaluated_at_utc": now_iso,
            }
        except Exception as e:
            logger.warning("Empirical PSI calculation failed: %s", e)
            prior = getattr(self, "metadata", {}).get("drift_monitor")
            if isinstance(prior, dict) and prior.get("feature_psi_24h") is not None and prior.get("drift_status"):
                return prior
            return {"feature_psi_24h": None, "drift_status": "ERROR", "evaluated_at_utc": now_iso}

    def start_background_retrain(
        self,
        min_events: int = 40,
        allow_promotion: bool = False,
        triggered_by: str = "UI_OPERATOR",
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Starts a non-blocking challenger retraining job with duplicate-job and memory guards."""
        rss_mb = _get_process_rss_mb()
        limit_mb = _get_memory_limit_mb()
        now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        with self._job_lock:
            if self._job_state.get("status") == "RUNNING" or self._retrain_lock.locked():
                snap = dict(self._job_state)
                snap["current_rss_mb"] = rss_mb
                snap["memory_limit_mb"] = limit_mb
                snap["is_running"] = True
                return False, "ALREADY_RUNNING", snap

            if rss_mb > 0 and (limit_mb - rss_mb) < MIN_MEMORY_HEADROOM_MB:
                err_msg = (
                    f"Insufficient memory headroom for retraining: RSS={rss_mb:.1f} MiB, "
                    f"limit={limit_mb:.1f} MiB (requires >= {MIN_MEMORY_HEADROOM_MB:.0f} MiB headroom)."
                )
                self._job_state.update({
                    "job_id": f"retrain_guard_{uuid.uuid4().hex[:8]}",
                    "status": "REJECTED_RESOURCE_GUARD",
                    "progress_stage": "MEMORY_GUARD_BLOCKED",
                    "triggered_by": triggered_by,
                    "started_at_utc": now_utc,
                    "finished_at_utc": now_utc,
                    "allow_promotion": bool(allow_promotion),
                    "rss_mb_before": rss_mb,
                    "rss_mb_after": rss_mb,
                    "memory_limit_mb": limit_mb,
                    "error": err_msg,
                })
                snap = dict(self._job_state)
                snap["current_rss_mb"] = rss_mb
                snap["is_running"] = False
                return False, "RESOURCE_LIMIT", snap

            job_id = f"retrain_{uuid.uuid4().hex[:10]}"
            self._job_state.update({
                "job_id": job_id,
                "status": "RUNNING",
                "progress_stage": "QUEUED",
                "triggered_by": triggered_by,
                "started_at_utc": now_utc,
                "finished_at_utc": None,
                "allow_promotion": bool(allow_promotion),
                "rss_mb_before": rss_mb,
                "rss_mb_after": None,
                "memory_limit_mb": limit_mb,
                "error": None,
                "promotion_decision": None,
                "last_challenger_id": None,
            })
            snap = dict(self._job_state)
            snap["current_rss_mb"] = rss_mb
            snap["is_running"] = True

        def _worker() -> None:
            try:
                res = self.run_retraining_cycle(
                    min_events=min_events,
                    allow_promotion=allow_promotion,
                    trigger_source=triggered_by,
                    _job_id=job_id,
                )
                done_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                failed_cycle = str(res.get("training_status", "")).upper() in ("FAILED", "REJECTED_RESOURCE_GUARD")
                self._update_job_state(
                    status="FAILED" if failed_cycle else "COMPLETED",
                    progress_stage="COMPLETED" if not failed_cycle else str(res.get("training_status")),
                    finished_at_utc=done_utc,
                    rss_mb_after=_get_process_rss_mb(),
                    error=res.get("promotion_reason") if failed_cycle else None,
                    promotion_decision=res.get("promotion_decision"),
                    last_challenger_id=res.get("last_challenger_id"),
                )
            except Exception as exc:
                done_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                self._update_job_state(
                    status="FAILED",
                    progress_stage="FAILED",
                    finished_at_utc=done_utc,
                    rss_mb_after=_get_process_rss_mb(),
                    error=str(exc),
                )

        t = threading.Thread(target=_worker, name=f"ml-{job_id}", daemon=True)
        t.start()
        return True, "STARTED", snap

    def run_retraining_cycle(
        self,
        min_events: int = 40,
        allow_promotion: bool = True,
        trigger_source: str = "SCHEDULED",
        _job_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Executes candidate-conditioned challenger evaluation & shadow-only promotion gate."""
        acquired = self._retrain_lock.acquire(blocking=False)
        if not acquired:
            raise RuntimeError("Challenger retraining already in progress")

        try:
            return self._run_retraining_cycle_locked(
                min_events=min_events,
                allow_promotion=allow_promotion,
                trigger_source=trigger_source,
                _job_id=_job_id,
            )
        finally:
            self._retrain_lock.release()

    def _run_retraining_cycle_locked(
        self,
        min_events: int = 40,
        allow_promotion: bool = True,
        trigger_source: str = "SCHEDULED",
        _job_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        import tracemalloc
        logger.info("Initiating ML Candidate-Conditioned Challenger Cycle via Feature Store (source=%s, allow_promotion=%s)...", trigger_source, allow_promotion)
        now_dt = datetime.datetime.now(datetime.timezone.utc)
        now_utc = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        now_ms = int(now_dt.timestamp() * 1000)

        rss_before = _get_process_rss_mb()
        limit_mb = _get_memory_limit_mb()
        if not _job_id:
            self._update_job_state(
                job_id=f"retrain_sync_{now_ms}",
                status="RUNNING",
                progress_stage="REFRESHING_VITALS",
                triggered_by=trigger_source,
                started_at_utc=now_utc,
                finished_at_utc=None,
                allow_promotion=bool(allow_promotion),
                rss_mb_before=rss_before,
                memory_limit_mb=limit_mb,
                error=None,
            )
        else:
            self._update_job_state(progress_stage="REFRESHING_VITALS")

        current = self.get_status()
        vitals = dict(current.get("dataset_vitals", {}))

        # Refresh dataset counts from database (Futures-only candles, real LIVE_PAPER trades)
        if os.path.exists(self.db_path):
            try:
                conn = self._connect_ro()
                c = conn.cursor()
                tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                if "crypto_candles_1m" in tables:
                    vitals["total_bars_evaluated"] = c.execute(
                        "SELECT count(*) FROM crypto_candles_1m WHERE market_type='FUTURES'"
                    ).fetchone()[0]
                if "crypto_candidate_ledger" in tables:
                    vitals["candidate_records"] = c.execute("SELECT count(*) FROM crypto_candidate_ledger").fetchone()[0]
                    cutoff_30d_ms = now_ms - 30 * 86_400_000
                    reg_rows = c.execute(
                        "SELECT DISTINCT regime FROM crypto_candidate_ledger "
                        "WHERE timestamp_ms >= ? AND regime IS NOT NULL",
                        (cutoff_30d_ms,),
                    ).fetchall()
                    if not reg_rows:
                        reg_rows = c.execute(
                            "SELECT DISTINCT regime FROM crypto_candidate_ledger WHERE regime IS NOT NULL"
                        ).fetchall()
                    if reg_rows:
                        vitals["regime_coverage"] = sorted(str(r[0]) for r in reg_rows if r[0])
                if "crypto_paper_positions" in tables:
                    vitals["real_trades_recorded"] = self._count_real_closed_trades(c)
                conn.close()
            except Exception as e:
                logger.warning("Error refreshing DB vitals during retraining: %s", e)

        MIN_RETRAIN_BARS = 1500
        bars_count = vitals.get("total_bars_evaluated", 0)

        validation_metrics = dict(current.get("validation_metrics", {
            "oos_roc_auc": None,
            "brier_score": None,
            "net_expectancy_bps": None,
            "walk_forward_efficiency": None,
            "cost_stress_2x_passed": None,
        }))

        training_succeeded = False
        challenger_status = "INSUFFICIENT_DATA" if bars_count < MIN_RETRAIN_BARS else "FAILED"
        promotion_decision = "NO_CHANGE"
        promotion_reason = "Insufficient Futures candle bars" if bars_count < MIN_RETRAIN_BARS else "Challenger training did not run"
        challenger_model_id: Optional[str] = None
        challenger_artifact_path: Optional[str] = None
        promoted_model_id: Optional[str] = None
        cost_stress_metrics: Dict[str, Any] = {}
        n_raw = 0
        n_eff = 0.0
        training_cutoff_ms = 0
        peak_mem_mb = 0.0

        from ml.feature_contract import FEATURE_SCHEMA_VERSION, FEATURE_COLS_V2, FEATURE_COLS_V2_1, FEATURE_COLS_ACTIVE

        inprocess_retrain_allowed = os.getenv("CRYPTO_ALLOW_INPROCESS_RETRAIN", "true").strip().lower() in ("1", "true", "yes", "on")

        if not inprocess_retrain_allowed:
            challenger_status = "DEFERRED_OFFBOX"
            promotion_decision = "DEFERRED_OFFBOX_PRESERVED_ACTIVE"
            promotion_reason = "In-process challenger training disabled via CRYPTO_ALLOW_INPROCESS_RETRAIN=false; active champion preserved."
        elif rss_before > 0 and (limit_mb - rss_before) < MIN_MEMORY_HEADROOM_MB:
            challenger_status = "REJECTED_RESOURCE_GUARD"
            promotion_decision = "ABORTED_LOW_MEMORY_PRESERVED_ACTIVE"
            promotion_reason = (
                f"Process RSS {rss_before:.1f} MiB leaves < {MIN_MEMORY_HEADROOM_MB:.0f} MiB headroom "
                f"under {limit_mb:.1f} MiB cap; active model preserved."
            )
            logger.warning(promotion_reason)
        else:
            started_tm = False
            if not tracemalloc.is_tracing():
                tracemalloc.start()
                started_tm = True

            try:
                if bars_count >= MIN_RETRAIN_BARS:
                    self._update_job_state(progress_stage="TRAINING_CHALLENGER")
                    from ml.feature_store import (
                        MicrostructuralFeatureStore,
                        MetaLabelModel,
                        evaluate_and_train_candidate_challenger,
                        DEFAULT_EMBARGO_BARS,
                    )
                    store = MicrostructuralFeatureStore(db_path=self.db_path)
                    ch = evaluate_and_train_candidate_challenger(
                        store=store,
                        min_events=min_events,
                        embargo_bars=DEFAULT_EMBARGO_BARS,
                    )
                    challenger_status = ch.get("status", "FAILED")
                    n_raw = int(ch.get("n_raw", 0))
                    n_eff = float(ch.get("n_eff", 0.0))
                    training_cutoff_ms = int(ch.get("training_cutoff_ms", 0))

                    if challenger_status == "OK" and ch.get("model") is not None:
                        training_succeeded = True
                        ch_model = ch["model"]
                        challenger_model_id = ch_model.model_id
                        vm = ch["validation_metrics"]
                        cost_stress_metrics = ch.get("cost_stress_metrics", {})

                        validation_metrics = {
                            "oos_roc_auc": vm["mean_oos_roc_auc"],
                            "brier_score": vm["mean_brier_score"],
                            "base_rate_brier": vm["base_rate_brier"],
                            "brier_skill_score": vm["brier_skill_score"],
                            "calibration_ece": vm["calibration_ece"],
                            "acceptance_rate": vm["acceptance_rate"],
                            "net_expectancy_bps": vm["net_expectancy_bps"],
                            "paired_incremental_net_edge_bps": vm["paired_incremental_net_edge_bps"],
                            "cost_stress_2x_net_expectancy_bps": vm["cost_stress_2x_net_expectancy_bps"],
                            "walk_forward_efficiency": vm["walk_forward_efficiency"],
                            "cost_stress_2x_passed": vm["cost_stress_2x_passed"],
                            "feature_importance": vm["feature_importance"],
                        }
                        vitals["effective_sample_size_neff"] = vm["effective_samples_neff"]
                        vitals["positive_meta_label_ratio"] = vm["positive_base_rate"]

                        # Persist challenger artifact atomically regardless of Gate 1 outcome
                        ch_dir = DATA_DIR / "models" / "challengers"
                        ch_path = ch_dir / f"{challenger_model_id}.json"
                        ch_model.save(ch_path)
                        challenger_artifact_path = str(ch_path)

                        active_path = DATA_DIR / "models" / "meta_model_active.json"
                        backup_path = DATA_DIR / "models" / "meta_model_previous.json"

                        if ch.get("gate1_passed"):
                            if allow_promotion:
                                # Back up existing active model atomically before shadow-champion swap
                                if active_path.exists():
                                    try:
                                        prev = MetaLabelModel.load(active_path)
                                        prev.save(backup_path)
                                    except Exception as e:
                                        logger.warning("Could not back up previous active model: %s", e)
                                ch_model.save(active_path)
                                promoted_model_id = ch_model.model_id
                                promotion_decision = "PROMOTED_SHADOW_CHAMPION"
                                promotion_reason = "Passed all Gate 1 offline OOS, calibration, and 2x friction stress checks (shadow-only; non-blocking)"
                            else:
                                promotion_decision = "EVALUATED_NO_AUTO_PROMOTE"
                                promotion_reason = (
                                    "Passed all Gate 1 offline checks, but manual challenger trigger does not "
                                    "auto-promote active champion (shadow-only; active model preserved)"
                                )
                        else:
                            promotion_decision = "REJECTED_GATE1_PRESERVED_ACTIVE"
                            promotion_reason = "; ".join(ch.get("gate1_reasons") or ["Failed Gate 1"])
                    else:
                        promotion_decision = "NO_CHANGE"
                        promotion_reason = ch.get("reason", challenger_status)
            except Exception as e:
                logger.warning("Challenger evaluation cycle encountered error: %s. Active model preserved.", e)
                challenger_status = "FAILED"
                promotion_decision = "ERROR_PRESERVED_ACTIVE"
                promotion_reason = str(e)
            finally:
                if started_tm:
                    _, peak_bytes = tracemalloc.get_traced_memory()
                    peak_mem_mb = round(peak_bytes / (1024 * 1024), 2)
                    tracemalloc.stop()
                import gc
                gc.collect()
                try:
                    import ctypes
                    libc = ctypes.CDLL("libc.so.6")
                    if hasattr(libc, "malloc_trim"):
                        libc.malloc_trim(0)
                except Exception:
                    pass

        self._update_job_state(progress_stage="DRIFT_AUDIT")
        drift = self.calculate_feature_drift()

        # Append immutable model history record (best-effort on test DBs that may lack full schema)
        self._update_job_state(progress_stage="PERSISTING")
        try:
            from storage.sqlite_store import SQLiteStore
            if self.db_path and os.path.exists(self.db_path):
                hist_store = SQLiteStore(db_path=self.db_path)
                hist_store.insert_ml_model_history({
                    "model_id": challenger_model_id or f"no_model_{now_ms}",
                    "role": "CHAMPION_SHADOW" if promoted_model_id else "CHALLENGER",
                    "feature_schema_version": FEATURE_SCHEMA_VERSION,
                    "training_mode": f"CANDIDATE_CONDITIONED_{trigger_source}",
                    "training_cutoff_ms": training_cutoff_ms or now_ms,
                    "n_raw": n_raw,
                    "n_eff": round(n_eff, 2),
                    "feature_cols_json": json.dumps(FEATURE_COLS_V2_1),
                    "validation_metrics_json": json.dumps(validation_metrics),
                    "cost_stress_metrics_json": json.dumps(cost_stress_metrics),
                    "promotion_decision": promotion_decision,
                    "promotion_reason": promotion_reason,
                    "artifact_path": challenger_artifact_path,
                    "created_at_ms": now_ms,
                    "created_at_iso": now_utc,
                })
        except Exception as e:
            logger.debug("Model history persistence skipped: %s", e)

        champion_after, _, _, _ = self._inspect_models_and_rollback()
        active_model_id = promoted_model_id or (champion_after["model_id"] if champion_after else None)
        existing_last_trained = current.get("last_trained_at_utc")
        if not active_model_id:
            overall_status = "UNVALIDATED"
        elif drift["drift_status"] == "DRIFT_ALERT":
            overall_status = "DRIFT_ALERT"
        else:
            overall_status = "ACTIVE"

        champion_validation_metrics = (
            validation_metrics
            if promoted_model_id
            else (
                champion_after["validation_metrics"]
                if champion_after and champion_after.get("validation_metrics")
                else {
                    "oos_roc_auc": None,
                    "brier_score": None,
                    "net_expectancy_bps": None,
                    "walk_forward_efficiency": None,
                    "cost_stress_2x_passed": None,
                }
            )
        )

        updated_payload = {
            "status": overall_status,
            "training_status": challenger_status if not training_succeeded else "SUCCESS",
            "engine_version": "v2.4-REGIME-CHALLENGER",
            "feature_schema_version": FEATURE_SCHEMA_VERSION,
            "execution_mode": "SHADOW_LOG_ONLY",
            "active_model_id": active_model_id,
            "last_challenger_id": challenger_model_id,
            "promotion_decision": promotion_decision,
            "promotion_reason": promotion_reason,
            "last_trained_at_utc": now_utc if promoted_model_id else (champion_after.get("trained_at_utc") if champion_after else None),
            "next_retrain_at_utc": get_next_eligible_retrain_utc(base_iso=now_utc),
            "next_drift_audit_at_utc": get_next_monday_utc(),
            "cadence": RETRAIN_CADENCE_LABEL,
            "peak_traced_mb": peak_mem_mb,
            "dataset_vitals": vitals,
            "validation_metrics": champion_validation_metrics,
            "drift_monitor": drift,
        }

        self._persist_metadata_atomically(updated_payload)
        logger.info("ML retraining metadata successfully updated atomically: %s", METADATA_FILE)

        enriched = self._enrich_status_payload(updated_payload)
        if not _job_id:
            done_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            failed_cycle = challenger_status in ("FAILED", "REJECTED_RESOURCE_GUARD")
            self._update_job_state(
                status="FAILED" if failed_cycle else "COMPLETED",
                progress_stage="COMPLETED" if not failed_cycle else challenger_status,
                finished_at_utc=done_utc,
                rss_mb_after=_get_process_rss_mb(),
                error=promotion_reason if failed_cycle else None,
                promotion_decision=promotion_decision,
                last_challenger_id=challenger_model_id,
            )
            enriched["governance"]["retrain_job"] = self.get_retrain_job_status()
        return enriched

    async def run_scheduler_loop(self, check_interval_seconds: int = 300):
        """Autonomous background worker running weekly Monday PSI audits and 30d/250-event data-gated retraining.

        Wakes up every check_interval_seconds (default 5m):
        1. Runs weekly Monday 00:00 UTC PSI feature drift audit without forcing retraining.
        2. Triggers challenger retraining only when next_retrain_at_utc has passed AND
           check_scheduled_retrain_eligibility() confirms >= 30d elapsed & >= 250 new candidates.
        """
        logger.info("Starting data-gated ML retraining scheduler loop (interval=%ds)...", check_interval_seconds)
        last_executed_date_str: Optional[str] = None
        last_drift_date_str: Optional[str] = None
        last_deferred_date_str: Optional[str] = None

        while True:
            try:
                now_utc = datetime.datetime.now(datetime.timezone.utc)
                status = self.get_status()
                today_str = now_utc.strftime("%Y-%m-%d")

                next_drift_iso = status.get("next_drift_audit_at_utc") or get_next_monday_utc()
                try:
                    drift_dt = datetime.datetime.fromisoformat(next_drift_iso.replace("Z", "+00:00"))
                except Exception:
                    drift_dt = now_utc + datetime.timedelta(days=1)
                if now_utc >= drift_dt and last_drift_date_str != today_str:
                    await asyncio.to_thread(self.run_weekly_drift_audit)
                    last_drift_date_str = today_str
                    status = self.get_status()

                next_retrain_iso = status.get("next_retrain_at_utc")
                if next_retrain_iso:
                    next_dt = datetime.datetime.fromisoformat(next_retrain_iso.replace("Z", "+00:00"))
                    if now_utc >= next_dt and last_executed_date_str != today_str and last_deferred_date_str != today_str:
                        eligible, reason, stats = await asyncio.to_thread(self.check_scheduled_retrain_eligibility, now_utc)
                        if not eligible:
                            logger.info(
                                "Autonomous ML Retraining deferred (%s): days=%.1f/%d, new_candidates=%d/%d",
                                reason,
                                stats.get("days_since_last", 0.0),
                                MIN_RETRAIN_INTERVAL_DAYS,
                                stats.get("new_candidates", 0),
                                MIN_NEW_CANDIDATES_FOR_RETRAIN,
                            )
                            last_deferred_date_str = today_str
                        elif self._retrain_lock.locked():
                            logger.info("Autonomous ML Retraining deferred: manual/previous cycle still active.")
                        else:
                            logger.info(
                                "Autonomous ML Retraining eligible (%s) at %s. Running walk-forward cycle...",
                                reason, now_utc.isoformat()
                            )
                            await asyncio.to_thread(self.run_retraining_cycle)
                            last_executed_date_str = today_str
                            logger.info(
                                "Autonomous ML Retraining cycle complete. Next cycle scheduled for %s.",
                                self.get_status().get("next_retrain_at_utc")
                            )
            except Exception as e:
                logger.error("Unexpected error in ML retraining scheduler loop: %s", e)

            await asyncio.sleep(check_interval_seconds)


retraining_engine = MLRetrainingEngine()

