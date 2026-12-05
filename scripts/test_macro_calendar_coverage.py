from datetime import datetime

from core.macro_calendar import get_macro_calendar_coverage, is_macro_volatility_window


def stamp(iso):
    return int(datetime.fromisoformat(iso).timestamp() * 1000)


def test_eastern_standard_time_and_verified_december_releases():
    assert is_macro_volatility_window(stamp("2026-12-04T13:30:00+00:00"))[0]
    assert not is_macro_volatility_window(stamp("2026-12-04T12:30:00+00:00"))[0]
    assert is_macro_volatility_window(stamp("2026-12-09T19:00:00+00:00"))[0]
    assert is_macro_volatility_window(stamp("2026-12-10T13:30:00+00:00"))[0]
    assert not is_macro_volatility_window(stamp("2026-12-16T18:00:00+00:00"))[0]


def test_unverified_month_does_not_invent_nfp():
    ts = stamp("2027-01-01T12:30:00+00:00")
    assert not is_macro_volatility_window(ts)[0]
    assert get_macro_calendar_coverage(ts)["status"] == "UNVERIFIED"
