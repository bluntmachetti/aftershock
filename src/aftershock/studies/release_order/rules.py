"""A release-order rule: a small JSON document that gives each waiting order a sort key.

Document (exactly these keys)::

    {"format": 1, "id": "<name>", "version": 1, "key": [<expression>, ...]}

``key`` has one to four expressions; orders are sorted by them in turn, smallest
first, and then by order id, which the host adds and a rule cannot see. An
expression is one of

- an integer literal;
- an input: ``"tick"`` (the current tick), ``"deadline"`` (the last tick at which the
  order can be released on time) or ``"arrival"`` (the tick it arrived);
- ``[operator, argument, ...]``: ``add sub mul min max`` (two arguments), ``neg abs``
  (one), and the comparisons ``lt le eq ne ge gt`` (two; 1 when true, else 0).

Integers only. There is no division and no loop, so evaluation always ends; a value
beyond ``MAX_MAGNITUDE`` is an error. A rule's identity is the SHA-256 of its
canonical JSON (:func:`aftershock.playbooks.document_sha256`).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, NamedTuple

FORMAT = 1
RULE_KEYS = frozenset({"format", "id", "version", "key"})
INPUTS: tuple[str, ...] = ("tick", "deadline", "arrival")
MAX_KEY_PARTS = 4
MAX_NODES = 64
MAX_DEPTH = 12
MAX_MAGNITUDE = 10**12

_BINARY: dict[str, Callable[[int, int], int]] = {
    "add": lambda a, b: a + b,
    "sub": lambda a, b: a - b,
    "mul": lambda a, b: a * b,
    "min": min,
    "max": max,
    "lt": lambda a, b: int(a < b),
    "le": lambda a, b: int(a <= b),
    "eq": lambda a, b: int(a == b),
    "ne": lambda a, b: int(a != b),
    "ge": lambda a, b: int(a >= b),
    "gt": lambda a, b: int(a > b),
}
_UNARY: dict[str, Callable[[int], int]] = {"neg": lambda a: -a, "abs": abs}


class RuleError(ValueError):
    """A rule document, an evaluation or a returned order that the host refuses."""


class Waiting(NamedTuple):
    """One order operations may release: its id, deadline and arrival tick."""

    id: str
    deadline: int
    arrival: int


# (rule, tick, waiting orders) -> the order ids, first to release first.
Evaluator = Callable[[dict[str, Any], int, Sequence[Waiting]], list[str]]


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_expression(node: Any, depth: int) -> int:
    """Raise unless ``node`` is a well-formed expression; return its node count."""
    if depth > MAX_DEPTH:
        raise RuleError(f"an expression may be nested at most {MAX_DEPTH} deep")
    if _is_int(node):
        if abs(node) > MAX_MAGNITUDE:
            raise RuleError(f"integer {node} is beyond {MAX_MAGNITUDE}")
        return 1
    if isinstance(node, str):
        if node not in INPUTS:
            raise RuleError(f"unknown input {node!r}; inputs: {list(INPUTS)}")
        return 1
    if not isinstance(node, list) or not node or not isinstance(node[0], str):
        raise RuleError(f"not an expression: {node!r}")
    operator, arguments = node[0], node[1:]
    wanted = 2 if operator in _BINARY else 1 if operator in _UNARY else None
    if wanted is None:
        raise RuleError(f"unknown operator {operator!r}; "
                        f"operators: {sorted(_BINARY) + sorted(_UNARY)}")
    if len(arguments) != wanted:
        raise RuleError(f"{operator} takes {wanted} argument(s), got {len(arguments)}")
    return 1 + sum(_check_expression(a, depth + 1) for a in arguments)


def validate_rule(document: Any) -> None:
    """Raise :class:`RuleError` unless ``document`` is a well-formed rule."""
    if not isinstance(document, dict) or set(document) != RULE_KEYS:
        raise RuleError(f"a rule is a mapping with exactly the keys {sorted(RULE_KEYS)}")
    if not _is_int(document["format"]) or document["format"] != FORMAT:
        raise RuleError(f"rule format must be {FORMAT}")
    if not isinstance(document["id"], str) or not document["id"]:
        raise RuleError("rule id must be a non-empty string")
    if not _is_int(document["version"]) or document["version"] < 1:
        raise RuleError("rule version must be an integer >= 1")
    key = document["key"]
    if not isinstance(key, list) or not 1 <= len(key) <= MAX_KEY_PARTS:
        raise RuleError(f"rule key must be a list of 1 to {MAX_KEY_PARTS} expressions")
    nodes = sum(_check_expression(part, 1) for part in key)
    if nodes > MAX_NODES:
        raise RuleError(f"a rule may have at most {MAX_NODES} nodes, got {nodes}")


def evaluate(node: Any, inputs: dict[str, int]) -> int:
    """The integer value of a validated expression."""
    if _is_int(node):
        return int(node)
    if isinstance(node, str):
        return inputs[node]
    arguments = [evaluate(a, inputs) for a in node[1:]]
    value = (_BINARY[node[0]](*arguments) if node[0] in _BINARY
             else _UNARY[node[0]](*arguments))
    if abs(value) > MAX_MAGNITUDE:
        raise RuleError(f"a rule value is beyond {MAX_MAGNITUDE}")
    return value


def order_by_rule(rule: dict[str, Any], tick: int, waiting: Sequence[Waiting]) -> list[str]:
    """``waiting`` sorted by the rule's key, then by id."""
    def key(order: Waiting) -> tuple[tuple[int, ...], str]:
        inputs = {"tick": tick, "deadline": order.deadline, "arrival": order.arrival}
        return tuple(evaluate(part, inputs) for part in rule["key"]), order.id

    return [order.id for order in sorted(waiting, key=key)]


def check_permutation(result: Any, waiting: Sequence[Waiting]) -> list[str]:
    """``result`` as a list, or :class:`RuleError` unless it names every waiting order
    exactly once and nothing else."""
    if not isinstance(result, list) or not all(isinstance(i, str) for i in result):
        raise RuleError("an evaluator must return a list of order ids")
    expected = {order.id for order in waiting}
    repeated = sorted({i for i in result if result.count(i) > 1})
    missing = sorted(expected - set(result))
    unknown = sorted(set(result) - expected)
    if repeated or missing or unknown:
        raise RuleError(f"the returned order is not a permutation of the waiting orders: "
                        f"missing {missing}, repeated {repeated}, unknown {unknown}")
    return result
