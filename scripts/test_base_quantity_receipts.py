import pytest

from paper.slippage import walk_base_quantity


def test_shallow_exit_records_only_quantity_and_fees_actually_supported():
    receipt = walk_base_quantity("SELL", 10, [(80, 4)])
    assert receipt.fills == ((80, 4),)
    assert receipt.filled_base == 4
    assert receipt.remaining_base == 6
    assert receipt.filled_notional == 320
    assert receipt.avg_price == 80
    assert receipt.fee_usdt == pytest.approx(0.128)


def test_full_exit_keeps_base_quantity_when_price_differs_from_entry():
    result = walk_base_quantity("SELL", 10, [(150, 8), (149, 9)])
    assert result.fills == ((150, 8), (149, 2))
    assert result.remaining_base == 0
    assert result.filled_notional == 1498


def test_no_depth_means_no_price_or_fee():
    result = walk_base_quantity("SELL", 10, [])
    assert result.filled_base == 0
    assert result.remaining_base == 10
    assert result.avg_price is None
    assert result.fee_usdt == 0


@pytest.mark.parametrize("side,levels,limit,expected", [
    ("SELL", [(99, 5), (101, 3)], 100, ((101, 3),)),
    ("BUY", [(101, 5), (99, 3)], 100, ((99, 3),)),
])
def test_limit_never_executes_at_a_worse_price(side, levels, limit, expected):
    assert walk_base_quantity(side, 5, levels, limit_price=limit).fills == expected


@pytest.mark.parametrize("levels", [[(float("nan"), 4)], [(80, -4)], [(80, 4), (80, 4)]])
def test_malformed_or_repeated_book_is_rejected(levels):
    with pytest.raises(ValueError):
        walk_base_quantity("SELL", 10, levels)


def test_lotted_entry_never_rounds_up_depth_or_executable_notional():
    from paper.slippage import walk_lotted_entry

    result = walk_lotted_entry("BUY", 1, [(101, 0.37), (102, 0.31)], 57, lot_step=0.1)
    assert result.filled_base == pytest.approx(0.5)
    assert result.filled_notional == pytest.approx(50.63)
    assert result.remaining_base == pytest.approx(0.5)
