from core.clock import now_utc_ms, now_utc_iso
from core.contracts import CandidateRecord
from storage.sqlite_store import SQLiteStore


def test_funnel_separates_cadence_risk_expiry_and_proof(tmp_path):
    store = SQLiteStore(tmp_path / "funnel.db")
    store.init_paper_tables()
    end = now_utc_ms()
    hour = end // 3600000 * 3600000
    ids = {k: f"CAND-S5-HOUR-BTCUSDT-{hour - i * 3600000}" for i,k in enumerate(
        ("market", "risk", "expired", "unproven", "verified")
    )}
    def insert(key, decision, code=None):
        store.insert_candidate(CandidateRecord(
            candidate_id=ids.get(key, f"CAND-S5-1H-BTCUSDT-{end}"), timestamp_ms=end-1,
            symbol="BTCUSDT", origin="QUANT", engine_version="v1", model_version="rules",
            signal_version="v1", decision=decision, decision_reason="test",
            direction="LONG" if decision == "ACCEPT" else None,
            strategy_id="STRAT_QUANT_HTF_SQUEEZE_V1", rejection_codes=[code] if code else [],
            created_at_iso=now_utc_iso(),
        ))
    insert("market", "REJECT", "REJECT_NO_VOL_COMPRESSION")
    insert("diagnostic", "REJECT", "REJECT_WAIT_NEXT_1H_BAR_CLOSE")
    for k in ("risk", "expired", "unproven", "verified"):
        insert(k, "ACCEPT")
    store.update_candidate_rejection(ids["risk"], "RISK_REJECT_CIRCUIT_BREAKER_TOTAL_DD")
    store.update_candidate_dispatch_status(ids["expired"], "EXPIRED")
    store.update_candidate_dispatch_status(ids["unproven"], "EXECUTED")
    from paper.paper_engine import PaperPosition
    p = PaperPosition("verified", "BTCUSDT", "LONG", 100, entry_price=100,
                      candidate_id=ids["verified"], desk="QUANT")
    store.record_paper_open("fixture", "long", p.to_dict())
    result = store.get_s5_observation_counts(end-3600000, end)
    assert result["eligible_opportunities"] is None
    assert result["canonical_observations"] == 5
    assert result["non_canonical_rows_excluded"] == 1
    assert result["market_signal_rejection_codes"] == {"REJECT_NO_VOL_COMPRESSION": 1}
    assert sum(result["counts"].values()) == 5
    for k in ("signal_rejected", "risk_rejected", "limit_expired",
              "accepted_unverified", "fill_receipt_verified"):
        assert result["counts"][k] == 1
