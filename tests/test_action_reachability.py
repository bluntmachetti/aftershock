"""Every advertised action is reachable; every unadvertised one is refused harmlessly.

The table is derived from the role files of the Town society, swarm and solo
rosters: for every (role, advertised decision type) pair a world is built in which
that seat's decision is accepted by the real registry and handlers and has its
effect; for every registered decision type a role does NOT advertise, the same
attempt is rejected with a reason and leaves the world exactly as a silent tick
would. Adding an action to a role file without a reachability case fails here.

Society seats advertise no ``dispatch``: resources reach a mission only as an
auction grant, so that path is exercised through the resolver for every seat.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

import aftershock.town as town_pkg
from aftershock.kernel.agents import Agent
from aftershock.kernel.engine import Engine
from aftershock.kernel.negotiation import DefaultResolver
from aftershock.kernel.protocol import (
    AgentResponse,
    Decision,
    Observation,
    Proposal,
    ProposalKind,
    TickRecord,
)
from aftershock.kernel.recorder import Recorder, digest
from aftershock.kernel.registry import DecisionRegistry
from aftershock.kernel.rng import rng_for
from aftershock.kernel.roles import RoleSpec, load_roles
from aftershock.kernel.routing import CURRENT, LEGACY, ProtocolPolicy
from aftershock.town.decisions import register_all
from aftershock.town.society import TownResolver, TownSociety
from aftershock.town.state import MissionStatus, TownState, new_town

SEED = 42
TOWN_DIR = Path(town_pkg.__file__).parent
ROSTERS: dict[str, tuple[str, type]] = {
    "society": ("roles", TownResolver),
    "swarm": ("roles_swarm", DefaultResolver),
    "solo": ("roles_solo", DefaultResolver),
}
PROTOCOLS = {"current": CURRENT, "legacy": LEGACY}


def _roles(roster: str) -> dict[str, RoleSpec]:
    return load_roles(TOWN_DIR / ROSTERS[roster][0])


def _registered() -> tuple[str, ...]:
    reg = DecisionRegistry()
    register_all(reg)
    return reg.decision_types()


# ---------------------------------------------------------------------------
# Reachability cases: precondition, params, effect (treated vs silent control)
# ---------------------------------------------------------------------------


def _open_mission(world: TownState) -> Any:
    """The first open mission (by id), with its district's road cleared."""
    mission = next(m for _id, m in sorted(world.missions.items())
                   if m.status == MissionStatus.open)
    world.districts[mission.district_id].road_blocked = False
    return mission


@dataclass
class Case:
    prepare: Callable[[TownState], dict[str, Any]]  # mutates the world, returns params
    effect: Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], None]


def _prep_dispatch(world: TownState) -> dict[str, Any]:
    mission = _open_mission(world)
    resource = sorted(mission.required)[0]
    world.pools[resource].available = max(world.pools[resource].available, 1)
    return {"mission_id": mission.id, "resource": resource, "qty": 1}


def _effect_dispatch(p: dict[str, Any], treated: dict[str, Any], control: dict[str, Any]) -> None:
    res, mid = p["resource"], p["mission_id"]
    assert treated["pools"][res]["available"] == control["pools"][res]["available"] - 1
    assert (treated["missions"][mid]["assigned"].get(res, 0)
            == control["missions"][mid]["assigned"].get(res, 0) + 1)


def _prep_recall(world: TownState) -> dict[str, Any]:
    mission = _open_mission(world)
    resource = sorted(mission.required)[0]
    mission.assigned[resource] = mission.assigned.get(resource, 0) + 1
    world.pools[resource].available -= 1
    return {"mission_id": mission.id, "resource": resource, "qty": 1}


def _effect_recall(p: dict[str, Any], treated: dict[str, Any], control: dict[str, Any]) -> None:
    res, mid = p["resource"], p["mission_id"]
    assert treated["pools"][res]["available"] == control["pools"][res]["available"] + 1
    assert (treated["missions"][mid]["assigned"][res]
            == control["missions"][mid]["assigned"][res] - 1)


def _prep_set_priority(world: TownState) -> dict[str, Any]:
    return {"mission_id": _open_mission(world).id, "priority": 9}


def _effect_set_priority(p: dict[str, Any], treated: dict[str, Any],
                         control: dict[str, Any]) -> None:
    assert treated["missions"][p["mission_id"]]["priority"] == 9
    assert control["missions"][p["mission_id"]]["priority"] != 9


def _prep_repair_road(world: TownState) -> dict[str, Any]:
    district = sorted(world.districts)[0]
    world.districts[district].road_blocked = True
    world.pools["repair_crew"].available = max(world.pools["repair_crew"].available, 1)
    return {"district_id": district}


def _effect_repair_road(p: dict[str, Any], treated: dict[str, Any],
                        control: dict[str, Any]) -> None:
    pools = "repair_crew"
    assert treated["pools"][pools]["available"] == control["pools"][pools]["available"] - 1
    unblocks = [a for a in treated["pending"]
                if a["resource"] == "road_unblock" and a["district_id"] == p["district_id"]]
    assert unblocks and not [a for a in control["pending"] if a["resource"] == "road_unblock"]


def _prep_broadcast(world: TownState) -> dict[str, Any]:
    world.panic = 0.5
    return {"message": "Responders are on the way."}


def _effect_broadcast(p: dict[str, Any], treated: dict[str, Any], control: dict[str, Any]) -> None:
    assert treated["panic"] < control["panic"]


CASES: dict[str, Case] = {
    "dispatch": Case(_prep_dispatch, _effect_dispatch),
    "recall": Case(_prep_recall, _effect_recall),
    "set_priority": Case(_prep_set_priority, _effect_set_priority),
    "repair_road": Case(_prep_repair_road, _effect_repair_road),
    "broadcast": Case(_prep_broadcast, _effect_broadcast),
}


# ---------------------------------------------------------------------------
# One real engine tick: the actor submits one thing, everyone else is silent
# ---------------------------------------------------------------------------


class OneShot(Agent):
    def __init__(self, agent_id: str, role: str, response: AgentResponse | None) -> None:
        super().__init__(agent_id, role)
        self._response = response

    async def act(self, observation: Observation) -> AgentResponse:
        return self._response or AgentResponse(agent_id=self.agent_id)


def _world() -> TownState:
    """The seeded town after the main quake has spawned its missions (tick 0)."""
    world = new_town(SEED)
    TownSociety().scheduled_events(world, 0, rng_for(SEED, "tick", 0))
    return world


def _tick(
    tmp_path: Path, run_id: str, roster: str, world: TownState, protocol: ProtocolPolicy,
    actor: str | None = None, response: AgentResponse | None = None,
) -> tuple[TickRecord, dict[str, Any]]:
    roles = _roles(roster)
    society = TownSociety(roster={name: name for name in roles})
    reg = DecisionRegistry()
    register_all(reg)
    agents: dict[str, Agent] = {
        aid: OneShot(aid, aid, response if aid == actor else None) for aid in roles
    }
    engine = Engine(
        world=world, society=society, agents=agents, registry=reg, roles=roles,
        resolver=ROSTERS[roster][1](), recorder=Recorder(tmp_path, run_id, {}),
        seed=SEED, max_ticks=2, protocol=protocol,
    )
    record = asyncio.run(engine.step(1))
    return record, world.to_dict()


def _decision(actor: str, dt: str, params: dict[str, Any]) -> AgentResponse:
    return AgentResponse(agent_id=actor, decisions=(Decision(
        decision_id=f"{actor}-reach", agent_id=actor, decision_type=dt, params=params),))


def _advertised() -> list[tuple[str, str, str]]:
    return [
        (roster, role, dt)
        for roster in sorted(ROSTERS)
        for role, spec in sorted(_roles(roster).items())
        for dt in spec.allowed_decisions
    ]


def _unadvertised() -> list[tuple[str, str, str]]:
    return [
        (roster, role, dt)
        for roster in sorted(ROSTERS)
        for role, spec in sorted(_roles(roster).items())
        for dt in _registered()
        if dt not in spec.allowed_decisions
    ]


# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------


def test_the_table_covers_every_advertised_and_registered_action() -> None:
    advertised = {dt for _r, _role, dt in _advertised()}
    missing = sorted((advertised | set(_registered())) - set(CASES))
    assert not missing, f"add a reachability case for: {missing}"
    assert len(_advertised()) >= 20  # society 7 + swarm 12 + solo 5 as of writing


@pytest.mark.parametrize("protocol", sorted(PROTOCOLS))
@pytest.mark.parametrize(("roster", "role", "dt"), _advertised())
def test_advertised_action_is_accepted_and_has_its_effect(
    tmp_path: Path, roster: str, role: str, dt: str, protocol: str
) -> None:
    case = CASES[dt]
    world = _world()
    params = case.prepare(world)
    control_world = copy.deepcopy(world)
    record, treated = _tick(tmp_path, "treated", roster, world, PROTOCOLS[protocol],
                            role, _decision(role, dt, params))
    _rec, control = _tick(tmp_path, "control", roster, control_world, PROTOCOLS[protocol])
    assert [d.decision_id for d in record.accepted] == [f"{role}-reach"], record.rejected
    assert not record.rejected
    case.effect(params, treated, control)


@pytest.mark.parametrize("protocol", sorted(PROTOCOLS))
@pytest.mark.parametrize(("roster", "role", "dt"), _unadvertised())
def test_unadvertised_action_is_rejected_with_a_reason_and_no_effect(
    tmp_path: Path, roster: str, role: str, dt: str, protocol: str
) -> None:
    world = _world()
    params = CASES[dt].prepare(world)  # a state in which the action would otherwise apply
    control_world = copy.deepcopy(world)
    record, treated = _tick(tmp_path, "treated", roster, world, PROTOCOLS[protocol],
                            role, _decision(role, dt, params))
    _rec, control = _tick(tmp_path, "control", roster, control_world, PROTOCOLS[protocol])
    assert not record.accepted
    [rejection] = record.rejected
    assert rejection.agent_id == role and rejection.decision_type == dt
    assert "not in role envelope" in rejection.reason
    assert digest(treated) == digest(control)


@pytest.mark.parametrize("protocol", sorted(PROTOCOLS))
@pytest.mark.parametrize("role", sorted(_roles("society")))
def test_society_seat_reaches_dispatch_through_the_auction(
    tmp_path: Path, role: str, protocol: str
) -> None:
    world = _world()
    params = _prep_dispatch(world)
    control_world = copy.deepcopy(world)
    request = AgentResponse(agent_id=role, proposals=(Proposal(
        proposal_id=f"{role}-req", sender=role, recipient=None,
        kind=ProposalKind.RESOURCE_REQUEST,
        body={"mission_id": params["mission_id"], "resource": params["resource"],
              "qty": 1, "urgency": 5}),))
    record, treated = _tick(tmp_path, "treated", "society", world, PROTOCOLS[protocol],
                            role, request)
    _rec, control = _tick(tmp_path, "control", "society", control_world, PROTOCOLS[protocol])
    [ruling] = [r for r in record.rulings if r.proposal_id == f"{role}-req"]
    assert ruling.accepted and ruling.decided_by == "kernel:auction"
    [grant] = record.accepted
    assert (grant.decision_id, grant.agent_id, grant.decision_type) == (
        f"{role}-req-grant", role, "dispatch")
    _effect_dispatch(params, treated, control)


def test_society_seats_cannot_dispatch_directly(tmp_path: Path) -> None:
    """The auction is the only way in: a direct dispatch is outside every society envelope."""
    for role, spec in sorted(_roles("society").items()):
        assert "dispatch" not in spec.allowed_decisions, role
