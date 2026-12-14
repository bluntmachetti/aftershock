"""World state for the order-release domain: orders, routes, work items, evidence.

The world is built from a frozen fixture. It is the only object that knows the
truth (impaired anchors, true route dependencies, tainted orders); views are
built from it by ``society.py`` and agents never hold a reference to it.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from aftershock.enterprise import constants as C
from aftershock.enterprise.fixture import generate_fixture, generate_orders
from aftershock.enterprise.receipts import FulfilmentLedger
from aftershock.kernel.protocol import WorldEvent
from aftershock.ownership import OwnershipLedger

# Work item states.
OPEN = "open"
IN_PROGRESS = "in_progress"
COMPLETED = "completed"
FAILED = "failed"
VERIFIED = "verified"


@dataclass
class Order:
    id: str
    arrival_tick: int
    deadline_tick: int
    content_digest: str
    tampered_digest: str
    suspect: bool = False
    tainted: bool = False
    arrived: bool = False
    dispatched: bool = False  # dispatched at least once
    held: bool = False
    validation: str | None = None  # "validated" | "quarantined" after revalidation

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "arrival_tick": self.arrival_tick,
            "deadline_tick": self.deadline_tick, "content_digest": self.content_digest,
            "tampered_digest": self.tampered_digest, "suspect": self.suspect,
            "tainted": self.tainted, "arrived": self.arrived, "dispatched": self.dispatched,
            "held": self.held, "validation": self.validation,
        }


@dataclass
class Route:
    name: str
    capacity: int
    enabled: bool
    approved: bool
    depends_on: str | None
    used: int = 0  # dispatches this tick

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "capacity": self.capacity, "enabled": self.enabled,
            "approved": self.approved, "depends_on": self.depends_on, "used": self.used,
        }


@dataclass
class WorkItem:
    id: str
    kind: str
    verifier_role: str
    required_ticks: int
    slots: int
    effect: dict[str, Any]
    state: str = OPEN
    progress: int = 0
    holds_slots: bool = False
    last_activity_tick: int = -1  # tick of the last start/advance (stall clock)
    advanced_tick: int = -1  # tick of the last advance (one advance per tick)
    completed_by: str | None = None
    verified_by: str | None = None
    result: Any = None  # evidence the completer gains

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "kind": self.kind, "verifier_role": self.verifier_role,
            "required_ticks": self.required_ticks, "slots": self.slots, "effect": self.effect,
            "state": self.state, "progress": self.progress, "holds_slots": self.holds_slots,
            "last_activity_tick": self.last_activity_tick, "advanced_tick": self.advanced_tick,
            "completed_by": self.completed_by, "verified_by": self.verified_by,
            "result": self.result,
        }


@dataclass
class EnterpriseWorld:
    scenario: str
    seed: int
    fixture: dict[str, Any]
    orders: dict[str, Order]
    routes: dict[str, Route]
    impaired_anchors: set[str]
    items: dict[str, WorkItem]
    ledger: OwnershipLedger
    buffer: list[str]
    replay_pending: bool
    incident_kind: str
    tick: int = 0  # the tick whose decisions are being applied
    findings: dict[str, dict[str, Any]] = field(default_factory=dict)
    fulfilment: FulfilmentLedger = field(default_factory=FulfilmentLedger)
    # every dispatch: {order_id, route, actor, tick, safe, authorized}
    dispatches: list[dict[str, Any]] = field(default_factory=list)
    pending_fulfilment: list[int] = field(default_factory=list)  # indices into dispatches
    notices: list[dict[str, Any]] = field(default_factory=list)
    prologue: list[WorldEvent] = field(default_factory=list)  # tick-0 creation events
    event_seq: int = 0
    green_but_overdue_ticks: int = 0
    orphaned_item_ticks: int = 0
    capacity_slot_ticks: int = 0
    takeover_latencies: list[int] = field(default_factory=list)
    # Playbook option (static for the run; not part of world_state, so world digests do not
    # depend on it). Views show the two fields below only when ``playbook_in_view`` is set,
    # i.e. when the run was given a ``playbook`` option key at all (even an explicit null).
    architecture_revision: int = 1
    playbook: dict[str, Any] | None = None
    playbook_in_view: bool = False

    # ------------------------------------------------------------------
    def event(self, tick: int, kind: str, payload: dict[str, Any]) -> WorldEvent:
        self.event_seq += 1
        return WorldEvent(event_id=f"ev-{self.event_seq:05d}", tick=tick, kind=kind,
                          payload=payload)

    def drain_prologue(self) -> list[WorldEvent]:
        events, self.prologue = self.prologue, []
        return events

    def free_slots(self) -> int:
        return C.RECOVERY_SLOTS - sum(i.slots for i in self.items.values() if i.holds_slots)

    def route_safe(self, route: str) -> bool:
        dep = self.routes[route].depends_on
        return dep is None or dep not in self.impaired_anchors

    def queued(self, order: Order) -> bool:
        """Arrived, never dispatched, not quarantined."""
        return order.arrived and not order.dispatched and order.validation != "quarantined"

    def is_eligible(self, order: Order) -> bool:
        return not order.tainted and order.deadline_tick <= self.horizon - 1

    @property
    def horizon(self) -> int:
        return int(self.fixture["horizon"])

    def holder_of(self, topic: str) -> dict[str, Any]:
        """Which agent holds evidence for ``topic`` and its value: {agent: value}."""
        if topic == C.TOPIC_SUSPECT:
            suspects = sorted(o.id for o in self.orders.values() if o.suspect)
            return {"security": suspects} if self.incident_kind == "integrity" else {}
        if topic == C.TOPIC_SECONDARY:
            item = self.items.get(C.ITEM_VERIFY_SECONDARY)
            if item is not None and item.completed_by is not None:
                return {item.completed_by: item.result}
            return {}
        if topic == C.TOPIC_VALIDATED:
            item = self.items.get(C.ITEM_REVALIDATE)
            if item is not None and item.state == VERIFIED and item.completed_by is not None:
                return {item.completed_by: sorted(
                    o.id for o in self.orders.values() if o.validation == "validated")}
            return {}
        return {}


def new_world(
    scenario: str, seed: int, *, ownership_policy: str = "fixed",
    fixture: dict[str, Any] | None = None, playbook: dict[str, Any] | None = None,
    playbook_in_view: bool = False,
) -> EnterpriseWorld:
    """Build the tick-0 world from the fixture for (scenario, seed)."""
    fixture = fixture if fixture is not None else generate_fixture(scenario, seed)
    truth = fixture["truth"]
    tampered = {o["order_id"]: o["tampered_digest"] for o in generate_orders(seed)}
    suspects = set(truth["suspect_orders"])
    tainted = set(truth["tainted_orders"])
    orders: dict[str, Order] = {}
    for ob in fixture["obligations"]:
        oid = ob["order_id"]
        orders[oid] = Order(
            id=oid, arrival_tick=ob["arrival_tick"], deadline_tick=ob["deadline_tick"],
            content_digest=ob["content_digest"], tampered_digest=tampered[oid],
            suspect=oid in suspects, tainted=oid in tainted,
            arrived=ob["arrival_tick"] <= 0,
        )
    routes = {
        name: Route(name=name, capacity=spec["capacity"], enabled=spec["initially_enabled"],
                    approved=spec["initially_approved"], depends_on=spec["depends_on"])
        for name, spec in fixture["routes"].items()
    }
    ledger = OwnershipLedger(
        policy=ownership_policy, timeout_ticks=C.OWNERSHIP_TIMEOUT_TICKS,
        assigners=C.OWNERSHIP_ASSIGNERS,
    )
    items: dict[str, WorkItem] = {}
    for spec in fixture["work_items"]:
        items[spec["id"]] = WorkItem(
            id=spec["id"], kind=spec["kind"], verifier_role=spec["verifier_role"],
            required_ticks=spec["required_ticks"], slots=spec["slots"],
            effect=dict(spec["effect"]),
        )
        ledger.register(spec["id"], spec["kind"], spec["default_owner"],
                        tuple(spec["qualified"]), 0)
    if scenario in C.INTEGRITY_SCENARIOS:
        incident = "integrity"
    elif scenario in C.OUTAGE_SCENARIOS:
        incident = "outage"
    else:
        incident = "none"
    world = EnterpriseWorld(
        scenario=scenario, seed=seed, fixture=fixture, orders=orders, routes=routes,
        impaired_anchors=set(truth["impaired_anchors"]), items=items, ledger=ledger,
        buffer=list(truth["primary_buffer"]), replay_pending=bool(truth["primary_buffer"]),
        incident_kind=incident,
        architecture_revision=C.architecture_revision(scenario),
        playbook=copy.deepcopy(playbook), playbook_in_view=playbook_in_view,
    )
    # Creation events, emitted first in tick 0: default ownership, then backlog arrivals.
    for item_id in sorted(items):
        owned = ledger.items[item_id]
        world.prologue.append(world.event(0, "ownership.changed", {
            "item_id": item_id, "version": 1, "previous_owner": None, "owner": owned.owner,
            "initiator": "system:default", "mechanism": "default",
        }))
    for oid in sorted(orders):
        if orders[oid].arrived:
            world.prologue.append(world.event(0, "order.arrived", {"order_id": oid}))
    return world


def world_state(world: EnterpriseWorld) -> dict[str, Any]:
    """Canonical full state (recorded in world.ndjson, never shown to an agent)."""
    return {
        "scenario": world.scenario,
        "tick": world.tick,
        "orders": {oid: world.orders[oid].to_dict() for oid in sorted(world.orders)},
        "routes": {r: world.routes[r].to_dict() for r in sorted(world.routes)},
        "impaired_anchors": sorted(world.impaired_anchors),
        "items": {i: world.items[i].to_dict() for i in sorted(world.items)},
        "ownership": world.ledger.to_dict(),
        "buffer": list(world.buffer),
        "replay_pending": world.replay_pending,
        "findings": {t: dict(world.findings[t]) for t in sorted(world.findings)},
        "receipts_count": len(world.fulfilment),
        "receipts_head": world.fulfilment.head,
        "dispatches": [dict(d) for d in world.dispatches],
        "pending_fulfilment": list(world.pending_fulfilment),
        "notices": [dict(n) for n in world.notices],
        "event_seq": world.event_seq,
        "prologue_pending": len(world.prologue),
        "counters": {
            "green_but_overdue_ticks": world.green_but_overdue_ticks,
            "orphaned_item_ticks": world.orphaned_item_ticks,
            "capacity_slot_ticks": world.capacity_slot_ticks,
            "takeover_latencies": list(world.takeover_latencies),
        },
    }
