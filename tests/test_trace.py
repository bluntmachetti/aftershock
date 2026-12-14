"""Lifecycle trace (trace.ndjson) and optional observation records."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from aftershock.kernel.agents import Agent
from aftershock.kernel.engine import Engine
from aftershock.kernel.negotiation import DefaultResolver
from aftershock.kernel.protocol import AgentResponse, Decision, Observation
from aftershock.kernel.recorder import Recorder, load_observations, load_trace
from aftershock.kernel.registry import DecisionRegistry
from aftershock.kernel.roles import RoleSpec
from test_protocol_v2 import (
    IDS,
    FnAgent,
    NoteHandler,
    TriSociety,
    handoff,
    make_engine,
    reply_at,
    send_at,
)


def _run(tmp_path: Path, run_id: str) -> list[dict[str, Any]]:
    fns = {"alpha": send_at(0, handoff()), "beta": reply_at(1, "beta", ("p0", True))}
    engine, _agents, _ = make_engine(tmp_path, fns, max_ticks=4, run_id=run_id)
    asyncio.run(engine.run())
    trace = load_trace(tmp_path / run_id)
    assert trace is not None
    return trace


def test_handoff_lifecycle_in_order_with_causes(tmp_path: Path) -> None:
    trace = _run(tmp_path, "a")
    ids = [e["id"] for e in trace]
    assert len(ids) == len(set(ids))
    assert ids == sorted(ids)
    assert [(e["tick"], e["seq"]) for e in trace] == sorted((e["tick"], e["seq"]) for e in trace)
    position = {e["id"]: i for i, e in enumerate(trace)}
    for i, e in enumerate(trace):
        for c in e["cause"]:
            assert c in position and position[c] < i, (e, c)

    def first(type_: str, **match: Any) -> dict[str, Any]:
        return next(e for e in trace if e["type"] == type_
                    and all(e.get(k) == v for k, v in match.items()))

    sub = first("proposal.submitted", proposal_id="p0")
    assert (sub["sender"], sub["recipient"], sub["kind"], sub["route"]) == (
        "alpha", "beta", "task_handoff", "bilateral")
    dlv = first("proposal.delivered", proposal_id="p0")
    assert (dlv["to"], dlv["mode"], dlv["tick"]) == ("beta", "bilateral", 1)
    assert dlv["cause"] == [sub["id"]]
    rep = first("reply.submitted", proposal_id="p0")
    assert (rep["responder"], rep["accept"]) == ("beta", True)
    res = first("proposal.resolved", proposal_id="p0")
    assert res["accepted"] is True and res["decided_by"] == "beta"
    assert set(res["cause"]) == {sub["id"], rep["id"]}
    fb = first("feedback.delivered", ref="p0")
    assert (fb["kind"], fb["to"], fb["tick"], fb["cause"]) == ("ruling", "alpha", 2, [res["id"]])
    order = [position[x["id"]] for x in (sub, dlv, rep, res, fb)]
    assert order == sorted(order)


def test_trace_is_byte_identical_across_runs(tmp_path: Path) -> None:
    _run(tmp_path, "a")
    _run(tmp_path, "b")
    assert (tmp_path / "a" / "trace.ndjson").read_bytes() == (
        tmp_path / "b" / "trace.ndjson").read_bytes()


class _Hang(Agent):
    async def act(self, observation: Observation) -> AgentResponse:
        await asyncio.sleep(9999)
        return AgentResponse(agent_id=self.agent_id)  # pragma: no cover


class _Boom(Agent):
    async def act(self, observation: Observation) -> AgentResponse:
        raise RuntimeError("boom")


def test_agent_response_status_classes(tmp_path: Path) -> None:
    world: dict[str, Any] = {"notes": 0}
    reg = DecisionRegistry()
    reg.register(NoteHandler())

    class Soc(TriSociety):
        def agent_ids(self) -> tuple[str, ...]:
            return ("a_ok", "b_silent", "c_timeout", "d_exc", "e_agent")

    def ok(obs: Observation) -> AgentResponse:
        return AgentResponse(agent_id="a_ok", decisions=(Decision(
            decision_id="d", agent_id="a_ok", decision_type="note"),))

    agents: dict[str, Agent] = {
        "a_ok": FnAgent("a_ok", ok),
        "b_silent": FnAgent("b_silent"),
        "c_timeout": _Hang("c_timeout", "worker"),
        "d_exc": _Boom("d_exc", "worker"),
        "e_agent": FnAgent("e_agent", lambda o: AgentResponse(
            agent_id="e_agent", error="parse failure: no JSON")),
    }
    engine = Engine(
        world=world, society=Soc(), agents=agents, registry=reg,
        roles={"worker": RoleSpec(name="worker", allowed_decisions=("note",))},
        resolver=DefaultResolver(), recorder=Recorder(tmp_path, "s", {}), seed=1,
        max_ticks=1, agent_timeout_s=0.05,
    )
    asyncio.run(engine.run())
    trace = load_trace(tmp_path / "s") or []
    by_agent = {e["agent"]: e for e in trace if e["type"] == "agent.response"}
    assert by_agent["a_ok"]["status"] == "ok" and "error_class" not in by_agent["a_ok"]
    assert by_agent["b_silent"]["status"] == "silent"
    assert (by_agent["c_timeout"]["status"], by_agent["c_timeout"]["error_class"]) == (
        "error", "timeout")
    assert (by_agent["d_exc"]["status"], by_agent["d_exc"]["error_class"]) == (
        "error", "exception")
    assert "boom" in by_agent["d_exc"]["error"]
    assert (by_agent["e_agent"]["status"], by_agent["e_agent"]["error_class"],
            by_agent["e_agent"]["error"]) == ("error", "agent", "parse failure: no JSON")
    applied = [e for e in trace if e["type"] == "decision.applied"]
    assert len(applied) == 1
    wev = [e for e in trace if e["type"] == "world.event"]
    assert wev[0]["source"] == "decision" and wev[0]["cause"] == [applied[0]["id"]]
    assert applied[0]["world_events"] == [wev[0]["event_id"]]


def test_trace_disabled_writes_no_file(tmp_path: Path) -> None:
    world: dict[str, Any] = {"notes": 0}
    reg = DecisionRegistry()
    reg.register(NoteHandler())
    engine = Engine(
        world=world, society=TriSociety(), agents={a: FnAgent(a) for a in IDS},
        registry=reg, roles={"worker": RoleSpec(name="worker", allowed_decisions=("note",))},
        resolver=DefaultResolver(), recorder=Recorder(tmp_path, "n", {}, trace=False),
        seed=1, max_ticks=2,
    )
    asyncio.run(engine.run())
    assert not (tmp_path / "n" / "trace.ndjson").exists()
    assert load_trace(tmp_path / "n") is None
    assert load_observations(tmp_path / "n") is None


class _Rendered(FnAgent):
    def input_record(self) -> dict[str, Any] | None:
        return {"prompt_sha": f"{self.agent_id}-{len(self.seen)}"}


@pytest.mark.parametrize("enabled", [True, False])
def test_observation_records(tmp_path: Path, enabled: bool) -> None:
    world: dict[str, Any] = {"notes": 0}
    reg = DecisionRegistry()
    reg.register(NoteHandler())
    agents: dict[str, Agent] = {a: FnAgent(a) for a in IDS}
    agents["beta"] = _Rendered("beta")
    engine = Engine(
        world=world, society=TriSociety(), agents=agents, registry=reg,
        roles={"worker": RoleSpec(name="worker", allowed_decisions=("note",))},
        resolver=DefaultResolver(),
        recorder=Recorder(tmp_path, "o", {}, record_observations=enabled),
        seed=1, max_ticks=2,
    )
    asyncio.run(engine.run())
    obs = load_observations(tmp_path / "o")
    if not enabled:
        assert obs is None
        return
    assert obs is not None
    assert [(r["tick"], r["agent_id"]) for r in obs] == [
        (t, a) for t in range(2) for a in IDS]
    ticks = [json.loads(x) for x in (tmp_path / "o" / "ticks.ndjson").read_text().splitlines()]
    for r in obs:
        assert r["digest"] == ticks[r["tick"]]["observation_digests"][r["agent_id"]]
        assert r["role"] == "worker"
        assert r["observation"]["agent_id"] == r["agent_id"]
    beta = [r["rendered"] for r in obs if r["agent_id"] == "beta"]
    assert beta == [{"prompt_sha": "beta-1"}, {"prompt_sha": "beta-2"}]
    assert all(r["rendered"] is None for r in obs if r["agent_id"] != "beta")


def test_refused_submissions_are_recorded_in_full_with_their_position(tmp_path: Path) -> None:
    """The tick record keeps a response as it stood after the kernel's checks; the
    trace must carry whatever was refused, or the record cannot be replayed."""
    from aftershock.kernel.protocol import Proposal, ProposalKind, ProposalResponse

    def act(obs: Observation) -> AgentResponse:
        if obs.tick:
            return AgentResponse(agent_id="alpha")
        return AgentResponse(
            agent_id="alpha",
            proposals=(
                Proposal(proposal_id="ok", sender="alpha", recipient=None,
                         kind=ProposalKind.INFO_SHARE, body={"n": 1}),
                Proposal(proposal_id="bad", sender="alpha", recipient="ghost",
                         kind=ProposalKind.ESCALATION, body={"why": "x"}),
            ),
            responses=(ProposalResponse(proposal_id="p9", responder="someone-else",
                                        accept=True, note="forged"),),
        )

    engine, _agents, _ = make_engine(tmp_path, {"alpha": act}, max_ticks=2)
    asyncio.run(engine.run())
    events = load_trace(tmp_path / "run")
    assert events is not None
    refused = {e["type"]: e for e in events
               if e["type"] in ("proposal.rejected", "reply.rejected")}
    assert refused["proposal.rejected"]["index"] == 1
    assert refused["proposal.rejected"]["submitted"]["body"] == {"why": "x"}
    assert refused["proposal.rejected"]["submitted"]["recipient"] == "ghost"
    assert refused["reply.rejected"]["index"] == 0
    assert refused["reply.rejected"]["submitted"]["note"] == "forged"
    tick0 = json.loads((tmp_path / "run" / "ticks.ndjson").read_text().splitlines()[0])
    recorded = next(r for r in tick0["responses"] if r["agent_id"] == "alpha")
    assert [p["proposal_id"] for p in recorded["proposals"]] == ["ok"]
    assert recorded["responses"] == []


def test_capped_rejection_feedback_leaves_a_trace_event(tmp_path: Path) -> None:
    from aftershock.kernel.engine import REJECTION_FEEDBACK_CAP

    def act(obs: Observation) -> AgentResponse:
        if obs.tick:
            return AgentResponse(agent_id="alpha")
        return AgentResponse(agent_id="alpha", decisions=tuple(
            Decision(decision_id=f"d{i:02d}", agent_id="alpha", decision_type="unknown",
                     params={}) for i in range(REJECTION_FEEDBACK_CAP + 2)))

    engine, agents, _ = make_engine(tmp_path, {"alpha": act}, max_ticks=3)
    asyncio.run(engine.run())
    events = load_trace(tmp_path / "run")
    assert events is not None
    dropped = [e for e in events if e["type"] == "feedback.dropped"]
    delivered = [e for e in events if e["type"] == "feedback.delivered"
                 and e["kind"] == "rejection"]
    assert len(delivered) == REJECTION_FEEDBACK_CAP and len(dropped) == 2
    assert all(e["to"] == "alpha" and e["cause"] and "only the most recent" in e["reason"]
               for e in dropped)
    assert len(agents["alpha"].seen[1].rejections) == REJECTION_FEEDBACK_CAP
