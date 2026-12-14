"""What is promoted: a rule and its waiting allowance, as one hashed document.

Document (exactly these keys)::

    {"policy_format": 1, "rule": <rule>, "waiting_allowance": <integer >= 0, or "unrestricted">}

A rule says nothing about how long it may make an order wait, so a rule on its own is
refused here. The same rule under two allowances is two policies with two hashes, and a
policy without a limit has to say so.
"""

from __future__ import annotations

import copy
from typing import Any

from aftershock.studies.release_order.rules import RULE_KEYS, RuleError, validate_rule

POLICY_FORMAT = 1
POLICY_KEYS = frozenset({"policy_format", "rule", "waiting_allowance"})
UNRESTRICTED = "unrestricted"


def validate_policy(document: Any) -> None:
    """Raise :class:`RuleError` unless ``document`` is a well-formed policy."""
    if isinstance(document, dict) and set(document) == RULE_KEYS:
        raise RuleError("a bare rule is not a policy: it does not say what its waiting "
                        "allowance is")
    if not isinstance(document, dict) or set(document) != POLICY_KEYS:
        raise RuleError(f"a policy is a mapping with exactly the keys {sorted(POLICY_KEYS)}")
    version, allowance = document["policy_format"], document["waiting_allowance"]
    if isinstance(version, bool) or version != POLICY_FORMAT or not isinstance(version, int):
        raise RuleError(f"policy format must be {POLICY_FORMAT}")
    if allowance != UNRESTRICTED and (
            not isinstance(allowance, int) or isinstance(allowance, bool) or allowance < 0):
        raise RuleError(f"the waiting allowance is an integer >= 0 or {UNRESTRICTED!r}")
    validate_rule(document["rule"])


def make_policy(rule: dict[str, Any], allowance: int | None) -> dict[str, Any]:
    """The policy of ``rule`` under ``allowance`` (None: no limit, written out)."""
    document = {"policy_format": POLICY_FORMAT, "rule": copy.deepcopy(rule),
                "waiting_allowance": UNRESTRICTED if allowance is None else allowance}
    validate_policy(document)
    return document


def policy_parts(document: Any) -> tuple[dict[str, Any], int | None]:
    """(rule, allowance) as the seat takes them, only from a valid policy."""
    validate_policy(document)
    allowance = document["waiting_allowance"]
    return copy.deepcopy(document["rule"]), None if allowance == UNRESTRICTED else allowance
