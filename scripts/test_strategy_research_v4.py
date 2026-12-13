import sqlite3
import pytest

from scripts.strategy_research_v4 import (
    M, H, compare, diagnostic, hourly, minutes, next_open, replay, s5_events, summary,
)


def bar(o=100, h=100, l=100, c=100):
    return (o, h, l, c, 10, 0)


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_stop_first_even_when_target_hit_and_charge_both_legs(side):
    r = replay({0: bar(h=102, l=98)}, 0, side, 50, 100, 1)
    assert r["reason"] == "stop"
    assert r["net"] == pytest.approx(-50 - 5.5 * (1.995 if side == "LONG" else 2.005))
    assert r["stress"] < r["net"]


def test_ratchet_only_applies_to_next_bar_and_handles_gap():
    r = replay({0: bar(h=101, l=99.9), M: bar(98, 99, 97, 98)}, 0, "LONG", 75, 200, 2)
    assert r["minutes"] == 2 and r["net"] == pytest.approx(-200-5.5*1.98)
    assert next_open(0) == M and next_open(M-1) == M


def test_funding_sensitivity_and_missing_paths():
    t = 8*H-M
    assert replay({t: bar()}, t, "SHORT", 75, 200, 1)["stress"] == -27
    assert replay({t: bar()}, t, "SHORT", 75, 200, 2) is None
    profile = (0,75,200,3)
    events = [(ts, "BTCUSDT", "LONG", profile, profile) for ts in (0,M,3*M)]
    result = compare(events, {"BTCUSDT": {i*M: bar() for i in range(2,7)}})
    assert result["paired"] == 1
    assert result["excluded"] == {"missing_path": 1, "overlap": 1}
    assert result["baseline"]["mean_net_bps"] == -11


def test_validated_hours_require_all_final_minutes_and_receipts():
    db = sqlite3.connect(":memory:")
    db.executescript("""
    CREATE TABLE crypto_candles_1m(symbol,market_type,open_time_ms,close_time_ms,open,high,low,close,
                                  volume,taker_buy_base_volume,event_time_ms,received_at_ms);
    CREATE TABLE crypto_candle_provenance(symbol,market_type,open_time_ms,is_closed);
    """)
    for t in range(H,2*H,M):
        db.execute("INSERT INTO crypto_candles_1m VALUES('BTCUSDT','FUTURES',?,?,100,102,99,101,3,1,?,?)",
                   (t,t+M-1,t+M,t+M))
        db.execute("INSERT INTO crypto_candle_provenance VALUES('BTCUSDT','FUTURES',?,?)", (t,int(t!=H)))
    assert len(hourly(minutes(db,"BTCUSDT",H,2*H+M,False))) == 1
    assert not hourly(minutes(db,"BTCUSDT",H,2*H+M,True))
    assert not hourly(minutes(db,"BTCUSDT",H,2*H,False))
    db.close()


def test_hour_received_too_late_cannot_create_eligible_window():
    bars = {t: (*bar()[:5],t+M) for t in range(H,27*H,M)}
    assert s5_events("BTCUSDT", bars)[0]["eligible"] == 1
    bars[H] = (*bar()[:5],27*H + 5*M + 1)
    assert s5_events("BTCUSDT", bars)[0]["eligible"] == 0


def test_legacy_opt_in_and_day_concentration():
    with sqlite3.connect(":memory:") as db:
        with pytest.raises(ValueError, match="legacy-unverified"):
            diagnostic(db, 30*24*H, False)
    rows = [dict(opened_at_ms=t, closed_at_ms=t+M, realised_pnl=n, entry_fee_usdt=1, exit_fee_usdt=1)
            for t,n in [(0,20), (H,-2), (20*H,-5)]]
    result = summary(rows)
    assert result["excluding_best_day"] == -5
    assert result["double_fees"] == 7


def test_portfolio_shared_constraints_and_separate_outcomes():
    from scripts.strategy_research_v4 import portfolio_screen
    cfg = (0, 75, 200, 2)
    btc, eth = "BTCUSDT", "ETHUSDT"
    bars = {s: {i*M: bar() for i in range(1, 6)} for s in [btc, eth]}
    q = [(0, btc, "LONG", cfg, cfg)]
    sh = [(1, btc, "SHORT", cfg, cfg), (2, eth, "LONG", cfg, cfg),
          (3, eth, "SHORT", cfg, cfg), (2*M, btc, "LONG", cfg, cfg)]
    out = portfolio_screen(q, sh[::-1], bars)
    assert out["QUANT"]["observed_usdt"] == -1.1
    assert out["SUPERHUMAN"]["observed_usdt"] == -2.2
    assert out["SUPERHUMAN"]["excluded"] == {
        "RISK_REJECT_SYMBOL_CONCURRENCY_EXCEEDED": 1, "RISK_REJECT_CORRELATED_BETA_EXPOSURE": 1}
    strict = portfolio_screen(q, sh, bars, single=True)
    assert strict["SUPERHUMAN"]["excluded"]["SINGLE_SLOT"] == 1
    assert strict["SUPERHUMAN"]["complete"] == 1


def test_portfolio_missing_path_reserves_slot_without_zero_imputation():
    from scripts.strategy_research_v4 import portfolio_screen
    cfg = (0, 75, 200, 3)
    event = (0, "BTCUSDT", "LONG", cfg, cfg)
    out = portfolio_screen([event], [(M, *event[1:])], {"BTCUSDT": {}})
    assert out["QUANT"]["missing"] == 1 and out["QUANT"]["observed_usdt"] is None
    assert sum(out["SUPERHUMAN"]["excluded"].values()) == 1
