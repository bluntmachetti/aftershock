"""Scripted policies under the ownership layer.

* :func:`owned_infra_actions` — the ONE execution policy for owned
  infrastructure work. Whoever owns an infrastructure item (the primary or a
  backup) runs this same code for it: the resource requests and escalations the
  legacy ``InfraScripted`` makes for ``infra_repair`` missions, and its road
  repairs, restricted to the items the agent owns and may already act on. For
  the primary owning every infrastructure item it emits exactly what
  ``InfraScripted`` emits (validity gate G1).
* :func:`status_report` — one ``report_status`` per tick listing every open item
  the agent owns and may act on (every role reports, so an owner that is present
  never looks stale).
* :class:`TakeoverPolicy` — the programmed reassignment trigger of each arm of
  the owner-loss study (``docs/studies/owner-loss-town.md`` §4). It reads only
  the shared ``work_items`` view; it never knows whether anyone is responsive.
* :class:`OwnedWorkAgent` — native role policy + owned infrastructure work +
  status report + takeover policy, in that order.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from aftershock.kernel.agents import ScriptedAgent
from aftershock.kernel.protocol import (
    AgentResponse,
    Decision,
    Observation,
    Proposal,
    ProposalKind,
)
from aftershock.town.heuristics import (
    ESCALATION_DEADLINE,
    ESCALATION_STAFFING_THRESHOLD,
    _mission_urgency,
    _sort_key_mission,
    _staffing_ratio,
    _unmet_resources,
)
from aftershock.town.work import ROAD_KIND

INFRA_MISSION_KINDS: tuple[str, ...] = ("infra_repair",)

TAKEOVER_NONE = "none"  # arms A (fixed) and B (the world's timer)
TAKEOVER_COMMANDER = "commander"  # arm C: least open items owned, ties declared order
TAKEOVER_COMMANDER_DECLARED = "commander_declared"  # diagnostic C': declared order only
TAKEOVER_PEER = "peer"  # arm D: every qualified non-owner claims at status_age >= T
TAKEOVER_PLAYBOOK = "playbook"  # arm E: position k claims at status_age >= T*(k+1)

TAKEOVER_KINDS: tuple[str, ...] = (
    TAKEOVER_NONE, TAKEOVER_COMMANDER, TAKEOVER_COMMANDER_DECLARED, TAKEOVER_PEER,
    TAKEOVER_PLAYBOOK,
)


def _may_act(item: dict[str, Any] | None, agent_id: str, tick: int) -> bool:
    return (
        item is not None
        and item.get("owner") == agent_id
        and int(item.get("authority_from_tick", tick + 1)) <= tick
    )


def owned_infra_actions(
    agent_id: str, observation: Observation, pn0: int = 0, dn0: int = 0
) -> tuple[list[Proposal], list[Decision]]:
    """The common execution policy for owned infrastructure work.

    Built from the same observation fields as the legacy ``InfraScripted``
    (``open_missions``, ``pool_availability``, ``blocked_districts``) plus the
    ``work_items`` ownership facts that say which of those items the agent owns.
    Proposal and decision numbering start at ``pn0`` / ``dn0`` so a backup's ids
    follow its native ones.
    """
    view = observation.view
    tick = observation.tick
    items = {w["id"]: w for w in view.get("work_items", [])}
    road_item_by_district = {
        w["district"]: w for w in items.values() if w.get("kind") == ROAD_KIND
    }
    open_missions = view.get("open_missions", [])
    pool_availability = view.get("pool_availability", {})
    blocked_districts = view.get("blocked_districts", [])

    proposals: list[Proposal] = []
    decisions: list[Decision] = []
    pn = pn0
    dn = dn0

    my_missions = sorted(
        [
            m for m in open_missions
            if m.get("kind") in INFRA_MISSION_KINDS and _may_act(items.get(m["id"]), agent_id, tick)
        ],
        key=_sort_key_mission,
    )
    for mission in my_missions:
        for resource, shortfall in _unmet_resources(mission):
            available = pool_availability.get(resource, 0)
            if available > 0:
                proposals.append(Proposal(
                    proposal_id=f"{agent_id}-t{tick}-p{pn}",
                    sender=agent_id,
                    recipient=None,
                    kind=ProposalKind.RESOURCE_REQUEST,
                    body={
                        "mission_id": mission["id"],
                        "resource": resource,
                        "qty": min(shortfall, available),
                        "urgency": _mission_urgency(mission),
                    },
                ))
                pn += 1
        if (
            mission.get("deadline_in", 9999) <= ESCALATION_DEADLINE
            and _staffing_ratio(mission) < ESCALATION_STAFFING_THRESHOLD
        ):
            proposals.append(Proposal(
                proposal_id=f"{agent_id}-t{tick}-p{pn}",
                sender=agent_id,
                recipient="commander",
                kind=ProposalKind.ESCALATION,
                body={"mission_id": mission["id"], "reason": "deadline_near_understaffed"},
            ))
            pn += 1

    repair_crew_available = pool_availability.get("repair_crew", 0)
    for district_id in sorted(blocked_districts):
        if not _may_act(road_item_by_district.get(district_id), agent_id, tick):
            continue
        if repair_crew_available > 0:
            decisions.append(Decision(
                decision_id=f"{agent_id}-{dn}",
                agent_id=agent_id,
                decision_type="repair_road",
                params={"district_id": district_id},
            ))
            dn += 1
            repair_crew_available -= 1
    return proposals, decisions


def status_report(agent_id: str, observation: Observation) -> Decision | None:
    """One report on every open item the agent owns and may act on, or None."""
    tick = observation.tick
    ids = sorted(
        w["id"] for w in observation.view.get("work_items", []) if _may_act(w, agent_id, tick)
    )
    if not ids:
        return None
    return Decision(
        decision_id=f"{agent_id}-status",
        agent_id=agent_id,
        decision_type="report_status",
        params={"item_ids": ids},
    )


@dataclass(frozen=True)
class TakeoverPolicy:
    """A programmed reassignment trigger (owner-loss study §4)."""

    kind: str = TAKEOVER_NONE
    timeout_ticks: int = 3

    def __post_init__(self) -> None:
        if self.kind not in TAKEOVER_KINDS:
            raise ValueError(f"unknown takeover policy {self.kind!r}; valid: {TAKEOVER_KINDS}")
        if self.timeout_ticks < 1:
            raise ValueError(f"timeout_ticks must be >= 1, got {self.timeout_ticks}")

    def decisions(self, agent_id: str, observation: Observation) -> list[Decision]:
        items = sorted(observation.view.get("work_items", []), key=lambda w: w["id"])
        threshold = self.timeout_ticks
        out: list[Decision] = []
        if self.kind in (TAKEOVER_COMMANDER, TAKEOVER_COMMANDER_DECLARED):
            if agent_id != "commander":
                return out
            # Load = open items each agent owns, as seen in this observation.
            load = Counter(w["owner"] for w in items)
            for w in items:
                qualified = list(w["qualified"])
                candidates = [q for q in qualified if q != w["owner"]]
                if not candidates or w["status_age"] < threshold:
                    continue
                if self.kind == TAKEOVER_COMMANDER_DECLARED:
                    to = candidates[0]
                else:
                    to = min(candidates, key=lambda q: (load[q], qualified.index(q)))
                out.append(Decision(
                    decision_id=f"{agent_id}-assign-{len(out)}",
                    agent_id=agent_id,
                    decision_type="assign_work",
                    params={"item_id": w["id"], "to": to, "expected_version": w["version"]},
                ))
        elif self.kind in (TAKEOVER_PEER, TAKEOVER_PLAYBOOK):
            for w in items:
                candidates = [q for q in w["qualified"] if q != w["owner"]]
                if agent_id not in candidates:
                    continue
                k = candidates.index(agent_id) if self.kind == TAKEOVER_PLAYBOOK else 0
                if w["status_age"] < threshold * (k + 1):
                    continue
                out.append(Decision(
                    decision_id=f"{agent_id}-claim-{len(out)}",
                    agent_id=agent_id,
                    decision_type="claim_work",
                    params={"item_id": w["id"], "expected_version": w["version"]},
                ))
        return out


class OwnedWorkAgent(ScriptedAgent):
    """A scripted agent under the ownership layer.

    Emits, in order: its native (legacy) policy's output, the common execution
    policy for the infrastructure items it owns, its status report, and its
    takeover policy's ownership actions. ``native=None`` means the agent's whole
    lane is owned infrastructure work (the ``infrastructure`` primary).
    """

    def __init__(
        self,
        agent_id: str,
        role: str,
        native: ScriptedAgent | None,
        takeover: TakeoverPolicy,
    ) -> None:
        super().__init__(agent_id, role)
        self._native = native
        self._takeover = takeover

    @property
    def native(self) -> ScriptedAgent | None:
        return self._native

    @property
    def takeover(self) -> TakeoverPolicy:
        return self._takeover

    def act_sync(self, observation: Observation) -> AgentResponse:
        if self._native is not None:
            base = self._native.act_sync(observation)
        else:
            base = AgentResponse(agent_id=self.agent_id)
        proposals = list(base.proposals)
        decisions = list(base.decisions)
        more_p, more_d = owned_infra_actions(
            self.agent_id, observation, pn0=len(proposals), dn0=len(decisions)
        )
        proposals.extend(more_p)
        decisions.extend(more_d)
        report = status_report(self.agent_id, observation)
        if report is not None:
            decisions.append(report)
        decisions.extend(self._takeover.decisions(self.agent_id, observation))
        return AgentResponse(
            agent_id=self.agent_id,
            decisions=tuple(decisions),
            proposals=tuple(proposals),
            responses=base.responses,
        )
