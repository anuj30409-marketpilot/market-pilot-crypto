from storage.sqlite_store import SQLiteStore


def test_cycle_audit_keeps_unknown_and_missing_distinct_across_desks(tmp_path):
    store = SQLiteStore(tmp_path / "cycles.db")
    t = 1_796_000_000_000 // 60000 * 60000
    store.record_paper_evaluation_cycle(t, "QUANT", "BTCUSDT", "STARTED")
    store.record_paper_evaluation_cycle(t, "QUANT", "BTCUSDT", "MISSING_BOOK")
    store.record_paper_evaluation_cycle(t, "OVERMIND", "BTCUSDT", "STARTED")
    store.record_paper_evaluation_cycle(t, "QUANT", "ETHUSDT", "STARTED")
    store.record_paper_evaluation_cycle(t, "QUANT", "ETHUSDT", "EVALUATED")
    store.record_paper_evaluation_cycle(t, "QUANT", "ETHUSDT", "MISSING_BOOK")
    result = store.get_paper_evaluation_cycles(t, t + 60000)
    assert result["unobserved_cycles"] is None
    assert [(r["desk"], r["symbol"], r["state"]) for r in result["observed_states"]] == [
        ("OVERMIND", "BTCUSDT", "STARTED"),
        ("QUANT", "BTCUSDT", "MISSING_BOOK"),
        ("QUANT", "ETHUSDT", "EVALUATED"),
    ]
