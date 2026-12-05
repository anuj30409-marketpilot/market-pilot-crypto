"""Unit and End-to-End Dispatch Verification for S5 (STRAT_QUANT_HTF_SQUEEZE_V1)."""
import asyncio
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from collectors.derivatives import SymbolDerivativesTracker
from collectors.orderbook import BoundedOrderbook
from core.clock import ms_to_iso, now_utc_ms
from core.contracts import Candle1m, DerivativesState, OrderbookSnapshot
from paper.dispatcher import STRATEGY_PROFILES, paper_dispatcher
from paper.paper_engine import paper_engine
from storage.registry import StrategyStatus
from storage.sqlite_store import sqlite_store
from strategies.evaluator import StrategyEvaluator
from strategies.htf_vol_squeeze import (
    BAR_MS,
    MIN_1H_BARS,
    STRATEGY_ID,
    evaluate_htf_vol_squeeze,
)


@contextmanager
def _isolated_sqlite_db(filename: str = "test_htf_vol_squeeze.db"):
    """Redirects sqlite_store and clears in-memory paper positions for isolated test execution."""
    test_db = Path("data") / filename
    if test_db.exists():
        test_db.unlink()
    orig_db = sqlite_store.db_path
    orig_positions = dict(paper_engine._positions)
    sqlite_store.db_path = test_db
    sqlite_store._init_db()
    sqlite_store.init_paper_tables()
    paper_engine._positions.clear()
    try:
        yield test_db
    finally:
        paper_engine._positions.clear()
        paper_engine._positions.update(orig_positions)
        sqlite_store.db_path = orig_db
        if test_db.exists():
            try:
                test_db.unlink()
            except Exception:
                pass


def _make_deriv(
    symbol: str = "BTCUSDT",
    now_ms: int = 0,
    regime: str = "RANGE",
    quarantine_state: str = "NORMAL",
) -> DerivativesState:
    ts = now_ms or now_utc_ms()
    return DerivativesState(
        symbol=symbol,
        mark_price=80_000.0,
        index_price=80_000.0,
        basis_bps=0.0,
        open_interest=50_000.0,
        funding_rate=0.0001,
        regime=regime,
        quarantine_state=quarantine_state,
        state_time_ms=ts,
        created_at_iso=ms_to_iso(ts),
    )


def _make_ob(symbol: str = "BTCUSDT", mid: float = 80_000.0, spread: float = 1.0) -> OrderbookSnapshot:
    now_ms = now_utc_ms()
    half = spread / 2.0
    bid = mid - half
    ask = mid + half
    return OrderbookSnapshot(
        symbol=symbol,
        market_type="FUTURES",
        best_bid=bid,
        best_ask=ask,
        mid_price=mid,
        microprice=mid,
        spread=spread,
        spread_bps=(spread / mid) * 10_000.0,
        bid_depth_5=25.0,
        ask_depth_5=25.0,
        update_id=1,
        event_time_ms=now_ms,
        received_at_ms=now_ms,
    )


def _build_squeezed_1h_bars(
    now_ms: int,
    direction: str = "LONG",
    close_age_ms: int = 30_000,
    n_total: int = 28,
    compressed: bool = True,
    vol_mult: float = 1.80,
    breakout: bool = True,
) -> list:
    """Constructs a canonical 1h OHLCV sequence with controllable squeeze, volume, and breakout."""
    bars = []
    latest_close_ms = now_ms - close_age_ms
    first_open_ms = latest_close_ms - (n_total * BAR_MS)

    # First (n_total - 7) bars: wide range (~240) to anchor ATR(24) high
    for idx in range(n_total - 1):
        open_ms = first_open_ms + (idx * BAR_MS)
        is_squeeze_tail = compressed and (idx >= n_total - 7)
        half_rng = 15.0 if is_squeeze_tail else 120.0
        bars.append({
            "open_time_ms": open_ms,
            "close_time_ms": open_ms + BAR_MS,
            "open": 80_000.0,
            "high": 80_000.0 + half_rng,
            "low": 80_000.0 - half_rng,
            "close": 80_000.0,
            "volume": 100.0,
        })

    # Final completed breakout/no-breakout bar t
    open_ms = first_open_ms + ((n_total - 1) * BAR_MS)
    if breakout and direction == "LONG":
        high_t, low_t, close_t = 80_220.0, 79_995.0, 80_180.0
    elif breakout and direction == "SHORT":
        high_t, low_t, close_t = 80_005.0, 79_780.0, 79_820.0
    else:
        high_t, low_t, close_t = 80_010.0, 79_990.0, 80_002.0

    # Keep SMA_20(volume) anchored cleanly: previous 19 bars = 100.0, solve for exact vol_mult * sma20?
    # Note: for vol_t = X and 19 prior bars = 100, SMA20 = (1900 + X) / 20.
    # For vol_t >= 1.30 * SMA20 -> X >= 1.30 * (1900 + X) / 20 -> 0.935 X >= 123.5 -> X >= 132.1.
    vol_t = 100.0 * vol_mult
    bars.append({
        "open_time_ms": open_ms,
        "close_time_ms": open_ms + BAR_MS,
        "open": 80_000.0,
        "high": high_t,
        "low": low_t,
        "close": close_t,
        "volume": vol_t,
    })
    return bars


def test_1h_bar_aggregation_and_intra_minute_volume_replacement():
    tracker = SymbolDerivativesTracker("BTCUSDT")
    base_hour_ms = 1_763_800_800_000  # Exact UTC hour multiple
    base_hour_ms = (base_hour_ms // BAR_MS) * BAR_MS

    # Minute 0: simulate 3 intra-minute WS updates with cumulative per-minute volumes 10 -> 14.5 -> 20.0
    for cum_vol, hi, lo, cl, closed in [
        (10.0, 80_020.0, 79_990.0, 80_010.0, False),
        (14.5, 80_035.0, 79_990.0, 80_025.0, False),
        (20.0, 80_035.0, 79_985.0, 80_015.0, True),
    ]:
        tracker.update_from_candle(Candle1m(
            symbol="BTCUSDT",
            market_type="FUTURES",
            open_time_ms=base_hour_ms,
            close_time_ms=base_hour_ms + 59_999,
            open=80_000.0,
            high=hi,
            low=lo,
            close=cl,
            volume=cum_vol,
            quote_volume=cum_vol * cl,
            trades_count=100,
            taker_buy_base_volume=cum_vol * 0.55,
            taker_buy_quote_volume=cum_vol * 0.55 * cl,
            event_time_ms=base_hour_ms + (59_999 if closed else 30_000),
            received_at_ms=base_hour_ms + (60_000 if closed else 30_001),
            is_closed=closed,
        ))

    # Minute 1 and Minute 59 (closed): verify intra-minute replacement didn't double-count Minute 0
    for m_idx, vol, cl, closed in [(1, 5.0, 80_050.0, True)] + [(m, 0.0, 80_050.0, True) for m in range(2, 59)] + [(59, 8.0, 80_100.0, True)]:
        om = base_hour_ms + (m_idx * 60_000)
        tracker.update_from_candle(Candle1m(
            symbol="BTCUSDT",
            market_type="FUTURES",
            open_time_ms=om,
            close_time_ms=om + 59_999,
            open=80_010.0,
            high=cl + 10.0,
            low=79_995.0,
            close=cl,
            volume=vol,
            quote_volume=vol * cl,
            trades_count=50,
            taker_buy_base_volume=vol * 0.5,
            taker_buy_quote_volume=vol * 0.5 * cl,
            event_time_ms=om + 59_999,
            received_at_ms=om + 60_000,
            is_closed=closed,
        ))

    assert len(tracker.recent_1h_bars) == 1
    bar0 = tracker.recent_1h_bars[0]
    assert bar0["open_time_ms"] == base_hour_ms
    assert bar0["close_time_ms"] == base_hour_ms + BAR_MS
    assert bar0["open"] == 80_000.0
    assert bar0["high"] == 80_110.0
    assert bar0["low"] == 79_985.0
    assert bar0["close"] == 80_100.0
    assert abs(bar0["volume"] - 33.0) < 1e-9  # 20.0 + 5.0 + 8.0 (NOT 10 + 14.5 + 20 + ...)


def test_s5_accepts_long_and_short_and_infers_direction():
    with _isolated_sqlite_db("test_s5_dir.db"):
        now_ms = now_utc_ms()
        ob = _make_ob("BTCUSDT")
        deriv = _make_deriv("BTCUSDT", now_ms=now_ms, regime="RANGE")

        # LONG breakout
        t_long = SymbolDerivativesTracker("BTCUSDT")
        t_long.recent_1h_bars = _build_squeezed_1h_bars(now_ms, direction="LONG")
        cand_long = evaluate_htf_vol_squeeze(deriv, ob, t_long)
        assert cand_long.decision == "ACCEPT", f"Expected LONG ACCEPT, got {cand_long.decision_reason}"
        assert cand_long.strategy_id == STRATEGY_ID
        assert cand_long.origin == "QUANT"
        assert paper_dispatcher.infer_direction(cand_long) == "LONG"

        # SHORT breakout
        t_short = SymbolDerivativesTracker("BTCUSDT")
        t_short.recent_1h_bars = _build_squeezed_1h_bars(now_ms, direction="SHORT")
        cand_short = evaluate_htf_vol_squeeze(deriv, ob, t_short)
        assert cand_short.decision == "ACCEPT", f"Expected SHORT ACCEPT, got {cand_short.decision_reason}"
        assert paper_dispatcher.infer_direction(cand_short) == "SHORT"


def test_s5_all_rejection_guards():
    with _isolated_sqlite_db("test_s5_guards.db"):
        now_ms = now_utc_ms()
        ob = _make_ob("BTCUSDT")
        deriv_ok = _make_deriv("BTCUSDT", now_ms=now_ms)

        # 1. REJECT_DATA_STALE
        t1 = SymbolDerivativesTracker("BTCUSDT")
        t1.recent_1h_bars = _build_squeezed_1h_bars(now_ms)
        c_stale = evaluate_htf_vol_squeeze(_make_deriv("BTCUSDT", now_ms=now_ms, quarantine_state="STALE"), ob, t1)
        assert c_stale.decision == "REJECT" and "REJECT_DATA_STALE" in c_stale.rejection_codes

        # 2. REJECT_INSUFFICIENT_1H_DATA
        t2 = SymbolDerivativesTracker("BTCUSDT")
        t2.recent_1h_bars = _build_squeezed_1h_bars(now_ms, n_total=MIN_1H_BARS - 1)
        c_insuff = evaluate_htf_vol_squeeze(deriv_ok, ob, t2)
        assert c_insuff.decision == "REJECT" and "REJECT_INSUFFICIENT_1H_DATA" in c_insuff.rejection_codes

        # 3. REJECT_WAIT_NEXT_1H_BAR_CLOSE (> 5m old bar close)
        t3 = SymbolDerivativesTracker("BTCUSDT")
        t3.recent_1h_bars = _build_squeezed_1h_bars(now_ms, close_age_ms=10 * 60_000)
        c_wait = evaluate_htf_vol_squeeze(deriv_ok, ob, t3)
        assert c_wait.decision == "REJECT" and "REJECT_WAIT_NEXT_1H_BAR_CLOSE" in c_wait.rejection_codes

        # 4. REJECT_BAR_ALREADY_EVALUATED
        t4 = SymbolDerivativesTracker("BTCUSDT")
        t4.recent_1h_bars = _build_squeezed_1h_bars(now_ms)
        c_first = evaluate_htf_vol_squeeze(deriv_ok, ob, t4)
        c_second = evaluate_htf_vol_squeeze(deriv_ok, ob, t4)
        assert c_first.decision == "ACCEPT"
        assert c_second.decision == "REJECT" and "REJECT_BAR_ALREADY_EVALUATED" in c_second.rejection_codes

        # 5. REJECT_NO_VOL_COMPRESSION
        t5 = SymbolDerivativesTracker("BTCUSDT")
        t5.recent_1h_bars = _build_squeezed_1h_bars(now_ms, compressed=False)
        c_no_sqz = evaluate_htf_vol_squeeze(deriv_ok, ob, t5)
        assert c_no_sqz.decision == "REJECT" and "REJECT_NO_VOL_COMPRESSION" in c_no_sqz.rejection_codes

        # 6. REJECT_WEAK_BREAKOUT_VOLUME
        t6 = SymbolDerivativesTracker("BTCUSDT")
        t6.recent_1h_bars = _build_squeezed_1h_bars(now_ms, vol_mult=1.05)
        c_weak_vol = evaluate_htf_vol_squeeze(deriv_ok, ob, t6)
        assert c_weak_vol.decision == "REJECT" and "REJECT_WEAK_BREAKOUT_VOLUME" in c_weak_vol.rejection_codes

        # 7. REJECT_NO_DONCHIAN_BREAKOUT
        t7 = SymbolDerivativesTracker("BTCUSDT")
        t7.recent_1h_bars = _build_squeezed_1h_bars(now_ms, breakout=False)
        c_no_brk = evaluate_htf_vol_squeeze(deriv_ok, ob, t7)
        assert c_no_brk.decision == "REJECT" and "REJECT_NO_DONCHIAN_BREAKOUT" in c_no_brk.rejection_codes


def test_s5_end_to_end_maker_dispatch_and_profile():
    prof = STRATEGY_PROFILES.get(STRATEGY_ID)
    assert prof is not None
    assert prof["sl_pct"] == 0.75
    assert prof["tp_pct"] == 1.80
    assert prof["max_hold_ms"] == 24 * 3600 * 1000
    assert prof["leverage"] == 5

    async def _run():
        with _isolated_sqlite_db("test_s5_dispatch.db"):
            paper_dispatcher.risk_controller.set_circuit_breaker("QUANT", False, "")
            now_ms = now_utc_ms()
            ob = BoundedOrderbook("BTCUSDT", market_type="FUTURES", max_levels=20)
            bids = [[str(80_000.0 - i * 5.0), "2.0"] for i in range(10)]
            asks = [[str(80_001.0 + i * 5.0), "2.0"] for i in range(10)]
            assert ob.apply_snapshot(bids, asks, last_update_id=1, event_time_ms=now_ms, received_at_ms=now_ms)
            orderbooks = {"BTCUSDT": ob}

            tracker = SymbolDerivativesTracker("BTCUSDT")
            tracker.recent_1h_bars = _build_squeezed_1h_bars(now_ms, direction="LONG")
            cand = evaluate_htf_vol_squeeze(_make_deriv("BTCUSDT", now_ms=now_ms), ob.get_snapshot(), tracker)
            assert cand.decision == "ACCEPT"
            sqlite_store.insert_candidate(cand)

            # Use live dispatcher with mocked calendar/spot-freshness gates to avoid wall-clock fragility
            with (
                patch("core.macro_calendar.is_macro_volatility_window", return_value=(False, "")),
                patch("collectors.derivatives.SymbolDerivativesTracker.is_spot_telemetry_stale", return_value=False),
            ):
                from scripts._strategy_test_fixtures import authorized_runtime_fixture
                from scripts.paper_test_fixtures import publish_cross_after_post
                with authorized_runtime_fixture():
                    cross = asyncio.create_task(publish_cross_after_post(ob, 80_000))
                    res = await paper_dispatcher.dispatch_candidate(cand, orderbooks)
                    await cross

            assert res["status"] == "EXECUTED", f"Expected EXECUTED dispatch for S5, got {res}"
            pos = res["position"]
            assert pos["desk"] == "QUANT"
            assert pos["strategy_id"] == STRATEGY_ID
            assert pos["max_hold_ms"] == 24 * 3600 * 1000
            # Later book crossing does not prove maker priority; budget a taker fee.
            conservative_fee = round(pos["notional_usdt"] * 0.0004, 4)
            assert abs(pos["entry_fee_usdt"] - conservative_fee) < 1e-2
            # Verify 0.75% SL and 1.80% TP distance alignment
            sl_dist_pct = abs(pos["entry_price"] - pos["stop_loss_price"]) / pos["entry_price"] * 100.0
            tp_dist_pct = abs(pos["take_profit_price"] - pos["entry_price"]) / pos["entry_price"] * 100.0
            assert abs(sl_dist_pct - 0.75) < 0.02
            assert abs(tp_dist_pct - 1.80) < 0.02

    asyncio.run(_run())


def test_evaluator_registers_s5():
    with _isolated_sqlite_db("test_s5_eval.db"):
        from storage.registry import strategy_registry
        strategy_registry._ensure_table()
        evaluator = StrategyEvaluator()
        strat = evaluator.registry.get_strategy(STRATEGY_ID, "1.0.0")
        assert strat is not None
        assert strat["status"] == StrategyStatus.RESEARCH.value


if __name__ == "__main__":
    test_1h_bar_aggregation_and_intra_minute_volume_replacement()
    test_s5_accepts_long_and_short_and_infers_direction()
    test_s5_all_rejection_guards()
    test_s5_end_to_end_maker_dispatch_and_profile()
    test_evaluator_registers_s5()
    print("ALL S5 HTF VOL SQUEEZE TESTS PASSED CLEANLY (100%)")


def test_durable_s5_identity_uses_completed_hour_and_rejects_gaps():
    from unittest.mock import patch
    base = (now_utc_ms() // BAR_MS) * BAR_MS + 30_000
    a = SymbolDerivativesTracker("BTCUSDT")
    a.recent_1h_bars = _build_squeezed_1h_bars(base)
    with patch("strategies.htf_vol_squeeze.now_utc_ms", return_value=base):
        first = evaluate_htf_vol_squeeze(_make_deriv("BTCUSDT", now_ms=base), _make_ob(), a, durable_runtime=True)
        second = evaluate_htf_vol_squeeze(_make_deriv("BTCUSDT", now_ms=base), _make_ob(), a, durable_runtime=True)
        assert first.candidate_id == second.candidate_id
        assert first.candidate_id.startswith("CAND-S5-HOUR-BTCUSDT-") and first.decision == "ACCEPT"
        del a.recent_1h_bars[-4]
        gapped = evaluate_htf_vol_squeeze(_make_deriv("BTCUSDT", now_ms=base), _make_ob(), a, durable_runtime=True)
        assert gapped.decision == "REJECT"
        assert "REJECT_INSUFFICIENT_1H_DATA" in gapped.rejection_codes
