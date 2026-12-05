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


# Confirmed monthly schedules, checked December 5, 2026. No guessed recurrence.
BLS_SOURCE = "https://www.bls.gov/schedule/2026/"
FED_SOURCE = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
VERIFIED_THROUGH = "2026-12-31T23:59:59Z"


def _epoch(iso: str) -> int:
    return int(datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


def _event(name, iso, source):
    return {"name": name, "timestamp_ms": _epoch(iso), "iso": iso, "source": source}


SCHEDULED_MACRO_EVENTS: List[Dict[str, Any]] = [
    _event("US_NFP_OCT2026", "2026-10-02T12:30:00Z", BLS_SOURCE),
    _event("US_CPI_OCT2026", "2026-10-14T12:30:00Z", BLS_SOURCE),
    _event("FOMC_RATE_DECISION_OCT2026", "2026-10-28T18:00:00Z", FED_SOURCE),
    _event("US_NFP_NOV2026", "2026-11-06T13:30:00Z", BLS_SOURCE),
    _event("US_CPI_NOV2026", "2026-11-10T13:30:00Z", BLS_SOURCE),
    _event("US_NFP_DEC2026", "2026-12-04T13:30:00Z", BLS_SOURCE),
    _event("FOMC_RATE_DECISION_DEC2026", "2026-12-09T19:00:00Z", FED_SOURCE),
    _event("FOMC_PRESS_CONFERENCE_DEC2026", "2026-12-09T19:30:00Z", FED_SOURCE),
    _event("US_CPI_DEC2026", "2026-12-10T13:30:00Z", BLS_SOURCE),
]


def get_macro_calendar_coverage(now_ms: Optional[int] = None) -> Dict[str, Any]:
    ts = now_utc_ms() if now_ms is None else now_ms
    known = _epoch("2026-10-01T00:00:00Z") <= ts <= _epoch(VERIFIED_THROUGH)
    return {"status": "KNOWN_LISTED_EVENTS" if known else "UNVERIFIED",
            "verified_through_utc": VERIFIED_THROUGH, "sources": [BLS_SOURCE, FED_SOURCE]}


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
    ts = now_utc_ms() if timestamp_ms is None else timestamp_ms
    buffer_ms = buffer_minutes * 60 * 1000

    for event in SCHEDULED_MACRO_EVENTS:
        event_ts = event["timestamp_ms"]
        if abs(ts - event_ts) <= buffer_ms:
            return True, event["name"]

    return False, None


def get_upcoming_macro_events(
    now_ms: Optional[int] = None,
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """Returns the next scheduled macro events after now_ms."""
    ts = now_ms or now_utc_ms()
    upcoming = [e for e in SCHEDULED_MACRO_EVENTS if e["timestamp_ms"] >= (ts - 3600_000)]
    return sorted(upcoming, key=lambda x: x["timestamp_ms"])[:limit]
