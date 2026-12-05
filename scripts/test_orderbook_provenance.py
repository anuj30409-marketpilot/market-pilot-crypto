"""Receive-time and ordering regressions, with no exchange access."""
import pytest
from collectors.orderbook import BoundedOrderbook


def test_receipt_frozen_and_old_book_not_executable():
    book = BoundedOrderbook("BTCUSDT")
    assert book.apply_snapshot([[99, 1]], [[101, 1]], 1, 100_000, received_at_ms=100_010)
    assert book.get_snapshot().received_at_ms == 100_010
    assert book.get_executable_snapshot(now_ms=100_500).event_time_ms == 100_000
    with pytest.raises(ValueError, match="fresh exchange evidence"):
        book.get_executable_snapshot(now_ms=103_001)
    assert book.get_snapshot().received_at_ms == 100_010


def test_diagnostic_snapshot_cannot_execute():
    book = BoundedOrderbook("BTCUSDT")
    assert book.apply_snapshot([[99, 1]], [[101, 1]], 1)
    assert book.get_snapshot().event_time_ms == 0
    with pytest.raises(ValueError, match="fresh exchange evidence"):
        book.get_executable_snapshot()


def test_disconnect_and_delayed_replay_do_not_restore_liquidity():
    book = BoundedOrderbook("BTCUSDT")
    assert book.apply_snapshot([[99, 1]], [[101, 1]], 2, 100_000, received_at_ms=100_010)
    book.invalidate()
    assert not book.apply_snapshot([[97, 1]], [[103, 1]], 2, 100_000, received_at_ms=100_020)
    assert not book.apply_snapshot([[97, 1]], [[103, 1]], 3, 99_999, received_at_ms=100_020)
    with pytest.raises(ValueError):
        book.get_executable_snapshot(now_ms=100_022)
    assert book.apply_snapshot([[98, 1]], [[102, 1]], 4, 100_030, received_at_ms=100_040)
    assert book.get_executable_snapshot(now_ms=100_050).best_bid == 98


@pytest.mark.parametrize("bid, ask", [(100, 100), (101, 100), (float("inf"), 100)])
def test_bad_book_invalidates_old_liquidity(bid, ask):
    book = BoundedOrderbook("BTCUSDT")
    assert book.apply_snapshot([[99, 1]], [[101, 1]], 1, 100_000, received_at_ms=100_010)
    assert not book.apply_snapshot([[bid, 1]], [[ask, 1]], 2, 100_020, received_at_ms=100_025)
    with pytest.raises(ValueError):
        book.get_executable_snapshot(now_ms=100_030)
