from __future__ import annotations

from typing import Iterable


def simple_returns(prices: Iterable[float]) -> list[float]:
    """Period-over-period simple returns: r_t = p_t / p_{t-1} - 1."""
    p = [float(x) for x in prices]
    if any(x <= 0 for x in p):
        raise ValueError("prices must be positive")
    return [b / a - 1.0 for a, b in zip(p, p[1:])]
