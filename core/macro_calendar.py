"""Macroeconomic Event Calendar & Volatility Window Guard.

Provides offline, zero-latency detection of high-kurtosis US macroeconomic
release windows (FOMC Rate Decisions, US CPI, Non-Farm Payrolls).

Implements an automated entry lockout window (+/- 30 minutes) around these binary
news releases to protect swing pullback and breakout strategies from whip-saw
stop-outs without altering strategy parameters (FM-5 compliant).
"""
import datetime
from typing import Tuple, Optional, List, Dict, Any
from core.clock import now_utc_ms


# Static UTC timestamps (epoch ms) of major 2026 economic releases
# Format: (event_name, epoch_ms, iso_str)
SCHEDULED_MACRO_EVENTS: List[Dict[str, Any]] = [
    # October 2026
    {"name": "US_NFP_OCT2026", "timestamp_ms": 1790944200000, "iso": "2026-10-02T12:30:00Z"},
    {"name": "US_CPI_OCT2026", "timestamp_ms": 1791981000000, "iso": "2026-10-14T12:30:00Z"},
    {"name": "FOMC_RATE_DECISION_OCT2026", "timestamp_ms": 1793210400000, "iso": "2026-10-28T18:00:00Z"},
    # November 2026
    {"name": "US_NFP_NOV2026", "timestamp_ms": 1793968200000, "iso": "2026-11-06T12:30:00Z"},
    {"name": "US_CPI_NOV2026", "timestamp_ms": 1794400200000, "iso": "2026-11-11T12:30:00Z"},
    # December 2026
    {"name": "US_NFP_DEC2026", "timestamp_ms": 1796387400000, "iso": "2026-12-04T12:30:00Z"},
    {"name": "US_CPI_DEC2026", "timestamp_ms": 1796819400000, "iso": "2026-12-09T12:30:00Z"},
    {"name": "FOMC_RATE_DECISION_DEC2026", "timestamp_ms": 1797444000000, "iso": "2026-12-16T18:00:00Z"},
]


def is_macro_volatility_window(
    timestamp_ms: Optional[int] = None,
    buffer_minutes: int = 30,
) -> Tuple[bool, Optional[str]]:
    """Checks if the given timestamp falls within +/- buffer_minutes of a major macro event.

    Args:
        timestamp_ms: Current UTC epoch ms. Defaults to now_utc_ms().
        buffer_minutes: Exclusion window in minutes around the event (default 30 mins).

    Returns:
        (is_in_window, event_name_or_None)
    """
    ts = timestamp_ms or now_utc_ms()
    buffer_ms = buffer_minutes * 60 * 1000

    for event in SCHEDULED_MACRO_EVENTS:
        event_ts = event["timestamp_ms"]
        if abs(ts - event_ts) <= buffer_ms:
            return True, event["name"]

    # Rule-based recurring release windows (First Friday NFP @ 12:30 UTC)
    dt = datetime.datetime.fromtimestamp(ts / 1000.0, tz=datetime.timezone.utc)
    if dt.weekday() == 4 and 1 <= dt.day <= 7:
        nfp_time = dt.replace(hour=12, minute=30, second=0, microsecond=0)
        nfp_ms = int(nfp_time.timestamp() * 1000)
        if abs(ts - nfp_ms) <= buffer_ms:
            return True, f"US_NFP_{dt.strftime('%b%Y').upper()}"

    return False, None


def get_upcoming_macro_events(
    now_ms: Optional[int] = None,
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """Returns the next scheduled macro events after now_ms."""
    ts = now_ms or now_utc_ms()
    upcoming = [e for e in SCHEDULED_MACRO_EVENTS if e["timestamp_ms"] >= (ts - 3600_000)]
    return sorted(upcoming, key=lambda x: x["timestamp_ms"])[:limit]
