"""What became of every waiting limit of a run.

An order gets its limit when the original order would have released it: that tick plus
the allowance. Each order the seat could release is in exactly one group:

- ``met``: released by its limit, also when the limit falls after the run;
- ``missed``: released after it, or not released although it fell inside the run;
- ``open``: not released, and the limit falls after the run, so nobody can say;
- ``never_set``: the original order would not have released it during the run either, or
  the policy is unrestricted.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

GROUPS = ("met", "missed", "open", "never_set")


def limit_groups(candidates: Iterable[str], shadow: Mapping[str, int],
                 released: Mapping[str, int], allowance: int | None, ticks: int
                 ) -> dict[str, list[str]]:
    """``shadow`` and ``released``: order id -> tick, for a run of ``ticks`` ticks."""
    groups: dict[str, list[str]] = {name: [] for name in GROUPS}
    for order_id in sorted(candidates):
        at = released.get(order_id)
        if allowance is None or order_id not in shadow:
            group = "never_set"
        else:
            limit = shadow[order_id] + allowance
            if at is not None:
                group = "met" if at <= limit else "missed"
            else:
                group = "open" if limit > ticks - 1 else "missed"
        groups[group].append(order_id)
    return groups


def count_groups(groups: Mapping[str, list[str]]) -> dict[str, int]:
    return {name: len(groups[name]) for name in GROUPS}


def limit_problems(counts: Mapping[str, int]) -> list[str]:
    """Why the limits of a policy that has some were not shown to be kept (empty: they
    were). Orders whose limit was never set are for the report; they decide nothing."""
    problems = []
    if counts["missed"]:
        problems.append("waiting limit missed")
    if counts["met"] + counts["missed"] == 0:
        problems.append("no waiting limit was tested")
    if counts["open"]:
        problems.append(f"{counts['open']} waiting limits still open at the end of the run")
    return problems
