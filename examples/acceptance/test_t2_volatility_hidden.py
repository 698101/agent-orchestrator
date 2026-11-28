"""Supervisor-held acceptance tests for task t2."""
import math
import statistics

import pytest

from pricestats.volatility import annualized_volatility


def test_matches_sample_std_scaled():
    r = [0.01, -0.02, 0.015, 0.0, -0.005]
    assert annualized_volatility(r) == pytest.approx(statistics.stdev(r) * math.sqrt(252))


def test_custom_periods():
    r = [0.02, -0.01, 0.03]
    assert annualized_volatility(r, periods_per_year=12) == pytest.approx(statistics.stdev(r) * math.sqrt(12))


def test_constant_returns_zero():
    assert annualized_volatility([0.01, 0.01, 0.01]) == pytest.approx(0.0)


def test_too_few_returns():
    with pytest.raises(ValueError):
        annualized_volatility([0.01])
    with pytest.raises(ValueError):
        annualized_volatility([])


def test_invalid_periods():
    with pytest.raises(ValueError):
        annualized_volatility([0.01, 0.02], periods_per_year=0)
