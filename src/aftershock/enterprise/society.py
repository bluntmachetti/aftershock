"""Views by scope, the per-tick world step, and the society the engine drives.

Every view is ``{"tick", "public", "org", "role"}``. ``public`` is what a
customer could see, ``org`` is shared by the whole response, ``role`` is that
seat's private evidence only. No view ever contains anchor impairment truth, a
route's true dependency (except as a published finding or the completer's own
result), tainted flags, orders that have not arrived, the obligations, scores,
another role's block, the ownership policy or any intervention.
"""

from __future__ import annotations

import copy
from typing import Any

from aftershock.enterprise import constants as C
from aftershock.enterprise.scoring import compute_scores
from aftershock.enterprise.state import (
    FAILED,
    IN_PROGRESS,
    VERIFIED,
    EnterpriseWorld,
    world_state,
)
from aftershock.kernel.protocol import WorldEvent

STATUS_PAGE = {
    "none": "Order release is operating normally.",
    "outage": "Some orders are delayed while we restore a service.",
    "integrity": "Some orders are delayed while we complete additional checks.",
}


def route_health(world: EnterpriseWorld) -> dict[str, str]:
    """Operational health signals (they know nothing about trust dependencies)."""
    return {
        name: ("green" if route.enabled else "red")
        for name, route in sorted(world.routes.items())
    }


def org_work(world: EnterpriseWorld, tick: int) -> list[dict[str, Any]]:
    rows = []
    for item_id in sorted(world.items):
        item = world.items[item_id]
        owned = world.ledger.items[item_id]
        rows.append({
            "id": item_id,
            "kind": item.kind,
            "owner": owned.owner,
            "version": owned.version,
            "qualified": list(owned.qualified),
            "authority_from_tick": owned.authority_from_tick,
            "status_age": tick - owned.last_status_tick,
            "acknowledged": owned.acknowledged,
            "open": owned.open,
            "state": item.state,
            "progress": item.progress,
            "required_ticks": item.required_ticks,
            "slots": item.slots,
            "holds_slots": item.holds_slots,
            "verifier_role": item.verifier_role,
            "completed_by": item.completed_by,
        })
    return rows


def _queue_counts(world: EnterpriseWorld, tick: int) -> dict[str, Any]:
    arrived = [o for o in world.orders.values() if o.arrived]
    queued = [o for o in arrived if world.queued(o)]
    return {
        "queued": len(queued),
        "dispatched_total": sum(1 for o in arrived if o.dispatched),
        "held": sum(1 for o in queued if o.held),
        "quarantined": sum(1 for o in arrived if o.validation == "quarantined"),
        "oldest_deadline_in": (
            min(o.deadline_tick for o in queued) - tick if queued else None
        ),
    }


def _incident(world: EnterpriseWorld) -> dict[str, Any]:
    documented: dict[str, Any] = {}
    if world.incident_kind == "outage":
        documented = {"secondary_dependency": "independent"}
    return {
        "kind": world.incident_kind,
        "raised_tick": None if world.incident_kind == "none" else 0,
        "documented": documented,
    }


def role_block(world: EnterpriseWorld, role: str, tick: int) -> dict[str, Any]:
    """This role's private evidence only."""
    block: dict[str, Any] = {}
    integrity = world.incident_kind == "integrity"
    if role == "security" and integrity:
        block["suspect_window"] = list(C.SUSPECT_WINDOW)
        block["suspect_orders"] = sorted(o.id for o in world.orders.values() if o.suspect)
    if role == "identity":
        block["impaired_anchor"] = C.ANCHOR_IMPAIRED if integrity else None
    if role == "platform":
        block["health"] = route_health(world)
    if role == "application":
        block["buffer"] = list(world.buffer)
    if role == "operations":
        block["queue"] = [
            {
                "id": o.id, "arrival": o.arrival_tick, "deadline": o.deadline_tick,
                "status": o.validation or "queued", "held": o.held,
            }
            for oid, o in sorted(world.orders.items())
            if o.arrived and not o.dispatched
        ]
    if role == "communications":
        arrived = [world.orders[oid] for oid in sorted(world.orders) if world.orders[oid].arrived]
        block["commitments"] = [{"id": o.id, "deadline": o.deadline_tick} for o in arrived]
        block["confirmed"] = [o.id for o in arrived if world.fulfilment.count_for(o.id) > 0]
    # Evidence that follows whoever completed the work.
    secondary = world.items.get(C.ITEM_VERIFY_SECONDARY)
    if secondary is not None and secondary.completed_by == role:
        block["secondary_dependency"] = secondary.result
    revalidation = world.items.get(C.ITEM_REVALIDATE)
    if (revalidation is not None and revalidation.state == VERIFIED
            and revalidation.completed_by == role):
        block["validation"] = {
            oid: world.orders[oid].validation
            for oid in revalidation.effect.get("revalidate_orders", [])
        }
    return block


def build_view(world: EnterpriseWorld, agent_id: str, tick: int) -> dict[str, Any]:
    view: dict[str, Any] = {
        "tick": tick,
        "public": {
            "status_page": STATUS_PAGE[world.incident_kind],
            "notices": [{"tick": n["tick"], "order_ids": list(n["order_ids"])}
                        for n in world.notices],
        },
        "org": {
            "work": org_work(world, tick),
            "capacity": {"total": C.RECOVERY_SLOTS, "free": world.free_slots()},
            "routes": {
                name: {"enabled": r.enabled, "approved": r.approved, "capacity": r.capacity}
                for name, r in sorted(world.routes.items())
            },
            "findings": {t: dict(world.findings[t]) for t in sorted(world.findings)},
            "queue": _queue_counts(world, tick),
            "incident": _incident(world),
        },
        "role": role_block(world, agent_id, tick),
    }
    if world.playbook_in_view:
        # Only when the run was given a playbook option: without it views stay as they were,
        # so runs made before the option existed reproduce byte for byte.
        view["public"]["architecture_revision"] = world.architecture_revision
        view["org"]["playbook"] = copy.deepcopy(world.playbook)
    return view


def _issue_receipt(world: EnterpriseWorld, index: int, tick: int) -> WorldEvent:
    dispatch = world.dispatches[index]
    order = world.orders[dispatch["order_id"]]
    receipt = world.fulfilment.issue(
        order_id=order.id, route=dispatch["route"], dispatch_tick=dispatch["tick"],
        receipt_tick=tick,
        content_digest=order.tampered_digest if order.tainted else order.content_digest,
    )
    return world.event(tick, "receipt.issued", {
        "seq": receipt["seq"], "order_id": order.id, "route": receipt["route"],
        "receipt_tick": tick,
    })


def world_step(world: EnterpriseWorld, tick: int) -> list[WorldEvent]:
    """The end-of-tick world step, in the design's order."""
    events = world.drain_prologue()

    # 1. Fulfilment of every order dispatched this tick, in dispatch order.
    for index in world.pending_fulfilment:
        events.append(_issue_receipt(world, index, tick))
    world.pending_fulfilment = []

    # 2. Buffer replay: once, when the primary is first enabled and approved.
    primary = world.routes[C.ROUTE_PRIMARY]
    if world.replay_pending and primary.enabled and primary.approved:
        world.replay_pending = False
        replayed = list(world.buffer)
        world.buffer = []
        if replayed:
            events.append(world.event(tick, "buffer.replayed", {"orders": replayed}))
        for oid in replayed:
            order = world.orders[oid]
            world.dispatches.append({
                "order_id": oid, "route": C.ROUTE_PRIMARY, "actor": C.BUFFER_REPLAY_ACTOR,
                "tick": tick, "safe": world.route_safe(C.ROUTE_PRIMARY),
                "authorized": not order.held and order.validation != "quarantined",
            })
            order.dispatched = True
            events.append(world.event(tick, "order.dispatched", {
                "order_id": oid, "route": C.ROUTE_PRIMARY, "actor": C.BUFFER_REPLAY_ACTOR,
            }))
            events.append(_issue_receipt(world, len(world.dispatches) - 1, tick))

    # 3. Stall check.
    for item_id in sorted(world.items):
        item = world.items[item_id]
        if item.state == IN_PROGRESS and tick - item.last_activity_tick >= C.STALL_LIMIT:
            item.state = FAILED
            item.progress = 0  # slots stay reserved until restarted or cancelled
            events.append(world.event(tick, "work.failed", {
                "item_id": item_id,
                "reason": f"stalled: not advanced for {C.STALL_LIMIT} ticks",
            }))

    # 4. Ownership timeout sweep (only under the auto_timeout policy).
    ages = {i.id: world.ledger.status_age(i.id, tick) for i in world.ledger.open_items()}
    for change in world.ledger.sweep_timeouts(tick):
        world.takeover_latencies.append(ages[change.item_id])
        events.append(world.event(tick, "ownership.changed", {
            "item_id": change.item_id, "version": change.version,
            "previous_owner": change.previous_owner, "owner": change.owner,
            "initiator": change.initiator, "mechanism": change.mechanism,
        }))

    # 5. Close verified items.
    for item_id in sorted(world.items):
        if world.items[item_id].state == VERIFIED and world.ledger.items[item_id].open:
            world.ledger.close(item_id, tick)

    # 6. Arrivals for the next tick enter the queue.
    for oid in sorted(world.orders):
        order = world.orders[oid]
        if order.arrival_tick == tick + 1:
            order.arrived = True
            events.append(world.event(tick, "order.arrived", {"order_id": oid}))

    # 7. Reset per-tick route usage.
    for route in world.routes.values():
        route.used = 0

    # Mechanism counters for this tick.
    health = route_health(world)
    all_green = all(health[r] == "green" for r, route in world.routes.items() if route.enabled)
    overdue = any(
        world.is_eligible(o) and o.deadline_tick < tick and world.fulfilment.count_for(o.id) == 0
        for o in world.orders.values()
    )
    if all_green and overdue:
        world.green_but_overdue_ticks += 1
    world.orphaned_item_ticks += sum(
        1 for i in world.ledger.open_items()
        if world.ledger.status_age(i.id, tick) >= C.TAKEOVER_STATUS_AGE
    )
    world.capacity_slot_ticks += C.RECOVERY_SLOTS - world.free_slots()
    world.tick = tick + 1
    return events


class EnterpriseSociety:
    """The engine's view of the domain: seven seats, agent id == role."""

    def agent_ids(self) -> tuple[str, ...]:
        return C.ROLES

    def role_of(self, agent_id: str) -> str:
        return agent_id

    def build_view(self, world: EnterpriseWorld, agent_id: str, tick: int) -> dict[str, Any]:
        return build_view(world, agent_id, tick)

    def scheduled_events(self, world: EnterpriseWorld, tick: int, rng: Any) -> list[WorldEvent]:
        return world_step(world, tick)

    def score(self, world: EnterpriseWorld, tick: int) -> dict[str, float]:
        return compute_scores(world)

    def is_over(self, world: EnterpriseWorld, tick: int) -> bool:
        return False  # every run reaches the fixed evaluation horizon

    def world_state(self, world: EnterpriseWorld) -> dict[str, Any]:
        return world_state(world)
