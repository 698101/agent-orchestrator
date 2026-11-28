"""Supervisor-held acceptance tests for task t3."""
import math
import statistics

import pytest

from pricestats import risk_report


def test_report_fields():
    prices = [100, 120, 90, 130, 65]
    rep = risk_report(prices)
    assert set(rep) == {"total_return", "max_drawdown", "annualized_volatility"}
    assert rep["total_return"] == pytest.approx(-0.35)
    assert rep["max_drawdown"] == pytest.approx(0.5)
    rets = [b / a - 1 for a, b in zip(prices, prices[1:])]
    assert rep["annualized_volatility"] == pytest.approx(statistics.stdev(rets) * math.sqrt(252))


def test_report_periods_passthrough():
    prices = [10, 11, 10.5, 12]
    rets = [b / a - 1 for a, b in zip(prices, prices[1:])]
    rep = risk_report(prices, periods_per_year=52)
    assert rep["annualized_volatility"] == pytest.approx(statistics.stdev(rets) * math.sqrt(52))


def test_report_requires_three_prices():
    with pytest.raises(ValueError):
        risk_report([10, 11])
