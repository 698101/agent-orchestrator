"""Supervisor-held acceptance tests for task t1 (never shown to the implementer)."""
import pytest

from pricestats.risk import max_drawdown


def test_known_drawdown():
    assert max_drawdown([100, 120, 90, 130, 65]) == pytest.approx(0.5)


def test_monotonic_up_is_zero():
    assert max_drawdown([1, 2, 3, 4]) == 0.0


def test_short_inputs():
    assert max_drawdown([]) == 0.0
    assert max_drawdown([42.0]) == 0.0


def test_accepts_generators_and_tuples():
    assert max_drawdown(x for x in (10, 5, 10)) == pytest.approx(0.5)
    assert max_drawdown((10, 8)) == pytest.approx(0.2)


def test_rejects_non_positive_prices():
    with pytest.raises(ValueError):
        max_drawdown([10, -1, 5])
    with pytest.raises(ValueError):
        max_drawdown([10, 0])


def test_returns_positive_fraction():
    dd = max_drawdown([50, 40, 45])
    assert 0.0 <= dd <= 1.0
