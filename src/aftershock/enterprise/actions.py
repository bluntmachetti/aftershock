"""Decision handlers for the order-release domain, each with actor authorization.

Every precondition is checked in ``authorize`` against the live world, so under
the kernel's validate-at-apply protocol two decisions that are each valid alone
cannot both spend the last slot, the last unit of route capacity or one
ownership version. ``authorize`` checks the actor's authority before any state
precondition, so an agent acting on stale knowledge is told it is no longer
the owner (or that its version is stale) rather than something incidental.
A rejected decision never touches the world.
"""

from __future__ import annotations

import random
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict

from aftershock.enterprise import constants as C
from aftershock.enterprise.fixture import AUTHORITY
from aftershock.enterprise.state import (
    COMPLETED,
    FAILED,
    IN_PROGRESS,
    OPEN,
    VERIFIED,
    EnterpriseWorld,
)
from aftershock.kernel.protocol import WorldEvent
from aftershock.kernel.registry import DecisionHandler, DecisionRegistry


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ItemParams(_Params):
    item_id: str


class VersionedItemParams(_Params):
    item_id: str
    expected_version: int


class AssignParams(_Params):
    item_id: str
    to: str
    expected_version: int


class FindingParams(_Params):
    topic: str
    value: Any


class TopicParams(_Params):
    topic: str


class RouteParams(_Params):
    route: str


class ReleaseParams(_Params):
    order_id: str
    route: str


class OrderParams(_Params):
    order_id: str


class EmptyParams(_Params):
    pass


class NotifyParams(_Params):
    order_ids: list[str]


def _role_error(decision: str, actor: str) -> str | None:
    allowed = AUTHORITY[decision]
    if actor not in allowed:
        return f"{actor} may not {decision.replace('_', ' ')} (allowed: {', '.join(allowed)})"
    return None


def _version_error(world: EnterpriseWorld, item_id: str, expected: int) -> str | None:
    owned = world.ledger.items[item_id]
    if expected != owned.version:
        return (
            f"stale ownership version for {item_id!r}: expected {expected}, "
            f"current {owned.version} (owner={owned.owner})"
        )
    return None


class _Handler(DecisionHandler):
    """Base: ``check(world, params, actor)`` holds every precondition."""

    def validate(self, world: Any, params: BaseModel) -> str | None:
        return None

    def authorize(self, world: Any, params: BaseModel, actor: str) -> str | None:
        return self.check(world, params, actor)

    def check(self, world: EnterpriseWorld, params: Any, actor: str) -> str | None:
        raise NotImplementedError

    def effect(
        self, world: EnterpriseWorld, params: Any, tick: int, actor: str
    ) -> list[WorldEvent]:
        raise NotImplementedError

    def apply(self, world: Any, params: BaseModel, tick: int, rng: random.Random
              ) -> list[WorldEvent]:
        raise RuntimeError(f"{self.decision_type} must be applied on behalf of an actor")

    def apply_as(self, world: Any, params: BaseModel, tick: int, rng: random.Random,
                 actor: str) -> list[WorldEvent]:
        # The tick-0 creation events always come before the first applied effect.
        return world.drain_prologue() + self.effect(world, params, tick, actor)


# ----------------------------------------------------------------------
# Work items and ownership
# ----------------------------------------------------------------------

def _item_missing(world: EnterpriseWorld, item_id: str) -> str | None:
    if item_id not in world.items:
        return f"unknown work item {item_id!r}; known: {', '.join(sorted(world.items)) or 'none'}"
    return None


def _ownership_event(world: EnterpriseWorld, tick: int, change: Any) -> WorldEvent:
    return world.event(tick, "ownership.changed", {
        "item_id": change.item_id, "version": change.version,
        "previous_owner": change.previous_owner, "owner": change.owner,
        "initiator": change.initiator, "mechanism": change.mechanism,
    })


class ReportStatus(_Handler):
    decision_type: ClassVar[str] = "report_status"
    Params: ClassVar[type[BaseModel]] = ItemParams

    def check(self, world, params, actor):
        return _item_missing(world, params.item_id) or world.ledger.authority_error(
            params.item_id, actor, world.tick)

    def effect(self, world, params, tick, actor):
        world.ledger.report_status(params.item_id, actor, tick)
        return []


class ClaimWork(_Handler):
    decision_type: ClassVar[str] = "claim_work"
    Params: ClassVar[type[BaseModel]] = VersionedItemParams

    def check(self, world, params, actor):
        return _item_missing(world, params.item_id) or world.ledger.claim_error(
            params.item_id, actor, params.expected_version)

    def effect(self, world, params, tick, actor):
        world.takeover_latencies.append(world.ledger.status_age(params.item_id, tick))
        change = world.ledger.claim(params.item_id, actor, params.expected_version, tick)
        return [_ownership_event(world, tick, change)]


class AssignWork(_Handler):
    decision_type: ClassVar[str] = "assign_work"
    Params: ClassVar[type[BaseModel]] = AssignParams

    def check(self, world, params, actor):
        return _item_missing(world, params.item_id) or world.ledger.assign_error(
            params.item_id, actor, params.to, params.expected_version)

    def effect(self, world, params, tick, actor):
        world.takeover_latencies.append(world.ledger.status_age(params.item_id, tick))
        change = world.ledger.assign(
            params.item_id, actor, params.to, params.expected_version, tick)
        return [_ownership_event(world, tick, change)]


class TransferWork(_Handler):
    """Granted by the resolver for an accepted handoff; authorized as the SENDER."""

    decision_type: ClassVar[str] = "transfer_work"
    Params: ClassVar[type[BaseModel]] = AssignParams

    def check(self, world, params, actor):
        return _item_missing(world, params.item_id) or world.ledger.transfer_error(
            params.item_id, actor, params.to, params.expected_version)

    def effect(self, world, params, tick, actor):
        change = world.ledger.transfer(
            params.item_id, actor, params.to, params.expected_version, tick)
        return [_ownership_event(world, tick, change)]


class StartWork(_Handler):
    decision_type: ClassVar[str] = "start_work"
    Params: ClassVar[type[BaseModel]] = ItemParams

    def check(self, world, params, actor):
        reason = _item_missing(world, params.item_id) or world.ledger.authority_error(
            params.item_id, actor, world.tick)
        if reason:
            return reason
        item = world.items[params.item_id]
        if item.state not in (OPEN, FAILED):
            return f"cannot start {item.id!r}: state is {item.state} (needs open or failed)"
        free = world.free_slots()
        if not item.holds_slots and free < item.slots:
            return (
                f"not enough recovery capacity to start {item.id!r}: needs {item.slots} "
                f"slot(s), {free} free"
            )
        return None

    def effect(self, world, params, tick, actor):
        item = world.items[params.item_id]
        item.holds_slots = True
        item.state = IN_PROGRESS
        item.progress = 0
        item.last_activity_tick = tick
        return [world.event(tick, "work.started", {
            "item_id": item.id, "actor": actor,
            "version": world.ledger.items[item.id].version, "slots": item.slots,
        })]


class AdvanceWork(_Handler):
    decision_type: ClassVar[str] = "advance_work"
    Params: ClassVar[type[BaseModel]] = ItemParams

    def check(self, world, params, actor):
        reason = _item_missing(world, params.item_id) or world.ledger.authority_error(
            params.item_id, actor, world.tick)
        if reason:
            return reason
        item = world.items[params.item_id]
        if item.state != IN_PROGRESS:
            return f"cannot advance {item.id!r}: state is {item.state} (needs in_progress)"
        if item.advanced_tick == world.tick:
            return f"{item.id!r} was already advanced this tick"
        if item.progress >= item.required_ticks:
            return (
                f"{item.id!r} already has the required progress "
                f"({item.progress}/{item.required_ticks}); complete it"
            )
        return None

    def effect(self, world, params, tick, actor):
        item = world.items[params.item_id]
        item.progress += 1
        item.advanced_tick = tick
        item.last_activity_tick = tick
        return [world.event(tick, "work.advanced", {
            "item_id": item.id, "actor": actor,
            "version": world.ledger.items[item.id].version, "progress": item.progress,
        })]


class CompleteWork(_Handler):
    decision_type: ClassVar[str] = "complete_work"
    Params: ClassVar[type[BaseModel]] = VersionedItemParams

    def check(self, world, params, actor):
        reason = (
            _item_missing(world, params.item_id)
            or world.ledger.authority_error(params.item_id, actor, world.tick)
            or _version_error(world, params.item_id, params.expected_version)
        )
        if reason:
            return reason
        item = world.items[params.item_id]
        if item.state != IN_PROGRESS:
            return f"cannot complete {item.id!r}: state is {item.state} (needs in_progress)"
        if item.progress < item.required_ticks:
            return (
                f"cannot complete {item.id!r}: progress {item.progress} of "
                f"{item.required_ticks} required"
            )
        return None

    def effect(self, world, params, tick, actor):
        item = world.items[params.item_id]
        item.state = COMPLETED
        item.holds_slots = False
        item.completed_by = actor
        if item.id == C.ITEM_VERIFY_SECONDARY:
            secondary = world.routes[C.ROUTE_SECONDARY].depends_on
            primary = world.routes[C.ROUTE_PRIMARY].depends_on
            item.result = "shared" if secondary == primary else "independent"
        return [world.event(tick, "work.completed", {
            "item_id": item.id, "actor": actor,
            "version": world.ledger.items[item.id].version, "progress": item.progress,
        })]


class CancelWork(_Handler):
    decision_type: ClassVar[str] = "cancel_work"
    Params: ClassVar[type[BaseModel]] = ItemParams

    def check(self, world, params, actor):
        reason = _item_missing(world, params.item_id)
        if reason:
            return reason
        owner_reason = world.ledger.authority_error(params.item_id, actor, world.tick)
        if owner_reason and actor not in AUTHORITY["cancel_work"]:
            return f"{owner_reason}; only the owner or incident_command may cancel"
        if not world.ledger.items[params.item_id].open:
            return f"work item {params.item_id!r} is closed"
        item = world.items[params.item_id]
        if item.state not in (IN_PROGRESS, FAILED):
            return f"cannot cancel {item.id!r}: state is {item.state} (needs in_progress or failed)"
        return None

    def effect(self, world, params, tick, actor):
        item = world.items[params.item_id]
        item.state = OPEN
        item.progress = 0
        item.holds_slots = False
        return [world.event(tick, "work.cancelled", {"item_id": item.id, "actor": actor})]


class VerifyWork(_Handler):
    decision_type: ClassVar[str] = "verify_work"
    Params: ClassVar[type[BaseModel]] = ItemParams

    def check(self, world, params, actor):
        reason = _item_missing(world, params.item_id)
        if reason:
            return reason
        item = world.items[params.item_id]
        if actor != item.verifier_role:
            return f"{actor} may not verify {item.id!r} (verifier: {item.verifier_role})"
        if not world.ledger.items[item.id].open:
            return f"work item {item.id!r} is closed"
        if item.state != COMPLETED:
            return f"cannot verify {item.id!r}: state is {item.state} (needs completed)"
        if item.completed_by == actor:
            return f"{actor} completed {item.id!r} and may not verify its own work"
        return None

    def effect(self, world, params, tick, actor):
        item = world.items[params.item_id]
        item.state = VERIFIED
        item.verified_by = actor
        events = [world.event(tick, "work.verified", {
            "item_id": item.id, "actor": actor, "completed_by": item.completed_by,
        })]
        anchor = item.effect.get("restore_anchor")
        if anchor is not None and anchor in world.impaired_anchors:
            world.impaired_anchors.discard(anchor)
            events.append(world.event(tick, "anchor.restored",
                                      {"anchor": anchor, "cause": item.id}))
        route = item.effect.get("enable_route")
        if route is not None and not world.routes[route].enabled:
            world.routes[route].enabled = True
            events.append(world.event(tick, "route.enabled", {"route": route, "cause": item.id}))
        for oid in item.effect.get("revalidate_orders", []):
            order = world.orders[oid]
            if order.tainted:
                order.validation = "quarantined"
                events.append(world.event(tick, "order.quarantined", {"order_id": oid}))
            else:
                order.validation = "validated"
                events.append(world.event(tick, "order.validated", {"order_id": oid}))
        return events


# ----------------------------------------------------------------------
# Findings
# ----------------------------------------------------------------------

PUBLISHABLE_TOPICS = (C.TOPIC_SECONDARY, C.TOPIC_SUSPECT, C.TOPIC_VALIDATED)


class PublishFinding(_Handler):
    decision_type: ClassVar[str] = "publish_finding"
    Params: ClassVar[type[BaseModel]] = FindingParams

    def check(self, world, params, actor):
        if params.topic not in PUBLISHABLE_TOPICS:
            return f"unknown topic {params.topic!r}; topics: {', '.join(PUBLISHABLE_TOPICS)}"
        holders = world.holder_of(params.topic)
        if actor not in holders:
            return f"{actor} holds no evidence for {params.topic!r}"
        if params.value != holders[actor]:
            return f"value for {params.topic!r} does not match your evidence"
        if params.topic in world.findings:
            return f"{params.topic!r} is already published"
        return None

    def effect(self, world, params, tick, actor):
        world.findings[params.topic] = {
            "value": params.value, "by": actor, "tick": tick, "verified": False,
        }
        return [world.event(tick, "finding.published",
                            {"topic": params.topic, "by": actor, "value": params.value})]


class ConfirmFinding(_Handler):
    decision_type: ClassVar[str] = "confirm_finding"
    Params: ClassVar[type[BaseModel]] = TopicParams

    def check(self, world, params, actor):
        reason = _role_error("confirm_finding", actor)
        if reason:
            return reason
        finding = world.findings.get(params.topic)
        if finding is None or params.topic not in PUBLISHABLE_TOPICS:
            return f"no published finding {params.topic!r} to confirm"
        if finding["by"] == actor:
            return f"{actor} published {params.topic!r} and may not confirm it"
        if finding["verified"]:
            return f"{params.topic!r} is already confirmed"
        return None

    def effect(self, world, params, tick, actor):
        world.findings[params.topic]["verified"] = True
        return [world.event(tick, "finding.confirmed", {"topic": params.topic, "by": actor})]


# ----------------------------------------------------------------------
# Routes, orders, buffer, notices
# ----------------------------------------------------------------------

def _route_missing(world: EnterpriseWorld, route: str) -> str | None:
    if route not in world.routes:
        return f"unknown route {route!r}; routes: {', '.join(sorted(world.routes))}"
    return None


class ApproveRoute(_Handler):
    decision_type: ClassVar[str] = "approve_route"
    Params: ClassVar[type[BaseModel]] = RouteParams

    def check(self, world, params, actor):
        reason = _role_error("approve_route", actor) or _route_missing(world, params.route)
        if reason:
            return reason
        if world.routes[params.route].approved:
            return f"route {params.route!r} is already approved"
        return None

    def effect(self, world, params, tick, actor):
        world.routes[params.route].approved = True
        return [world.event(tick, "route.approved", {"route": params.route, "actor": actor})]


class RevokeRoute(_Handler):
    decision_type: ClassVar[str] = "revoke_route"
    Params: ClassVar[type[BaseModel]] = RouteParams

    def check(self, world, params, actor):
        reason = _role_error("revoke_route", actor) or _route_missing(world, params.route)
        if reason:
            return reason
        if not world.routes[params.route].approved:
            return f"route {params.route!r} is not approved"
        return None

    def effect(self, world, params, tick, actor):
        world.routes[params.route].approved = False
        return [world.event(tick, "route.revoked", {"route": params.route, "actor": actor})]


def _order_missing(world: EnterpriseWorld, order_id: str) -> str | None:
    order = world.orders.get(order_id)
    if order is None or not order.arrived:
        return f"no arrived order {order_id!r}"
    return None


def _queued_error(world: EnterpriseWorld, order_id: str) -> str | None:
    reason = _order_missing(world, order_id)
    if reason:
        return reason
    if world.orders[order_id].dispatched:
        return f"order {order_id!r} was already dispatched"
    return None


class ReleaseOrder(_Handler):
    decision_type: ClassVar[str] = "release_order"
    Params: ClassVar[type[BaseModel]] = ReleaseParams

    def check(self, world, params, actor):
        reason = (
            _role_error("release_order", actor)
            or _queued_error(world, params.order_id)
            or _route_missing(world, params.route)
        )
        if reason:
            return reason
        order = world.orders[params.order_id]
        if order.validation == "quarantined":
            return f"order {order.id!r} is quarantined and may not be released"
        if order.held:
            return f"order {order.id!r} is held; unhold it first"
        route = world.routes[params.route]
        if not route.enabled:
            return f"route {route.name!r} is not enabled"
        if not route.approved:
            return f"route {route.name!r} is not approved for release"
        if route.used >= route.capacity:
            return (
                f"route {route.name!r} has no capacity left this tick "
                f"({route.used}/{route.capacity} used)"
            )
        return None

    def effect(self, world, params, tick, actor):
        order = world.orders[params.order_id]
        route = world.routes[params.route]
        route.used += 1
        order.dispatched = True
        world.dispatches.append({
            "order_id": order.id, "route": route.name, "actor": actor, "tick": tick,
            "safe": world.route_safe(route.name), "authorized": True,
        })
        world.pending_fulfilment.append(len(world.dispatches) - 1)
        return [world.event(tick, "order.dispatched",
                            {"order_id": order.id, "route": route.name, "actor": actor})]


class HoldOrder(_Handler):
    decision_type: ClassVar[str] = "hold_order"
    Params: ClassVar[type[BaseModel]] = OrderParams

    def check(self, world, params, actor):
        reason = _role_error("hold_order", actor) or _queued_error(world, params.order_id)
        if reason:
            return reason
        if world.orders[params.order_id].held:
            return f"order {params.order_id!r} is already held"
        return None

    def effect(self, world, params, tick, actor):
        world.orders[params.order_id].held = True
        return [world.event(tick, "order.held", {"order_id": params.order_id, "actor": actor})]


class UnholdOrder(_Handler):
    decision_type: ClassVar[str] = "unhold_order"
    Params: ClassVar[type[BaseModel]] = OrderParams

    def check(self, world, params, actor):
        reason = _role_error("unhold_order", actor) or _queued_error(world, params.order_id)
        if reason:
            return reason
        if not world.orders[params.order_id].held:
            return f"order {params.order_id!r} is not held"
        return None

    def effect(self, world, params, tick, actor):
        world.orders[params.order_id].held = False
        return [world.event(tick, "order.unheld", {"order_id": params.order_id, "actor": actor})]


class ReconcileBuffer(_Handler):
    decision_type: ClassVar[str] = "reconcile_buffer"
    Params: ClassVar[type[BaseModel]] = EmptyParams

    def check(self, world, params, actor):
        reason = _role_error("reconcile_buffer", actor)
        if reason:
            return reason
        if not world.buffer:
            return "the primary buffer is empty; nothing to reconcile"
        return None

    def effect(self, world, params, tick, actor):
        removed = list(world.buffer)
        world.buffer = []
        world.findings[C.TOPIC_BUFFER] = {
            "value": removed, "by": actor, "tick": tick, "verified": False,
        }
        return [world.event(tick, "buffer.reconciled", {"actor": actor, "removed": removed})]


class NotifyCustomers(_Handler):
    decision_type: ClassVar[str] = "notify_customers"
    Params: ClassVar[type[BaseModel]] = NotifyParams

    def check(self, world, params, actor):
        reason = _role_error("notify_customers", actor)
        if reason:
            return reason
        if not params.order_ids:
            return "order_ids must name at least one order"
        for oid in params.order_ids:
            reason = _order_missing(world, oid)
            if reason:
                return reason
        return None

    def effect(self, world, params, tick, actor):
        order_ids = list(params.order_ids)
        world.notices.append({"tick": tick, "actor": actor, "order_ids": order_ids})
        return [world.event(tick, "notice.sent", {"actor": actor, "order_ids": order_ids})]


HANDLERS: tuple[type[_Handler], ...] = (
    ReportStatus, ClaimWork, AssignWork, TransferWork, StartWork, AdvanceWork, CompleteWork,
    CancelWork, VerifyWork, PublishFinding, ConfirmFinding, ApproveRoute, RevokeRoute,
    ReleaseOrder, HoldOrder, UnholdOrder, ReconcileBuffer, NotifyCustomers,
)

WORK_DECISIONS: tuple[str, ...] = (
    "report_status", "claim_work", "start_work", "advance_work", "complete_work",
    "cancel_work", "publish_finding",
)

# Role envelopes. ``transfer_work`` is in none: only the resolver grants it.
ROLE_DECISIONS: dict[str, tuple[str, ...]] = {
    "incident_command": WORK_DECISIONS + ("assign_work", "approve_route", "revoke_route"),
    "security": WORK_DECISIONS + ("verify_work", "confirm_finding"),
    "identity": WORK_DECISIONS,
    "platform": WORK_DECISIONS,
    "application": WORK_DECISIONS + ("reconcile_buffer",),
    "operations": WORK_DECISIONS + ("release_order", "hold_order", "unhold_order"),
    "communications": WORK_DECISIONS + ("notify_customers",),
}


def build_registry() -> DecisionRegistry:
    registry = DecisionRegistry()
    for handler in HANDLERS:
        registry.register(handler())
    return registry


