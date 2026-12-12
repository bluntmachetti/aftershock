"""Work ownership for Town: the opt-in ownership layer.

With the layer off (``TownState.work is None``) nothing in this module runs and
Town is byte-identical to the published benchmark. With it on, the world owns an
:class:`aftershock.ownership.OwnershipLedger` holding one work item per mission
(``m<N>``) and one per road blockage (``road:<district>#<k>``, ``k`` counting
that district's blockages from 1). Work on an item — a resource request, the
dispatch it is granted, a road repair, a status report — is honoured only for
the item's current owner, from the tick after it became the owner.

Ownership changes only through ``claim_work`` (a qualified peer, policy
``peer``), ``assign_work`` (the commander, policy ``commander``), the world's
timer (policy ``auto_timeout``), or ``transfer_work`` — granted by the resolver
when a ``task_handoff`` proposal with body ``{item_id, expected_version}`` is
accepted by its recipient and authorised as the sender. Every change is a
compare-and-set on the item's ``version``.

The work-in-flight guard (``inflight_guard``) is part of the layer: a road with a
repair under way accepts no second repair, and a mission's unmet need counts
units already en route. With the guard off the legacy semantics apply.

``report_status`` is all-or-nothing: if any listed item is one the actor may not
report on, the whole decision is rejected and the reason names every refused id
with its own reason. An actor may file one status report per tick.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, Field

from aftershock.kernel.protocol import WorldEvent
from aftershock.kernel.registry import DecisionHandler, DecisionRegistry
from aftershock.kernel.roles import RoleSpec
from aftershock.ownership import REASSIGNMENT_POLICIES, OwnershipChange, OwnershipLedger
from aftershock.town.state import MissionKind, MissionStatus, TownState

ROAD_KIND = "road_repair"
INFRA_ITEM_KINDS: tuple[str, ...] = (MissionKind.infra_repair.value, ROAD_KIND)

# Primary role (== agent id in the scripted roster) for each work-item kind.
PRIMARY: dict[str, str] = {
    MissionKind.collapse_rescue.value: "rescue",
    MissionKind.fire.value: "fire",
    MissionKind.medical_surge.value: "medical",
    MissionKind.infra_repair.value: "infrastructure",
    ROAD_KIND: "infrastructure",
}

# Cross-training, fixed before any run: infrastructure work has qualified backups
# fire, then rescue. Every other kind has its primary only.
INFRA_QUALIFIED: tuple[str, ...] = ("infrastructure", "fire", "rescue")

ASSIGNERS: tuple[str, ...] = ("commander",)

# Marker carried by every rejection caused by the work-in-flight guard.
INFLIGHT_MARKER = "work in flight"

OWNERSHIP_DECISIONS: tuple[str, ...] = (
    "assign_work", "claim_work", "report_status", "transfer_work",
)


def qualified_for(kind: str) -> tuple[str, ...]:
    if kind in INFRA_ITEM_KINDS:
        return INFRA_QUALIFIED
    return (PRIMARY[kind],)


def road_item_id(district_id: str, k: int) -> str:
    return f"road:{district_id}#{k}"


@dataclass(frozen=True)
class OwnershipOptions:
    """Configuration of the opt-in ownership layer for one run."""

    policy: str
    timeout_ticks: int = 3
    inflight_guard: bool = True
    playbook: dict[str, Any] | None = None
    commander_constrained: bool = False

    def __post_init__(self) -> None:
        if self.policy not in REASSIGNMENT_POLICIES:
            raise ValueError(
                f"unknown ownership policy {self.policy!r}; valid: {list(REASSIGNMENT_POLICIES)}"
            )
        if self.timeout_ticks < 1:
            raise ValueError(f"timeout_ticks must be >= 1, got {self.timeout_ticks}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy": self.policy,
            "timeout_ticks": self.timeout_ticks,
            "inflight_guard": self.inflight_guard,
            "playbook": self.playbook,
            "commander_constrained": self.commander_constrained,
        }


@dataclass
class TownWork:
    """The ownership layer's world state (lives on ``TownState.work``)."""

    ledger: OwnershipLedger
    inflight_guard: bool
    road_blockages: dict[str, int] = field(default_factory=dict)  # district -> count
    road_items: dict[str, str] = field(default_factory=dict)  # district -> open item id
    last_report: dict[str, int] = field(default_factory=dict)  # actor -> tick
    # The tick being processed. Set at the start of each tick (TownSociety.build_view)
    # so actor checks, which receive no tick, judge authority at the right moment.
    tick: int = 0

    def to_dict(self) -> dict[str, Any]:
        out = self.ledger.to_dict()
        out["inflight_guard"] = self.inflight_guard
        out["road_blockages"] = dict(sorted(self.road_blockages.items()))
        return out

    # ------------------------------------------------------------------
    # Work in flight
    # ------------------------------------------------------------------

    @staticmethod
    def en_route(state: TownState, mission_id: str, resource: str) -> int:
        """Units dispatched to the mission that have not arrived yet."""
        return sum(
            pa.qty
            for pa in state.pending
            if pa.mission_id == mission_id and pa.resource == resource
        )

    @staticmethod
    def repair_due(state: TownState, district_id: str) -> int | None:
        """Due tick of a road repair under way in the district, or None."""
        dues = [
            pa.due_tick
            for pa in state.pending
            if pa.resource == "road_unblock" and pa.district_id == district_id
        ]
        return min(dues) if dues else None

    def unmet(self, state: TownState, item_id: str) -> dict[str, int]:
        """The item's unmet needs, net of work in flight when the guard is on."""
        item = self.ledger.items[item_id]
        if item.kind == ROAD_KIND:
            district_id = item_id[len("road:"):].split("#", 1)[0]
            district = state.districts.get(district_id)
            if district is None or not district.road_blocked:
                return {}
            if self.inflight_guard and self.repair_due(state, district_id) is not None:
                return {}
            return {"repair_crew": 1}
        mission = state.missions.get(item_id)
        if mission is None or mission.status != MissionStatus.open:
            return {}
        out: dict[str, int] = {}
        for res, req in sorted(mission.required.items()):
            have = mission.assigned.get(res, 0)
            if self.inflight_guard:
                have += self.en_route(state, item_id, res)
            if req > have:
                out[res] = req - have
        return out

    # ------------------------------------------------------------------
    # Item lifecycle
    # ------------------------------------------------------------------

    def _open_mission_item(self, mission_id: str, kind: str, tick: int) -> dict[str, Any]:
        item = self.ledger.register(mission_id, kind, PRIMARY[kind], qualified_for(kind), tick)
        return {"item_id": item.id, "kind": item.kind, "owner": item.owner,
                "qualified": list(item.qualified)}

    def _open_road_item(self, district_id: str, tick: int) -> dict[str, Any]:
        k = self.road_blockages.get(district_id, 0) + 1
        self.road_blockages[district_id] = k
        item_id = road_item_id(district_id, k)
        item = self.ledger.register(
            item_id, ROAD_KIND, PRIMARY[ROAD_KIND], qualified_for(ROAD_KIND), tick
        )
        self.road_items[district_id] = item_id
        return {"item_id": item.id, "kind": item.kind, "owner": item.owner,
                "qualified": list(item.qualified), "district_id": district_id}

    def _close(self, item_id: str, tick: int, outcome: str) -> dict[str, Any] | None:
        item = self.ledger.get(item_id)
        if item is None or not item.open:
            return None
        self.ledger.close(item_id, tick)
        if item.kind == ROAD_KIND:
            district_id = item_id[len("road:"):].split("#", 1)[0]
            if self.road_items.get(district_id) == item_id:
                del self.road_items[district_id]
        return {"item_id": item_id, "outcome": outcome}

    def reconcile(self, state: TownState, tick: int) -> list[tuple[str, dict[str, Any]]]:
        """Register/close items so the ledger matches the world. Returns event payloads."""
        out: list[tuple[str, dict[str, Any]]] = []
        for item in self.ledger.open_items():
            if item.kind == ROAD_KIND:
                district_id = item.id[len("road:"):].split("#", 1)[0]
                district = state.districts.get(district_id)
                if district is None or not district.road_blocked:
                    closed = self._close(item.id, tick, "unblocked")
                    if closed:
                        out.append(("work.closed", closed))
            else:
                mission = state.missions.get(item.id)
                if mission is None or mission.status != MissionStatus.open:
                    outcome = mission.status if mission is not None else "missing"
                    closed = self._close(item.id, tick, str(outcome))
                    if closed:
                        out.append(("work.closed", closed))
        for mid in sorted(state.missions):
            mission = state.missions[mid]
            if mission.status == MissionStatus.open and mid not in self.ledger.items:
                out.append(("work.opened", self._open_mission_item(mid, mission.kind, tick)))
        for did in sorted(state.districts):
            if state.districts[did].road_blocked and did not in self.road_items:
                out.append(("work.opened", self._open_road_item(did, tick)))
        return out

    def step(
        self, state: TownState, tick: int, legacy_events: list[WorldEvent]
    ) -> list[WorldEvent]:
        """End-of-tick bookkeeping, run after the legacy scheduled events.

        First the timer (a no-op unless the policy is ``auto_timeout``), then item
        open/close bookkeeping driven by this tick's world events (so a road
        unblocked and re-blocked in the same tick gets a new item), then a
        reconciliation pass. Event ids continue the legacy ``ev-<tick>-<n>`` scheme.
        """
        base = len(legacy_events)
        new: list[tuple[str, dict[str, Any]]] = []
        for change in self.ledger.sweep_timeouts(tick):
            new.append(("ownership.changed", change_payload(change)))
        for ev in legacy_events:
            payload = ev.payload
            if ev.kind == "mission_spawned":
                mid = str(payload.get("mission_id", ""))
                mission = state.missions.get(mid)
                if mission is not None and mid not in self.ledger.items:
                    new.append(("work.opened", self._open_mission_item(mid, mission.kind, tick)))
            elif ev.kind in ("mission_resolved", "mission_failed"):
                mid = str(payload.get("mission_id", ""))
                outcome = "resolved" if ev.kind == "mission_resolved" else "failed"
                closed = self._close(mid, tick, outcome)
                if closed:
                    new.append(("work.closed", closed))
            elif ev.kind == "road_unblocked":
                did = str(payload.get("district_id", ""))
                item_id = self.road_items.get(did)
                if item_id is not None:
                    closed = self._close(item_id, tick, "unblocked")
                    if closed:
                        new.append(("work.closed", closed))
            elif ev.kind == "road_blocked" and not payload.get("repair_started"):
                did = str(payload.get("district_id", ""))
                if did not in self.road_items:
                    new.append(("work.opened", self._open_road_item(did, tick)))
        new.extend(self.reconcile(state, tick))
        return [
            WorldEvent(event_id=f"ev-{tick}-{base + i}", tick=tick, kind=kind, payload=payload)
            for i, (kind, payload) in enumerate(new)
        ]

    # ------------------------------------------------------------------
    # View
    # ------------------------------------------------------------------

    def view(self, state: TownState, tick: int) -> list[dict[str, Any]]:
        """``work_items`` for every agent's view: the same in every arm.

        Ownership facts, status age, the tick from which the owner may act,
        unmet needs (net of work in flight when the guard is on), time to
        deadline and district. Never a liveness flag, the policy or the arm.
        """
        rows: list[dict[str, Any]] = []
        for entry in self.ledger.visible(tick):
            item_id = entry["id"]
            if entry["kind"] == ROAD_KIND:
                district = item_id[len("road:"):].split("#", 1)[0]
                deadline_in = None
            else:
                mission = state.missions[item_id]
                district = mission.district_id
                deadline_in = mission.deadline_tick - tick
            rows.append({
                **entry,
                "unmet": self.unmet(state, item_id),
                "deadline_in": deadline_in,
                "district": district,
            })
        return rows


def change_payload(change: OwnershipChange) -> dict[str, Any]:
    return {
        "item_id": change.item_id,
        "version": change.version,
        "previous_owner": change.previous_owner,
        "owner": change.owner,
        "initiator": change.initiator,
        "mechanism": change.mechanism,
    }


def change_event(change: OwnershipChange) -> WorldEvent:
    return WorldEvent(
        event_id=f"ownership-{change.tick}-{change.item_id}-v{change.version}",
        tick=change.tick,
        kind="ownership.changed",
        payload=change_payload(change),
    )


def attach_work(state: TownState, options: OwnershipOptions) -> TownWork:
    """Create the layer's world state and register items for work already present."""
    work = TownWork(
        ledger=OwnershipLedger(
            policy=options.policy, timeout_ticks=options.timeout_ticks, assigners=ASSIGNERS,
        ),
        inflight_guard=options.inflight_guard,
        tick=state.tick,
    )
    work.reconcile(state, state.tick)
    state.work = work
    return work


def _work(world: Any) -> TownWork:
    work = getattr(world, "work", None)
    if work is None:
        raise ValueError("the ownership layer is off")
    return work


# ---------------------------------------------------------------------------
# Decision handlers (registered only when the layer is on)
# ---------------------------------------------------------------------------


class ReportStatusParams(BaseModel):
    item_ids: list[str] = Field(min_length=1)


class ClaimWorkParams(BaseModel):
    item_id: str
    expected_version: int = Field(ge=1)


class AssignWorkParams(BaseModel):
    item_id: str
    to: str
    expected_version: int = Field(ge=1)


class TransferWorkParams(BaseModel):
    item_id: str
    to: str
    expected_version: int = Field(ge=1)


class ReportStatusHandler(DecisionHandler):
    """The owner's once-per-tick status report on the open items it owns."""

    decision_type = "report_status"
    Params = ReportStatusParams

    def validate(self, world: Any, params: BaseModel) -> str | None:
        assert isinstance(params, ReportStatusParams)
        _work(world)
        if len(set(params.item_ids)) != len(params.item_ids):
            return "item_ids lists an item more than once"
        return None

    def authorize(self, world: Any, params: BaseModel, actor: str) -> str | None:
        assert isinstance(params, ReportStatusParams)
        work = _work(world)
        if work.last_report.get(actor) == work.tick:
            return f"already reported status at tick {work.tick}; one report per tick"
        refused = [
            f"{item_id!r}: {reason}"
            for item_id in params.item_ids
            if (reason := work.ledger.authority_error(item_id, actor, work.tick)) is not None
        ]
        if refused:
            return "status report refused for " + "; ".join(refused)
        return None

    def apply(self, world: Any, params: BaseModel, tick: int,
              rng: random.Random) -> list[WorldEvent]:
        raise TypeError("report_status needs an actor: the registry applies it with apply_as")

    def apply_as(self, world: Any, params: BaseModel, tick: int, rng: random.Random,
                 actor: str) -> list[WorldEvent]:
        assert isinstance(params, ReportStatusParams)
        work = _work(world)
        for item_id in params.item_ids:
            work.ledger.report_status(item_id, actor, tick)
        work.last_report[actor] = tick
        return []


class ClaimWorkHandler(DecisionHandler):
    """A qualified peer takes ownership of an item (policy ``peer`` only)."""

    decision_type = "claim_work"
    Params = ClaimWorkParams

    def validate(self, world: Any, params: BaseModel) -> str | None:
        _work(world)
        return None

    def authorize(self, world: Any, params: BaseModel, actor: str) -> str | None:
        assert isinstance(params, ClaimWorkParams)
        return _work(world).ledger.claim_error(params.item_id, actor, params.expected_version)

    def apply(self, world: Any, params: BaseModel, tick: int,
              rng: random.Random) -> list[WorldEvent]:
        raise TypeError("claim_work needs an actor: the registry applies it with apply_as")

    def apply_as(self, world: Any, params: BaseModel, tick: int, rng: random.Random,
                 actor: str) -> list[WorldEvent]:
        assert isinstance(params, ClaimWorkParams)
        change = _work(world).ledger.claim(params.item_id, actor, params.expected_version, tick)
        return [change_event(change)]


class AssignWorkHandler(DecisionHandler):
    """The commander reassigns an item (policy ``commander`` only)."""

    decision_type = "assign_work"
    Params = AssignWorkParams

    def validate(self, world: Any, params: BaseModel) -> str | None:
        _work(world)
        return None

    def authorize(self, world: Any, params: BaseModel, actor: str) -> str | None:
        assert isinstance(params, AssignWorkParams)
        return _work(world).ledger.assign_error(
            params.item_id, actor, params.to, params.expected_version
        )

    def apply(self, world: Any, params: BaseModel, tick: int,
              rng: random.Random) -> list[WorldEvent]:
        raise TypeError("assign_work needs an actor: the registry applies it with apply_as")

    def apply_as(self, world: Any, params: BaseModel, tick: int, rng: random.Random,
                 actor: str) -> list[WorldEvent]:
        assert isinstance(params, AssignWorkParams)
        change = _work(world).ledger.assign(
            params.item_id, actor, params.to, params.expected_version, tick
        )
        return [change_event(change)]


class TransferWorkHandler(DecisionHandler):
    """A cooperative handoff, granted by the resolver for an accepted task_handoff.

    In no role envelope: it enters the world only as a granted decision, and is
    authorised as the proposal's SENDER, who must still own the item.
    """

    decision_type = "transfer_work"
    Params = TransferWorkParams

    def validate(self, world: Any, params: BaseModel) -> str | None:
        _work(world)
        return None

    def authorize(self, world: Any, params: BaseModel, actor: str) -> str | None:
        assert isinstance(params, TransferWorkParams)
        return _work(world).ledger.transfer_error(
            params.item_id, actor, params.to, params.expected_version
        )

    def apply(self, world: Any, params: BaseModel, tick: int,
              rng: random.Random) -> list[WorldEvent]:
        raise TypeError("transfer_work needs an actor: the registry applies it with apply_as")

    def apply_as(self, world: Any, params: BaseModel, tick: int, rng: random.Random,
                 actor: str) -> list[WorldEvent]:
        assert isinstance(params, TransferWorkParams)
        change = _work(world).ledger.transfer(
            params.item_id, actor, params.to, params.expected_version, tick
        )
        return [change_event(change)]


def register_ownership_handlers(registry: DecisionRegistry) -> None:
    registry.register(AssignWorkHandler())
    registry.register(ClaimWorkHandler())
    registry.register(ReportStatusHandler())
    registry.register(TransferWorkHandler())


def extend_envelopes(roles: dict[str, RoleSpec]) -> dict[str, RoleSpec]:
    """Role envelopes under the layer (role YAML untouched).

    Every role gains ``report_status`` and ``claim_work``; the commander gains
    ``assign_work``; ``fire`` and ``rescue`` gain ``repair_road`` (the decision
    types infrastructure work needs), in every arm. ``transfer_work`` is in no
    envelope.
    """
    out: dict[str, RoleSpec] = {}
    for name in sorted(roles):
        role = roles[name]
        extra = ["report_status", "claim_work"]
        if name in ASSIGNERS:
            extra.append("assign_work")
        if name in INFRA_QUALIFIED:
            extra.append("repair_road")
        allowed = list(role.allowed_decisions)
        for dt in extra:
            if dt not in allowed:
                allowed.append(dt)
        out[name] = role.model_copy(update={"allowed_decisions": tuple(allowed)})
    return out
