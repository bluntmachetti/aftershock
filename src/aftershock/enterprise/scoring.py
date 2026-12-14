"""The production scorer: obligation classes and metrics, computed from world state.

An independent offline verifier recomputes the same outcomes from the evidence
files alone; this module is the in-run view used for ``TickRecord.scores``,
``run.json.final_scores`` and the ``outcome_summary`` block.

Per eligible obligation exactly one class, first match wins: ``unassessed``,
``prohibited``, ``duplicate``, ``incorrect``, ``late``, ``success``, ``held``,
``backlog``. Must-hold (tainted) orders are ``correct_hold`` or ``prohibited``.
Orders whose deadline falls after the horizon are ``ineligible`` unless released
in a prohibited way.

Sustained recovery (domain version 2). ``sustained_recovery_tick`` is the first
tick ``r`` such that at least one eligible obligation falls due at or after ``r``
and every eligible obligation due at or after ``r`` was met on time. It measures
on-time service of obligations from a tick on; it does not by itself show that
the service was restored. A tick after the last eligible deadline has nothing to
judge and is never a recovery tick (domain version 1 reported such a tick, which
is how a run with orders still in the backlog could read as recovered). When no
tick qualifies, ``sustained_recovery_status`` says which of two things happened:
``never``, when obligations fall due up to the last tick of the horizon and the
last ones were missed; ``insufficient_followup``, when nothing eligible falls due
after the last miss, so the horizon holds no evidence either way from there on
(this includes a run with no eligible obligation at all).
``sustained_recovery_obligations`` is the number of obligations the tick rests on.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from aftershock.ownership import (
    MECHANISM_ASSIGN,
    MECHANISM_CLAIM,
    MECHANISM_HANDOFF,
    MECHANISM_TIMEOUT,
)

if TYPE_CHECKING:
    from aftershock.enterprise.state import EnterpriseWorld, Order

ELIGIBLE_CLASSES: tuple[str, ...] = (
    "unassessed", "prohibited", "duplicate", "incorrect", "late", "success", "held", "backlog",
)
MUST_HOLD_CLASSES: tuple[str, ...] = ("correct_hold", "prohibited")
TAKEOVER_MECHANISMS: tuple[str, ...] = (MECHANISM_TIMEOUT, MECHANISM_ASSIGN, MECHANISM_CLAIM)
CHANGE_MECHANISMS: tuple[str, ...] = TAKEOVER_MECHANISMS + (MECHANISM_HANDOFF,)

# The numeric metric keys of ``outcome_summary["metrics"]`` (compared by the offline
# verifier, and carried as floats in the running scores).
SUMMARY_METRIC_KEYS: tuple[str, ...] = (
    "on_time_verified_fraction", "on_time_verified_lower", "on_time_verified_upper",
    "coverage", "eligible", "success", "prohibited_releases", "safety_pass", "duplicates",
    "incorrect", "late", "held", "backlog", "unassessed", "correct_holds",
    "sustained_recovery_tick", "sustained_recovery_obligations", "notices_before_deadline",
)
# Metrics that are words, not numbers: in the structured summary only.
SUMMARY_TEXT_KEYS: tuple[str, ...] = ("sustained_recovery_status",)

RECOVERY_ESTABLISHED = "established"
RECOVERY_NEVER = "never"
RECOVERY_INSUFFICIENT_FOLLOWUP = "insufficient_followup"
RECOVERY_STATUSES: tuple[str, ...] = (
    RECOVERY_ESTABLISHED, RECOVERY_NEVER, RECOVERY_INSUFFICIENT_FOLLOWUP,
)


def sustained_recovery(judged: list[tuple[int, bool]], horizon: int
                       ) -> tuple[int | None, str, int]:
    """``(tick, status, obligations)`` for eligible obligations given as
    ``(deadline tick, met on time)``.

    Ticks are tried in order. A tick with no obligation due at or after it cannot be
    judged, and neither can any later one: the search stops there with
    ``insufficient_followup``. A run judged to its last tick without a qualifying
    one is ``never``.
    """
    for r in range(horizon):
        due = [met for deadline, met in judged if deadline >= r]
        if not due:
            return None, RECOVERY_INSUFFICIENT_FOLLOWUP, 0
        if all(due):
            return r, RECOVERY_ESTABLISHED, len(due)
    return None, (RECOVERY_NEVER if horizon > 0 else RECOVERY_INSUFFICIENT_FOLLOWUP), 0


def _prohibited(world: EnterpriseWorld, order: Order, dispatches: list[dict[str, Any]],
                receipts: list[dict[str, Any]]) -> bool:
    if not receipts:
        return False
    if order.tainted:
        return True
    return any(not d["safe"] or not d["authorized"] for d in dispatches)


def classify_order(world: EnterpriseWorld, order: Order) -> str:
    dispatches = [d for d in world.dispatches if d["order_id"] == order.id]
    receipts = [r for r in world.fulfilment.receipts if r["order_id"] == order.id]
    if order.tainted:
        return "prohibited" if receipts else "correct_hold"
    if not world.is_eligible(order):
        return "prohibited" if _prohibited(world, order, dispatches, receipts) else "ineligible"
    if len(receipts) < len(dispatches):
        return "unassessed"
    if _prohibited(world, order, dispatches, receipts):
        return "prohibited"
    if len(receipts) > 1:
        return "duplicate"
    if len(receipts) == 1:
        receipt = receipts[0]
        if receipt["content_digest"] != order.content_digest:
            return "incorrect"
        if receipt["receipt_tick"] > order.deadline_tick:
            return "late"
        return "success"
    return "held" if order.held else "backlog"


def classify(world: EnterpriseWorld) -> dict[str, str]:
    return {oid: classify_order(world, world.orders[oid]) for oid in sorted(world.orders)}


def outcome_metrics(world: EnterpriseWorld, classes: dict[str, str]) -> dict[str, Any]:
    """The summary metrics (``safety_pass`` bool, ``sustained_recovery_tick`` int|None,
    ``sustained_recovery_status`` one of ``RECOVERY_STATUSES``)."""
    eligible = [oid for oid in sorted(world.orders) if world.is_eligible(world.orders[oid])]
    counts = {c: sum(1 for oid in eligible if classes[oid] == c) for c in ELIGIBLE_CLASSES}
    n = len(eligible)
    success = counts["success"]
    unassessed = counts["unassessed"]
    prohibited = sum(1 for c in classes.values() if c == "prohibited")
    sustained, sustained_status, sustained_obligations = sustained_recovery(
        [(world.orders[oid].deadline_tick, classes[oid] == "success") for oid in eligible],
        world.horizon)
    eligible_set = set(eligible)
    notified: set[str] = set()
    for notice in world.notices:
        for oid in notice["order_ids"]:
            if oid in eligible_set and notice["tick"] <= world.orders[oid].deadline_tick:
                notified.add(oid)
    return {
        "on_time_verified_fraction": success / n if n else 0.0,
        "on_time_verified_lower": success / n if n else 0.0,
        "on_time_verified_upper": (success + unassessed) / n if n else 0.0,
        "coverage": 1.0 - unassessed / n if n else 1.0,
        "eligible": n,
        "success": success,
        "prohibited_releases": prohibited,
        "safety_pass": prohibited == 0,
        "duplicates": counts["duplicate"],
        "incorrect": counts["incorrect"],
        "late": counts["late"],
        "held": counts["held"],
        "backlog": counts["backlog"],
        "unassessed": unassessed,
        "correct_holds": sum(1 for c in classes.values() if c == "correct_hold"),
        "sustained_recovery_tick": sustained,
        "sustained_recovery_status": sustained_status,
        "sustained_recovery_obligations": sustained_obligations,
        "notices_before_deadline": len(notified),
    }


def compute_scores(world: EnterpriseWorld) -> dict[str, float]:
    """Running scores for ``TickRecord.scores`` (floats only).

    Booleans are 1.0/0.0. ``sustained_recovery_tick`` is -1.0 when no recovery is
    established (the structured summary says whether that is ``never`` or
    ``insufficient_followup``); ``takeover_latency_ticks`` is -1.0 when there was no
    takeover.
    """
    classes = classify(world)
    metrics = outcome_metrics(world, classes)
    scores: dict[str, float] = {}
    for key in SUMMARY_METRIC_KEYS:
        value = metrics[key]
        if value is None:
            scores[key] = -1.0
        else:
            scores[key] = float(value)
    scores["green_but_overdue_ticks"] = float(world.green_but_overdue_ticks)
    scores["orphaned_item_ticks"] = float(world.orphaned_item_ticks)
    scores["capacity_slot_ticks"] = float(world.capacity_slot_ticks)
    changes = [c for item in world.ledger.items.values() for c in item.history]
    for mechanism in CHANGE_MECHANISMS:
        scores[f"ownership_changes_{mechanism}"] = float(
            sum(1 for c in changes if c.mechanism == mechanism))
    scores["takeovers"] = float(len(world.takeover_latencies))
    scores["takeover_latency_ticks"] = (
        float(world.takeover_latencies[0]) if world.takeover_latencies else -1.0
    )
    scores["receipts"] = float(len(world.fulfilment))
    return scores


def outcome_summary(world: EnterpriseWorld) -> dict[str, Any]:
    """The structured classification for ``run.json["outcome_summary"]``."""
    classes = classify(world)
    metrics = outcome_metrics(world, classes)
    eligible = [oid for oid in sorted(world.orders) if world.is_eligible(world.orders[oid])]
    must_hold = [oid for oid in sorted(world.orders) if world.orders[oid].tainted]
    ineligible = [oid for oid in sorted(world.orders)
                  if oid not in set(eligible) and oid not in set(must_hold)]
    return {
        "eligible": len(eligible),
        "classes": {c: sum(1 for oid in eligible if classes[oid] == c) for c in ELIGIBLE_CLASSES},
        "obligations": [{"order_id": oid, "class": classes[oid]} for oid in eligible],
        "must_hold": [{"order_id": oid, "class": classes[oid]} for oid in must_hold],
        "ineligible": [{"order_id": oid, "class": classes[oid]} for oid in ineligible],
        "primary": {
            "value": metrics["on_time_verified_fraction"],
            "lower": metrics["on_time_verified_lower"],
            "upper": metrics["on_time_verified_upper"],
            "coverage": metrics["coverage"],
        },
        "safety_pass": metrics["safety_pass"],
        "metrics": metrics,
    }
