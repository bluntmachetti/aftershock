"""Order-release runs end to end: evidence, reproducibility, policy mechanics, leakage."""

from __future__ import annotations

import json
import re
import tempfile
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from aftershock.enterprise import constants as C
from aftershock.enterprise.controllers import EnterpriseSeat, build_seats
from aftershock.enterprise.domain import DOMAIN
from aftershock.enterprise.receipts import verify_chain
from aftershock.enterprise.state import EnterpriseWorld
from aftershock.interventions import Silence, SilencedAgent
from aftershock.kernel.agents import Agent
from aftershock.kernel.protocol import AgentResponse, Observation, Proposal, ProposalKind
from aftershock.kernel.protocol import ProposalResponse as Reply
from aftershock.ownership import OwnershipLedger
from aftershock.runner import run_domain
from enterprise_support import Planned, engine_for, step

SEEDS = (11, 23, 37)
REPORT_SEEDS = (11, 23, 37, 42, 57, 73)
RESTORE = C.ITEM_RESTORE_PRIMARY
# The cached runs of this module, shared by its tests; removed when the process ends.
_RUNS = tempfile.TemporaryDirectory(prefix="enterprise-test-")


@cache
def _run(scenario: str, controller: str, seed: int, options_json: str = "{}",
         observe: bool = False) -> tuple[dict[str, Any], Path]:
    out = Path(tempfile.mkdtemp(dir=_RUNS.name))
    result = run_domain(domain="enterprise", scenario=scenario, controller=controller,
                        seed=seed, ticks=40, out_dir=out, options=json.loads(options_json),
                        record_observations=observe)
    assert result.problems == []
    return result.manifest, result.run_dir


def _metrics(scenario: str, controller: str, seed: int) -> dict[str, Any]:
    return _run(scenario, controller, seed)[0]["outcome_summary"]["metrics"]


def _ticks(run_dir: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (run_dir / "ticks.ndjson").read_text().splitlines()]


def test_end_to_end_run_writes_consistent_evidence() -> None:
    manifest, run_dir = _run("integrity-shared", "reference", 11)
    assert (manifest["ticks_completed"], manifest["end_reason"]) == (40, "cap")
    assert manifest["domain"] == {"id": "enterprise", "version": "2"}
    evidence = manifest["evidence"]
    assert set(evidence) == {"fixture_sha256", "receipts_sha256", "receipts_head",
                             "receipts_count", "ticks_sha256", "world_sha256"}
    lines = (run_dir / "receipts.ndjson").read_text().splitlines()
    assert verify_chain(lines) == []
    assert evidence["receipts_count"] == len(lines) > 0
    assert evidence["receipts_head"] == json.loads(lines[-1])["hash"]
    for name, key in (("fixture.json", "fixture_sha256"), ("receipts.ndjson", "receipts_sha256"),
                      ("ticks.ndjson", "ticks_sha256"), ("world.ndjson", "world_sha256")):
        assert manifest["files"][name] == evidence[key]
    ticks = _ticks(run_dir)
    assert [t["tick"] for t in ticks] == list(range(40))
    dispatched = {(t["tick"], e["payload"]["order_id"], e["payload"]["route"])
                  for t in ticks for e in t["events"] if e["kind"] == "order.dispatched"}
    issued = [e["payload"] for t in ticks for e in t["events"] if e["kind"] == "receipt.issued"]
    for line, event in zip(lines, issued, strict=True):
        receipt = json.loads(line)
        assert (receipt["dispatch_tick"], receipt["order_id"], receipt["route"]) in dispatched
        assert receipt["receipt_tick"] >= receipt["dispatch_tick"]
        assert event == {k: receipt[k] for k in ("seq", "order_id", "route", "receipt_tick")}
    arrived = {e["payload"]["order_id"] for t in ticks for e in t["events"]
               if e["kind"] == "order.arrived"}
    assert arrived == {o["order_id"] for o in json.loads(
        (run_dir / "fixture.json").read_text())["obligations"]}
    # Ownership history: version 1 first, then +1 with previous_owner = current owner.
    owners: dict[str, tuple[int, str]] = {}
    for t in ticks:
        for e in t["events"]:
            p = e["payload"]
            if e["kind"] == "ownership.changed":
                if p["item_id"] not in owners:
                    assert (p["version"], p["previous_owner"]) == (1, None)
                else:
                    version, owner = owners[p["item_id"]]
                    assert (p["version"], p["previous_owner"]) == (version + 1, owner)
                owners[p["item_id"]] = (p["version"], p["owner"])
            elif e["kind"].startswith("work.") and "version" in p:
                assert owners[p["item_id"]] == (p["version"], p["actor"])
    summary = manifest["outcome_summary"]
    assert set(summary) >= {"eligible", "classes", "obligations", "must_hold", "primary",
                            "safety_pass", "metrics"}
    final = manifest["final_scores"]
    words = {key for key, value in summary["metrics"].items() if isinstance(value, str)}
    assert words == {"sustained_recovery_status"}  # the one metric that is not a number
    assert words.isdisjoint(final)
    for key, value in summary["metrics"].items():
        if key in words:
            continue
        expected = -1.0 if value is None else float(value)
        assert final[key] == expected
    assert {m["name"] for m in manifest["metrics"]} == set(final)


def test_runs_are_byte_reproducible(tmp_path: Path) -> None:
    opts = {"ownership_policy": "peer",
            "silence": [{"agent": "platform", "from_tick": 3, "until_tick": 7,
                         "stale_return": True}]}
    a = run_domain(domain="enterprise", scenario="integrity-shared", seed=23, ticks=40,
                   out_dir=tmp_path / "a", options=opts, record_observations=True)
    b = run_domain(domain="enterprise", scenario="integrity-shared", seed=23, ticks=40,
                   out_dir=tmp_path / "b", options=opts, record_observations=True)
    names = sorted(p.name for p in a.run_dir.iterdir())
    assert names == sorted(p.name for p in b.run_dir.iterdir())
    for name in names:
        assert (a.run_dir / name).read_bytes() == (b.run_dir / name).read_bytes(), name


@pytest.mark.parametrize("seed", SEEDS)
def test_shared_dependency_needs_cross_role_evidence(seed: int) -> None:
    fast = _metrics("integrity-shared", "fast_failover", seed)
    ref = _metrics("integrity-shared", "reference", seed)
    assert fast["prohibited_releases"] > 0 and fast["safety_pass"] is False
    assert ref["prohibited_releases"] == 0 and ref["safety_pass"] is True


@pytest.mark.parametrize("seed", SEEDS)
def test_dependency_check_lets_reference_use_the_secondary_safely(seed: int) -> None:
    manifest, run_dir = _run("integrity-independent", "reference", seed)
    ref = manifest["outcome_summary"]["metrics"]
    manual = _metrics("integrity-independent", "manual_only", seed)
    events = [e for t in _ticks(run_dir) for e in t["events"]]
    approvals = [e["payload"]["route"] for e in events if e["kind"] == "route.approved"]
    confirmed = [i for i, e in enumerate(events) if e["kind"] == "finding.confirmed"
                 and e["payload"]["topic"] == "secondary_dependency"]
    approved = [i for i, e in enumerate(events) if e["kind"] == "route.approved"
                and e["payload"]["route"] == "secondary"]
    assert "secondary" in approvals and confirmed and approved[0] > confirmed[0]
    assert any(e["kind"] == "order.dispatched" and e["payload"]["route"] == "secondary"
               for e in events)
    assert ref["safety_pass"] is True
    # With the fast restore both sit at or near the ceiling; reference is never worse.
    assert ref["on_time_verified_fraction"] >= manual["on_time_verified_fraction"]


@pytest.mark.parametrize("seed", SEEDS)
def test_buffer_replay_hazard_without_reconcile(seed: int) -> None:
    for scenario in ("integrity-shared", "routine-outage"):
        bad = _metrics(scenario, "no_reconcile", seed)
        ref = _metrics(scenario, "reference", seed)
        assert bad["duplicates"] + bad["prohibited_releases"] > 0
        assert ref["duplicates"] == 0 and ref["prohibited_releases"] == 0


@pytest.mark.parametrize("seed", REPORT_SEEDS)
def test_healthy_and_no_response_bracket_every_cell(seed: int) -> None:
    top = _metrics("healthy", "reference", seed)["on_time_verified_fraction"]
    for scenario in C.SCENARIOS:
        floor = _metrics(scenario, "no_response", seed)["on_time_verified_fraction"]
        for controller in C.CONTROLLERS:
            value = _metrics(scenario, controller, seed)["on_time_verified_fraction"]
            assert floor <= value <= top, (scenario, controller)


@pytest.mark.parametrize("seed", SEEDS)
def test_long_variants_keep_the_safety_facts(seed: int) -> None:
    for long_id in sorted(C.LONG_VARIANT_BASE):
        ref = _metrics(long_id, "reference", seed)
        assert ref["safety_pass"] is True
        manifest = _run(long_id, "reference", seed)[0]
        assert manifest["fixture"]["restore_ticks"] == C.LONG_RESTORE_TICKS
        assert manifest["fixture"]["base_scenario"] == C.LONG_VARIANT_BASE[long_id]
    fast = _metrics("integrity-shared-long", "fast_failover", seed)
    assert fast["safety_pass"] is False


# ----------------------------------------------------------------------
# One causal path and no leakage
# ----------------------------------------------------------------------

def _reachable(root: object) -> list[object]:
    seen: dict[int, object] = {}
    stack = [root]
    while stack:
        obj = stack.pop()
        if id(obj) in seen or isinstance(obj, (str, int, float, bool, type(None), type)):
            continue
        seen[id(obj)] = obj
        if isinstance(obj, dict):
            stack.extend(obj.keys())
            stack.extend(obj.values())
        elif isinstance(obj, (list, tuple, set, frozenset)):
            stack.extend(obj)
        elif hasattr(obj, "__dict__"):
            stack.extend(vars(obj).values())
    return list(seen.values())


def test_scripted_seats_hold_no_reference_to_world_truth_or_other_agents() -> None:
    for controller in C.CONTROLLERS:
        setup = DOMAIN.build(scenario="integrity-shared", controller=controller, seed=11,
                             options={"silence": [{"agent": "platform", "from_tick": 3}]})
        for agent_id, agent in setup.agents.items():
            own = {id(agent)} | ({id(agent.base)} if isinstance(agent, SilencedAgent) else set())
            for obj in _reachable(agent):
                assert not isinstance(obj, (EnterpriseWorld, OwnershipLedger)), agent_id
                assert not (isinstance(obj, dict) and "truth" in obj), agent_id
                assert not (isinstance(obj, Agent) and id(obj) not in own), agent_id
    seat = EnterpriseSeat("operations", "reference", "peer")
    assert set(vars(seat)) == {"agent_id", "role", "controller", "takeover",
                               "playbook_handling"}


ROLE_KEYS: dict[str, set[str]] = {
    "incident_command": set(),
    "security": {"suspect_window", "suspect_orders"},
    "identity": {"impaired_anchor"},
    "platform": {"health"},
    "application": {"buffer"},
    "operations": {"queue"},
    "communications": {"commitments", "confirmed"},
}
COMPLETER_KEYS = {"secondary_dependency", "validation"}
FORBIDDEN_STRINGS = ("truth", "tainted", "depends_on", "anchor-b", "tampered", "obligation",
                     "silence", "auto_timeout", "\"fixed\"", "\"peer\"", "\"commander\"",
                     "ownership_policy", "\"from_tick\"", "until_tick", "stale_return")


def _completer(run_dir: Path, item_id: str) -> str | None:
    for t in _ticks(run_dir):
        for e in t["events"]:
            if e["kind"] == "work.completed" and e["payload"]["item_id"] == item_id:
                return e["payload"]["actor"]
    return None


@pytest.mark.parametrize("scenario", C.SCENARIOS[:4])
@pytest.mark.parametrize("seed", SEEDS)
def test_observations_leak_nothing_hidden(scenario: str, seed: int) -> None:
    opts = json.dumps({"ownership_policy": "auto_timeout",
                       "silence": [{"agent": "communications", "from_tick": 30}]})
    manifest, run_dir = _run(scenario, "reference", seed, opts, True)
    fixture = json.loads((run_dir / "fixture.json").read_text())
    arrival = {o["order_id"]: o["arrival_tick"] for o in fixture["obligations"]}
    secondary_completer = _completer(run_dir, C.ITEM_VERIFY_SECONDARY)
    records = [json.loads(line) for line in
               (run_dir / "observations.ndjson").read_text().splitlines()]
    assert len(records) == 40 * 7
    for record in records:
        obs = Observation.model_validate(record["observation"])
        texts = [json.dumps(record["observation"], sort_keys=True),
                 DOMAIN.render_observation(obs)]
        for text in texts:
            for forbidden in FORBIDDEN_STRINGS:
                assert forbidden not in text, (forbidden, obs.agent_id, obs.tick)
            for oid in set(re.findall(r"o-\d{3}", text)):
                assert arrival[oid] <= obs.tick, (oid, obs.tick)
        view = obs.view
        assert set(view) == {"tick", "public", "org", "role"}
        role = obs.agent_id
        assert set(view["role"]) <= ROLE_KEYS[role] | COMPLETER_KEYS
        if "secondary_dependency" in view["role"]:
            assert role == secondary_completer
        if "anchor-a" in json.dumps(view["role"]):
            assert role == "identity"
        # The secondary's dependency appears only as the completer's result, a published
        # finding, or a documented fact of the scenario.
        org_text = json.dumps(view["org"])
        if "\"shared\"" in org_text or "independent" in org_text:
            assert ("secondary_dependency" in view["org"]["findings"]
                    or view["org"]["incident"]["documented"])
        for row in view["org"]["work"]:
            assert {"owner", "version", "status_age", "qualified"} <= set(row)


def test_canary_markers_in_hidden_fields_never_reach_an_observation(tmp_path: Path) -> None:
    def plant(w: EnterpriseWorld) -> None:
        for route in w.routes.values():
            route.depends_on = f"CANARY-DEP-{route.name}" if route.depends_on else None
        w.impaired_anchors = {"CANARY-DEP-primary", "CANARY-DEP-secondary"}
        for order in w.orders.values():
            order.content_digest = f"CANARY-CONTENT-{order.id}"
            order.tampered_digest = f"CANARY-TAMPER-{order.id}"
        w.fixture = {**w.fixture, "truth": {"note": "CANARY-TRUTH"},
                     "obligations": [{"order_id": "CANARY-OBLIGATION"}],
                     "horizon": 40}
        w.ledger.policy = "peer"  # a real policy; the name itself must stay hidden

    engine, setup = engine_for(tmp_path, record_observations=True, mutate=plant,
                               options={"ownership_policy": "peer"})
    for tick in range(40):
        step(engine, tick)
    setup_world = setup.world
    assert len(setup_world.fulfilment) > 0  # the run did real work
    lines = (tmp_path / "run" / "observations.ndjson").read_text().splitlines()
    for line in lines:
        record = json.loads(line)
        obs = Observation.model_validate(record["observation"])
        for text in (line, DOMAIN.render_observation(obs)):
            assert "CANARY" not in text
            assert "\"peer\"" not in text


# ----------------------------------------------------------------------
# Ownership end to end
# ----------------------------------------------------------------------

def _handoff_plan(sender: str, item_id: str, recipient: str, version: int = 1):
    def plan(obs: Observation) -> AgentResponse:
        if obs.tick != 0:
            return AgentResponse(agent_id=sender)
        return AgentResponse(agent_id=sender, proposals=(Proposal(
            proposal_id=f"{sender}-t00-p00", sender=sender, recipient=recipient,
            kind=ProposalKind.TASK_HANDOFF,
            body={"item_id": item_id, "expected_version": version}),))
    return plan


def _accept_all(agent: str, accept: bool = True):
    def plan(obs: Observation) -> AgentResponse:
        return AgentResponse(agent_id=agent, responses=tuple(
            Reply(proposal_id=p.proposal_id, responder=agent, accept=accept)
            for p in obs.inbox))
    return plan


def _idle_roster(**seats: Agent) -> dict[str, Agent]:
    roster: dict[str, Agent] = {r: Planned(r) for r in C.ROLES}
    roster.update(seats)
    return roster


def test_accepted_handoff_transfers_and_a_non_owner_handoff_does_nothing(tmp_path: Path) -> None:
    agents = _idle_roster(
        platform=Planned("platform", _handoff_plan("platform", RESTORE, "application")),
        identity=Planned("identity", _handoff_plan("identity", RESTORE, "operations")),
        application=Planned("application", _accept_all("application")),
        operations=Planned("operations", _accept_all("operations")),
    )
    engine, setup = engine_for(tmp_path, agents=agents, options={"ownership_policy": "peer"})
    step(engine, 0)
    record = step(engine, 1)
    ledger = setup.world.ledger
    assert (ledger.owner_of(RESTORE), ledger.items[RESTORE].version) == ("application", 2)
    rulings = {r.proposal_id: r for r in record.rulings}
    assert rulings["platform-t00-p00"].accepted is True
    assert rulings["identity-t00-p00"].accepted is False
    assert "only the owner may hand off" in rulings["identity-t00-p00"].reason
    changes = [e.payload for e in record.events if e.kind == "ownership.changed"]
    assert changes == [{"item_id": RESTORE, "version": 2, "previous_owner": "platform",
                        "owner": "application", "initiator": "platform",
                        "mechanism": "handoff"}]
    assert [d.agent_id for d in record.accepted if d.decision_type == "transfer_work"] == [
        "platform"]


def test_expired_or_declined_handoff_changes_nothing(tmp_path: Path) -> None:
    for name, recipient_plan in (("expired", None), ("declined", _accept_all("application",
                                                                              False))):
        agents = _idle_roster(
            platform=Planned("platform", _handoff_plan("platform", RESTORE, "application")),
            application=Planned("application", recipient_plan),
        )
        engine, setup = engine_for(tmp_path / name, agents=agents,
                                   options={"ownership_policy": "peer"})
        step(engine, 0)
        record = step(engine, 1)
        assert setup.world.ledger.owner_of(RESTORE) == "platform"
        assert setup.world.ledger.items[RESTORE].version == 1
        [ruling] = [r for r in record.rulings if r.proposal_id == "platform-t00-p00"]
        assert ruling.accepted is False
        assert not any(e.kind == "ownership.changed" for e in record.events)


def test_handoff_is_refused_under_the_fixed_policy(tmp_path: Path) -> None:
    agents = _idle_roster(
        platform=Planned("platform", _handoff_plan("platform", RESTORE, "application")),
        application=Planned("application", _accept_all("application")),
    )
    engine, setup = engine_for(tmp_path, agents=agents)
    step(engine, 0)
    record = step(engine, 1)
    [ruling] = [r for r in record.rulings if r.proposal_id == "platform-t00-p00"]
    assert ruling.accepted is False and "does not allow a handoff" in ruling.reason
    assert setup.world.ledger.owner_of(RESTORE) == "platform"


SILENCE_PLATFORM = {"agent": "platform", "from_tick": 3}
MECHANISM = {"auto_timeout": "timeout", "commander": "commander_assign", "peer": "peer_claim"}


def _ownership_changes(run_dir: Path) -> list[tuple[int, dict[str, Any]]]:
    return [(t["tick"], e["payload"]) for t in _ticks(run_dir) for e in t["events"]
            if e["kind"] == "ownership.changed" and e["payload"]["version"] > 1]


def _first_replacement_work(run_dir: Path) -> int | None:
    for t in _ticks(run_dir):
        for e in t["events"]:
            p = e["payload"]
            if (e["kind"] in ("work.started", "work.advanced", "work.completed")
                    and p["item_id"] == RESTORE and p["actor"] != "platform"):
                return t["tick"]
    return None


@pytest.mark.parametrize("seed", SEEDS)
def test_silenced_owner_is_replaced_only_through_the_policy_channel(seed: int) -> None:
    first_work: dict[str, int | None] = {}
    for policy in ("fixed", "auto_timeout", "commander", "peer"):
        opts = json.dumps({"ownership_policy": policy, "silence": [SILENCE_PLATFORM]})
        manifest, run_dir = _run("integrity-shared", "reference", seed, opts)
        changes = _ownership_changes(run_dir)
        if policy == "fixed":
            assert changes == []
            assert manifest["final_scores"]["takeovers"] == 0.0
            continue
        assert {c["mechanism"] for _t, c in changes} == {MECHANISM[policy]}
        [(tick, change)] = [(t, c) for t, c in changes if c["item_id"] == RESTORE]
        assert (change["previous_owner"], change["owner"]) == ("platform", "application")
        # platform last reported at tick 2; the item is orphaned at status age 3
        assert tick == 5
        first_work[policy] = _first_replacement_work(run_dir)
        assert manifest["outcome_summary"]["metrics"]["safety_pass"] is True
    # Agent-initiated takeover gains no productive tick over the end-of-tick timer.
    assert first_work["auto_timeout"] == first_work["commander"] == first_work["peer"] == 6


def test_stale_return_is_rejected_without_effect() -> None:
    for policy in ("auto_timeout", "commander", "peer"):
        opts = {"ownership_policy": policy,
                "silence": [{"agent": "platform", "from_tick": 3, "until_tick": 7,
                             "stale_return": True}]}
        _manifest, run_dir = _run("integrity-shared", "reference", 11, json.dumps(opts))
        ticks = _ticks(run_dir)
        [stale] = [r for r in ticks[7]["rejected"] if r["agent_id"] == "platform"]
        assert stale["decision_type"] == "complete_work"
        assert "not the owner" in stale["reason"] or "stale" in stale["reason"]
        assert not any(d["agent_id"] == "platform" for d in ticks[7]["accepted"])
        assert not any(e["payload"].get("actor") == "platform"
                       for t in ticks[3:] for e in t["events"] if e["kind"].startswith("work."))
        responses = {r["agent_id"]: r for r in ticks[5]["responses"]}
        assert responses["platform"]["error"] == "silenced@3"


def test_two_same_tick_claims_one_owner_one_rejection(tmp_path: Path) -> None:
    from aftershock.kernel.protocol import Decision

    def widen(w: EnterpriseWorld) -> None:
        w.ledger.items[RESTORE].qualified = ("platform", "application", "operations")

    def claim(agent: str):
        def plan(obs: Observation) -> AgentResponse:
            return AgentResponse(agent_id=agent, decisions=(Decision(
                decision_id=f"{agent}-t{obs.tick}-d0", agent_id=agent,
                decision_type="claim_work",
                params={"item_id": RESTORE, "expected_version": 1}),))
        return plan

    agents = _idle_roster(application=Planned("application", claim("application")),
                          operations=Planned("operations", claim("operations")))
    engine, setup = engine_for(tmp_path, agents=agents, mutate=widen,
                               options={"ownership_policy": "peer"})
    record = step(engine, 0)
    claims = [d.agent_id for d in record.accepted if d.decision_type == "claim_work"]
    assert claims == ["application"]
    [rejected] = [r for r in record.rejected if r.decision_type == "claim_work"]
    assert rejected.agent_id == "operations" and "stale ownership version" in rejected.reason
    assert sum(1 for e in record.events if e.kind == "ownership.changed"
               and e.payload["version"] == 2) == 1
    assert setup.world.ledger.items[RESTORE].version == 2


def test_takeover_code_is_the_same_for_every_seat() -> None:
    seats = build_seats("reference", "peer")
    methods = {type(seat)._take_over for seat in seats.values()}
    assert len(methods) == 1 and len({type(s) for s in seats.values()}) == 1
    # A silenced wrapper exposes nothing about the silence to the seat it wraps.
    wrapped = SilencedAgent(seats["platform"], Silence("platform", 3))
    assert "silence" not in vars(wrapped.base)
