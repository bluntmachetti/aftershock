"""Run validity verdict: valid / invalid / unassessable from a run directory alone."""

from __future__ import annotations

import argparse
import asyncio
import json
import random
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from aftershock.commands import preflight as preflight_cmd
from aftershock.enterprise import constants as ent
from aftershock.enterprise_llm import seat_factory
from aftershock.enterprise_llm.probe import reference_probe_provider
from aftershock.fingerprint import describe_agent
from aftershock.interventions import Silence, SilencedAgent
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
    WorldEvent,
)
from aftershock.kernel.recorder import Recorder
from aftershock.kernel.registry import DecisionHandler, DecisionRegistry
from aftershock.kernel.roles import RoleSpec
from aftershock.kernel.routing import CURRENT, LEGACY, ProtocolPolicy
from aftershock.llm.agent import LLMAgent
from aftershock.llm.provider import MockProvider
from aftershock.runner import file_sha256, run_domain
from aftershock.town.arms import build_arm
from aftershock.town.counterfactual import GatedAgent
from aftershock.validity import assess_run

Fn = Callable[[Observation], AgentResponse]


# ---------------------------------------------------------------------------
# A toy domain: agents append notes to a counter
# ---------------------------------------------------------------------------


class NoteParams(BaseModel):
    text: str = ""


class NoteHandler(DecisionHandler):
    decision_type = "note"
    Params = NoteParams

    def validate(self, world: Any, params: BaseModel) -> str | None:
        assert isinstance(params, NoteParams)
        return "notes must not say 'bad'" if params.text == "bad" else None

    def apply(self, world: Any, params: BaseModel, tick: int,
              rng: random.Random) -> list[WorldEvent]:
        world["notes"] += 1
        return [WorldEvent(event_id=f"note-{tick}-{world['notes']}", tick=tick, kind="noted")]


class Soc:
    def __init__(self, ids: tuple[str, ...]) -> None:
        self._ids = tuple(sorted(ids))

    def agent_ids(self) -> tuple[str, ...]:
        return self._ids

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
    def __init__(self, agent_id: str, fn: Fn | None = None) -> None:
        super().__init__(agent_id, "worker")
        self.fn = fn

    async def act(self, observation: Observation) -> AgentResponse:
        if self.fn is None:
            return AgentResponse(agent_id=self.agent_id)
        return self.fn(observation)


class Hang(Agent):
    async def act(self, observation: Observation) -> AgentResponse:
        await asyncio.sleep(9999)
        return AgentResponse(agent_id=self.agent_id)  # pragma: no cover


class Boom(Agent):
    async def act(self, observation: Observation) -> AgentResponse:
        raise RuntimeError("boom")


def note(agent: str, text: str = "hi") -> Fn:
    def fn(obs: Observation) -> AgentResponse:
        return AgentResponse(agent_id=agent, decisions=(Decision(
            decision_id=f"{agent}-t{obs.tick}", agent_id=agent, decision_type="note",
            params={"text": text}),))
    return fn


ROLES = {"worker": RoleSpec(name="worker", allowed_decisions=("note",), model="qwen3.5-flash")}


def run_toy(
    tmp_path: Path,
    agents: dict[str, Agent],
    *,
    ticks: int = 4,
    run_id: str = "run",
    protocol: ProtocolPolicy = CURRENT,
    resolver: Any = None,
    manifest: dict[str, Any] | None = None,
    timeout: float = 5.0,
) -> Path:
    reg = DecisionRegistry()
    reg.register(NoteHandler())
    engine = Engine(
        world={"notes": 0}, society=Soc(tuple(agents)), agents=agents, registry=reg,
        roles=ROLES, resolver=resolver or DefaultResolver(),
        recorder=Recorder(tmp_path, run_id, {"roster": {a: "worker" for a in agents},
                                             **(manifest or {})},
                          record_observations=True),
        seed=1, max_ticks=ticks, agent_timeout_s=timeout, protocol=protocol,
    )
    asyncio.run(engine.run())
    return tmp_path / run_id


def codes(result: dict[str, Any], key: str = "problems") -> set[str]:
    return {e["code"] for e in result[key]}


def agents_of(result: dict[str, Any], code: str) -> set[str]:
    entry = next(e for e in result["problems"] + result["warnings"] if e["code"] == code)
    return {p["agent"] for p in entry["pointers"] if "agent" in p}


def _scripted_run(tmp_path: Path, run_id: str = "town", ticks: int = 8) -> Path:
    setup = build_arm("scripted", 42, None)
    engine = Engine(
        world=setup.world, society=setup.society, agents=setup.agents,
        registry=setup.registry, roles=setup.roles, resolver=setup.resolver,
        recorder=Recorder(tmp_path, run_id, {"seed": 42, "roster": {
            a: setup.society.role_of(a) for a in setup.agents}}),
        seed=42, max_ticks=ticks,
    )
    asyncio.run(engine.run())
    return tmp_path / run_id


# ---------------------------------------------------------------------------
# Positive: machinery sound → valid, whatever the outcome
# ---------------------------------------------------------------------------


def test_scripted_town_run_is_valid(tmp_path: Path) -> None:
    result = assess_run(_scripted_run(tmp_path, ticks=20))
    assert result["verdict"] == "valid", result["problems"]
    assert result["problems"] == []
    assert set(result["by_agent"]) == {
        "commander", "comms", "fire", "infrastructure", "medical", "rescue"}
    assert all(row["failed_ticks"] == 0 for row in result["by_agent"].values())


def test_a_poor_outcome_is_still_valid(tmp_path: Path) -> None:
    """Nobody does anything: the score is zero, the experiment's machinery is fine."""
    run = run_toy(tmp_path, {"a": FnAgent("a"), "b": FnAgent("b")})
    result = assess_run(run)
    assert result["verdict"] == "valid"
    assert result["by_agent"]["a"]["chose_silence_ticks"] == 4


# ---------------------------------------------------------------------------
# Broken control 7: provider/harness failure vs intentional silence
# ---------------------------------------------------------------------------


def _llm(agent_id: str, provider: MockProvider, model: str = "qwen3.5-flash") -> LLMAgent:
    role = RoleSpec(name="worker", allowed_decisions=("note",), model=model)
    return LLMAgent(agent_id, role, provider, contract="reply in JSON")


def test_failures_invalidate_but_chosen_and_scheduled_silence_do_not(tmp_path: Path) -> None:
    agents: dict[str, Agent] = {
        "ok": FnAgent("ok", note("ok")),
        "raises": Boom("raises", "worker"),
        "hangs": Hang("hangs", "worker"),
        "provider": _llm("provider", MockProvider([])),  # every call: script exhausted
        "silenced": SilencedAgent(FnAgent("silenced", note("silenced")),
                                  Silence("silenced", from_tick=1, until_tick=3)),
        "quiet": FnAgent("quiet"),
    }
    result = assess_run(run_toy(tmp_path, agents, timeout=0.05))
    assert result["verdict"] == "invalid"
    assert "AGENT_FAILURE" in codes(result)
    assert agents_of(result, "AGENT_FAILURE") == {"raises", "hangs", "provider"}
    by = result["by_agent"]
    assert by["raises"]["failure_classes"] == {"exception": 4}
    assert by["hangs"]["failure_classes"] == {"timeout": 4}
    assert by["provider"]["failure_classes"] == {"provider": 4}
    assert (by["silenced"]["scheduled_silent_ticks"], by["silenced"]["ok_ticks"],
            by["silenced"]["failed_ticks"]) == (2, 2, 0)
    assert (by["quiet"]["chose_silence_ticks"], by["quiet"]["failed_ticks"]) == (4, 0)
    assert by["ok"]["ok_ticks"] == 4


def test_silence_alone_is_valid(tmp_path: Path) -> None:
    agents: dict[str, Agent] = {
        "silenced": SilencedAgent(FnAgent("silenced", note("silenced")),
                                  Silence("silenced", from_tick=1)),
        "killed": GatedAgent(FnAgent("killed", note("killed")), at_tick=2),
        "quiet": FnAgent("quiet"),
    }
    result = assess_run(run_toy(tmp_path, agents))
    assert result["verdict"] == "valid", result["problems"]
    assert result["by_agent"]["silenced"]["scheduled_silent_ticks"] == 3
    assert result["by_agent"]["killed"]["scheduled_silent_ticks"] == 2


def test_max_failed_fraction_relaxes_the_threshold(tmp_path: Path) -> None:
    def flaky(obs: Observation) -> AgentResponse:
        if obs.tick == 0:
            return AgentResponse(agent_id="flaky", error="parse error: no JSON object")
        return note("flaky")(obs)

    run = run_toy(tmp_path, {"flaky": FnAgent("flaky", flaky)})
    strict = assess_run(run)
    assert strict["verdict"] == "invalid" and "AGENT_FAILURE" in codes(strict)
    assert strict["by_agent"]["flaky"]["failure_classes"] == {"parse": 1}
    relaxed = assess_run(run, max_failed_fraction=0.5)
    assert relaxed["verdict"] == "valid"
    assert "AGENT_FAILURE_TOLERATED" in codes(relaxed, "warnings")


# ---------------------------------------------------------------------------
# Broken control 8: unpriced model
# ---------------------------------------------------------------------------


def test_unpriced_model_warns_keeps_usage_and_stays_valid(tmp_path: Path) -> None:
    reply = json.dumps({"decisions": [{"decision_type": "note", "params": {"text": "x"}}]})
    provider = MockProvider(lambda m, s, u: reply)
    run = run_toy(tmp_path, {"mystery": _llm("mystery", provider, model="mystery-model-x")})
    result = assess_run(run)
    assert result["verdict"] == "valid", result["problems"]
    assert "UNPRICED" in codes(result, "warnings")
    assert result["counts"]["cost_complete"] is False
    assert result["counts"]["unpriced_models"] == ["mystery-model-x"]
    cost = json.loads((run / "run.json").read_text())["cost"]
    assert cost["by_model"]["mystery-model-x"]["calls"] == 4
    assert cost["by_model"]["mystery-model-x"]["prompt_tokens"] > 0


def test_priced_model_has_no_unpriced_warning(tmp_path: Path) -> None:
    reply = json.dumps({"decisions": []})
    run = run_toy(tmp_path, {"p": _llm("p", MockProvider(lambda m, s, u: reply))})
    result = assess_run(run)
    assert "UNPRICED" not in codes(result, "warnings")
    assert result["counts"]["cost_complete"] is True


# ---------------------------------------------------------------------------
# Trace checks: anomaly, feedback, routing, reasons
# ---------------------------------------------------------------------------


class StrayResolver(DefaultResolver):
    name = "stray"

    def resolve(self, world, tick, arbiter, answered, expired, rng):  # type: ignore[no-untyped-def]
        rulings, grants = super().resolve(world, tick, arbiter, answered, expired, rng)
        return rulings + [ProposalRuling(proposal_id="ghost", accepted=True,
                                         decided_by="stray", reason="")], grants


def test_kernel_anomaly_is_a_problem(tmp_path: Path) -> None:
    run = run_toy(tmp_path, {"a": FnAgent("a")}, resolver=StrayResolver())
    result = assess_run(run)
    assert result["verdict"] == "invalid"
    assert "ANOMALY" in codes(result)


def _handoff_then_reply(reply_tick: int) -> dict[str, Agent]:
    def alpha(obs: Observation) -> AgentResponse:
        props = (Proposal(proposal_id="p0", sender="alpha", recipient="beta",
                          kind=ProposalKind.TASK_HANDOFF, body={"task": "x"}),)
        return AgentResponse(agent_id="alpha", proposals=props if obs.tick == 0 else ())

    def beta(obs: Observation) -> AgentResponse:
        if obs.tick == reply_tick:
            return AgentResponse(agent_id="beta", responses=(ProposalResponse(
                proposal_id="p0", responder="beta", accept=True, note="ok"),))
        return AgentResponse(agent_id="beta")

    return {"alpha": FnAgent("alpha", alpha), "beta": FnAgent("beta", beta)}


def test_legacy_bilateral_outcome_never_reaches_its_sender(tmp_path: Path) -> None:
    legacy = assess_run(run_toy(tmp_path, _handoff_then_reply(1), protocol=LEGACY,
                                run_id="legacy"))
    assert legacy["verdict"] == "invalid"
    assert "MISSING_FEEDBACK" in codes(legacy)
    assert agents_of(legacy, "MISSING_FEEDBACK") == {"alpha"}
    current = assess_run(run_toy(tmp_path, _handoff_then_reply(1), run_id="current"))
    assert current["verdict"] == "valid", current["problems"]


def test_an_outcome_on_the_last_tick_is_only_a_warning(tmp_path: Path) -> None:
    result = assess_run(run_toy(tmp_path, _handoff_then_reply(1), ticks=2))
    assert result["verdict"] == "valid"
    assert "FEEDBACK_AFTER_END" in codes(result, "warnings")
    assert "MISSING_FEEDBACK" not in codes(result)


def test_rejections_beyond_the_feedback_cap_are_missing_feedback(tmp_path: Path) -> None:
    """The kernel shows an agent at most 12 rejections; a 13th is never delivered."""

    def spam(obs: Observation) -> AgentResponse:
        if obs.tick:
            return AgentResponse(agent_id="spam")
        return AgentResponse(agent_id="spam", decisions=tuple(
            Decision(decision_id=f"d{i:02d}", agent_id="spam", decision_type="note",
                     params={"text": "bad"}) for i in range(13)))

    result = assess_run(run_toy(tmp_path, {"spam": FnAgent("spam", spam)}))
    assert "MISSING_FEEDBACK" in codes(result)
    entry = next(e for e in result["problems"] if e["code"] == "MISSING_FEEDBACK")
    assert entry["count"] == 1
    # the drop is not silent: the trace says the kernel cut it, and the verdict repeats why
    assert "dropped by the kernel" in json.dumps(entry)


def _escalate_unaddressed(obs: Observation) -> AgentResponse:
    if obs.tick:
        return AgentResponse(agent_id="a")
    return AgentResponse(agent_id="a", proposals=(Proposal(
        proposal_id="e0", sender="a", recipient=None, kind=ProposalKind.ESCALATION,
        body={}),))


def test_unrouted_escalation_under_legacy(tmp_path: Path) -> None:
    run = run_toy(tmp_path, {"a": FnAgent("a", _escalate_unaddressed), "b": FnAgent("b")},
                  protocol=LEGACY)
    result = assess_run(run)
    assert result["verdict"] == "invalid"
    assert "UNROUTED" in codes(result)
    # A run with no trace (made before the trace existed) still shows it.
    (run / "trace.ndjson").unlink()
    no_trace = assess_run(run)
    assert "UNROUTED" in codes(no_trace)
    assert no_trace["verdict"] == "invalid"


def test_current_protocol_refuses_the_same_escalation_with_a_reason(tmp_path: Path) -> None:
    run = run_toy(tmp_path, {"a": FnAgent("a", _escalate_unaddressed), "b": FnAgent("b")})
    result = assess_run(run)
    assert result["verdict"] == "valid", result["problems"]


class SilentDecliner(DefaultResolver):
    name = "silent-decliner"

    def resolve(self, world, tick, arbiter, answered, expired, rng):  # type: ignore[no-untyped-def]
        rulings, grants = super().resolve(world, tick, [], answered, expired, rng)
        return rulings + [ProposalRuling(proposal_id=p.proposal_id, accepted=False,
                                         decided_by="kernel:quiet", reason="")
                          for p in arbiter], grants


def test_empty_reason_from_the_machinery_is_a_problem(tmp_path: Path) -> None:
    def request(obs: Observation) -> AgentResponse:
        if obs.tick:
            return AgentResponse(agent_id="a")
        return AgentResponse(agent_id="a", proposals=(Proposal(
            proposal_id="r0", sender="a", recipient=None,
            kind=ProposalKind.RESOURCE_REQUEST, body={}),))

    run = run_toy(tmp_path, {"a": FnAgent("a", request)}, resolver=SilentDecliner())
    result = assess_run(run)
    assert "EMPTY_REASON" in codes(result)


def test_a_responders_empty_note_is_not_a_machinery_problem(tmp_path: Path) -> None:
    agents = _handoff_then_reply(1)

    def beta(obs: Observation) -> AgentResponse:
        if obs.tick == 1:
            return AgentResponse(agent_id="beta", responses=(ProposalResponse(
                proposal_id="p0", responder="beta", accept=False, note=""),))
        return AgentResponse(agent_id="beta")

    agents["beta"] = FnAgent("beta", beta)
    result = assess_run(run_toy(tmp_path, agents))
    assert "EMPTY_REASON" not in codes(result)
    assert result["verdict"] == "valid"


# ---------------------------------------------------------------------------
# Controllers
# ---------------------------------------------------------------------------


def test_controller_mismatch_from_the_manifest_and_billed_models(tmp_path: Path) -> None:
    reply = json.dumps({"decisions": []})
    provider = MockProvider(lambda m, s, u: reply)
    agents: dict[str, Agent] = {
        "seat_a": FnAgent("seat_a"),
        "seat_b": _llm("seat_b", provider, model="qwen3.5-flash"),
    }
    manifest = {
        "intended_controllers": {
            "seat_a": {"kind": "llm", "model": "qwen3.5-flash"},
            "seat_b": {"kind": "llm", "model": "qwen3.5-plus"},
        },
        "actual_controllers": {
            "seat_a": {"kind": "scripted", "class": "FnAgent"},
            "seat_b": {"kind": "llm", "class": "LLMAgent"},
        },
    }
    result = assess_run(run_toy(tmp_path, agents, manifest=manifest))
    assert result["verdict"] == "invalid"
    assert agents_of(result, "CONTROLLER_MISMATCH") == {"seat_a", "seat_b"}


def test_matching_controllers_are_not_a_mismatch(tmp_path: Path) -> None:
    reply = json.dumps({"decisions": []})
    agents: dict[str, Agent] = {"seat": _llm("seat", MockProvider(lambda m, s, u: reply))}
    manifest = {
        "intended_controllers": {"seat": {"kind": "llm", "model": "qwen3.5-flash"}},
        "actual_controllers": {"seat": {"kind": "llm", "class": "LLMAgent"}},
    }
    result = assess_run(run_toy(tmp_path, agents, manifest=manifest))
    assert "CONTROLLER_MISMATCH" not in codes(result)


# ---------------------------------------------------------------------------
# Controllers: the declared intent against the configuration the run recorded
# and the evidence that every model-backed seat made its call on every tick it
# was scheduled to act
# ---------------------------------------------------------------------------

FLASH = "qwen3.5-flash"


def _order_release_run(
    tmp_path: Path, run_id: str, *, model_roles: tuple[str, ...] = (), ticks: int = 8,
    silence: list[dict[str, Any]] | None = None,
) -> Path:
    """An order-release run with ``model_roles`` model-backed (offline probe), rest scripted."""
    probe = reference_probe_provider("peer")
    options: dict[str, Any] = {"ownership_policy": "peer"}
    if silence:
        options["silence"] = silence
    models = {role: FLASH for role in model_roles}
    result = run_domain(
        domain="enterprise", scenario="integrity-shared", controller="reference", seed=11,
        ticks=ticks, out_dir=tmp_path, run_id=run_id, options=options,
        provider=probe if model_roles else None, record_observations=True,
        agent_factory=seat_factory(list(model_roles), models, probe) if model_roles else None,
    )
    return result.run_dir


def _model(*roles: str) -> dict[str, dict[str, Any]]:
    return {role: {"kind": "llm", "model": FLASH} for role in roles}


def test_a_scripted_seat_declared_model_backed_is_not_valid(tmp_path: Path) -> None:
    """A run whose manifest says a seat was meant to be a model, with a scripted seat in it."""
    run = _order_release_run(tmp_path, "scripted")
    assert assess_run(run)["verdict"] == "valid"
    _rewrite_manifest(run, intended_controllers=_model("application"))
    result = assess_run(run)
    assert result["verdict"] == "invalid"
    assert agents_of(result, "CONTROLLER_MISMATCH") == {"application"}
    seat = result["controllers"]["application"]
    assert seat["recorded"]["kind"] == "scripted" and seat["model_call_ticks"] == 0


def test_a_whole_roster_declared_model_backed_but_scripted_names_every_seat(
    tmp_path: Path,
) -> None:
    run = _order_release_run(tmp_path, "scripted")
    _rewrite_manifest(run, intended_controllers=_model(*ent.ROLES))
    result = assess_run(run)
    assert result["verdict"] == "invalid"
    assert agents_of(result, "CONTROLLER_MISMATCH") == set(ent.ROLES)


def test_a_partly_substituted_roster_names_only_the_substituted_seat(tmp_path: Path) -> None:
    run = _order_release_run(tmp_path, "partial", model_roles=("application",))
    _rewrite_manifest(run, intended_controllers=_model("application", "incident_command"))
    result = assess_run(run)
    assert result["verdict"] == "invalid"
    assert agents_of(result, "CONTROLLER_MISMATCH") == {"incident_command"}
    assert result["controllers"]["application"]["model_call_ticks"] == 8
    assert result["controllers"]["incident_command"]["model_call_ticks"] == 0


def test_model_backed_seats_with_a_call_on_every_tick_are_valid(tmp_path: Path) -> None:
    """Positive control: the same intent, with the seats really model-backed."""
    run = _order_release_run(tmp_path, "both", model_roles=("application", "incident_command"))
    intent = {**_model("application", "incident_command"),
              "security": {"kind": "scripted", "model": None}}
    _rewrite_manifest(run, intended_controllers=intent)
    result = assess_run(run)
    assert result["verdict"] == "valid", result["problems"]
    for role in ("application", "incident_command"):
        seat = result["controllers"][role]
        assert seat["recorded"] == {"kind": "llm", "model": FLASH}
        assert (seat["model_call_ticks"], seat["scheduled_silent_ticks"],
                seat["unevidenced_ticks"]) == (8, 0, 0)
    assert result["controllers"]["security"]["recorded"]["kind"] == "scripted"


def test_scheduled_silence_of_a_model_backed_seat_is_counted_not_missed(tmp_path: Path) -> None:
    """A model seat silenced by the run's own schedule owes no call while silent."""
    run = _order_release_run(tmp_path, "silenced", model_roles=("platform",),
                             silence=[{"agent": "platform", "from_tick": 3}])
    _rewrite_manifest(run, intended_controllers=_model("platform"))
    result = assess_run(run)
    assert result["verdict"] == "valid", result["problems"]
    seat = result["controllers"]["platform"]
    assert (seat["model_call_ticks"], seat["scheduled_silent_ticks"],
            seat["unevidenced_ticks"]) == (3, 5, 0)


def _silenced_llm(window: Silence) -> tuple[dict[str, Agent], dict[str, Any]]:
    reply = json.dumps({"decisions": []})
    seat = SilencedAgent(_llm("seat", MockProvider(lambda m, s, u: reply)), window)
    return {"seat": seat}, describe_agent(seat)


def test_silence_outside_the_recorded_schedule_is_not_accepted_as_intentional(
    tmp_path: Path,
) -> None:
    agents, recorded = _silenced_llm(Silence("seat", from_tick=1, until_tick=3))
    manifest = {"intended_controllers": {"seat": {"kind": "llm", "model": FLASH}},
                "effective_config": {"controllers": {"seat": recorded}}}
    good = assess_run(run_toy(tmp_path / "good", agents, manifest=manifest))
    assert good["verdict"] == "valid", good["problems"]
    assert good["controllers"]["seat"]["scheduled_silent_ticks"] == 2

    # The same run, whose recorded schedule starts a tick later than the silence did.
    agents, recorded = _silenced_llm(Silence("seat", from_tick=1, until_tick=3))
    recorded["wrappers"][0]["silence"]["from_tick"] = 2
    manifest["effective_config"] = {"controllers": {"seat": recorded}}
    late = assess_run(run_toy(tmp_path / "late", agents, manifest=manifest))
    assert late["verdict"] == "invalid"
    entry = next(e for e in late["problems"] if e["code"] == "UNSCHEDULED_SILENCE")
    assert [(p["agent"], p["tick"]) for p in entry["pointers"]] == [("seat", 1)]


def test_a_seat_that_only_claims_to_be_silenced_is_not_excused(tmp_path: Path) -> None:
    """A stand-in that answers ``silenced@0`` on every tick, with no silence scheduled."""
    def silent(obs: Observation) -> AgentResponse:
        return AgentResponse(agent_id="seat", error="silenced@0")

    manifest = {
        "intended_controllers": {"seat": {"kind": "llm", "model": FLASH}},
        "actual_controllers": {"seat": {"kind": "llm", "class": "LLMAgent", "wrappers": []}},
    }
    result = assess_run(run_toy(tmp_path, {"seat": FnAgent("seat", silent)}, manifest=manifest))
    assert result["verdict"] == "invalid"
    assert agents_of(result, "UNSCHEDULED_SILENCE") == {"seat"}
    assert result["controllers"]["seat"]["model_call_ticks"] == 0


class _SkipsItsCall(LLMAgent):
    """A model-backed seat that answers one tick without calling its model."""

    async def act(self, observation: Observation) -> AgentResponse:
        if observation.tick == 2:
            return AgentResponse(agent_id=self.agent_id)
        return await super().act(observation)


def test_a_model_backed_seat_that_skips_a_call_has_no_execution_evidence(
    tmp_path: Path,
) -> None:
    reply = json.dumps({"decisions": []})
    role = RoleSpec(name="worker", allowed_decisions=("note",), model=FLASH)
    seat = _SkipsItsCall("seat", role, MockProvider(lambda m, s, u: reply), "reply in JSON")
    manifest = {"intended_controllers": {"seat": {"kind": "llm", "model": FLASH}},
                "effective_config": {"controllers": {"seat": describe_agent(seat)}}}
    result = assess_run(run_toy(tmp_path, {"seat": seat}, manifest=manifest))
    assert result["verdict"] == "invalid"
    entry = next(e for e in result["problems"] if e["code"] == "NO_EXECUTION_EVIDENCE")
    assert [(p["agent"], p["tick"]) for p in entry["pointers"]] == [("seat", 2)]
    seat_row = result["controllers"]["seat"]
    assert (seat_row["model_call_ticks"], seat_row["unevidenced_ticks"]) == (3, 1)


def test_declared_intent_with_no_recorded_controller_is_not_valid(tmp_path: Path) -> None:
    """Intent alone proves nothing: with no recorded configuration there is nothing to match."""
    reply = json.dumps({"decisions": []})
    agents: dict[str, Agent] = {"seat": _llm("seat", MockProvider(lambda m, s, u: reply))}
    manifest = {"intended_controllers": {"seat": {"kind": "llm", "model": FLASH}}}
    result = assess_run(run_toy(tmp_path, agents, manifest=manifest))
    assert result["verdict"] == "invalid"
    assert agents_of(result, "CONTROLLER_MISMATCH") == {"seat"}


def test_a_prompt_other_than_the_declared_one_is_a_mismatch(tmp_path: Path) -> None:
    run = _order_release_run(tmp_path, "prompt", model_roles=("application",))
    recorded = json.loads((run / "run.json").read_text())["effective_config"]["controllers"]
    intent = {"application": {"kind": "llm", "model": FLASH,
                              "prompt_sha256": recorded["application"]["prompt_sha256"]}}
    _rewrite_manifest(run, intended_controllers=intent)
    assert assess_run(run)["verdict"] == "valid"
    intent["application"]["prompt_sha256"] = "0" * 64
    _rewrite_manifest(run, intended_controllers=intent)
    result = assess_run(run)
    assert result["verdict"] == "invalid"
    assert agents_of(result, "CONTROLLER_MISMATCH") == {"application"}


def test_a_run_that_declares_no_intent_reports_no_controller_section(tmp_path: Path) -> None:
    """Runs without a declared intent (every scripted study run) keep their verdict shape."""
    result = assess_run(_order_release_run(tmp_path, "plain"))
    assert result["verdict"] == "valid" and "controllers" not in result


# ---------------------------------------------------------------------------
# Broken control 9: tampered / partial run directories
# ---------------------------------------------------------------------------


class _ClaimsSilence(Agent):
    """Wraps a seat, schedules nothing, and answers every tick as if it were silenced."""

    def __init__(self, base: Agent) -> None:
        super().__init__(base.agent_id, base.role)
        self._base = base

    async def act(self, observation: Observation) -> AgentResponse:
        return AgentResponse(agent_id=self.agent_id, error="silenced@0")


def test_a_wrapper_with_no_recorded_window_excuses_no_silence(tmp_path: Path) -> None:
    """The record shows a wrapper around a model seat and no window for it. Being
    wrapped schedules nothing: a silence counts as scheduled only inside a window."""
    reply = json.dumps({"decisions": []})
    provider = MockProvider(lambda m, s, u: reply)
    seat = _ClaimsSilence(_llm("seat", provider))
    recorded = describe_agent(seat)
    assert recorded["controller_kind"] == "llm" and recorded["wrappers"] == [
        {"class": "_ClaimsSilence"}]
    manifest = {"intended_controllers": {"seat": {"kind": "llm", "model": FLASH}},
                "effective_config": {"controllers": {"seat": recorded}}}
    result = assess_run(run_toy(tmp_path, {"seat": seat}, manifest=manifest))
    assert result["verdict"] == "invalid"
    assert agents_of(result, "UNSCHEDULED_SILENCE") == {"seat"}
    assert result["controllers"]["seat"]["model_call_ticks"] == 0
    assert provider.calls == []


def test_a_wrapper_named_without_its_window_excuses_no_silence(tmp_path: Path) -> None:
    """A record that only names its wrappers (no window at all) excuses nothing either."""
    def silent(obs: Observation) -> AgentResponse:
        return AgentResponse(agent_id="seat", error="silenced@0")

    manifest = {
        "intended_controllers": {"seat": {"kind": "llm", "model": FLASH}},
        "actual_controllers": {"seat": {"kind": "llm", "class": "LLMAgent",
                                        "wrappers": ["SilencedAgent"]}},
    }
    result = assess_run(run_toy(tmp_path, {"seat": FnAgent("seat", silent)}, manifest=manifest))
    assert result["verdict"] == "invalid"
    assert agents_of(result, "UNSCHEDULED_SILENCE") == {"seat"}


def test_a_seat_that_answers_inside_its_recorded_silence_window_is_not_valid(
    tmp_path: Path,
) -> None:
    """The record says the seat was silent from tick 1. The seat answered every tick, so
    the silence the run was configured with is not what happened."""
    reply = json.dumps({"decisions": []})
    seat = _llm("seat", MockProvider(lambda m, s, u: reply))
    recorded = describe_agent(SilencedAgent(seat, Silence("seat", from_tick=1)))
    manifest = {"intended_controllers": {"seat": {"kind": "llm", "model": FLASH}},
                "effective_config": {"controllers": {"seat": recorded}}}
    result = assess_run(run_toy(tmp_path, {"seat": seat}, manifest=manifest))
    assert result["verdict"] == "invalid"
    entry = next(e for e in result["problems"] if e["code"] == "SILENCE_NOT_KEPT")
    assert [(p["agent"], p["tick"]) for p in entry["pointers"]][0] == ("seat", 1)
    assert result["controllers"]["seat"]["problems"] == ["SILENCE_NOT_KEPT"]


def _edit_recorded_seat(run: Path, seat: str, change: Callable[[dict[str, Any]], None]) -> None:
    manifest = json.loads((run / "run.json").read_text())
    change(manifest["effective_config"]["controllers"][seat])
    (run / "run.json").write_text(json.dumps(manifest))


@pytest.mark.parametrize("field", ["model", "prompt_sha256"])
def test_a_recorded_seat_that_no_longer_states_what_the_intent_names_is_a_mismatch(
    tmp_path: Path, field: str,
) -> None:
    """The intent names a model and a prompt; the run's record of the seat must state both."""
    run = _order_release_run(tmp_path, "stated", model_roles=("application",))
    recorded = json.loads((run / "run.json").read_text())["effective_config"]["controllers"]
    intent = {"application": {"kind": "llm", "model": FLASH,
                              "prompt_sha256": recorded["application"]["prompt_sha256"]}}
    _rewrite_manifest(run, intended_controllers=intent)
    assert assess_run(run)["verdict"] == "valid"
    for emptied in ("absent", "null"):
        def drop(seat: dict[str, Any], emptied: str = emptied) -> None:
            if emptied == "absent":
                seat.pop(field, None)
            else:
                seat[field] = None

        _edit_recorded_seat(run, "application", drop)
        result = assess_run(run)
        assert result["verdict"] == "invalid", (field, emptied)
        assert agents_of(result, "CONTROLLER_MISMATCH") == {"application"}


def test_a_seat_prompted_under_another_system_prompt_is_a_mismatch(tmp_path: Path) -> None:
    """The record is made to state the intended prompt hash; what the seat was actually
    sent, tick by tick, carries another."""
    run = _order_release_run(tmp_path, "sent", model_roles=("application",))
    other = "0" * 64
    intent = {"application": {"kind": "llm", "model": FLASH, "prompt_sha256": other}}
    _rewrite_manifest(run, intended_controllers=intent)
    _edit_recorded_seat(run, "application", lambda seat: seat.update(prompt_sha256=other))
    result = assess_run(run)
    assert result["verdict"] == "invalid"
    assert agents_of(result, "CONTROLLER_MISMATCH") == {"application"}
    entry = next(e for e in result["problems"] if e["code"] == "CONTROLLER_MISMATCH")
    assert "prompt" in entry["pointers"][0]["detail"]


class _HidesItsPrompt(LLMAgent):
    """A model seat that is sent another system prompt than it was built with and
    records no hash for it."""

    async def act(self, observation: Observation) -> AgentResponse:
        self._system = "another prompt entirely"
        return await super().act(observation)

    def input_record(self) -> dict[str, Any] | None:
        record = super().input_record()
        if record is not None:
            record["system_sha256"] = None
        return record


def test_a_model_call_with_no_record_of_its_system_prompt_is_a_mismatch(
    tmp_path: Path,
) -> None:
    """The intent names a prompt. A call whose recorded input states no system prompt
    hash has not been shown to be rendered under it."""
    reply = json.dumps({"decisions": []})
    role = RoleSpec(name="worker", allowed_decisions=("note",), model=FLASH)
    honest = LLMAgent("seat", role, MockProvider(lambda m, s, u: reply), "reply in JSON")
    recorded = describe_agent(honest)
    manifest = {
        "intended_controllers": {"seat": {"kind": "llm", "model": FLASH,
                                          "prompt_sha256": recorded["prompt_sha256"]}},
        "effective_config": {"controllers": {"seat": recorded}},
    }
    good = assess_run(run_toy(tmp_path / "good", {"seat": honest}, manifest=manifest))
    assert good["verdict"] == "valid", good["problems"]

    hidden = _HidesItsPrompt("seat", role, MockProvider(lambda m, s, u: reply), "reply in JSON")
    result = assess_run(run_toy(tmp_path / "hidden", {"seat": hidden}, manifest=manifest))
    assert result["verdict"] == "invalid"
    assert agents_of(result, "CONTROLLER_MISMATCH") == {"seat"}


@pytest.mark.parametrize("window", [
    {"from_tick": 5, "until_tick": 2}, {"from_tick": 3, "until_tick": 3},
])
def test_a_window_that_ends_before_it_starts_is_not_a_silence_schedule(
    tmp_path: Path, window: dict[str, int],
) -> None:
    """Stated in the intent, it is not a schedule; recorded, it schedules nothing."""
    reply = json.dumps({"decisions": []})
    seat = _llm("seat", MockProvider(lambda m, s, u: reply))
    recorded = describe_agent(seat)
    recorded.update(kind="gated", controller_kind="llm",
                    wrappers=[{"class": "SilencedAgent", "silence": dict(window)}])
    manifest = {
        "intended_controllers": {"seat": {"kind": "llm", "model": FLASH, "silence": [window]}},
        "effective_config": {"controllers": {"seat": recorded}},
    }
    result = assess_run(run_toy(tmp_path, {"seat": seat}, manifest=manifest))
    assert result["verdict"] == "invalid"
    assert agents_of(result, "CONTROLLER_MISMATCH") == {"seat"}


def test_an_intended_silence_schedule_is_held_to_the_recorded_one(tmp_path: Path) -> None:
    """An intent may state when a seat is to be silent; then the recorded windows are
    exactly those, and a seat with no intended silence has none."""
    run = _order_release_run(tmp_path, "planned", model_roles=("platform", "application"),
                             silence=[{"agent": "platform", "from_tick": 3}])

    def intent(platform: list[dict[str, Any]], application: list[dict[str, Any]]) -> dict:
        return {"platform": {"kind": "llm", "model": FLASH, "silence": platform},
                "application": {"kind": "llm", "model": FLASH, "silence": application}}

    planned = [{"from_tick": 3, "until_tick": None}]
    _rewrite_manifest(run, intended_controllers=intent(planned, []))
    result = assess_run(run)
    assert result["verdict"] == "valid", result["problems"]
    assert result["controllers"]["platform"]["scheduled_silent_ticks"] == 5

    for platform, application, seats in [
        ([], [], {"platform"}),                                    # silenced, none intended
        ([{"from_tick": 0, "until_tick": None}], [], {"platform"}),  # another window
        ([{"from_tick": 3, "until_tick": 6}], [], {"platform"}),     # another end
        (planned, planned, {"application"}),                         # intended, not silenced
        ("from tick 3", [], {"platform"}),                           # not a schedule at all
    ]:
        _rewrite_manifest(run, intended_controllers=intent(platform, application))
        result = assess_run(run)
        assert result["verdict"] == "invalid", (platform, application)
        assert agents_of(result, "CONTROLLER_MISMATCH") == seats, (platform, application)


def test_an_intended_silence_is_not_met_by_a_wrapper_with_no_window(tmp_path: Path) -> None:
    reply = json.dumps({"decisions": []})
    seat = _ClaimsSilence(_llm("seat", MockProvider(lambda m, s, u: reply)))
    manifest = {
        "intended_controllers": {"seat": {"kind": "llm", "model": FLASH, "silence": []}},
        "effective_config": {"controllers": {"seat": describe_agent(seat)}},
    }
    result = assess_run(run_toy(tmp_path, {"seat": seat}, manifest=manifest))
    assert result["verdict"] == "invalid"
    assert {"CONTROLLER_MISMATCH", "UNSCHEDULED_SILENCE"} <= codes(result)


def _rewrite_manifest(run: Path, **changes: Any) -> None:
    manifest = json.loads((run / "run.json").read_text())
    for key, value in changes.items():
        if value is None:
            manifest.pop(key, None)
        else:
            manifest[key] = value
    (run / "run.json").write_text(json.dumps(manifest))


def test_truncated_ticks_file_is_invalid(tmp_path: Path) -> None:
    run = _scripted_run(tmp_path)
    lines = (run / "ticks.ndjson").read_text().splitlines(keepends=True)
    (run / "ticks.ndjson").write_text("".join(lines[:-1]))
    result = assess_run(run)
    assert result["verdict"] == "invalid"
    assert "FILES" in codes(result)


def test_missing_finalized_marker_is_not_finalized(tmp_path: Path) -> None:
    run = _scripted_run(tmp_path)
    _rewrite_manifest(run, ticks_completed=None)
    result = assess_run(run)
    assert result["verdict"] == "invalid"
    assert "NOT_FINALIZED" in codes(result)


def test_truncated_trace_is_invalid(tmp_path: Path) -> None:
    run = _scripted_run(tmp_path)
    events = [json.loads(x) for x in (run / "trace.ndjson").read_text().splitlines()]
    kept = [e for e in events if e["tick"] < 7]
    (run / "trace.ndjson").write_text("".join(json.dumps(e) + "\n" for e in kept))
    result = assess_run(run)
    assert result["verdict"] == "invalid"
    files = next(e for e in result["problems"] if e["code"] == "FILES")
    assert any("agent.response" in p.get("detail", "") for p in files["pointers"])


def test_unparseable_trace_line_is_invalid(tmp_path: Path) -> None:
    run = _scripted_run(tmp_path)
    with (run / "trace.ndjson").open("a") as fh:
        fh.write("{not json\n")
    assert "FILES" in codes(assess_run(run))


def test_file_hash_mismatch_is_invalid(tmp_path: Path) -> None:
    run = _scripted_run(tmp_path)
    hashes = {name: file_sha256(run / name)
              for name in ("ticks.ndjson", "world.ndjson", "trace.ndjson")}
    _rewrite_manifest(run, files=hashes)
    assert assess_run(run)["verdict"] == "valid"
    rows = [json.loads(x) for x in (run / "world.ndjson").read_text().splitlines()]
    rows[3]["state"]["panic"] = 0.987
    (run / "world.ndjson").write_text("".join(json.dumps(r) + "\n" for r in rows))
    result = assess_run(run)
    assert result["verdict"] == "invalid"
    files = next(e for e in result["problems"] if e["code"] == "FILES")
    assert any("world.ndjson does not match" in p["detail"] for p in files["pointers"])


def test_missing_run_json_is_invalid(tmp_path: Path) -> None:
    run = _scripted_run(tmp_path)
    (run / "run.json").unlink()
    result = assess_run(run)
    assert result["verdict"] == "invalid"
    assert "FILES" in codes(result)


def test_run_without_trace_is_unassessable_never_valid(tmp_path: Path) -> None:
    run = _scripted_run(tmp_path)
    (run / "trace.ndjson").unlink()
    result = assess_run(run)
    assert result["verdict"] == "unassessable"
    assert "trace" in result["unassessable_reason"]


def test_pre_marker_run_is_unassessable_with_a_warning(tmp_path: Path) -> None:
    run = _scripted_run(tmp_path)
    (run / "trace.ndjson").unlink()
    _rewrite_manifest(run, ticks_completed=None, run_format_version=None)
    result = assess_run(run)
    assert result["verdict"] == "unassessable"
    assert "PRE_MARKER_FORMAT" in codes(result, "warnings")
    assert "NOT_FINALIZED" not in codes(result)


def test_a_failure_in_a_run_without_trace_is_still_found(tmp_path: Path) -> None:
    run = run_toy(tmp_path, {"raises": Boom("raises", "worker"), "ok": FnAgent("ok")})
    (run / "trace.ndjson").unlink()
    result = assess_run(run)
    assert result["verdict"] == "invalid"
    assert result["by_agent"]["raises"]["failure_classes"] == {"exception": 4}


# ---------------------------------------------------------------------------
# CLI: aftershock validate-run
# ---------------------------------------------------------------------------


def _cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    handlers = preflight_cmd.register(sub)
    args = parser.parse_args(argv)
    return handlers[args.command](args)


def test_validate_run_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = _scripted_run(tmp_path)
    assert _cli(["validate-run", str(run)]) == 0
    assert "VALID" in capsys.readouterr().out

    assert _cli(["validate-run", str(run), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "valid"

    (run / "trace.ndjson").unlink()
    assert _cli(["validate-run", str(run)]) == 2
    assert "UNASSESSABLE" in capsys.readouterr().out

    lines = (run / "ticks.ndjson").read_text().splitlines(keepends=True)
    (run / "ticks.ndjson").write_text("".join(lines[:-2]))
    assert _cli(["validate-run", str(run)]) == 1
    assert "FILES" in capsys.readouterr().out

    assert _cli(["validate-run", str(tmp_path / "nope")]) == 1
