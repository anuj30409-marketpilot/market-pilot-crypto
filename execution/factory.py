"""Crypto Broker Factory and Mode Enforcer.

Enforces:
1. Default-safe invariant: default broker is ALWAYS PaperBroker unless explicitly overridden.
2. Dual-key environment gating:
   - CRYPTO_EXECUTION_MODE must be set to "LIVE_PILOT" or "LIVE"
   - ALLOW_LIVE_CRYPTO_EXECUTION must equal "true" or "1"
3. Capital readiness enforcement:
   - Live execution requires CapitalReadinessService evaluation verification.
4. Desk isolation:
   - Enforces isolation between QUANT and OVERMIND desks.
"""
import logging
import os
from typing import Optional

from execution.broker_base import BaseCryptoBroker
from execution.paper_broker import paper_broker, PaperBroker

logger = logging.getLogger("execution.factory")

# Global singleton cache
_ACTIVE_BROKER: Optional[BaseCryptoBroker] = None


def get_crypto_broker(desk: Optional[str] = None, force_refresh: bool = False) -> BaseCryptoBroker:
    """Returns the authorized active broker instance enforcing safety gates."""
    global _ACTIVE_BROKER

    if _ACTIVE_BROKER is not None and not force_refresh and not desk:
        return _ACTIVE_BROKER

    mode = os.getenv("CRYPTO_EXECUTION_MODE", "PAPER").strip().upper()
    allow_live = os.getenv("ALLOW_LIVE_CRYPTO_EXECUTION", "0").strip().lower() in ("1", "true", "yes")

    if mode in ("LIVE", "LIVE_PILOT"):
        if not allow_live:
            logger.critical(
                "SAFETY LOCKOUT: CRYPTO_EXECUTION_MODE=%s requested but ALLOW_LIVE_CRYPTO_EXECUTION is NOT true! "
                "Failsafe fallback to PaperBroker activated.", mode
            )
            _ACTIVE_BROKER = paper_broker
            return _ACTIVE_BROKER

        try:
            from core.readiness import capital_readiness_service
            report = capital_readiness_service.get_readiness_report()

            # Per-desk readiness isolation (INV-CRYPTO-010): evaluate specific desk if provided
            if desk:
                d_key = "superhuman" if desk.upper() in ("SUPERHUMAN", "OVERMIND") else "quant"
                desk_eval = report.get(d_key, {})
                if not desk_eval.get("ready_for_real_capital", False):
                    logger.warning(
                        "DESK PROMOTION POLICY LOCKOUT: Desk %s has not met readiness gates. "
                        "Failsafe fallback to PaperBroker for this desk.", desk
                    )
                    return paper_broker
            elif report.get("overall_status") != "READY_FOR_RESTRICTED_PILOT":
                logger.critical(
                    "PROMOTION POLICY LOCKOUT (INV-CRYPTO-001): Readiness gates not met (%s). "
                    "Failsafe fallback to PaperBroker activated.", report.get("overall_status")
                )
                _ACTIVE_BROKER = paper_broker
                return _ACTIVE_BROKER
        except Exception as e:
            logger.critical("Failed to evaluate capital readiness service: %s. Failsafe fallback to PaperBroker.", e)
            _ACTIVE_BROKER = paper_broker
            return _ACTIVE_BROKER

        # If live venue requested and passed gates, load live broker (e.g. Binance / Delta)
        venue = os.getenv("CRYPTO_LIVE_VENUE", "BINANCE").strip().upper()
        if venue == "BINANCE":
            try:
                from execution.binance_broker import BinanceFuturesBroker
                logger.info("Initializing Live BinanceFuturesBroker (Mode: %s)...", mode)
                _ACTIVE_BROKER = BinanceFuturesBroker()
                return _ACTIVE_BROKER
            except ImportError:
                logger.warning("BinanceFuturesBroker not yet loaded; falling back to PaperBroker.")
        elif venue == "DELTA_INDIA":
            try:
                from execution.delta_broker import DeltaIndiaBroker
                logger.info("Initializing Live DeltaIndiaBroker (Mode: %s)...", mode)
                _ACTIVE_BROKER = DeltaIndiaBroker()
                return _ACTIVE_BROKER
            except ImportError:
                logger.warning("DeltaIndiaBroker not yet loaded; falling back to PaperBroker.")

    _ACTIVE_BROKER = paper_broker
    return _ACTIVE_BROKER
