"""Aggregation for recorded study output that is identical on every Python version.

``sum()`` over floats is not: Python 3.12 changed it to compensated summation, so
the same six numbers can add up to a different last bit on 3.11 and on 3.13, and
a mean that lands on a rounding boundary then prints a different final digit. A
result file that must reproduce byte for byte cannot depend on that.

``math.fsum`` returns the correctly rounded sum on every version and for every
order of its inputs, so everything a study averages goes through here.
"""

from __future__ import annotations

import math
from collections.abc import Iterable


def exact_sum(values: Iterable[float | int]) -> float:
    """Correctly rounded sum, independent of input order and Python version."""
    return math.fsum(values)


def mean(values: Iterable[float | int | None], digits: int | None = None) -> float | None:
    """Mean of the non-None values, optionally rounded; None when there are none."""
    kept = [v for v in values if v is not None]
    if not kept:
        return None
    value = math.fsum(kept) / len(kept)
    return value if digits is None else round(value, digits)
