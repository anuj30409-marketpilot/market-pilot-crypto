"""Read-only evaluation of a frozen model on receipt-backed forward paper outcomes.

This evaluator cannot promote a model, place an order, or prove when a plan was
registered. The caller must independently retain the expected plan SHA before
the holdout begins. Unobserved signals and missing fills are never scored as zero.
"""
import hashlib
import hmac
import json
from math import fsum, isclose, isfinite
import sqlite3
from contextlib import closing
from pathlib import Path


def validate_plan(raw: bytes, expected_sha: str) -> dict:
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha):
        raise ValueError("The forward plan must match the preregistered SHA-256")
    plan = json.loads(raw)
    timestamp_fields = ("trained_through_ms", "frozen_at_ms", "start_ms", "end_ms", "embargo_ms")
    if any(type(plan.get(key)) is not int for key in timestamp_fields):
        raise ValueError("Plan timestamps must be explicit integers")
    if not (0 <= plan["trained_through_ms"] <= plan["frozen_at_ms"]
            < plan["start_ms"] < plan["end_ms"]):
        raise ValueError("Fit, freeze, and holdout must be chronological")
    if plan["embargo_ms"] < 0 or plan["trained_through_ms"] + plan["embargo_ms"] >= plan["start_ms"]:
        raise ValueError("The training cutoff must precede the holdout embargo")
    if not isinstance(plan.get("model_id"), str) or not plan["model_id"]:
        raise ValueError("Freeze an exact model identity")
    threshold = plan.get("threshold")
    if type(threshold) not in (int, float) or not isfinite(threshold) or not 0 < threshold < 1:
        raise ValueError("Freeze a finite probability threshold between zero and one")
    if type(plan.get("min_verified_outcomes")) is not int or plan["min_verified_outcomes"] < 2:
        raise ValueError("Specify at least two verified observations before opening the holdout")
    if plan.get("desk") not in ("QUANT", "OVERMIND", "ALL"):
        raise ValueError("Specify the existing paper desk")
    return plan


def evaluate_rows(plan: dict, rows, *, as_of_ms: int) -> dict:
    if type(as_of_ms) is not int or as_of_ms < plan["start_ms"]:
        raise ValueError("Report cutoff cannot precede holdout start")
    qualified = []
    excluded = {}
    seen = set()
    for row in rows:
        identity = row["candidate_id"]
        if identity in seen:
            raise ValueError("Duplicate candidate identity in holdout evidence")
        seen.add(identity)
        probability, qty, exited, pnl = (row[k] for k in ("prediction_probability", "qty_base", "receipt_exit_qty", "realised_pnl"))
        reason = None
        if (row["model_id"] != plan["model_id"] or row["threshold"] != plan["threshold"]
                or row["feature_quality_status"] not in ("VERIFIED", "VALID", "COMPLETE", "READY")
                or type(probability) not in (int, float) or not isfinite(probability) or not 0 <= probability <= 1):
            reason = "unverified_forecast"
        elif not row["entry_receipt_id"] or any(row[k] is None for k in ("closed_at_ms", "opened_at_ms", "last_exit_event_ms")):
            reason = "no_completed_receipt_chain"
        elif (row["execution_mode"] != "LIVE_PAPER" or row["status"] != "CLOSED"
                or row["direction"] != row["position_direction"] or row["strategy_id"] != row["position_strategy"]
                or row["symbol"] != row["position_symbol"]):
            reason = "position_scope_mismatch"
        elif not (plan["start_ms"] <= row["event_timestamp_ms"] < plan["end_ms"]
                  and row["event_timestamp_ms"] <= row["created_at_ms"] <= row["opened_at_ms"]
                  < row["last_exit_event_ms"] <= row["closed_at_ms"] <= as_of_ms):
            reason = "outcome_unavailable_at_cutoff"
        elif (qty is None or exited is None or pnl is None or not all(isfinite(x) for x in (qty, exited, pnl))
                or qty <= 0 or not isclose(qty, exited, rel_tol=1e-10, abs_tol=1e-12)):
            reason = "incomplete_economics"
        if reason:
            excluded[reason] = excluded.get(reason, 0) + 1
            continue
        qualified.append((probability >= plan["threshold"], pnl))
    selected = [pnl for included, pnl in qualified if included]
    ready = as_of_ms >= plan["end_ms"] and len(qualified) >= plan["min_verified_outcomes"] and bool(selected)
    return {
        "scope": "OBSERVED_FORWARD_PAPER_ONLY_NO_PROMOTION",
        "status": "READY_TO_REVIEW" if ready else "INSUFFICIENT_OBSERVED_EVIDENCE",
        "verified_paper_outcomes": len(qualified),
        "above_frozen_threshold": len(selected),
        "excluded": excluded,
        "missed_signal_counterfactual_pnl": None,
        "observed_after_cost_mean_usdt": fsum(pnl for _, pnl in qualified) / len(qualified) if ready else None,
        "above_threshold_after_cost_mean_usdt": fsum(selected) / len(selected) if ready else None,
    }


def evaluate_backup(path: Path, plan: dict, *, as_of_ms: int) -> dict:
    """Use a standalone SQLite backup, not a live file with unmatched WAL data."""
    path = path.resolve(strict=True)
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("Supply a standalone, consistent backup without SQLite sidecars")
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True, timeout=2)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        rows = conn.execute("""
            SELECT m.*, p.status,p.execution_mode,p.opened_at_ms,p.closed_at_ms,p.qty_base,p.realised_pnl,
                   p.direction AS position_direction,p.strategy_id AS position_strategy,
                   p.symbol AS position_symbol,e.intent_id AS entry_receipt_id,
                   (SELECT SUM(qty) FROM crypto_paper_exit_receipts x WHERE x.position_id=p.position_id) AS receipt_exit_qty,
                   (SELECT MAX(event_ms) FROM crypto_paper_exit_receipts x WHERE x.position_id=p.position_id) AS last_exit_event_ms
            FROM crypto_ml_predictions m
            LEFT JOIN crypto_paper_positions p ON p.position_id=m.position_id AND p.candidate_id=m.candidate_id
            LEFT JOIN crypto_paper_entry_receipts e ON e.position_id=p.position_id
            WHERE m.event_timestamp_ms >= ? AND m.event_timestamp_ms < ?
                AND m.model_id=? AND m.signal_decision='ACCEPT'
                AND (?='ALL' OR p.desk=? OR p.position_id IS NULL)
            ORDER BY m.event_timestamp_ms,m.candidate_id
        """, (plan["start_ms"], min(plan["end_ms"], as_of_ms), plan["model_id"], plan["desk"], plan["desk"]))
        return evaluate_rows(plan, rows, as_of_ms=as_of_ms)
