"""Regression tests for 2026-12-05 peer-reviewed quant audit fixes:
1. S5 ATR-scaled 1.5x/3.5x SL/TP with clamps and fallback.
2. SH4 routed to SHADOW_RECORDED (DISCOVERY).
3. SH1 and S5 execute as immediate TAKER breakouts (not 2.0s passive limits).
4. S1 funding reversion opposing HTF trend no longer raises NameError and uses dynamic FX rate.
"""
from unittest.mock import AsyncMock

import pytest

from core.clock import now_utc_ms, now_utc_iso
from core.contracts import CandidateRecord, DerivativesState, OrderbookSnapshot
from execution.broker_base import OrderExecutionResult, OrderStatus
from paper.dispatcher import PaperDispatcher, paper_dispatcher
from scripts._strategy_test_fixtures import authorized_runtime_fixture
from scripts.paper_test_fixtures import fresh_book
from strategies.funding_reversion import evaluate_funding_reversion


def test_s5_atr_scaled_sl_tp_and_fallback():
    disp = PaperDispatcher()
    # Fallback when no atr_1h_bps provided -> profile default (0.75 / 1.80)
    _, sl_def, tp_def, _ = disp.calculate_position_size("STRAT_QUANT_HTF_SQUEEZE_V1", 10000.0, 60000.0)
    assert sl_def == 0.75
    assert tp_def == 1.80

    # Normal ATR = 60 bps -> SL = 1.5*60 = 90 bps (0.90%), TP = 3.5*60 = 210 bps (2.10%)
    _, sl_mid, tp_mid, _ = disp.calculate_position_size("STRAT_QUANT_HTF_SQUEEZE_V1", 10000.0, 60000.0, atr_1h_bps=60.0)
    assert sl_mid == pytest.approx(0.90)
    assert tp_mid == pytest.approx(2.10)

    # Low ATR clamp (10 bps -> floor 0.35% / 0.80%) and high ATR clamp (150 bps -> cap 1.50% / 4.00%)
    _, sl_lo, tp_lo, _ = disp.calculate_position_size("STRAT_QUANT_HTF_SQUEEZE_V1", 10000.0, 60000.0, atr_1h_bps=10.0)
    assert sl_lo == 0.35 and tp_lo == 0.80
    _, sl_hi, tp_hi, _ = disp.calculate_position_size("STRAT_QUANT_HTF_SQUEEZE_V1", 10000.0, 60000.0, atr_1h_bps=150.0)
    assert sl_hi == 1.50 and tp_hi == 4.00


@pytest.mark.asyncio
async def test_sh4_routed_to_shadow_recorded():
    now_ms = now_utc_ms()
    cand = CandidateRecord(
        candidate_id=f"SH4-SHADOW-{now_ms}",
        timestamp_ms=now_ms,
        symbol="BTCUSDT",
        origin="OVERMIND",
        strategy_id="STRAT_SUPERHUMAN_SWING_V1",
        strategy_version="2.0.0",
        decision="ACCEPT",
        direction="LONG",
        decision_reason="SH4 swing candidate",
        expected_edge_bps=25.0,
        estimated_cost_bps=10.0,
        expected_net_edge_bps=15.0,
        regime="TRENDING_UP",
        created_at_iso=now_utc_iso(),
    )
    broker = AsyncMock()
    with authorized_runtime_fixture(spot_at_ms=now_ms):
        res = await paper_dispatcher.dispatch_candidate(cand, {"BTCUSDT": fresh_book("BTCUSDT", 60000.0, 60001.0)}, broker=broker)
    assert res["status"] == "SHADOW_RECORDED"
    assert res["reason"] == "SH4_SHADOW_DISCOVERY_ACTIVE_PER_AUDIT_2026_12_05"
    broker.open_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("strat_id,origin", [
    ("STRAT_SUPERHUMAN_MACRO_REGIME_V1", "OVERMIND"),
    ("STRAT_QUANT_HTF_SQUEEZE_V1", "QUANT"),
])
async def test_sh1_and_s5_dispatch_as_taker(strat_id, origin):
    now_ms = now_utc_ms()
    cand = CandidateRecord(
        candidate_id=f"TAKER-{strat_id}-{now_ms}",
        timestamp_ms=now_ms,
        symbol="BTCUSDT",
        origin=origin,
        strategy_id=strat_id,
        strategy_version="1.0.0",
        decision="ACCEPT",
        direction="LONG",
        decision_reason="Breakout signal",
        expected_edge_bps=25.0,
        estimated_cost_bps=8.0,
        expected_net_edge_bps=17.0,
        regime="TRENDING_UP",
        created_at_iso=now_utc_iso(),
    )
    captured = {}

    class CapturingBroker:
        is_live_exchange = False

        def generate_client_order_id(self, desk, sid, sym):
            return f"cid-{sid}-{sym}"

        async def open_order(self, req, orderbooks=None):
            captured["order_type"] = req.order_type
            captured["post_only"] = req.post_only
            return OrderExecutionResult(
                exchange_order_id="oid-1",
                client_order_id=req.client_order_id,
                symbol=req.symbol,
                side=req.side,
                status=OrderStatus.FILLED,
                executed_qty_base=req.quantity_base,
                avg_fill_price=60001.0,
                fee_usdt=1.0,
            )

    with authorized_runtime_fixture(spot_at_ms=now_ms):
        await paper_dispatcher.dispatch_candidate(cand, {"BTCUSDT": fresh_book("BTCUSDT", 60000.0, 60001.0)}, broker=CapturingBroker())
    assert captured["order_type"] == "TAKER"
    assert captured["post_only"] is False


def test_s1_funding_reversion_no_name_error_on_opposing_htf_trend():
    now_ms = now_utc_ms()
    deriv = DerivativesState(
        symbol="BTCUSDT",
        mark_price=60000.0,
        index_price=60015.0,
        basis_bps=-2.5,
        funding_rate=-0.0005,
        funding_zscore_7d=-2.5,
        open_interest=1000000.0,
        regime="FUNDING_EXTREME",
        quarantine_state="NORMAL",
        state_time_ms=now_ms,
        created_at_iso=now_utc_iso(),
    )
    ob = fresh_book("BTCUSDT", 59999.0, 60001.0).get_snapshot()

    class DownTrendTracker:
        # 400 falling 1m bars -> ema_fast < ema_slow on 15m -> opposing trend for LONG carry
        recent_closes = [65000.0 - i * 10.0 for i in range(400)]
        recent_highs = [c + 5.0 for c in recent_closes]
        recent_lows = [c - 5.0 for c in recent_closes]
        recent_volumes = [100.0] * 400
        recent_open_times = [now_ms - (400 - i) * 60000 for i in range(400)]

    cand = evaluate_funding_reversion(deriv, ob, tracker=DownTrendTracker())
    assert cand.decision == "REJECT"
    assert "REJECT_OPPOSING_HTF_TREND" in cand.rejection_codes
    assert cand.conversion_rate_applied > 0


def test_ml_retraining_engine_ignores_permission_error_on_candidate_db(monkeypatch):
    from pathlib import Path
    from ml.retraining_engine import MLRetrainingEngine, DATA_DIR

    orig_exists = Path.exists

    def fake_exists(self):
        if str(self) == "/home/ubuntu/market-pilot-crypto/data/crypto_research.db":
            raise PermissionError(13, "Permission denied", str(self))
        if self in (DATA_DIR / "crypto_research.db", DATA_DIR / "crypto_research_vm2.db"):
            return False
        return orig_exists(self)

    monkeypatch.setattr(Path, "exists", fake_exists)
    engine = MLRetrainingEngine()
    assert engine.db_path == str(DATA_DIR / "crypto_research.db")


def test_equity_evidence_since_ms_scopes_peak_without_deleting_history(tmp_path):
    from storage.sqlite_store import SQLiteStore, EPOCH_5_START_MS

    store = SQLiteStore(tmp_path / "eq_since.db")
    store.init_paper_tables()
    pre_t = (EPOCH_5_START_MS - 3600_000) // 60_000 * 60_000
    post_t = (EPOCH_5_START_MS + 3600_000) // 60_000 * 60_000
    store.record_verified_paper_equity("QUANT", pre_t, 10057.34)
    store.record_verified_paper_equity("QUANT", post_t, 9246.73)

    # Default (all-time) preserves original high-water peak
    all_time = store.get_paper_equity_evidence("QUANT", post_t)
    assert all_time["peak"] == pytest.approx(10057.34)

    # Scoped since EPOCH_5_START_MS sees only Epoch 5 marks
    scoped = store.get_paper_equity_evidence("QUANT", post_t, since_ms=EPOCH_5_START_MS)
    assert scoped["peak"] == pytest.approx(9246.73)


def test_quant_epoch5_drawdown_baseline_unblocks_s5_without_phantom_capital(tmp_path, monkeypatch):
    from paper.dispatcher import PortfolioRiskController
    from storage.sqlite_store import SQLiteStore, EPOCH_5_START_MS
    import paper.dispatcher as disp_mod

    store = SQLiteStore(tmp_path / "dd_e5.db")
    store.init_paper_tables()
    monkeypatch.setattr(disp_mod, "sqlite_store", store)

    pre_t = EPOCH_5_START_MS - (3 * 86_400_000)
    post_t = EPOCH_5_START_MS + (4 * 86_400_000)
    store.record_verified_paper_equity("QUANT", pre_t, 10057.34)
    store.record_verified_paper_equity("QUANT", post_t, 9190.0)

    # Pre-Epoch-5 loss of -$810 (8.1% all-time DD) must NOT lock QUANT in Epoch 5
    pre_closed = [{
        "position_id": "pre-s4",
        "execution_mode": "LIVE_PAPER",
        "exit_reason": "STOP_LOSS",
        "realised_pnl": -810.0,
        "closed_at_ms": pre_t,
    }]
    rc = PortfolioRiskController(store=store)
    allowed, reason = rc.check_portfolio_limits(
        symbol="BTCUSDT",
        direction="LONG",
        candidate_notional=2000.0,
        open_positions=[],
        closed_positions=pre_closed,
        account_equity=9190.0,
        now_ms=post_t,
        desk="QUANT",
    )
    assert allowed, f"Expected QUANT allowed in Epoch 5, got: {reason}"

    # An 8.1% loss AFTER EPOCH_5_START_MS (-$750 over 2 days ago, from $9190 -> $8440) MUST still trip 8.0% DD
    post_closed = pre_closed + [{
        "position_id": "post-s5-loss",
        "execution_mode": "LIVE_PAPER",
        "exit_reason": "STOP_LOSS",
        "realised_pnl": -750.0,
        "closed_at_ms": EPOCH_5_START_MS + (2 * 86_400_000),
    }]
    allowed2, reason2 = rc.check_portfolio_limits(
        symbol="BTCUSDT",
        direction="LONG",
        candidate_notional=2000.0,
        open_positions=[],
        closed_positions=post_closed,
        account_equity=8440.0,
        now_ms=post_t,
        desk="QUANT",
    )
    assert not allowed2
    assert "CIRCUIT_BREAKER_TOTAL_DD" in reason2


def test_ml_challenger_profiles_align_sh1_and_s5_taker_costs():
    from ml.feature_store import _CHALLENGER_PROFILES

    assert "STRAT_QUANT_HTF_SQUEEZE_V1" in _CHALLENGER_PROFILES
    assert _CHALLENGER_PROFILES["STRAT_QUANT_HTF_SQUEEZE_V1"]["entry_fee_bps"] == 4.0
    assert _CHALLENGER_PROFILES["STRAT_SUPERHUMAN_MACRO_REGIME_V1"]["entry_fee_bps"] == 4.0
