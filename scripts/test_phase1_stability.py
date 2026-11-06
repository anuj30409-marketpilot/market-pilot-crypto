"""Unit tests for Phase 1 Operational Stability & Memory Protection.

Verifies:
1. ParquetStore streaming part-file generation without O(N) re-reads.
2. ParquetStore retention pruning older than N days.
3. DerivativesTracker spot feed staleness detection (>120s) & quarantine tagging.
4. PortfolioRiskController per-desk circuit breaker isolation (INV-CRYPTO-010).
5. PortfolioRiskController 8.0% peak-to-trough total drawdown circuit breaker.
"""
import shutil
import tempfile
import time
from pathlib import Path
from core.contracts import AggTrade
from storage.parquet_store import ParquetStore
from collectors.derivatives import SymbolDerivativesTracker
from paper.dispatcher import PortfolioRiskController, DAILY_DRAWDOWN_LIMIT_PCT, TOTAL_DRAWDOWN_LIMIT_PCT


def test_parquet_store_streaming_parts_and_pruning():
    tmp_dir = Path(tempfile.mkdtemp(prefix="test_parquet_"))
    try:
        store = ParquetStore(base_dir=tmp_dir)
        now_ms = int(time.time() * 1000)

        # 1. Batch 1
        trades_1 = [
            AggTrade(
                trade_id=1,
                symbol="BTCUSDT",
                market_type="FUTURES",
                price=80000.0,
                quantity=0.1,
                is_buyer_maker=False,
                event_time_ms=now_ms,
                received_at_ms=now_ms,
            )
        ]
        store.write_agg_trades_batch(trades_1)

        # 2. Batch 2
        trades_2 = [
            AggTrade(
                trade_id=2,
                symbol="BTCUSDT",
                market_type="FUTURES",
                price=80010.0,
                quantity=0.2,
                is_buyer_maker=True,
                event_time_ms=now_ms + 100,
                received_at_ms=now_ms + 100,
            )
        ]
        store.write_agg_trades_batch(trades_2)

        # Check part files created
        agg_dir = tmp_dir / "aggtrades" / "symbol=BTCUSDT"
        assert agg_dir.exists(), "Symbol dir should exist"
        date_dirs = list(agg_dir.glob("date=*"))
        assert len(date_dirs) == 1, "Should have 1 date directory"
        parquet_files = list(date_dirs[0].glob("*.parquet"))
        assert len(parquet_files) == 2, f"Should have 2 independent part files, got {len(parquet_files)}"

        # 3. Test retention pruning
        # Create a fake old partition directory (e.g. 10 days ago)
        old_date_dir = agg_dir / "date=2020-01-01"
        old_date_dir.mkdir(parents=True, exist_ok=True)
        (old_date_dir / "dummy.parquet").touch()

        pruned = store.prune_older_than(days=7)
        assert pruned == 1, f"Expected 1 partition pruned, got {pruned}"
        assert not old_date_dir.exists(), "Old partition should be removed"
        assert date_dirs[0].exists(), "Current partition should be retained"

    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_spot_telemetry_staleness_and_quarantine():
    tracker = SymbolDerivativesTracker(symbol="BTCUSDT")
    tracker.mark_price = 80000.0
    now_ms = 1_700_000_000_000

    # Fresh spot candle (30s ago)
    tracker.last_spot_candle_time_ms = now_ms - 30_000
    assert not tracker.is_spot_telemetry_stale(now_ms), "Should not be stale within 120s"
    assert tracker.compute_spot_perp_divergence_z(now_ms) == 0.0  # Not enough samples but not stale

    # Stale spot candle (130s ago)
    tracker.last_spot_candle_time_ms = now_ms - 130_000
    assert tracker.is_spot_telemetry_stale(now_ms), "Should be stale beyond 120s"

    # State quarantine
    state = tracker.get_state()
    assert state is not None
    assert state.quarantine_state == "DEGRADED_SPOT_STALE", f"Expected DEGRADED_SPOT_STALE, got {state.quarantine_state}"


def test_per_desk_circuit_breaker_isolation():
    rc = PortfolioRiskController()
    now_ms = 1_700_000_000_000

    # Simulate Quant desk hitting 24h daily loss limit ($10,000 equity * 2.5% = $250 loss)
    closed_quant_losses = [
        {"closed_at_ms": now_ms - 1000, "realised_pnl": -300.0, "execution_mode": "LIVE_PAPER", "exit_reason": "STOP_LOSS"}
    ]
    allowed_quant, reason_quant = rc.check_portfolio_limits(
        symbol="BTCUSDT",
        direction="LONG",
        candidate_notional=1000.0,
        open_positions=[],
        closed_positions=closed_quant_losses,
        account_equity=9700.0,
        now_ms=now_ms,
        desk="QUANT",
    )
    assert not allowed_quant, "Quant desk should trip 24h daily drawdown circuit breaker"
    assert "CIRCUIT_BREAKER_DAILY_DD" in reason_quant

    # Verify Overmind AI desk remains 100% HEALTHY (INV-CRYPTO-010 complete isolation!)
    allowed_overmind, reason_overmind = rc.check_portfolio_limits(
        symbol="ETHUSDT",
        direction="LONG",
        candidate_notional=1000.0,
        open_positions=[],
        closed_positions=[],
        account_equity=10000.0,
        now_ms=now_ms,
        desk="OVERMIND",
    )
    assert allowed_overmind, f"Overmind AI desk should NOT be affected by Quant breaker! Got: {reason_overmind}"
    assert reason_overmind == "ACCEPT"


def test_total_peak_to_trough_drawdown_breaker():
    rc = PortfolioRiskController()
    # Reset any prior test circuit breaker state
    rc.set_circuit_breaker("QUANT", is_active=False)
    rc.set_circuit_breaker("OVERMIND", is_active=False)
    rc.set_circuit_breaker("ALL", is_active=False)
    now_ms = 1_700_000_000_000

    # Simulate multi-day cumulative loss exceeding 8.0% of $10,000 initial capital ($800 loss)
    # with 24h loss only -$50 (so daily 2.5% DD doesn't trip), but cumulative total is -$950
    closed_multi_day = [
        {"closed_at_ms": now_ms - (4 * 86400 * 1000), "realised_pnl": -300.0, "execution_mode": "LIVE_PAPER", "exit_reason": "STOP_LOSS"},
        {"closed_at_ms": now_ms - (3 * 86400 * 1000), "realised_pnl": -300.0, "execution_mode": "LIVE_PAPER", "exit_reason": "STOP_LOSS"},
        {"closed_at_ms": now_ms - (2 * 86400 * 1000), "realised_pnl": -300.0, "execution_mode": "LIVE_PAPER", "exit_reason": "STOP_LOSS"},
        {"closed_at_ms": now_ms - (12 * 3600 * 1000), "realised_pnl": -50.0, "execution_mode": "LIVE_PAPER", "exit_reason": "STOP_LOSS"},
    ]
    allowed, reason = rc.check_portfolio_limits(
        symbol="BTCUSDT",
        direction="LONG",
        candidate_notional=1000.0,
        open_positions=[],
        closed_positions=closed_multi_day,
        account_equity=9150.0,
        now_ms=now_ms,
        desk="QUANT",
    )
    assert not allowed, "Should trip total peak-to-trough drawdown circuit breaker"
    assert "CIRCUIT_BREAKER_TOTAL_DD" in reason
    # Clean up test circuit breaker state
    rc.set_circuit_breaker("QUANT", is_active=False)
    rc.set_circuit_breaker("OVERMIND", is_active=False)
    rc.set_circuit_breaker("ALL", is_active=False)


if __name__ == "__main__":
    test_parquet_store_streaming_parts_and_pruning()
    test_spot_telemetry_staleness_and_quarantine()
    test_per_desk_circuit_breaker_isolation()
    test_total_peak_to_trough_drawdown_breaker()
    print("ALL PHASE 1 STABILITY TESTS PASSED!")
