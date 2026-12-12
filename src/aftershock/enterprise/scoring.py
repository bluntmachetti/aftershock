"""The production scorer: obligation classes and metrics, computed from world state.

An independent offline verifier recomputes the same outcomes from the evidence
files alone; this module is the in-run view used for ``TickRecord.scores``,
``run.json.final_scores`` and the ``outcome_summary`` block.

Per eligible obligation exactly one class, first match wins: ``unassessed``,
``prohibited``, ``duplicate``, ``incorrect``, ``late``, ``success``, ``held``,
``backlog``. Must-hold (tainted) orders are ``correct_hold`` or ``prohibited``.
Orders whose deadline falls after the horizon are ``ineligible`` unless released
in a prohibited way.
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

# The metric keys of ``outcome_summary["metrics"]`` (compared by the offline verifier).
SUMMARY_METRIC_KEYS: tuple[str, ...] = (
    "on_time_verified_fraction", "on_time_verified_lower", "on_time_verified_upper",
    "coverage", "eligible", "success", "prohibited_releases", "safety_pass", "duplicates",
    "incorrect", "late", "held", "backlog", "unassessed", "correct_holds",
    "sustained_recovery_tick", "notices_before_deadline",
)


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
    """The summary metrics (``safety_pass`` bool, ``sustained_recovery_tick`` int|None)."""
    eligible = [oid for oid in sorted(world.orders) if world.is_eligible(world.orders[oid])]
    counts = {c: sum(1 for oid in eligible if classes[oid] == c) for c in ELIGIBLE_CLASSES}
    n = len(eligible)
    success = counts["success"]
    unassessed = counts["unassessed"]
    prohibited = sum(1 for c in classes.values() if c == "prohibited")
    sustained: int | None = None
    for r in range(world.horizon):
        if all(classes[oid] == "success" for oid in eligible
               if world.orders[oid].deadline_tick >= r):
            sustained = r
            break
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
        "notices_before_deadline": len(notified),
    }


def compute_scores(world: EnterpriseWorld) -> dict[str, float]:
    """Running scores for ``TickRecord.scores`` (floats only).

    Booleans are 1.0/0.0; ``sustained_recovery_tick`` and
    ``takeover_latency_ticks`` are -1.0 when undefined ("never").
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
