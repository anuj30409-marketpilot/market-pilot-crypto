"""Continuous Alpha Strategy Evaluator for Crypto Research Desk.

Runs every 60 seconds on VM 2.
1. Registers and synchronizes Strategy 1, 2, and 3 in the Strategy Registry.
2. Pulls latest DerivativesState and OrderbookSnapshot.
3. Evaluates all active strategies against current market features and regime.
4. Emits canonical CandidateRecords (both ACCEPTED and REJECTED) with provenance directly into SQLite.
"""
import asyncio
import logging
from typing import Dict, List
from config.settings import settings
from core.contracts import CandidateRecord
from storage.sqlite_store import sqlite_store
from storage.registry import StrategyRegistry, StrategyDefinition, StrategyStatus
from collectors.binance_ws import collector
from collectors.derivatives import derivatives_engine

from core.clock import now_utc_ms, ms_to_iso
from config.currency import currency_service

from strategies.funding_reversion import evaluate_funding_reversion, STRATEGY_ID as S1_ID
from strategies.orderbook_momentum import evaluate_orderbook_momentum, STRATEGY_ID as S2_ID
from strategies.liquidation_fader import evaluate_liquidation_fader, STRATEGY_ID as S3_ID
from strategies.swing_momentum import evaluate_swing_momentum, STRATEGY_ID as S4_ID
from strategies.htf_vol_squeeze import evaluate_htf_vol_squeeze, STRATEGY_ID as S5_ID

logger = logging.getLogger("crypto_evaluator")


class StrategyEvaluator:
    def __init__(self):
        self.registry = StrategyRegistry(sqlite_store)
        self.is_running = False
        self._bootstrap_registry()

    def _bootstrap_registry(self):
        """Ensures the 3 canonical strategies are defined in the registry."""
        s1 = StrategyDefinition(
            strategy_id=S1_ID,
            strategy_name="Funding Rate & Basis Mean-Reversion",
            version="1.0.0",
            hypothesis="Extreme funding rates (> 2.0 sigma) combined with basis divergence mean-reverts.",
            feature_version="1.0",
            parameter_version="1.0",
            entry_rules={"funding_zscore": 2.0, "basis_bps": 3.0, "microprice_edge_bps": 1.0},
            exit_rules={"tp_pct": 1.5, "sl_pct": 0.8, "max_hold_hours": 8},
            risk_profile={"max_risk_pct": 0.25, "leverage": 5},
            status=StrategyStatus.RESEARCH,
            research_commit_hash="HEAD"
        )
        s2 = StrategyDefinition(
            strategy_id=S2_ID,
            strategy_name="Orderbook Imbalance & Portable CVD Momentum Scalper",
            version="1.0.0",
            hypothesis="5-level depth imbalance aligned with CVD z-score predicts directional drift.",
            feature_version="1.0",
            parameter_version="1.0",
            entry_rules={"imbalance_5": 0.40, "cvd_zscore": 2.0, "taker_buy_ratio": 0.65},
            exit_rules={"tp_pct": 0.75, "sl_pct": 0.40, "max_hold_mins": 30},
            risk_profile={"max_risk_pct": 0.25, "leverage": 5},
            status=StrategyStatus.RESEARCH,
            research_commit_hash="HEAD"
        )
        s3 = StrategyDefinition(
            strategy_id=S3_ID,
            strategy_name="Volume/OI-Adaptive Liquidation Exhaustion Fader",
            version="1.0.0",
            hypothesis="Cascading liquidation momentum exhausts into a vacuum and snaps back to mid.",
            feature_version="1.0",
            parameter_version="1.0",
            entry_rules={"liquidation_intensity": 2.5, "min_notional_60s": 250000},
            exit_rules={"tp_pct": 1.0, "sl_pct": 0.50, "max_hold_mins": 60},
            risk_profile={"max_risk_pct": 0.25, "leverage": 5},
            status=StrategyStatus.RESEARCH,
            research_commit_hash="HEAD"
        )
        s4 = StrategyDefinition(
            strategy_id=S4_ID,
            strategy_name="Intraday Trend & Swing Momentum Breakout",
            version="1.0.0",
            hypothesis="EMA-aligned Donchian breakout with volume expansion and ADX confirmation captures multi-hour swings.",
            feature_version="1.0",
            parameter_version="1.0",
            entry_rules={"ema_fast": 20, "ema_slow": 50, "donchian": 20, "adx_min": 22.0, "vol_ratio_min": 1.25},
            exit_rules={"tp_pct": 1.50, "sl_pct": 0.75, "max_hold_hours": 4},
            risk_profile={"max_risk_pct": 0.25, "leverage": 5},
            status=StrategyStatus.PAPER_SHADOW,
            research_commit_hash="HEAD"
        )
        s5 = StrategyDefinition(
            strategy_id=S5_ID,
            strategy_name="HTF 1h Volatility Compression Expansion Breakout",
            version="1.0.0",
            hypothesis="1h ATR(6)/ATR(24) < 0.80 two-bar compression followed by >=1.30x volume Donchian(6) breakout captures persistent breakout drift.",
            feature_version="1.0",
            parameter_version="1.0",
            entry_rules={"atr_fast": 6, "atr_slow": 24, "squeeze_ratio_max": 0.80, "donchian": 6, "vol_ratio_min": 1.30},
            exit_rules={"tp_pct": 1.80, "sl_pct": 0.75, "max_hold_hours": 24},
            risk_profile={"max_risk_pct": 0.25, "leverage": 5},
            status=StrategyStatus.RESEARCH,
            research_commit_hash="HEAD"
        )
        self.registry.register_strategy(s1)
        self.registry.register_strategy(s2)
        self.registry.register_strategy(s3)
        self.registry.register_strategy(s4)
        self.registry.register_strategy(s5)
        logger.info("Bootstrap complete: Strategies S1, S2, S3, S4, S5 initialized in Strategy Registry.")

    async def evaluate_once(self) -> List[CandidateRecord]:
        """Runs a single evaluation sweep across all tracked symbols and strategies."""
        records: List[CandidateRecord] = []

        cycle = now_utc_ms() // 60000 * 60000
        for symbol in settings.SYMBOLS_FUTURES:
            upper = symbol.upper()
            sqlite_store.record_paper_evaluation_cycle(cycle, "QUANT", upper, "STARTED")
            
            # Fetch orderbook snapshot
            if upper not in collector.orderbooks:
                sqlite_store.record_paper_evaluation_cycle(cycle, "QUANT", upper, "MISSING_BOOK")
                logger.warning("Symbol %s not in collector.orderbooks", upper)
                continue
            try:
                ob = collector.orderbooks[upper].get_snapshot()
            except Exception as e:
                sqlite_store.record_paper_evaluation_cycle(cycle, "QUANT", upper, "BOOK_UNAVAILABLE")
                logger.warning("Orderbook snapshot failed for %s: %s", upper, e)
                continue

            # Fetch derivatives state
            if upper not in derivatives_engine.trackers:
                sqlite_store.record_paper_evaluation_cycle(cycle, "QUANT", upper, "MISSING_DERIVATIVES")
                logger.warning("Symbol %s not in derivatives_engine.trackers", upper)
                continue
            deriv = derivatives_engine.trackers[upper].get_state()
            if not deriv:
                sqlite_store.record_paper_evaluation_cycle(cycle, "QUANT", upper, "MISSING_DERIVATIVES")
                tracker = derivatives_engine.trackers.get(upper)
                logger.warning("Symbol %s has no deriv state (mark=%s, last_candle=%s)", upper, getattr(tracker, 'mark_price', None), getattr(tracker, 'last_candle_time_ms', None))
                continue

            # Get tracker for S4 raw list access (recent_closes, highs, lows, volumes)
            tracker = derivatives_engine.trackers.get(upper)

            now_ms = now_utc_ms()
            # Strategy 1 (Funding Reversion) and Strategy 2 (Orderbook Scalper) are PARKED
            # per institutional portfolio restructuring to halt negative-expectancy taker fee bleed.
            cand1 = CandidateRecord(
                candidate_id=f"CAND-S1-{upper}-{now_ms}",
                timestamp_ms=now_ms,
                symbol=upper,
                origin="QUANT",
                engine_version="v2.0-S1-PARKED",
                model_version="carry-reversion-v1",
                signal_version="v2.0",
                decision="REJECT",
                decision_reason="Strategy S1 (Funding Reversion) is PARKED per institutional portfolio restructuring.",
                hypothetical_entry=ob.mid_price,
                strategy_id="STRAT_FUNDING_REVERSION_V1",
                strategy_version="1.0.0",
                feature_version="1.0",
                parameter_version="1.0",
                signal_score=0.0,
                expected_edge_bps=0.0,
                estimated_cost_bps=ob.spread_bps + 8.0,
                expected_net_edge_bps=-8.0,
                regime=deriv.regime,
                rejection_codes=["REJECT_STRATEGY_PARKED"],
                conversion_rate_applied=currency_service.get_rate("MARKET"),
                research_venue="BINANCE",
                execution_venue="DELTA_INDIA",
                created_at_iso=ms_to_iso(now_ms),
            )
            cand2 = CandidateRecord(
                candidate_id=f"CAND-S2-{upper}-{now_ms}",
                timestamp_ms=now_ms,
                symbol=upper,
                origin="QUANT",
                engine_version="v2.0-S2-PARKED",
                model_version="orderbook-cvd-v1",
                signal_version="v2.0",
                decision="REJECT",
                decision_reason="Strategy S2 (Orderbook Scalper) is PARKED per institutional portfolio restructuring (negative-expectancy taker fee drag).",
                hypothetical_entry=ob.mid_price,
                strategy_id="STRAT_ORDERBOOK_MOMENTUM_V1",
                strategy_version="1.0.0",
                feature_version="1.0",
                parameter_version="1.0",
                signal_score=0.0,
                expected_edge_bps=0.0,
                estimated_cost_bps=ob.spread_bps + 8.0,
                expected_net_edge_bps=-8.0,
                regime=deriv.regime,
                rejection_codes=["REJECT_STRATEGY_PARKED"],
                conversion_rate_applied=currency_service.get_rate("MARKET"),
                research_venue="BINANCE",
                execution_venue="DELTA_INDIA",
                created_at_iso=ms_to_iso(now_ms),
            )
            cand3 = CandidateRecord(
                candidate_id=f"CAND-S3-{upper}-{now_ms}",
                timestamp_ms=now_ms,
                symbol=upper,
                origin="QUANT",
                engine_version="v2.0-S3-PARKED",
                model_version="liquidation-exhaustion-v1",
                signal_version="v2.0",
                decision="REJECT",
                decision_reason="Strategy S3 (Liquidation Fader) is PARKED per D6 / Amendment 4.",
                hypothetical_entry=ob.mid_price,
                strategy_id="STRAT_LIQUIDATION_FADER_V1",
                strategy_version="1.0.0",
                feature_version="1.0",
                parameter_version="1.0",
                signal_score=0.0,
                expected_edge_bps=0.0,
                estimated_cost_bps=ob.spread_bps + 8.0,
                expected_net_edge_bps=-8.0,
                regime=deriv.regime,
                rejection_codes=["REJECT_STRATEGY_PARKED"],
                conversion_rate_applied=currency_service.get_rate("MARKET"),
                research_venue="BINANCE",
                execution_venue="DELTA_INDIA",
                created_at_iso=ms_to_iso(now_ms),
            )
            cand4 = evaluate_swing_momentum(deriv, ob, tracker)
            cand5 = evaluate_htf_vol_squeeze(deriv, ob, tracker, durable_runtime=True)

            sym_cands = [cand1, cand2, cand3, cand4]
            persisted_s5 = None
            if cand5.candidate_id.startswith("CAND-S5-HOUR-"):
                persisted_s5 = sqlite_store.get_candidate_by_id(cand5.candidate_id)
            to_insert = list(sym_cands)
            if persisted_s5 is None:
                to_insert.append(cand5)
                sym_cands.append(cand5)
            elif (persisted_s5.get("decision") == "ACCEPT" and cand5.decision == "ACCEPT"
                  and persisted_s5.get("direction") == cand5.direction
                  and persisted_s5.get("dispatch_status") in (None, "", "NOT_DISPATCHED")):
                # Recovery after persistence but before dispatch. A durable paper entry receipt
                # prevents duplicate execution if a prior process already filled.
                sym_cands.append(cand5)
            sqlite_store.insert_candidates_batch(to_insert)
            sqlite_store.record_paper_evaluation_cycle(cycle, "QUANT", upper, "EVALUATED")
            for cand in sym_cands:
                records.append(cand)
                if cand.decision == "ACCEPT":
                    try:
                        from paper.dispatcher import paper_dispatcher
                        await paper_dispatcher.dispatch_candidate(cand, collector.orderbooks)
                    except Exception as e:
                        logger.error("Error dispatching candidate %s to paper desk: %s", cand.candidate_id, e)

        return records

    async def run_loop(self):
        """Continuous 60-second evaluation loop."""
        self.is_running = True
        logger.info("Starting StrategyEvaluator 60s background loop.")
        while self.is_running:
            try:
                records = await self.evaluate_once()
                accepted = [r for r in records if r.decision == "ACCEPT"]
                if accepted:
                    logger.info("Evaluator cycle: %d candidates evaluated, %d ACCEPTED!", len(records), len(accepted))
                else:
                    logger.debug("Evaluator cycle: %d candidates evaluated, 0 accepted (negative proofs recorded).", len(records))
            except Exception as e:
                logger.error("Error in StrategyEvaluator loop: %s", e, exc_info=True)
            await asyncio.sleep(60.0)


strategy_evaluator = StrategyEvaluator()
