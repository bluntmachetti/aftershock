"""Society protocol v2: typed addressing, reply binding, sender feedback.

Each test drives a tiny three-agent society (alpha, beta, gamma) with agents
built from plain functions of the observation, and inspects both the recorded
TickRecords and the raw Observations the agents were actually handed.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from aftershock.kernel.agents import Agent
from aftershock.kernel.engine import Engine
from aftershock.kernel.negotiation import DefaultResolver
from aftershock.kernel.protocol import (
    AgentResponse,
    Decision,
    Observation,
    Proposal,
    ProposalKind,
    ProposalResponse,
    ProposalRuling,
    Rejection,
    TickRecord,
    WorldEvent,
)
from aftershock.kernel.recorder import Recorder, load_trace
from aftershock.kernel.registry import DecisionHandler, DecisionRegistry
from aftershock.kernel.roles import RoleSpec
from aftershock.kernel.routing import (
    CURRENT,
    LEGACY,
    ProtocolPolicy,
    Route,
    classify,
    policy_for,
)
from aftershock.kernel.versions import PROTOCOL_CURRENT, PROTOCOL_LEGACY
from aftershock.llm.digest import render_observation

IDS = ("alpha", "beta", "gamma")
Fn = Callable[[Observation], AgentResponse]


# ---------------------------------------------------------------------------
# Toy domain
# ---------------------------------------------------------------------------


class NoteParams(BaseModel):
    text: str = ""


class NoteHandler(DecisionHandler):
    decision_type = "note"
    Params = NoteParams

    def validate(self, world: Any, params: BaseModel) -> str | None:
        return None

    def apply(
        self, world: Any, params: BaseModel, tick: int, rng: random.Random
    ) -> list[WorldEvent]:
        world["notes"] += 1
        return [WorldEvent(event_id=f"note-{tick}", tick=tick, kind="noted")]


class TriSociety:
    def agent_ids(self) -> tuple[str, ...]:
        return IDS

    def role_of(self, agent_id: str) -> str:
        return "worker"

    def build_view(self, world: Any, agent_id: str, tick: int) -> dict[str, Any]:
        return {"tick": tick}

    def scheduled_events(self, world: Any, tick: int, rng: random.Random) -> list[WorldEvent]:
        return []

    def score(self, world: Any, tick: int) -> dict[str, float]:
        return {"notes": float(world["notes"])}

    def is_over(self, world: Any, tick: int) -> bool:
        return False

    def world_state(self, world: Any) -> dict[str, Any]:
        return {"notes": world["notes"]}


class FnAgent(Agent):
    """Agent whose response is a plain function of the observation; keeps every
    observation it was handed so tests can assert on what it actually saw."""

    def __init__(self, agent_id: str, fn: Fn | None = None) -> None:
        super().__init__(agent_id, "worker")
        self.fn = fn
        self.seen: list[Observation] = []

    async def act(self, observation: Observation) -> AgentResponse:
        self.seen.append(observation)
        if self.fn is None:
            return AgentResponse(agent_id=self.agent_id)
        return self.fn(observation)


def make_engine(
    tmp_path: Path,
    fns: dict[str, Fn],
    *,
    protocol: ProtocolPolicy = CURRENT,
    resolver: Any = None,
    max_ticks: int = 6,
    run_id: str = "run",
) -> tuple[Engine, dict[str, FnAgent], dict[str, Any]]:
    world: dict[str, Any] = {"notes": 0}
    agents = {aid: FnAgent(aid, fns.get(aid)) for aid in IDS}
    reg = DecisionRegistry()
    reg.register(NoteHandler())
    engine = Engine(
        world=world,
        society=TriSociety(),
        agents=dict(agents),
        registry=reg,
        roles={"worker": RoleSpec(name="worker", allowed_decisions=("note",))},
        resolver=resolver or DefaultResolver(),
        recorder=Recorder(tmp_path, run_id, {"seed": 1}),
        seed=1,
        max_ticks=max_ticks,
        agent_timeout_s=5.0,
        protocol=protocol,
    )
    return engine, agents, world


async def run_steps(engine: Engine, n: int) -> list[TickRecord]:
    return [await engine.step(t) for t in range(n)]


def handoff(pid: str = "p0", sender: str = "alpha", recipient: str | None = "beta",
            kind: ProposalKind = ProposalKind.TASK_HANDOFF) -> Proposal:
    return Proposal(proposal_id=pid, sender=sender, recipient=recipient, kind=kind,
                    body={"task": "help"})


def send_at(tick: int, *proposals: Proposal, agent: str = "alpha") -> Fn:
    def fn(obs: Observation) -> AgentResponse:
        if obs.tick == tick:
            return AgentResponse(agent_id=agent, proposals=proposals)
        return AgentResponse(agent_id=agent)

    return fn


def reply_at(tick: int, agent: str, *replies: tuple[str, bool]) -> Fn:
    def fn(obs: Observation) -> AgentResponse:
        if obs.tick == tick:
            return AgentResponse(
                agent_id=agent,
                responses=tuple(
                    ProposalResponse(proposal_id=pid, responder=agent, accept=acc, note="n")
                    for pid, acc in replies
                ),
            )
        return AgentResponse(agent_id=agent)

    return fn


def rulings_for(obs: Observation, pid: str) -> list[ProposalRuling]:
    return [r for r in obs.rulings if r.proposal_id == pid]


# ---------------------------------------------------------------------------
# routing.py
# ---------------------------------------------------------------------------


def test_policy_for_names_and_versions() -> None:
    assert policy_for("legacy") is LEGACY
    assert policy_for("current") is CURRENT
    assert policy_for(PROTOCOL_LEGACY) is LEGACY
    assert policy_for(PROTOCOL_CURRENT) is CURRENT
    assert LEGACY.version == PROTOCOL_LEGACY
    assert CURRENT.version == PROTOCOL_CURRENT
    with pytest.raises(ValueError):
        policy_for("v3")


def test_classify_current_table() -> None:
    ids = IDS
    rr = handoff(kind=ProposalKind.RESOURCE_REQUEST, recipient=None)
    assert classify(CURRENT, rr, ids) == (Route.ARBITRATED, None)
    route, reason = classify(CURRENT, handoff(kind=ProposalKind.RESOURCE_REQUEST), ids)
    assert route is None and reason is not None and "omit the recipient" in reason
    assert classify(CURRENT, handoff(kind=ProposalKind.INFO_SHARE, recipient=None), ids) == (
        Route.BROADCAST, None)
    assert classify(CURRENT, handoff(kind=ProposalKind.INFO_SHARE), ids) == (Route.DIRECT, None)
    for kind in (ProposalKind.ESCALATION, ProposalKind.TASK_HANDOFF):
        assert classify(CURRENT, handoff(kind=kind), ids) == (Route.BILATERAL, None)
        route, reason = classify(CURRENT, handoff(kind=kind, recipient=None), ids)
        assert route is None
        assert reason == f"{kind.value} requires a recipient; valid recipients: beta, gamma"


def test_classify_legacy_table() -> None:
    ids = IDS
    esc = handoff(kind=ProposalKind.ESCALATION, recipient=None)
    assert classify(LEGACY, esc, ids) == (Route.ARBITRATED, None)
    assert classify(LEGACY, handoff(recipient="zeta"), ids) == (Route.BILATERAL, None)
    assert classify(LEGACY, handoff(kind=ProposalKind.INFO_SHARE), ids) == (
        Route.BILATERAL, None)


# ---------------------------------------------------------------------------
# Sender feedback (defect 1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "accepted", "decided_by", "word"),
    [(True, True, "beta", "accepted"), (False, False, "beta", "declined"),
     (None, False, "kernel:timeout", "declined")],
)
async def test_sender_sees_exactly_one_outcome_at_t_plus_2(
    tmp_path: Path, reply: bool | None, accepted: bool, decided_by: str, word: str
) -> None:
    fns: dict[str, Fn] = {"alpha": send_at(0, handoff())}
    if reply is not None:
        fns["beta"] = reply_at(1, "beta", ("p0", reply))
    engine, agents, _ = make_engine(tmp_path, fns)
    records = await run_steps(engine, 4)

    ruled = [r for r in records[1].rulings if r.proposal_id == "p0"]
    assert len(ruled) == 1 and ruled[0].decided_by == decided_by

    alpha = agents["alpha"].seen
    assert rulings_for(alpha[0], "p0") == []
    assert rulings_for(alpha[1], "p0") == []
    got = rulings_for(alpha[2], "p0")
    assert len(got) == 1
    assert got[0].accepted is accepted and got[0].decided_by == decided_by
    assert rulings_for(alpha[3], "p0") == []

    text = render_observation(alpha[2])
    rulings_section = text.split("RULINGS", 1)[1].split("RECENTLY REJECTED", 1)[0]
    assert f"[p0] {word}" in rulings_section


@pytest.mark.asyncio
async def test_legacy_sender_never_sees_bilateral_outcome(tmp_path: Path) -> None:
    """LEGACY reproduces the old defect on purpose."""
    fns = {"alpha": send_at(0, handoff()), "beta": reply_at(1, "beta", ("p0", True))}
    engine, agents, _ = make_engine(tmp_path, fns, protocol=LEGACY)
    await run_steps(engine, 4)
    assert all(rulings_for(o, "p0") == [] for o in agents["alpha"].seen)


# ---------------------------------------------------------------------------
# Reply binding (defect 2)
# ---------------------------------------------------------------------------


def _rejections(obs: Observation, pid: str) -> list[Rejection]:
    return [r for r in obs.rejections if r.decision_id == pid]


@pytest.mark.asyncio
async def test_third_agent_reply_rejected_and_proposal_times_out(tmp_path: Path) -> None:
    fns = {"alpha": send_at(0, handoff()), "gamma": reply_at(1, "gamma", ("p0", True))}
    engine, agents, _ = make_engine(tmp_path, fns)
    records = await run_steps(engine, 3)

    ruling = next(r for r in records[1].rulings if r.proposal_id == "p0")
    assert ruling.decided_by == "kernel:timeout" and ruling.accepted is False
    reason = "you are not the recipient of 'p0' (addressed to beta)"
    expected = Rejection(decision_id="p0", agent_id="gamma",
                         decision_type="proposal_response", reason=reason)
    assert expected in records[1].rejected
    assert _rejections(agents["gamma"].seen[2], "p0") == [expected]
    assert _rejections(agents["beta"].seen[2], "p0") == []


@pytest.mark.asyncio
async def test_legacy_third_agent_reply_still_wins(tmp_path: Path) -> None:
    fns = {"alpha": send_at(0, handoff()), "gamma": reply_at(1, "gamma", ("p0", True))}
    engine, _agents, _ = make_engine(tmp_path, fns, protocol=LEGACY)
    records = await run_steps(engine, 2)
    ruling = next(r for r in records[1].rulings if r.proposal_id == "p0")
    assert ruling.decided_by == "gamma"


@pytest.mark.asyncio
async def test_duplicate_reply_first_wins(tmp_path: Path) -> None:
    fns = {"alpha": send_at(0, handoff()),
           "beta": reply_at(1, "beta", ("p0", True), ("p0", False))}
    engine, agents, _ = make_engine(tmp_path, fns)
    records = await run_steps(engine, 3)
    ruling = next(r for r in records[1].rulings if r.proposal_id == "p0")
    assert ruling.accepted is True
    rej = _rejections(agents["beta"].seen[2], "p0")
    assert [r.reason for r in rej] == ["duplicate response to 'p0'"]
    assert rulings_for(agents["alpha"].seen[2], "p0")[0].accepted is True


@pytest.mark.asyncio
async def test_unrelated_reply_rejected(tmp_path: Path) -> None:
    fns = {"beta": reply_at(0, "beta", ("nope", True))}
    engine, agents, _ = make_engine(tmp_path, fns)
    records = await run_steps(engine, 2)
    assert [r.reason for r in records[0].rejected] == [
        "no proposal 'nope' is awaiting a response"]
    assert [r.reason for r in _rejections(agents["beta"].seen[1], "nope")] == [
        "no proposal 'nope' is awaiting a response"]
    assert records[0].rulings == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(("first", "word"), [(None, "expired"), (True, "answered")])
async def test_late_reply_rejected(tmp_path: Path, first: bool | None, word: str) -> None:
    def beta(obs: Observation) -> AgentResponse:
        replies: list[ProposalResponse] = []
        if obs.tick == 1 and first is not None:
            replies.append(ProposalResponse(proposal_id="p0", responder="beta", accept=first))
        if obs.tick == 2:
            replies.append(ProposalResponse(proposal_id="p0", responder="beta", accept=True))
        return AgentResponse(agent_id="beta", responses=tuple(replies))

    engine, agents, _ = make_engine(tmp_path, {"alpha": send_at(0, handoff()), "beta": beta})
    records = await run_steps(engine, 4)
    assert [r.reason for r in records[2].rejected] == [
        f"proposal 'p0' was already resolved at tick 1 ({word})"]
    # The late reply has no effect on the proposal: one ruling, recorded at tick 1.
    assert [r.proposal_id for r in records[2].rulings] == []
    alpha_outcomes = [r for o in agents["alpha"].seen for r in rulings_for(o, "p0")]
    assert len(alpha_outcomes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("recipient", [None, "beta"])
async def test_reply_to_info_share_rejected(tmp_path: Path, recipient: str | None) -> None:
    share = handoff("s0", kind=ProposalKind.INFO_SHARE, recipient=recipient)
    fns = {"alpha": send_at(0, share), "beta": reply_at(1, "beta", ("s0", True))}
    engine, agents, _ = make_engine(tmp_path, fns)
    records = await run_steps(engine, 3)
    assert [r.reason for r in records[1].rejected] == ["proposal 's0' does not take a response"]
    assert [r.reason for r in _rejections(agents["beta"].seen[2], "s0")] == [
        "proposal 's0' does not take a response"]
    # The auto-accepted ruling is the only outcome alpha ever sees.
    outcomes = [r for o in agents["alpha"].seen for r in rulings_for(o, "s0")]
    expected_by = "kernel:broadcast" if recipient is None else "kernel:direct"
    assert [(r.accepted, r.decided_by) for r in outcomes] == [(True, expected_by)]


# ---------------------------------------------------------------------------
# Typed addressing (defects 3, 4)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("proposal", "fragment"),
    [
        (handoff(kind=ProposalKind.ESCALATION, recipient=None),
         "escalation requires a recipient; valid recipients: beta, gamma"),
        (handoff(recipient=None),
         "task_handoff requires a recipient; valid recipients: beta, gamma"),
        (handoff(recipient="zeta"), "unknown recipient 'zeta'; valid recipients: beta, gamma"),
        (handoff(recipient="alpha"),
         "cannot address a proposal to yourself; valid recipients: beta, gamma"),
        (handoff(kind=ProposalKind.RESOURCE_REQUEST),
         "resource_request is arbitrated; omit the recipient"),
    ],
)
async def test_addressing_rejections_reach_sender(
    tmp_path: Path, proposal: Proposal, fragment: str
) -> None:
    engine, agents, _ = make_engine(tmp_path, {"alpha": send_at(0, proposal)})
    records = await run_steps(engine, 3)
    ruling = next(r for r in records[0].rulings if r.proposal_id == "p0")
    assert ruling.accepted is False
    assert ruling.decided_by == "kernel:addressing"
    assert ruling.reason == fragment
    assert rulings_for(agents["alpha"].seen[1], "p0") == [ruling]
    assert rulings_for(agents["alpha"].seen[2], "p0") == []
    # Nothing was delivered anywhere.
    assert all(o.inbox == () for a in agents.values() for o in a.seen)


@pytest.mark.asyncio
async def test_legacy_unaddressed_escalation_goes_to_arbiter(tmp_path: Path) -> None:
    esc = handoff(kind=ProposalKind.ESCALATION, recipient=None)
    engine, _agents, _ = make_engine(tmp_path, {"alpha": send_at(0, esc)}, protocol=LEGACY)
    records = await run_steps(engine, 1)
    ruling = next(r for r in records[0].rulings if r.proposal_id == "p0")
    assert (ruling.decided_by, ruling.reason) == ("kernel:default", "no arbiter configured")


@pytest.mark.asyncio
async def test_legacy_unknown_recipient_dropped_silently(tmp_path: Path) -> None:
    engine, _agents, _ = make_engine(
        tmp_path, {"alpha": send_at(0, handoff(recipient="zeta"))}, protocol=LEGACY)
    records = await run_steps(engine, 3)
    assert all(r.rulings == () for r in records)


@pytest.mark.asyncio
async def test_duplicate_proposal_id_rejected(tmp_path: Path) -> None:
    fns = {"alpha": send_at(0, handoff("p0"), handoff("p0", recipient="gamma"))}
    engine, agents, _ = make_engine(tmp_path, fns)
    records = await run_steps(engine, 3)
    dup = [r for r in records[0].rulings if r.decided_by == "kernel:addressing"]
    assert [r.reason for r in dup] == ["duplicate proposal_id 'p0'"]
    assert [p.proposal_id for p in agents["beta"].seen[1].inbox] == ["p0"]
    assert agents["gamma"].seen[1].inbox == ()


@pytest.mark.asyncio
async def test_duplicate_of_pending_bilateral_rejected(tmp_path: Path) -> None:
    from aftershock.kernel.routing import ProtocolPolicy as P

    ttl2 = P(PROTOCOL_CURRENT, True, True, True, bilateral_ttl_ticks=2)

    def alpha(obs: Observation) -> AgentResponse:
        if obs.tick in (0, 1):
            return AgentResponse(agent_id="alpha", proposals=(handoff("p0"),))
        return AgentResponse(agent_id="alpha")

    engine, _agents, _ = make_engine(tmp_path, {"alpha": alpha}, protocol=ttl2)
    records = await run_steps(engine, 2)
    dup = [r for r in records[1].rulings if r.decided_by == "kernel:addressing"]
    assert [r.reason for r in dup] == ["duplicate proposal_id 'p0' (already used at tick 0)"]


@pytest.mark.asyncio
async def test_direct_info_share_reaches_only_recipient(tmp_path: Path) -> None:
    share = handoff("s0", kind=ProposalKind.INFO_SHARE, recipient="beta")
    engine, agents, _ = make_engine(tmp_path, {"alpha": send_at(0, share)})
    records = await run_steps(engine, 3)
    ruling = next(r for r in records[0].rulings if r.proposal_id == "s0")
    assert (ruling.accepted, ruling.decided_by) == (True, "kernel:direct")
    assert [p.proposal_id for p in agents["beta"].seen[1].inbox] == ["s0"]
    assert agents["gamma"].seen[1].inbox == ()
    assert agents["alpha"].seen[1].inbox == ()
    assert agents["beta"].seen[2].inbox == ()  # no reply expected, no re-delivery
    assert rulings_for(agents["alpha"].seen[1], "s0") == [ruling]
    # no timeout is ever recorded for a direct share
    assert not any(r.decided_by == "kernel:timeout" for rec in records for r in rec.rulings)


# ---------------------------------------------------------------------------
# Lifetime (ttl)
# ---------------------------------------------------------------------------

TTL2 = ProtocolPolicy(PROTOCOL_CURRENT, True, True, True, bilateral_ttl_ticks=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer_tick", [1, 2])
async def test_ttl2_answer_window(tmp_path: Path, answer_tick: int) -> None:
    fns = {"alpha": send_at(0, handoff()), "beta": reply_at(answer_tick, "beta", ("p0", True))}
    engine, agents, _ = make_engine(tmp_path, fns, protocol=TTL2)
    records = await run_steps(engine, 5)
    ruled_at = [r.tick for r in records for x in r.rulings if x.proposal_id == "p0"]
    assert ruled_at == [answer_tick]
    seen_at = [o.tick for o in agents["alpha"].seen if rulings_for(o, "p0")]
    assert seen_at == [answer_tick + 1]
    inbox_ticks = [o.tick for o in agents["beta"].seen if o.inbox]
    assert inbox_ticks == list(range(1, answer_tick + 1))


@pytest.mark.asyncio
async def test_ttl2_timeout_only_after_second_opportunity(tmp_path: Path) -> None:
    engine, agents, _ = make_engine(tmp_path, {"alpha": send_at(0, handoff())}, protocol=TTL2)
    records = await run_steps(engine, 5)
    ruled = [(r.tick, x.decided_by) for r in records for x in r.rulings if x.proposal_id == "p0"]
    assert ruled == [(2, "kernel:timeout")]
    assert [o.tick for o in agents["beta"].seen if o.inbox] == [1, 2]
    assert [o.tick for o in agents["alpha"].seen if rulings_for(o, "p0")] == [3]


# ---------------------------------------------------------------------------
# Identity rulings (defect 5) and resolver guarantees
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_identity_ruling_delivered_to_submitter(tmp_path: Path) -> None:
    spoof = handoff("x0", sender="alpha", recipient="gamma")
    engine, agents, _ = make_engine(tmp_path, {"beta": send_at(0, spoof, agent="beta")})
    records = await run_steps(engine, 2)
    ruling = next(r for r in records[0].rulings if r.proposal_id == "x0")
    assert ruling.decided_by == "kernel:identity"
    assert rulings_for(agents["beta"].seen[1], "x0") == [ruling]
    assert rulings_for(agents["alpha"].seen[1], "x0") == []


class SilentResolver:
    name = "silent"

    def resolve(self, world, tick, arbiter, answered, expired, rng):  # noqa: ANN001
        return [], []


class DoubleResolver:
    name = "double"

    def resolve(self, world, tick, arbiter, answered, expired, rng):  # noqa: ANN001
        out: list[ProposalRuling] = []
        for p in arbiter:
            out.append(ProposalRuling(proposal_id=p.proposal_id, accepted=True, decided_by="x"))
            out.append(ProposalRuling(proposal_id=p.proposal_id, accepted=False, decided_by="y"))
        return out, []


@pytest.mark.asyncio
async def test_unresolved_proposal_gets_synthesized_ruling(tmp_path: Path) -> None:
    req = handoff(kind=ProposalKind.RESOURCE_REQUEST, recipient=None)
    engine, agents, _ = make_engine(tmp_path, {"alpha": send_at(0, req)},
                                    resolver=SilentResolver())
    records = await run_steps(engine, 2)
    ruling = next(r for r in records[0].rulings if r.proposal_id == "p0")
    assert (ruling.accepted, ruling.decided_by, ruling.reason) == (
        False, "kernel:unresolved", "resolver returned no ruling")
    assert rulings_for(agents["alpha"].seen[1], "p0") == [ruling]


@pytest.mark.asyncio
async def test_multiple_rulings_keep_first_and_flag_anomaly(tmp_path: Path) -> None:
    req = handoff(kind=ProposalKind.RESOURCE_REQUEST, recipient=None)
    engine, agents, _ = make_engine(tmp_path, {"alpha": send_at(0, req)},
                                    resolver=DoubleResolver())
    records = await run_steps(engine, 2)
    engine._recorder.close()
    assert [r.decided_by for r in records[0].rulings if r.proposal_id == "p0"] == ["x"]
    assert [r.decided_by for r in rulings_for(agents["alpha"].seen[1], "p0")] == ["x"]
    trace = load_trace(engine._recorder.run_dir)
    assert trace is not None
    anomalies = [e for e in trace if e["type"] == "kernel.anomaly"]
    assert len(anomalies) == 1 and "p0" in anomalies[0]["detail"]


# ---------------------------------------------------------------------------
# Acknowledgement confers no authority
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_accepted_and_timed_out_handoff_leave_identical_world(tmp_path: Path) -> None:
    worlds: list[bytes] = []
    for tag, beta in (("acc", reply_at(1, "beta", ("p0", True))), ("tmo", None)):
        fns: dict[str, Fn] = {"alpha": send_at(0, handoff())}
        if beta is not None:
            fns["beta"] = beta
        engine, _agents, _ = make_engine(tmp_path, fns, max_ticks=4, run_id=tag)
        await engine.run()
        worlds.append((tmp_path / tag / "world.ndjson").read_bytes())
    assert worlds[0] == worlds[1]


# ---------------------------------------------------------------------------
# Adapter rejections hook
# ---------------------------------------------------------------------------


class AdapterAgent(FnAgent):
    def __init__(self, agent_id: str) -> None:
        super().__init__(agent_id)
        self._pending: list[Rejection] = []

    async def act(self, observation: Observation) -> AgentResponse:
        self.seen.append(observation)
        if observation.tick == 0:
            self._pending = [
                Rejection(decision_id="alpha-t0-p0", agent_id="alpha",
                          decision_type="proposal", reason="unknown proposal kind 'gossip'"),
                Rejection(decision_id="spoof", agent_id="beta",
                          decision_type="proposal", reason="claims another agent"),
            ]
        return AgentResponse(agent_id=self.agent_id)

    def pop_adapter_rejections(self) -> list[Rejection]:
        out, self._pending = self._pending, []
        return out


class RaisingHookAgent(FnAgent):
    def pop_adapter_rejections(self) -> list[Rejection]:
        raise RuntimeError("hook broke")

    def input_record(self) -> dict[str, Any] | None:
        raise RuntimeError("record broke")


@pytest.mark.asyncio
async def test_adapter_rejection_recorded_and_fed_back(tmp_path: Path) -> None:
    engine, _agents, world = make_engine(tmp_path, {})
    adapter = AdapterAgent("alpha")
    engine._agents["alpha"] = adapter
    records = await run_steps(engine, 2)
    engine._recorder.close()

    rej = [r for r in records[0].rejected if r.agent_id == "alpha"]
    assert [r.reason for r in rej] == ["unknown proposal kind 'gossip'", "claims another agent"]
    assert all(r.agent_id == "alpha" for r in records[0].rejected)
    assert [r.decision_id for r in adapter.seen[1].rejections] == ["spoof", "alpha-t0-p0"] or [
        r.decision_id for r in adapter.seen[1].rejections] == ["alpha-t0-p0", "spoof"]
    assert world["notes"] == 0
    trace = load_trace(engine._recorder.run_dir) or []
    stages = [e for e in trace if e["type"] == "decision.rejected" and e["stage"] == "adapter"]
    assert len(stages) == 2


@pytest.mark.asyncio
async def test_raising_hooks_do_not_kill_tick(tmp_path: Path) -> None:
    engine, _agents, _ = make_engine(tmp_path, {})
    engine._agents["alpha"] = RaisingHookAgent("alpha")
    records = await run_steps(engine, 2)
    engine._recorder.close()
    assert records[0].rejected == ()
    trace = load_trace(engine._recorder.run_dir) or []
    anomalies = [e for e in trace if e["type"] == "kernel.anomaly"]
    assert len(anomalies) == 4  # 2 hooks x 2 ticks
    assert {e["where"] for e in anomalies} == {
        "agent.pop_adapter_rejections", "agent.input_record"}


# ---------------------------------------------------------------------------
# Town: LEGACY byte identity, CURRENT world identity
# ---------------------------------------------------------------------------

DEMO = Path(__file__).resolve().parent.parent / "demo_runs" / "seed42-scripted"


def _town_run(out: Path, seed: int, ticks: int, protocol: ProtocolPolicy, run_id: str) -> Path:
    from aftershock.town.arms import build_arm

    setup = build_arm("scripted", seed, None)
    recorder = Recorder(out, run_id, {"run_id": run_id, "seed": seed, "ticks": ticks,
                                      "arm": "scripted"})
    engine = Engine(
        world=setup.world, society=setup.society, agents=setup.agents,
        registry=setup.registry, roles=setup.roles, resolver=setup.resolver,
        recorder=recorder, seed=seed, max_ticks=ticks,
        agent_timeout_s=setup.default_timeout_s, protocol=protocol,
    )
    asyncio.run(engine.run())
    return out / run_id


def test_legacy_reproduces_demo_run_bytes(tmp_path: Path) -> None:
    rd = _town_run(tmp_path, 42, 10, LEGACY, "legacy")
    assert (rd / "ticks.ndjson").read_bytes() == (DEMO / "ticks.ndjson").read_bytes()
    assert (rd / "world.ndjson").read_bytes() == (DEMO / "world.ndjson").read_bytes()


def test_current_keeps_demo_world_bytes(tmp_path: Path) -> None:
    """Under CURRENT only the observation digests and the ruling list may move:
    commander's answered escalations now reach their senders (observation digests
    of tick t+2 change) — the world itself must not."""
    rd = _town_run(tmp_path, 42, 10, CURRENT, "current")
    assert (rd / "world.ndjson").read_bytes() == (DEMO / "world.ndjson").read_bytes()
    import json

    new = [json.loads(x) for x in (rd / "ticks.ndjson").read_text().splitlines()]
    old = [json.loads(x) for x in (DEMO / "ticks.ndjson").read_text().splitlines()]
    assert len(new) == len(old)
    for a, b in zip(new, old, strict=True):
        for key in ("accepted", "rejected", "events", "scores", "world_digest", "responses"):
            assert a[key] == b[key], key


@pytest.mark.parametrize("seed", [11, 23, 37, 42, 57, 73])
def test_scripted_world_identical_under_both_protocols(tmp_path: Path, seed: int) -> None:
    a = _town_run(tmp_path, seed, 60, LEGACY, f"l{seed}")
    b = _town_run(tmp_path, seed, 60, CURRENT, f"c{seed}")
    assert (a / "world.ndjson").read_bytes() == (b / "world.ndjson").read_bytes()


# ---------------------------------------------------------------------------
# Validate at apply: two individually valid decisions cannot both take effect
# ---------------------------------------------------------------------------


class TakeSlotHandler(DecisionHandler):
    """A one-slot pool. ``apply`` keeps a silent guard as a second line of defence."""

    decision_type = "note"  # reuse the worker envelope
    Params = NoteParams

    def validate(self, world: Any, params: BaseModel) -> str | None:
        if world["slot"] is not None:
            return f"slot already taken by {world['slot']}"
        return None

    def apply(
        self, world: Any, params: BaseModel, tick: int, rng: random.Random
    ) -> list[WorldEvent]:
        raise AssertionError("apply_as is used")  # pragma: no cover

    def apply_as(
        self, world: Any, params: BaseModel, tick: int, rng: random.Random, actor: str
    ) -> list[WorldEvent]:
        if world["slot"] is not None:
            return []  # silent guard (what the LEGACY order relies on)
        world["slot"] = actor
        return [WorldEvent(event_id=f"slot-{tick}", tick=tick, kind="slot_taken",
                           payload={"by": actor})]


class SlotSociety(TriSociety):
    def world_state(self, world: Any) -> dict[str, Any]:
        return {"slot": world["slot"]}

    def score(self, world: Any, tick: int) -> dict[str, float]:
        return {}


def _take(agent: str) -> Fn:
    def fn(obs: Observation) -> AgentResponse:
        if obs.tick == 0:
            return AgentResponse(agent_id=agent, decisions=(Decision(
                decision_id=f"{agent}-take", agent_id=agent, decision_type="note"),))
        return AgentResponse(agent_id=agent)

    return fn


def _slot_engine(tmp_path: Path, protocol: ProtocolPolicy, run_id: str
                 ) -> tuple[Engine, dict[str, FnAgent], dict[str, Any]]:
    world: dict[str, Any] = {"slot": None}
    agents = {aid: FnAgent(aid, _take(aid) if aid in ("beta", "gamma") else None)
              for aid in IDS}
    reg = DecisionRegistry()
    reg.register(TakeSlotHandler())
    engine = Engine(
        world=world, society=SlotSociety(), agents=dict(agents), registry=reg,
        roles={"worker": RoleSpec(name="worker", allowed_decisions=("note",))},
        resolver=DefaultResolver(), recorder=Recorder(tmp_path, run_id, {}), seed=1,
        max_ticks=3, protocol=protocol,
    )
    return engine, agents, world


@pytest.mark.asyncio
async def test_validate_at_apply_rejects_conflicting_second_claim(tmp_path: Path) -> None:
    engine, agents, world = _slot_engine(tmp_path, CURRENT, "cur")
    records = await run_steps(engine, 2)
    engine._recorder.close()
    assert world["slot"] == "beta"  # deterministic winner: sorted agent id
    assert [d.decision_id for d in records[0].accepted] == ["beta-take"]
    expected = Rejection(decision_id="gamma-take", agent_id="gamma", decision_type="note",
                         reason="slot already taken by beta")
    assert list(records[0].rejected) == [expected]
    assert list(agents["gamma"].seen[1].rejections) == [expected]
    trace = load_trace(tmp_path / "cur") or []
    rej = [e for e in trace if e["type"] == "decision.rejected"]
    assert [(e["decision_id"], e["stage"]) for e in rej] == [("gamma-take", "apply")]


@pytest.mark.asyncio
async def test_legacy_accepts_both_claims_second_is_silent_noop(tmp_path: Path) -> None:
    engine, agents, world = _slot_engine(tmp_path, LEGACY, "leg")
    records = await run_steps(engine, 2)
    assert world["slot"] == "beta"
    assert [d.decision_id for d in records[0].accepted] == ["beta-take", "gamma-take"]
    assert records[0].rejected == ()
    assert [e.kind for e in records[0].events] == ["slot_taken"]
    assert agents["gamma"].seen[1].rejections == ()


# ---------------------------------------------------------------------------
# A proposal id names one proposal for the whole run
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_closed_id_cannot_rebind_late_reply(tmp_path: Path) -> None:
    """An expired handoff's id is reused; a delayed reply to the ORIGINAL must not
    be counted as an answer to the new proposal."""

    def alpha(obs: Observation) -> AgentResponse:
        proposals = (handoff("p0"),) if obs.tick in (0, 2) else ()
        return AgentResponse(agent_id="alpha", proposals=proposals)

    engine, agents, _ = make_engine(
        tmp_path, {"alpha": alpha, "beta": reply_at(3, "beta", ("p0", True))}
    )
    records = await run_steps(engine, 5)

    assert not any(
        ruling.accepted
        for record in records
        for ruling in record.rulings
        if ruling.proposal_id == "p0"
    )
    # The reuse itself is refused, with a reason, and the sender is told.
    reuse = [r for r in records[2].rulings if r.proposal_id == "p0"]
    assert [(r.accepted, r.decided_by) for r in reuse] == [(False, "kernel:addressing")]
    assert "already used at tick 0" in reuse[0].reason
    assert rulings_for(agents["alpha"].seen[3], "p0") == reuse
    # Nothing was delivered for the refused reuse, so beta's late reply is just late.
    assert not agents["beta"].seen[3].inbox
    late = _rejections(agents["beta"].seen[4], "p0")
    assert len(late) == 1 and "already resolved at tick 1 (expired)" in late[0].reason


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["arbitrated", "broadcast"])
async def test_proposal_id_reuse_rejected_for_every_route(tmp_path: Path, kind: str) -> None:
    from aftershock.kernel.protocol import ProposalKind

    def make(pid: str) -> Proposal:
        if kind == "arbitrated":
            return Proposal(
                proposal_id=pid, sender="alpha", recipient=None,
                kind=ProposalKind.RESOURCE_REQUEST, body={},
            )
        return Proposal(
            proposal_id=pid, sender="alpha", recipient=None,
            kind=ProposalKind.INFO_SHARE, body={},
        )

    def alpha(obs: Observation) -> AgentResponse:
        proposals = (make("p0"),) if obs.tick in (0, 2) else ()
        return AgentResponse(agent_id="alpha", proposals=proposals)

    engine, _, _ = make_engine(tmp_path, {"alpha": alpha})
    records = await run_steps(engine, 4)
    reuse = [r for r in records[2].rulings if r.proposal_id == "p0"]
    assert [(r.accepted, r.decided_by) for r in reuse] == [(False, "kernel:addressing")]
    assert "already used at tick 0" in reuse[0].reason


@pytest.mark.asyncio
async def test_legacy_allows_proposal_id_reuse(tmp_path: Path) -> None:
    """Published behaviour, kept reproducible: ids were never checked across ticks."""

    def alpha(obs: Observation) -> AgentResponse:
        proposals = (handoff("p0"),) if obs.tick in (0, 2) else ()
        return AgentResponse(agent_id="alpha", proposals=proposals)

    engine, _, _ = make_engine(
        tmp_path, {"alpha": alpha, "beta": reply_at(3, "beta", ("p0", True))}, protocol=LEGACY
    )
    records = await run_steps(engine, 5)
    assert [r.accepted for r in records[3].rulings if r.proposal_id == "p0"] == [True]
