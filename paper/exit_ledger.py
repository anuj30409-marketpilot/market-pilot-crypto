"""Durable, quantity-conserving paper exit settlement. No exchange routes."""
import json
from math import isclose

from paper.slippage import BaseQuantityReceipt


def init_exit_ledger(store):
    with store._get_connection() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS crypto_paper_exit_intents (
                position_id TEXT PRIMARY KEY,
                reason TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS crypto_paper_exit_receipts (
                position_id TEXT NOT NULL,
                event_ms INTEGER NOT NULL,
                update_id INTEGER NOT NULL,
                received_ms INTEGER NOT NULL,
                qty REAL NOT NULL CHECK(qty > 0),
                notional REAL NOT NULL CHECK(notional > 0),
                fee REAL NOT NULL CHECK(fee >= 0),
                levels_json TEXT NOT NULL,
                PRIMARY KEY(position_id, event_ms, update_id)
            );
        """)


def exit_state(conn, position_id):
    intent = conn.execute(
        "SELECT reason FROM crypto_paper_exit_intents WHERE position_id=?", (position_id,)
    ).fetchone()
    qty, notional, fee = conn.execute("""
        SELECT COALESCE(SUM(qty),0),COALESCE(SUM(notional),0),COALESCE(SUM(fee),0)
        FROM crypto_paper_exit_receipts WHERE position_id=?
    """, (position_id,)).fetchone()
    return (intent[0] if intent else None, qty, notional, fee)


def settle_exit(store, position_id, reason, snapshot, receipt: BaseQuantityReceipt, now_ms):
    """Keep the intent, immutable fill, and terminal ledger settlement in one transaction."""
    with store._get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        p = conn.execute("SELECT * FROM crypto_paper_positions WHERE position_id=?", (position_id,)).fetchone()
        if p is None or p["status"] != "OPEN" or p["execution_mode"] == "LIVE_EXCHANGE":
            return None
        previous, qty, _, _ = exit_state(conn, position_id)
        if previous and previous != "TAKE_PROFIT":
            reason = previous
        conn.execute("""
            INSERT INTO crypto_paper_exit_intents VALUES (?, ?)
            ON CONFLICT(position_id) DO UPDATE SET reason=excluded.reason
            WHERE reason<>excluded.reason
        """, (position_id, reason))

        added_qty = 0.0
        added_fee = 0.0
        added_avg = None
        entry = float(p["entry_price"])
        if entry <= 0 or float(p["notional_usdt"]) <= 0:
            raise ValueError("Cannot settle position without a verified entry basis")
        original_qty = float(p["notional_usdt"]) / entry
        remaining = original_qty - qty
        if snapshot is not None and receipt is not None and receipt.filled_base > 0:
            # Never walk the same or an older book again after a partial.
            last = conn.execute("""
                SELECT event_ms,update_id FROM crypto_paper_exit_receipts WHERE position_id=?
                ORDER BY event_ms DESC,update_id DESC LIMIT 1
            """, (position_id,)).fetchone()
            key = (snapshot.event_time_ms, snapshot.update_id)
            if last is None or key > tuple(last):
                if not isclose(receipt.requested_base, remaining, abs_tol=1e-12, rel_tol=1e-12):
                    raise ValueError("Stale remaining base quantity")
                if receipt.filled_base > remaining and not isclose(receipt.filled_base, remaining, abs_tol=1e-12, rel_tol=1e-12):
                    raise ValueError("Exit would exceed original position")
                conn.execute("""
                    INSERT INTO crypto_paper_exit_receipts VALUES (?,?,?,?,?,?,?,?)
                """, (position_id, *key, snapshot.received_at_ms, receipt.filled_base,
                      receipt.filled_notional, receipt.fee_usdt, json.dumps(receipt.fills)))
                added_qty, added_fee, added_avg = receipt.filled_base, receipt.fee_usdt, receipt.avg_price

        reason, qty, notional, fee = exit_state(conn, position_id)
        result = {"pending_exit_reason": reason, "exited_qty_base": qty,
                  "exit_receipt_notional": notional, "exit_receipt_fees": fee,
                  "last_fill_qty": added_qty, "last_fill_fee": added_fee, "last_fill_price": added_avg}
        if qty > 0 and isclose(qty, original_qty, rel_tol=1e-12, abs_tol=1e-12):
            avg = notional / qty
            sign = 1 if p["direction"] == "LONG" else -1
            exit_fees = p["entry_fee_usdt"] + fee
            realised = sign * (notional - entry * qty) - exit_fees - p["funding_paid_usdt"]
            overshoot = None
            if reason in ("STOP_LOSS", "RATCHET_PROFIT_LOCK") and p["stop_loss_price"]:
                overshoot = round(sign * (p["stop_loss_price"] - avg) / entry * 10000, 2)
            conn.execute("""
                UPDATE crypto_paper_positions SET status='CLOSED', exit_price=?, exit_slippage_bps=NULL,
                exit_fee_usdt=?, realised_pnl=?, total_fees_usdt=?, exit_reason=?, closed_at_ms=?,
                unrealised_pnl=0, exit_overshoot_bps=? WHERE position_id=?
            """, (avg, fee, realised, exit_fees, reason, now_ms, overshoot, position_id))
            if p["candidate_id"]:
                conn.execute("""
                    UPDATE crypto_candidate_ledger SET actual_paper_exit=?,actual_pnl=? WHERE candidate_id=?
                """, (avg, realised, p["candidate_id"]))
                conn.execute("""
                    UPDATE crypto_ml_predictions SET trade_outcome_pnl=?,trade_exit_reason=? WHERE candidate_id=?
                """, (realised, reason, p["candidate_id"]))
            result.update(status="CLOSED", closed_at_ms=now_ms, exit_price=avg, exit_slippage_bps=None,
                          exit_fee_usdt=fee, realised_pnl=realised, total_fees_usdt=exit_fees,
                          exit_reason=reason, unrealised_pnl=0, exit_overshoot_bps=overshoot,
                          pending_exit_reason=None)
        return result
