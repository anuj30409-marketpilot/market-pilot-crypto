import asyncio

import pytest

from collectors.orderbook import BoundedOrderbook
from core.clock import now_utc_ms
from paper.passive_entry import observe_limit_fill


def setup_book():
    book = BoundedOrderbook("BTCUSDT")
    now = now_utc_ms() - 1
    assert book.apply_snapshot([[100, 10]], [[101, 10]], 1, now, received_at_ms=now)
    return book


@pytest.mark.asyncio
async def test_visible_passive_limit_alone_is_not_a_fill():
    assert await observe_limit_fill(setup_book(), "BUY", 1000, window_s=0.15) is None


@pytest.mark.asyncio
async def test_after_post_book_can_support_only_a_partial_fill():
    ob = setup_book()

    async def send_after_post():
        await asyncio.sleep(0.16)
        now = now_utc_ms()
        assert ob.apply_snapshot([[98, 5]], [[99, 3]], 2, now, received_at_ms=now)

    task = asyncio.create_task(send_after_post())
    result = await observe_limit_fill(ob, "BUY", 1000, window_s=0.6)
    await task
    assert result.partial
    assert result.avg_price == 99
    assert result.filled_notional == 297


@pytest.mark.asyncio
async def test_limit_cannot_start_crossed():
    with pytest.raises(ValueError, match="crosses"):
        await observe_limit_fill(setup_book(), "BUY", 1000, posted_limit=101)
