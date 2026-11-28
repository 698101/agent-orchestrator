import pytest

from pricestats import simple_returns


def test_simple_returns_basic():
    assert simple_returns([100, 110, 99]) == pytest.approx([0.1, -0.1])


def test_simple_returns_short_input():
    assert simple_returns([5]) == []
    assert simple_returns([]) == []


def test_simple_returns_rejects_non_positive():
    with pytest.raises(ValueError):
        simple_returns([1, 0, 2])
