"""Broker selection for the approved Crypto Pilot paper-only release.

Readiness reports are evidence, not authorization. Venue credentials and
environment flags cannot arm a real broker in this build.
"""
import logging
import os
from typing import Optional

from execution.broker_base import BaseCryptoBroker
from execution.paper_broker import paper_broker

logger = logging.getLogger("execution.factory")
PAPER_ONLY_ROUTING = True
_reported_lockout = False


def get_crypto_broker(desk: Optional[str] = None, force_refresh: bool = False) -> BaseCryptoBroker:
    """Return only the existing paper broker for all consumers and desks."""
    global _reported_lockout
    mode = os.getenv("CRYPTO_EXECUTION_MODE", "PAPER").strip().upper()
    live_requested = os.getenv("ALLOW_LIVE_CRYPTO_EXECUTION", "0").strip().lower() in ("1", "true", "yes")
    if not _reported_lockout and (mode not in ("", "PAPER", "LIVE_PAPER") or live_requested):
        logger.critical("Crypto broker request conflicts with the paper-only release and will stay paper-only.")
        _reported_lockout = True
    return paper_broker
