from collectors.orderbook import BoundedOrderbook
from core.clock import now_utc_ms


def fresh_book(symbol, bid, ask, *, depth=100, sequence=1):
    book = BoundedOrderbook(symbol)
    now = now_utc_ms()
    assert book.apply_snapshot([(bid, depth)], [(ask, depth)], sequence, now, received_at_ms=now)
    return book
