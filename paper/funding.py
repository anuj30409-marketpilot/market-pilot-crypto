"""Settled public funding observations for receipt-backed paper positions only."""
from dataclasses import dataclass
from math import isfinite
from typing import Optional


@dataclass(frozen=True)
class FundingObservation:
    symbol: str
    time_ms: int
    rate: float
    mark: float


def parse_observation(row, expected_symbol, cutoff_ms) -> Optional[FundingObservation]:
    try:
        if row["symbol"] != expected_symbol:
            return None
        time_ms = int(row["fundingTime"])
        rate, mark = float(row["fundingRate"]), float(row["markPrice"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if not 0 < time_ms <= cutoff_ms or not isfinite(rate) or not isfinite(mark) or mark <= 0:
        return None
    return FundingObservation(expected_symbol, time_ms, rate, mark)


def apply_settled_funding(store, observation):
    """Record each position/settlement exactly once, preserving pre-upgrade history."""
    booked = {}
    with store._get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("""
            SELECT p.* FROM crypto_paper_positions p
            JOIN crypto_paper_entry_receipts e ON e.position_id=p.position_id
            WHERE p.symbol=? AND p.execution_mode='LIVE_PAPER' AND p.opened_at_ms<?
            AND (p.closed_at_ms IS NULL OR p.closed_at_ms>?)
            AND p.status IN ('OPEN','CLOSED')
        """, (observation.symbol, observation.time_ms, observation.time_ms)).fetchall()
        for p in rows:
            exited = conn.execute("""
                SELECT COALESCE(SUM(qty),0) FROM crypto_paper_exit_receipts
                WHERE position_id=? AND event_ms<?
            """, (p["position_id"], observation.time_ms)).fetchone()[0]
            held = max(0.0, p["notional_usdt"] / p["entry_price"] - exited) if p["entry_price"] > 0 else 0.0
            if not held:
                continue
            sign = 1 if p["direction"] == "LONG" else -1
            charge = sign * held * observation.mark * observation.rate
            result = conn.execute("""
                INSERT OR IGNORE INTO crypto_paper_funding_receipts VALUES (?,?,?,?,?,?,?)
            """, (p["position_id"], observation.time_ms, observation.symbol, held,
                   observation.mark, observation.rate, charge))
            if result.rowcount != 1:
                continue
            conn.execute("""
                UPDATE crypto_paper_positions SET funding_paid_usdt=funding_paid_usdt+?,
                    last_funding_at_ms=max(last_funding_at_ms,?), realised_pnl=realised_pnl-?
                WHERE position_id=?
            """, (charge, observation.time_ms, charge, p["position_id"]))
            if p["status"] == "CLOSED" and p["candidate_id"] and p["realised_pnl"] is not None:
                pnl = p["realised_pnl"] - charge
                conn.execute("UPDATE crypto_candidate_ledger SET actual_pnl=? WHERE candidate_id=?", (pnl, p["candidate_id"]))
                conn.execute("UPDATE crypto_ml_predictions SET trade_outcome_pnl=? WHERE candidate_id=?", (pnl, p["candidate_id"]))
            booked[p["position_id"]] = (charge, observation.time_ms)
    return booked
