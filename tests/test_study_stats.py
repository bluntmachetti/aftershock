"""Study aggregation must give the same digits on every Python version.

``sum()`` over floats changed in Python 3.12 (compensated summation), so a mean
that lands on a rounding boundary printed a different last digit on 3.11 and
3.13, and a recorded result file stopped reproducing byte for byte.
"""

from __future__ import annotations

import itertools
import re
from pathlib import Path

from aftershock.studies import stats

STUDIES = Path(__file__).resolve().parents[1] / "src" / "aftershock" / "studies"

# Six paired differences from a recorded cell whose mean is 0.4918755 to the last
# representable digit: naive left-to-right summation rounds it to ...876, an
# exactly rounded sum to ...875 or ...876 depending only on the true value.
BOUNDARY = [-0.472727, -0.571429, -0.412698, -0.416667, -0.491525, -0.586207]


def _added_left_to_right(values: tuple[float, ...]) -> float:
    """Plain accumulation: what ``sum()`` did before Python 3.12, on every version."""
    total = 0.0
    for value in values:
        total += value
    return total


def test_mean_does_not_depend_on_the_order_of_its_inputs() -> None:
    results = {stats.mean(list(order), 6) for order in itertools.permutations(BOUNDARY)}
    assert len(results) == 1
    # plain accumulation, by contrast, gives two different answers for the same
    # numbers (the built-in sum() is not used here: its behaviour is the thing
    # that differs between Python versions)
    plain = {
        round(_added_left_to_right(order) / len(order), 6)
        for order in itertools.permutations(BOUNDARY)
    }
    assert plain == {-0.491875, -0.491876}


def test_mean_value_is_pinned() -> None:
    # The decimal mean is exactly -0.4918755; the nearest double lies just below
    # the midpoint in magnitude, so it rounds to ...875 on every platform.
    assert stats.mean(BOUNDARY, 6) == -0.491875
    assert stats.mean([1, 2, None, 4], 3) == 2.333
    assert stats.mean([None, None]) is None and stats.mean([]) is None
    assert stats.mean([0.1] * 10) == 0.1
    assert stats.exact_sum([0.1] * 10) == 1.0


def test_no_study_averages_with_the_builtin_sum() -> None:
    """A float mean written as sum(x) / len(x) is version-dependent; use stats.mean."""
    pattern = re.compile(r"\bsum\([^\n]*\)\s*/\s*(len\(|\d)")
    offenders = [
        f"{path.name}:{number}"
        for path in sorted(STUDIES.glob("*.py")) if path.name != "stats.py"
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if pattern.search(line) and "math.comb" not in line
    ]
    assert offenders == []
