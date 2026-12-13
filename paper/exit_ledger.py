"""Durable, quantity-conserving paper exit settlement. No exchange routes."""
import json
from math import isclose, isfinite

from paper.slippage import BaseQuantityReceipt


def _exit_costs(conn, position_id, sign, entry):
    """Compare each fill to its own executable mid. Positive costs are adverse.

    The stop-to-mid gap excludes the book walk. Both are already embedded in
    realized P&L. Missing legacy quotes invalidate the aggregate benchmark.
    """
    count, quoted, reference, cost, gap, stop_distance = conn.execute("""
        SELECT COUNT(*), COUNT(q.mid_price), SUM(r.qty * q.mid_price),
               SUM(r.qty * q.mid_price - r.notional),
               SUM(r.qty * (q.stop_trigger - q.mid_price)),
               SUM(r.qty * q.stop_trigger - r.notional)
                 / SUM(CASE WHEN q.stop_trigger IS NOT NULL THEN r.qty END)
        FROM crypto_paper_exit_receipts r LEFT JOIN crypto_paper_exit_quotes q
          USING (position_id, event_ms, update_id)
        WHERE r.position_id=?
    """, (position_id,)).fetchone()
    if not count or quoted != count or not isfinite(reference) or reference <= 0:
        return None, None, None, None
    # A partial TP may precede a stop. Only the stopped quantity has a trigger.
    overshoot = round(sign * stop_distance / entry * 10000, 2) if stop_distance is not None else None
    return sign * cost * 10000 / reference, sign * cost, sign * gap if gap is not None else None, overshoot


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
        # Preserve the first stop level even while awaiting liquidity across restarts.
        trigger = p["stop_loss_price"] if reason in ("STOP_LOSS", "RATCHET_PROFIT_LOCK") else None
        conn.execute("""
            INSERT INTO crypto_paper_exit_intents(position_id,reason) VALUES (?, ?)
            ON CONFLICT(position_id) DO UPDATE SET reason=excluded.reason
            WHERE reason<>excluded.reason
        """, (position_id, reason))
        if reason in ("STOP_LOSS", "RATCHET_PROFIT_LOCK"):
            if previous != reason:
                conn.execute("INSERT OR IGNORE INTO crypto_paper_stop_triggers VALUES (?, ?)",
                             (position_id, trigger))
            saved = conn.execute("SELECT stop_trigger FROM crypto_paper_stop_triggers WHERE position_id=?",
                                 (position_id,)).fetchone()
            # Stop already pending before upgrade: its original level is unknown.
            trigger = saved[0] if saved else None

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
                mid = getattr(snapshot, "mid_price", None)
                if mid is not None and isfinite(mid) and mid > 0:
                    conn.execute("""
                        INSERT INTO crypto_paper_exit_quotes(position_id,event_ms,update_id,mid_price,stop_trigger)
                        VALUES (?,?,?,?,?)
                    """, (position_id, *key, mid, trigger))
                added_qty, added_fee, added_avg = receipt.filled_base, receipt.fee_usdt, receipt.avg_price

        reason, qty, notional, fee = exit_state(conn, position_id)
        sign = 1 if p["direction"] == "LONG" else -1
        if added_qty:
            bps, cost, gap, overshoot = _exit_costs(conn, position_id, sign, entry)
        else:
            bps, cost, gap, overshoot = (p["exit_slippage_bps"], p["exit_slippage_usdt"],
                                         p["exit_gap_usdt"], p["exit_overshoot_bps"])
        result = {"pending_exit_reason": reason, "exited_qty_base": qty,
                  "exit_slippage_bps": bps, "exit_slippage_usdt": cost, "exit_gap_usdt": gap,
                  "exit_receipt_notional": notional, "exit_receipt_fees": fee,
                  "last_fill_qty": added_qty, "last_fill_fee": added_fee, "last_fill_price": added_avg}
        if qty > 0 and isclose(qty, original_qty, rel_tol=1e-12, abs_tol=1e-12):
            avg = notional / qty
            exit_fees = p["entry_fee_usdt"] + fee
            realised = sign * (notional - entry * qty) - exit_fees - p["funding_paid_usdt"]
            conn.execute("""
                UPDATE crypto_paper_positions SET status='CLOSED', exit_price=?, exit_slippage_bps=?,
                exit_slippage_usdt=?, exit_gap_usdt=?,
                exit_fee_usdt=?, realised_pnl=?, total_fees_usdt=?, exit_reason=?, closed_at_ms=?,
                unrealised_pnl=0, exit_overshoot_bps=? WHERE position_id=?
            """, (avg, bps, cost, gap, fee, realised, exit_fees, reason, now_ms, overshoot, position_id))
            if p["candidate_id"]:
                conn.execute("""
                    UPDATE crypto_candidate_ledger SET actual_paper_exit=?,actual_pnl=? WHERE candidate_id=?
                """, (avg, realised, p["candidate_id"]))
                conn.execute("""
                    UPDATE crypto_ml_predictions SET trade_outcome_pnl=?,trade_exit_reason=? WHERE candidate_id=?
                """, (realised, reason, p["candidate_id"]))
            result.update(status="CLOSED", closed_at_ms=now_ms, exit_price=avg,
                          exit_fee_usdt=fee, realised_pnl=realised, total_fees_usdt=exit_fees,
                          exit_reason=reason, unrealised_pnl=0, exit_overshoot_bps=overshoot,
                          pending_exit_reason=None)
        elif added_qty:
            conn.execute("""
                UPDATE crypto_paper_positions SET exit_slippage_bps=?, exit_slippage_usdt=?, exit_gap_usdt=?
                WHERE position_id=?
            """, (bps, cost, gap, position_id))
        return result
