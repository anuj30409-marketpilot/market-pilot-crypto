import hashlib
import json
import pytest

from ml.forward_holdout import evaluate_rows, validate_plan


def plan(**kw):
    raw = json.dumps(dict(trained_through_ms=10, frozen_at_ms=15, start_ms=20, end_ms=40,
                          embargo_ms=5, model_id="pinned-model", threshold=.6,
                          min_verified_outcomes=2, desk="ALL") | kw).encode()
    return validate_plan(raw, hashlib.sha256(raw).hexdigest())


def observation(candidate_id, probability=.55, pnl=0, **kw):
    return dict(candidate_id=candidate_id, model_id="pinned-model", threshold=.6,
                feature_quality_status="VERIFIED", prediction_probability=probability,
                qty_base=3.0, receipt_exit_qty=3.0, entry_receipt_id="entry", event_timestamp_ms=21,
                created_at_ms=22, opened_at_ms=24, last_exit_event_ms=30, closed_at_ms=31,
                execution_mode="LIVE_PAPER", status="CLOSED", direction="LONG", position_direction="LONG",
                strategy_id="SH1", position_strategy="SH1", symbol="BTCUSDT", position_symbol="BTCUSDT",
                realised_pnl=pnl) | kw


def test_fixed_threshold_compares_only_observed_outcomes():
    r = evaluate_rows(plan(), [observation("a", .8, 15), observation("b", .4, -5),
                               observation("c", .9, 999, entry_receipt_id=None)], as_of_ms=42)
    assert r["status"] == "READY_TO_REVIEW"
    assert r["verified_paper_outcomes"] == 2 and r["observed_after_cost_mean_usdt"] == 5
    assert r["above_threshold_after_cost_mean_usdt"] == 15
    assert r["missed_signal_counterfactual_pnl"] is None


def test_outcome_cannot_exist_before_forecast_or_without_full_fill():
    r = evaluate_rows(plan(), [observation("late", created_at_ms=25),
                               observation("partial", receipt_exit_qty=1),
                               observation("future", closed_at_ms=51)], as_of_ms=45)
    assert r["verified_paper_outcomes"] == 0
    assert r["status"] == "INSUFFICIENT_OBSERVED_EVIDENCE"
    assert r["observed_after_cost_mean_usdt"] is None


def test_plan_fails_for_unfrozen_threshold_or_training_overlap():
    with pytest.raises(ValueError, match="SHA"):
        validate_plan(b"{}", "0" * 64)
    with pytest.raises(ValueError, match="embargo"):
        plan(embargo_ms=10)
    with pytest.raises(ValueError, match="probability threshold"):
        plan(threshold=float("nan"))


def test_read_only_backup_requires_matching_entry_and_exit_receipts(tmp_path):
    import sqlite3
    from contextlib import closing
    from ml.forward_holdout import evaluate_backup
    from storage.sqlite_store import SQLiteStore

    source = SQLiteStore(db_path=tmp_path / "source.db")
    source.init_paper_tables()
    with closing(source._get_connection()) as conn, conn:
        for id, prob, pnl in (("a", .8, 15), ("b", .4, -5)):
            conn.execute("""
                INSERT INTO crypto_ml_predictions
                    (candidate_id,strategy_id,symbol,direction,event_timestamp_ms,model_id,
                     prediction_probability,threshold,ml_recommendation,feature_quality_status,
                     signal_decision,position_id,created_at_ms)
                VALUES (?, 'SH1','BTCUSDT','LONG',21,'pinned-model',?,.6,'PASS','COMPLETE','ACCEPT',?,22)
            """, (id, prob, id))
            conn.execute("""
                INSERT INTO crypto_paper_positions
                    (position_id,candidate_id,strategy_id,symbol,direction,notional_usdt,leverage,
                     entry_price,entry_slippage_bps,entry_fee_usdt,margin_usdt,opened_at_ms,
                     closed_at_ms,last_funding_at_ms,status,realised_pnl,qty_base)
                VALUES (?,?,'SH1','BTCUSDT','LONG',300,3,100,0,0,100,24,31,24,'CLOSED',?,3)
            """, (id, id, pnl))
            conn.execute("INSERT INTO crypto_paper_entry_receipts VALUES (?,?,?,?)", (id, "fixture", id, "{}"))
            conn.execute("INSERT INTO crypto_paper_exit_receipts VALUES (?,?,?,?,?,?,?,?)",
                         (id, 30, 1, 30, 3., 300., 0., "[]"))
    backup = tmp_path / "standalone.db"
    with closing(source._get_connection()) as conn, closing(sqlite3.connect(backup)) as dest:
        conn.backup(dest)
    before = backup.read_bytes()
    result = evaluate_backup(backup, plan(), as_of_ms=42)
    assert result["verified_paper_outcomes"] == 2 and result["observed_after_cost_mean_usdt"] == 5
    assert before == backup.read_bytes()
