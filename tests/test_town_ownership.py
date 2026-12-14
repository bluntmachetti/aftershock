"""Town ownership layer: layer-off byte identity, item lifecycle, authority,
auction, reassignment races, handoffs, the work-in-flight guard and views."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from aftershock.kernel.agents import Agent
from aftershock.kernel.engine import Engine
from aftershock.kernel.protocol import (
    AgentResponse,
    Decision,
    Observation,
    Proposal,
    ProposalKind,
    ProposalResponse,
    TickRecord,
    WorldEvent,
)
from aftershock.kernel.recorder import Recorder, digest
from aftershock.kernel.rng import rng_for
from aftershock.kernel.routing import CURRENT
from aftershock.town.arms import ArmSetup, build_arm
from aftershock.town.state import Mission, PendingArrival, TimelineEntry
from aftershock.town.work import INFLIGHT_MARKER, OwnershipOptions

SEEDS = (11, 23, 37, 42, 57, 73)

# sha256 of world.ndjson / ticks.ndjson for the scripted arm, 60 ticks, protocol
# current, layer off — computed from the code before the ownership layer existed.
LAYER_OFF_DIGESTS: dict[int, tuple[str, str]] = {
    11: ("5fc3ec472e4c6b99dca1bb56c66f2eb50763b7a4be35ca61cfcb32f7ea6b63eb",
         "e2ea4198a22af531f184b0df637a2a4c24edc432489efff8cfde29ac04cc5f34"),
    23: ("07796314bc912b54c007fb80aa1f9b16ed2b1f4da12deb0f6a035b7a2068606a",
         "27a34cd7b3773efa216f6209c1e16480de62df96b16803562ae6e8750df85923"),
    37: ("fe61eb54754938a531012bcfa8daee4f8c43178fd1aff1f81396c17b93111015",
         "7954b537550229f0a3908f6d0affd65beb8c70281d2a55342de32a2afa6b4ede"),
    42: ("432ef617aa923b9011f85beb987db323afcca4bbc871ad5b717d3b6bce911e6b",
         "8da18c73053265a795e0fd76f387998d3e33f2ccf586ff39a095a51e49f4f6c9"),
    57: ("d99dc3f57e87952fda30b2276241e0ce704727c53112c5894541e7d4899670d5",
         "b2a55d25c6b74fe02e531e07684a33073007a6745ab94ffe1dc4a8ac4c7d513b"),
    73: ("364b1ccdc7636bd34d8e16d4fe5bf29d3c8139c13dd45f0e5455528745e554e5",
         "966235fbd256c169dd0dfc4dae165fcc8b8e460e6ef762537d274c9f9943974a"),
}

DEMO = Path(__file__).resolve().parent.parent / "demo_runs" / "seed42-scripted"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run(setup: ArmSetup, out: Path, run_id: str, seed: int, ticks: int) -> Path:
    recorder = Recorder(out, run_id, {"run_id": run_id, "seed": seed})
    engine = Engine(
        world=setup.world, society=setup.society, agents=setup.agents,
        registry=setup.registry, roles=setup.roles, resolver=setup.resolver,
        recorder=recorder, seed=seed, max_ticks=ticks, protocol=CURRENT,
    )
    asyncio.run(engine.run())
    return out / run_id


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Fixed(Agent):
    """Emits a prescribed response at given ticks, nothing otherwise."""

    def __init__(self, agent_id: str, plan: dict[int, dict[str, Any]] | None = None) -> None:
        super().__init__(agent_id, agent_id)
        self.plan = plan or {}
        self.seen: list[Observation] = []

    async def act(self, observation: Observation) -> AgentResponse:
        self.seen.append(observation)
        spec = self.plan.get(observation.tick, {})
        return AgentResponse(agent_id=self.agent_id, **spec)


def dec(agent: str, n: str, dtype: str, **params: Any) -> Decision:
    return Decision(decision_id=f"{agent}-{n}", agent_id=agent, decision_type=dtype,
                    params=params)


def probe(policy: str = "peer", guard: bool = True) -> ArmSetup:
    """A quiet world: infra mission m1 in a blocked harbor, nothing scheduled."""
    setup = build_arm("scripted", 42, None,
                      ownership=OwnershipOptions(policy, inflight_guard=guard))
    w = setup.world
    w.timeline = []
    w.missions["m1"] = Mission(
        id="m1", kind="infra_repair", district_id="harbor", severity=2, lives_at_risk=10,
        spawned_tick=0, deadline_tick=40, required={"repair_crew": 1}, assigned={},
        progress=0.0, status="open",
    )
    w.next_mission_no = 2
    w.districts["harbor"].road_blocked = True
    w.work.reconcile(w, 0)
    return setup


def fixed_agents(setup: ArmSetup, plans: dict[str, dict[int, dict[str, Any]]]) -> dict[str, Fixed]:
    agents = {aid: Fixed(aid, plans.get(aid)) for aid in sorted(setup.agents)}
    setup.agents = dict(agents)
    return agents


def step_engine(setup: ArmSetup, out: Path, ticks: int) -> list[TickRecord]:
    recorder = Recorder(out, "probe", {"run_id": "probe"})
    engine = Engine(
        world=setup.world, society=setup.society, agents=setup.agents,
        registry=setup.registry, roles=setup.roles, resolver=setup.resolver,
        recorder=recorder, seed=42, max_ticks=ticks, protocol=CURRENT,
    )

    async def go() -> list[TickRecord]:
        return [await engine.step(t) for t in range(ticks)]

    records = asyncio.run(go())
    recorder.close()
    return records


def rejected_reason(record: TickRecord, decision_id: str) -> str | None:
    for rej in record.rejected:
        if rej.decision_id == decision_id:
            return rej.reason
    return None


def accepted_ids(record: TickRecord) -> set[str]:
    return {d.decision_id for d in record.accepted}


def validate(setup: ArmSetup, decision: Decision, tick: int) -> str | None:
    setup.world.work.tick = tick
    role = setup.society.role_of(decision.agent_id)
    _params, reason = setup.registry.validate(
        setup.world, decision, setup.roles[role].allowed_decisions
    )
    return reason


# ---------------------------------------------------------------------------
# Layer off: byte identity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", SEEDS)
def test_layer_off_is_byte_identical(tmp_path: Path, seed: int) -> None:
    rd = _run(build_arm("scripted", seed, None), tmp_path, f"s{seed}", seed, 60)
    world_sha, ticks_sha = LAYER_OFF_DIGESTS[seed]
    assert _sha(rd / "world.ndjson") == world_sha
    assert _sha(rd / "ticks.ndjson") == ticks_sha


def test_layer_off_world_matches_demo_run(tmp_path: Path) -> None:
    rd = _run(build_arm("scripted", 42, None), tmp_path, "demo", 42, 10)
    assert (rd / "world.ndjson").read_bytes() == (DEMO / "world.ndjson").read_bytes()


def test_layer_off_adds_nothing() -> None:
    plain = build_arm("scripted", 42, None)
    assert plain.world.work is None
    assert "ownership" not in plain.world.to_dict()
    view = plain.society.build_view(plain.world, "fire", 0)
    assert "work_items" not in view
    assert "report_status" not in plain.registry.decision_types()
    assert "repair_road" not in plain.roles["fire"].allowed_decisions


def test_layer_on_extends_registry_envelopes_and_state() -> None:
    setup = build_arm("scripted", 42, None, ownership=OwnershipOptions("fixed"))
    assert {"assign_work", "claim_work", "report_status", "transfer_work"} <= set(
        setup.registry.decision_types()
    )
    for role in setup.roles.values():
        assert {"report_status", "claim_work"} <= set(role.allowed_decisions)
        assert "transfer_work" not in role.allowed_decisions
    assert "assign_work" in setup.roles["commander"].allowed_decisions
    assert "repair_road" in setup.roles["fire"].allowed_decisions
    assert "repair_road" in setup.roles["rescue"].allowed_decisions
    assert "repair_road" not in setup.roles["medical"].allowed_decisions
    assert "ownership" in setup.world.to_dict()
    with pytest.raises(ValueError, match="scripted arm only"):
        build_arm("society", 42, object(), ownership=OwnershipOptions("fixed"))


# ---------------------------------------------------------------------------
# Item lifecycle
# ---------------------------------------------------------------------------


def test_mission_items_follow_missions(tmp_path: Path) -> None:
    setup = build_arm("scripted", 42, None, ownership=OwnershipOptions("fixed"))
    rd = _run(setup, tmp_path, "life", 42, 60)
    for line in (rd / "world.ndjson").read_text().splitlines():
        state = json.loads(line)["state"]
        items = state["ownership"]["items"]
        for mid, mission in state["missions"].items():
            item = items[mid]
            assert item["kind"] == mission["kind"]
            assert item["open"] == (mission["status"] == "open")
            assert item["history"][0]["initiator"] == "system:default"
        blocked = {d for d, v in state["districts"].items() if v["road_blocked"]}
        open_roads = {
            i.split("#")[0][len("road:"):]
            for i, v in items.items() if v["kind"] == "road_repair" and v["open"]
        }
        assert open_roads == blocked
    infra = [v for v in items.values() if v["kind"] in ("infra_repair", "road_repair")]
    assert infra and all(v["qualified"] == ["infrastructure", "fire", "rescue"] for v in infra)
    other = [v for v in items.values() if v["kind"] not in ("infra_repair", "road_repair")]
    assert all(len(v["qualified"]) == 1 for v in other)


def test_road_items_count_blockages_per_district_including_same_tick_reblock() -> None:
    setup = probe()
    w = setup.world
    work = w.work
    assert work.road_items == {"harbor": "road:harbor#1"}

    def ev(kind: str, district: str) -> WorldEvent:
        return WorldEvent(event_id=f"x-{kind}", tick=3, kind=kind,
                          payload={"district_id": district})

    # Unblocked and re-blocked within one tick: the old item closes, a new one opens.
    out = work.step(w, 3, [ev("road_unblocked", "harbor"), ev("road_blocked", "harbor")])
    kinds = [(e.kind, e.payload["item_id"]) for e in out]
    assert ("work.closed", "road:harbor#1") in kinds
    assert ("work.opened", "road:harbor#2") in kinds
    assert work.road_items == {"harbor": "road:harbor#2"}
    assert [e.event_id for e in out] == [f"ev-3-{2 + i}" for i in range(len(out))]
    # Unblocked: closed, nothing open for the district.
    w.districts["harbor"].road_blocked = False
    out = work.step(w, 4, [ev("road_unblocked", "harbor")])
    assert [(e.kind, e.payload["item_id"]) for e in out] == [("work.closed", "road:harbor#2")]
    assert work.ledger.items["road:harbor#2"].closed_tick == 4
    # Blocked again later: #3.
    w.districts["harbor"].road_blocked = True
    out = work.step(w, 9, [ev("road_blocked", "harbor")])
    assert [(e.kind, e.payload["item_id"]) for e in out] == [("work.opened", "road:harbor#3")]


def test_items_cover_timeline_and_injected_creation(tmp_path: Path) -> None:
    setup = build_arm("scripted", 42, None, ownership=OwnershipOptions("fixed"))
    setup.world.timeline = [TimelineEntry(tick=1, kind="blockage", district_id="market")]
    setup.society.inject_event("fire", "harbor")
    setup.society.inject_event("road_block", "industrial")
    agents = fixed_agents(setup, {})
    step_engine(setup, tmp_path, 3)
    items = setup.world.work.ledger.items
    assert "m1" in items and items["m1"].kind == "fire" and items["m1"].owner == "fire"
    assert "road:industrial#1" in items and items["road:industrial#1"].created_tick == 0
    assert "road:market#1" in items and items["road:market#1"].created_tick == 1
    view_items = {w["id"] for w in agents["fire"].seen[2].view["work_items"]}
    assert {"m1", "road:industrial#1", "road:market#1"} <= view_items


# ---------------------------------------------------------------------------
# Authority
# ---------------------------------------------------------------------------


def test_report_status_authority_and_once_per_tick() -> None:
    setup = probe()
    ok = dec("infrastructure", "status", "report_status", item_ids=["m1", "road:harbor#1"])
    assert validate(setup, ok, 1) is None
    bad = dec("fire", "status", "report_status", item_ids=["m1"])
    reason = validate(setup, bad, 1)
    assert reason is not None and "not the owner of 'm1'" in reason
    mixed = dec("infrastructure", "status", "report_status", item_ids=["m1", "m99"])
    reason = validate(setup, mixed, 1)
    assert reason is not None and "'m99'" in reason and "not found" in reason
    setup.registry.apply(setup.world, ok, setup.registry.validate(setup.world, ok, None)[0],
                         1, rng_for(42, "t"))
    assert setup.world.work.ledger.items["m1"].last_status_tick == 1
    again = validate(setup, ok, 1)
    assert again is not None and "one report per tick" in again


@pytest.mark.parametrize("action", ["dispatch", "repair_road"])
def test_non_owner_work_rejected_with_reason_world_unchanged(action: str) -> None:
    setup = probe()
    before = digest(setup.world.to_dict())
    if action == "dispatch":
        good = dec("infrastructure", "g", "dispatch", mission_id="m1", resource="repair_crew",
                   qty=1)
        bad = dec("fire", "g", "dispatch", mission_id="m1", resource="repair_crew", qty=1)
        setup.world.work.tick = 1
        assert setup.registry.validate(setup.world, good, None)[1] is None
        reason = setup.registry.validate(setup.world, bad, None)[1]
    else:
        assert validate(setup, dec("infrastructure", "0", "repair_road",
                                   district_id="harbor"), 1) is None
        reason = validate(setup, dec("fire", "0", "repair_road", district_id="harbor"), 1)
    assert reason is not None and "not the owner of" in reason
    assert digest(setup.world.to_dict()) == before


def test_new_owner_rejected_in_change_tick_accepted_next(tmp_path: Path) -> None:
    setup = probe("peer")
    claim = dec("fire", "claim-0", "claim_work", item_id="road:harbor#1", expected_version=1)
    fixed_agents(setup, {
        "fire": {
            # "fire-work-0" sorts after "fire-claim-0": the claim is applied first.
            2: {"decisions": (claim, dec("fire", "work-0", "repair_road", district_id="harbor"))},
            3: {"decisions": (dec("fire", "work-0", "repair_road", district_id="harbor"),)},
        },
    })
    records = step_engine(setup, tmp_path, 4)
    assert "fire-claim-0" in accepted_ids(records[2])
    reason = rejected_reason(records[2], "fire-work-0")
    assert reason is not None and "takes effect at tick 3" in reason
    assert "fire-work-0" in accepted_ids(records[3])


def test_previous_owner_cannot_complete_work_after_reassignment(tmp_path: Path) -> None:
    """infrastructure's request is granted and it starts a repair in the tick fire
    claims both items; fire's claims apply first (agent order), so the grant and
    the repair are rejected at apply and reserve nothing."""
    setup = probe("peer")
    setup.world.districts["harbor"].road_blocked = False  # dispatch lands immediately
    setup.world.timeline = [TimelineEntry(tick=0, kind="blockage", district_id="market")]
    request = Proposal(proposal_id="infrastructure-t2-p0", sender="infrastructure",
                       kind=ProposalKind.RESOURCE_REQUEST,
                       body={"mission_id": "m1", "resource": "repair_crew", "qty": 1,
                             "urgency": 5})
    fixed_agents(setup, {
        "fire": {2: {"decisions": (
            dec("fire", "claim-0", "claim_work", item_id="m1", expected_version=1),
            dec("fire", "claim-1", "claim_work", item_id="road:market#1", expected_version=1),
        )}},
        "infrastructure": {2: {
            "proposals": (request,),
            "decisions": (dec("infrastructure", "0", "repair_road", district_id="market"),),
        }},
    })
    records = step_engine(setup, tmp_path, 3)
    rec = records[2]
    assert {"fire-claim-0", "fire-claim-1"} <= accepted_ids(rec)
    ruling = next(r for r in rec.rulings if r.proposal_id == "infrastructure-t2-p0")
    assert ruling.accepted  # the auction ran before the claims were applied
    grant = rejected_reason(rec, "infrastructure-t2-p0-grant")
    assert grant is not None and "not the owner of 'm1'" in grant
    repair = rejected_reason(rec, "infrastructure-0")
    assert repair is not None and "not the owner of 'road:market#1'" in repair
    w = setup.world
    assert w.pools["repair_crew"].available == 3
    assert w.missions["m1"].assigned == {}
    assert not any(pa.resource == "road_unblock" for pa in w.pending)


def test_auction_declines_non_owner_and_reserves_nothing() -> None:
    setup = probe()
    w = setup.world
    w.pools["repair_crew"].available = 1
    props = [
        Proposal(proposal_id="fire-p0", sender="fire", kind=ProposalKind.RESOURCE_REQUEST,
                 body={"mission_id": "m1", "resource": "repair_crew", "qty": 1, "urgency": 10}),
        Proposal(proposal_id="infrastructure-p0", sender="infrastructure",
                 kind=ProposalKind.RESOURCE_REQUEST,
                 body={"mission_id": "m1", "resource": "repair_crew", "qty": 1, "urgency": 1}),
    ]
    rulings, grants = setup.resolver.resolve(w, 1, props, [], [], rng_for(42, "t"))
    by_id = {r.proposal_id: r for r in rulings}
    assert not by_id["fire-p0"].accepted
    assert "not the owner of 'm1'" in by_id["fire-p0"].reason
    assert by_id["infrastructure-p0"].accepted  # the one unit was not reserved for fire
    assert [g.agent_id for g in grants] == ["infrastructure"]


def test_two_same_tick_claims_one_owner_one_stale_one_effect(tmp_path: Path) -> None:
    setup = probe("peer")
    fixed_agents(setup, {
        "fire": {1: {"decisions": (
            dec("fire", "claim-0", "claim_work", item_id="m1", expected_version=1),)}},
        "rescue": {1: {"decisions": (
            dec("rescue", "claim-0", "claim_work", item_id="m1", expected_version=1),)}},
    })
    rec = step_engine(setup, tmp_path, 2)[1]
    assert "fire-claim-0" in accepted_ids(rec)
    stale = rejected_reason(rec, "rescue-claim-0")
    assert stale is not None and "stale ownership version" in stale
    changes = [e for e in rec.events if e.kind == "ownership.changed"]
    assert len(changes) == 1 and changes[0].payload["owner"] == "fire"
    item = setup.world.work.ledger.items["m1"]
    assert (item.owner, item.version) == ("fire", 2)


def test_reassignment_channels_closed_by_policy() -> None:
    setup = probe("fixed")
    claim = dec("fire", "claim-0", "claim_work", item_id="m1", expected_version=1)
    assert "does not allow a peer claim" in (validate(setup, claim, 1) or "")
    assign = dec("commander", "assign-0", "assign_work", item_id="m1", to="fire",
                 expected_version=1)
    assert "does not allow an assignment" in (validate(setup, assign, 1) or "")
    commander = probe("commander")
    assert validate(commander, assign, 1) is None
    assert "does not allow a peer claim" in (validate(commander, claim, 1) or "")
    to_medical = dec("commander", "assign-0", "assign_work", item_id="m1", to="medical",
                     expected_version=1)
    assert "not qualified" in (validate(commander, to_medical, 1) or "")


# ---------------------------------------------------------------------------
# Cooperative handoff (task_handoff -> transfer_work)
# ---------------------------------------------------------------------------


def _handoff(sender: str, pid: str, recipient: str = "fire") -> Proposal:
    return Proposal(proposal_id=pid, sender=sender, recipient=recipient,
                    kind=ProposalKind.TASK_HANDOFF,
                    body={"item_id": "m1", "expected_version": 1})


def test_accepted_handoff_transfers(tmp_path: Path) -> None:
    setup = probe("peer")
    fixed_agents(setup, {
        "infrastructure": {1: {"proposals": (_handoff("infrastructure", "infra-h1"),)}},
        "fire": {2: {"responses": (ProposalResponse(proposal_id="infra-h1", responder="fire",
                                                    accept=True),)}},
    })
    rec = step_engine(setup, tmp_path, 3)[2]
    assert "infra-h1-grant" in accepted_ids(rec)
    change = next(e for e in rec.events if e.kind == "ownership.changed")
    assert change.payload["mechanism"] == "handoff"
    assert change.payload["initiator"] == "infrastructure"
    assert setup.world.work.ledger.items["m1"].owner == "fire"


def test_expired_handoff_does_not_transfer(tmp_path: Path) -> None:
    setup = probe("peer")
    fixed_agents(setup, {
        "infrastructure": {1: {"proposals": (_handoff("infrastructure", "infra-h1"),)}},
    })
    rec = step_engine(setup, tmp_path, 3)[2]
    ruling = next(r for r in rec.rulings if r.proposal_id == "infra-h1")
    assert not ruling.accepted and ruling.decided_by == "kernel:timeout"
    assert setup.world.work.ledger.items["m1"].owner == "infrastructure"
    assert not any(e.kind == "ownership.changed" for e in rec.events)


def test_handoff_accepted_for_non_owner_sender_does_nothing(tmp_path: Path) -> None:
    setup = probe("peer")
    fixed_agents(setup, {
        "rescue": {1: {"proposals": (_handoff("rescue", "rescue-h1"),)}},
        "fire": {2: {"responses": (ProposalResponse(proposal_id="rescue-h1", responder="fire",
                                                    accept=True),)}},
    })
    before = setup.world.work.ledger.items["m1"].version
    rec = step_engine(setup, tmp_path, 3)[2]
    reason = rejected_reason(rec, "rescue-h1-grant")
    assert reason is not None and "only the owner may hand off" in reason
    item = setup.world.work.ledger.items["m1"]
    assert (item.owner, item.version) == ("infrastructure", before)


def test_handoff_refused_under_fixed(tmp_path: Path) -> None:
    setup = probe("fixed")
    fixed_agents(setup, {
        "infrastructure": {1: {"proposals": (_handoff("infrastructure", "infra-h1"),)}},
        "fire": {2: {"responses": (ProposalResponse(proposal_id="infra-h1", responder="fire",
                                                    accept=True),)}},
    })
    rec = step_engine(setup, tmp_path, 3)[2]
    assert "does not allow a handoff" in (rejected_reason(rec, "infra-h1-grant") or "")


# ---------------------------------------------------------------------------
# Work in flight
# ---------------------------------------------------------------------------


def test_guard_rejects_duplicate_repair_naming_due_tick(tmp_path: Path) -> None:
    setup = probe("fixed", guard=True)
    repair = {"decisions": (dec("infrastructure", "0", "repair_road", district_id="harbor"),)}
    fixed_agents(setup, {"infrastructure": {1: repair, 2: repair}})
    records = step_engine(setup, tmp_path, 3)
    assert "infrastructure-0" in accepted_ids(records[1])
    reason = rejected_reason(records[2], "infrastructure-0")
    assert reason is not None and "due tick 4" in reason and INFLIGHT_MARKER in reason
    assert setup.world.pools["repair_crew"].available == 2


def test_guard_off_keeps_legacy_duplicate_repairs(tmp_path: Path) -> None:
    setup = probe("fixed", guard=False)
    repair = {"decisions": (dec("infrastructure", "0", "repair_road", district_id="harbor"),)}
    fixed_agents(setup, {"infrastructure": {1: repair, 2: repair}})
    records = step_engine(setup, tmp_path, 3)
    assert "infrastructure-0" in accepted_ids(records[2])
    assert setup.world.pools["repair_crew"].available == 1


@pytest.mark.parametrize("guard", [True, False])
def test_en_route_units_counted_only_with_guard(guard: bool) -> None:
    setup = probe("fixed", guard=guard)
    w = setup.world
    w.pending.append(PendingArrival(due_tick=3, mission_id="m1", resource="repair_crew", qty=1))
    item = next(x for x in w.work.view(w, 1) if x["id"] == "m1")
    request = Proposal(proposal_id="infrastructure-p0", sender="infrastructure",
                       kind=ProposalKind.RESOURCE_REQUEST,
                       body={"mission_id": "m1", "resource": "repair_crew", "qty": 1,
                             "urgency": 5})
    rulings, grants = setup.resolver.resolve(w, 1, [request], [], [], rng_for(42, "t"))
    if guard:
        assert item["unmet"] == {}
        assert not rulings[0].accepted and INFLIGHT_MARKER in rulings[0].reason
        assert grants == []
    else:
        assert item["unmet"] == {"repair_crew": 1}
        assert rulings[0].accepted and len(grants) == 1


def test_road_unmet_net_of_repair_in_flight() -> None:
    setup = probe("fixed", guard=True)
    w = setup.world
    road = lambda: next(x for x in w.work.view(w, 1) if x["id"] == "road:harbor#1")  # noqa: E731
    assert road()["unmet"] == {"repair_crew": 1} and road()["deadline_in"] is None
    w.pending.append(PendingArrival(due_tick=4, mission_id="", resource="road_unblock", qty=1,
                                    district_id="harbor"))
    assert road()["unmet"] == {}


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


def test_work_items_view_fields_and_identity_across_policies() -> None:
    views = []
    for policy in ("fixed", "auto_timeout", "commander", "peer"):
        setup = probe(policy)
        world = copy.deepcopy(probe("fixed").world)
        world.work.ledger.policy = policy  # same world state, different policy
        views.append(setup.society.build_view(world, "fire", 3))
    assert all(v == views[0] for v in views)
    row = next(x for x in views[0]["work_items"] if x["id"] == "m1")
    assert set(row) == {
        "id", "kind", "owner", "version", "qualified", "status_age", "authority_from_tick",
        "acknowledged", "unmet", "deadline_in", "district",
    }
    assert row["status_age"] == 3 and row["deadline_in"] == 37 and row["district"] == "harbor"
    text = json.dumps(views[0])
    for banned in ("policy", "fixed", "auto_timeout", "peer", "alive", "silenc", "killed"):
        assert banned not in text
