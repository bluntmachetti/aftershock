"""Offline preflight: positive controls and deliberately broken controls.

Each broken control must be caught by its specific code; each assertion names the
code so removing the check fails the test.
"""

from __future__ import annotations

import argparse
import json
import random
import socket
from typing import Any

import pytest
from pydantic import BaseModel

from aftershock.commands import preflight as preflight_cmd
from aftershock.interventions import Silence, SilencedAgent
from aftershock.kernel.agents import Agent
from aftershock.kernel.negotiation import DefaultResolver
from aftershock.kernel.protocol import AgentResponse, Decision, Observation, WorldEvent
from aftershock.kernel.registry import DecisionHandler, DecisionRegistry
from aftershock.kernel.roles import RoleSpec
from aftershock.kernel.versions import PROTOCOL_CURRENT, PROTOCOL_LEGACY
from aftershock.preflight import (
    PreflightReport,
    expected_controllers,
    preflight,
    probe_provider_for_town,
    unwrap_agent,
)
from aftershock.town.arms import build_arm
from aftershock.town.counterfactual import GatedAgent

SEED = 42


def _society(protocol: str = PROTOCOL_CURRENT, *, addressed: bool = True,
             role_models: dict[str, str] | None = None) -> tuple[Any, Any]:
    provider = probe_provider_for_town(addressed_escalation=addressed)
    setup = build_arm("society", SEED, provider, protocol=protocol, role_models=role_models)
    return setup, provider


def _acting_feedback_ok(report: PreflightReport) -> None:
    assert report.first_actions, "nobody acted"
    for agent, first in report.first_actions.items():
        assert first["feedback"]["status"] in ("delivered", "not_required"), (agent, first)
    assert any(f["feedback"]["status"] == "delivered" for f in report.first_actions.values())


# ---------------------------------------------------------------------------
# Positive controls
# ---------------------------------------------------------------------------


def test_positive_town_scripted() -> None:
    setup = build_arm("scripted", SEED, None)
    report = preflight(setup, protocol="current", expected=expected_controllers("scripted"),
                       seed=SEED)
    assert report.ok, report.problems
    assert report.run_verdict["verdict"] == "valid"
    _acting_feedback_ok(report)
    assert {c["kind"] for c in report.controllers.values()} == {"scripted"}
    assert report.feedback_checks["checked_observation"] > 0


def test_positive_town_society_with_probe_provider() -> None:
    setup, provider = _society()
    report = preflight(setup, protocol="current", expected=expected_controllers("society"),
                       provider_prompts=provider, seed=SEED)
    assert report.ok, report.problems
    assert report.run_verdict["verdict"] == "valid"
    _acting_feedback_ok(report)
    assert set(report.first_actions) == set(setup.agents)
    # every delivered outcome was checked against the next rendered model input
    assert report.feedback_checks["checked_rendered"] == report.feedback_checks["delivered"] > 0
    assert "RENDERED_INPUT_UNCHECKED" not in report.codes("warning")
    ctl = report.controllers["commander"]
    assert (ctl["kind"], ctl["model"], ctl["mode"], ctl["fallback"]) == (
        "llm", "qwen3.5-plus", "json", None)
    # the escalation was answered and its outcome reached its sender
    assert report.run_verdict["counts"]["outcomes"] > 0


@pytest.mark.parametrize("arm", ["swarm", "solo"])
def test_positive_town_direct_dispatch_arms(arm: str) -> None:
    provider = probe_provider_for_town()
    setup = build_arm(arm, SEED, provider)
    report = preflight(setup, protocol="current", expected=expected_controllers(arm),
                       provider_prompts=provider, seed=SEED)
    assert report.ok, report.problems
    assert all(f["outcome"]["status"] == "applied" for f in report.first_actions.values())


def test_report_is_deterministic() -> None:
    dicts = []
    for _ in range(2):
        setup, provider = _society()
        dicts.append(json.dumps(preflight(setup, protocol="current", provider_prompts=provider,
                                          expected=expected_controllers("society"),
                                          seed=SEED).to_dict(), sort_keys=True))
    assert dicts[0] == dicts[1]


def test_without_prompts_rendered_inputs_are_reported_unchecked() -> None:
    setup, _provider = _society()
    report = preflight(setup, protocol="current", seed=SEED)
    assert "RENDERED_INPUT_UNCHECKED" in report.codes("warning")


# ---------------------------------------------------------------------------
# Broken 1: legacy protocol
# ---------------------------------------------------------------------------


def test_legacy_bilateral_outcome_never_reaches_its_sender() -> None:
    setup, provider = _society(PROTOCOL_LEGACY)
    report = preflight(setup, protocol="legacy", provider_prompts=provider, seed=SEED)
    assert not report.ok
    assert "MISSING_FEEDBACK" in report.codes()
    entry = next(p for p in report.problems if p["code"] == "MISSING_FEEDBACK")
    assert entry["source"] == "run" and entry["pointers"][0]["agent"] == "comms"


def test_legacy_unaddressed_escalation_is_unrouted() -> None:
    setup, provider = _society(PROTOCOL_LEGACY, addressed=False)
    report = preflight(setup, protocol="legacy", provider_prompts=provider, seed=SEED)
    assert not report.ok
    assert "UNROUTED" in report.codes()


def test_current_unaddressed_escalation_is_refused_with_a_reason_not_unrouted() -> None:
    setup, provider = _society(addressed=False)
    report = preflight(setup, protocol="current", provider_prompts=provider, seed=SEED)
    assert "UNROUTED" not in report.codes()
    assert report.ok, report.problems


# ---------------------------------------------------------------------------
# Broken 2: silent substitution
# ---------------------------------------------------------------------------


def test_scripted_agents_where_models_were_intended() -> None:
    setup = build_arm("scripted", SEED, None)
    report = preflight(setup, protocol="current", expected=expected_controllers("society"),
                       seed=SEED)
    assert not report.ok
    assert "SILENT_SUBSTITUTION" in report.codes()
    subs = {p["agent"] for p in report.problems if p["code"] == "SILENT_SUBSTITUTION"}
    assert subs == set(setup.agents)
    assert "CONTROLLER_MISMATCH" in report.codes()  # also recorded in the probe's run.json


def test_a_different_model_than_intended() -> None:
    setup, provider = _society(role_models={"infrastructure": "qwen3.5-plus"})
    report = preflight(setup, protocol="current", expected=expected_controllers("society"),
                       provider_prompts=provider, seed=SEED)
    subs = [p for p in report.problems if p["code"] == "SILENT_SUBSTITUTION"]
    assert [p["agent"] for p in subs] == ["infrastructure"]
    assert "qwen3.5-flash" in subs[0]["detail"] and "qwen3.5-plus" in subs[0]["detail"]


def test_intent_matching_the_override_is_not_a_substitution() -> None:
    models = {"infrastructure": "qwen3.5-plus"}
    setup, provider = _society(role_models=models)
    report = preflight(setup, protocol="current",
                       expected=expected_controllers("society", models),
                       provider_prompts=provider, seed=SEED)
    assert report.ok, report.problems


def test_wrappers_are_unwrapped() -> None:
    setup = build_arm("scripted", SEED, None)
    inner = setup.agents["fire"]
    wrapped = SilencedAgent(GatedAgent(inner, at_tick=9), Silence("fire", from_tick=9))
    base, wrappers = unwrap_agent(wrapped)
    assert base is inner and wrappers == ["SilencedAgent", "GatedAgent"]


# ---------------------------------------------------------------------------
# Broken 3: an advertised action no seat of that role can ever execute
# ---------------------------------------------------------------------------


class StampParams(BaseModel):
    text: str = ""


class StampHandler(DecisionHandler):
    """Only the registrar may stamp — whatever the world looks like."""

    decision_type = "stamp"
    Params = StampParams

    def validate(self, world: Any, params: BaseModel) -> str | None:
        return None

    def authorize(self, world: Any, params: BaseModel, actor: str) -> str | None:
        return None if actor == "registrar" else f"{actor} may not stamp"

    def apply(self, world: Any, params: BaseModel, tick: int,
              rng: random.Random) -> list[WorldEvent]:
        world["stamps"] += 1
        return [WorldEvent(event_id=f"stamp-{tick}", tick=tick, kind="stamped")]


class OfficeSociety:
    def __init__(self, roster: dict[str, str], view: dict[str, Any] | None = None) -> None:
        self._roster = roster
        self._view = view or {}

    def agent_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._roster))

    def role_of(self, agent_id: str) -> str:
        return self._roster[agent_id]

    def build_view(self, world: Any, agent_id: str, tick: int) -> dict[str, Any]:
        return {"tick": tick, **self._view}

    def scheduled_events(self, world: Any, tick: int, rng: random.Random) -> list[WorldEvent]:
        return []

    def score(self, world: Any, tick: int) -> dict[str, float]:
        return {"stamps": float(world["stamps"])}

    def is_over(self, world: Any, tick: int) -> bool:
        return False

    def world_state(self, world: Any) -> dict[str, Any]:
        return dict(world)


class FnAgent(Agent):
    def __init__(self, agent_id: str, role: str, fn: Any = None) -> None:
        super().__init__(agent_id, role)
        self.fn = fn

    async def act(self, observation: Observation) -> AgentResponse:
        return self.fn(observation) if self.fn else AgentResponse(agent_id=self.agent_id)


def _stamper(agent: str) -> Any:
    def fn(obs: Observation) -> AgentResponse:
        return AgentResponse(agent_id=agent, decisions=(Decision(
            decision_id=f"{agent}-t{obs.tick}", agent_id=agent, decision_type="stamp"),))
    return fn


class OfficeSetup:
    def __init__(self, agents: dict[str, Agent], roles: dict[str, RoleSpec],
                 registry: DecisionRegistry, view: dict[str, Any] | None = None) -> None:
        self.world: dict[str, Any] = {"stamps": 0}
        self.agents = agents
        self.roles = roles
        self.registry = registry
        self.society = OfficeSociety({a: ag.role for a, ag in agents.items()}, view)
        self.resolver = DefaultResolver()
        self.default_timeout_s = 0.05


def _office(clerk_fn: Any = None, *, register: bool = True) -> OfficeSetup:
    reg = DecisionRegistry()
    if register:
        reg.register(StampHandler())
    roles = {
        "registrar": RoleSpec(name="registrar", allowed_decisions=("stamp",)),
        "clerk": RoleSpec(name="clerk", allowed_decisions=("stamp",)),  # advertised, never allowed
    }
    agents: dict[str, Agent] = {
        "registrar": FnAgent("registrar", "registrar", _stamper("registrar")),
        "clerk": FnAgent("clerk", "clerk", clerk_fn or _stamper("clerk")),
    }
    return OfficeSetup(agents, roles, reg)


def test_advertised_action_refused_to_the_role_in_every_state() -> None:
    report = preflight(_office(), protocol="current")
    unexec = [p for p in report.problems if p["code"] == "ADVERTISED_UNEXECUTABLE"]
    assert [p["agent"] for p in unexec] == ["clerk"]
    assert report.actions["clerk"]["advertised"]["stamp"]["rejected"] == {"authorize": 4}
    assert report.actions["registrar"]["advertised"]["stamp"]["applied"] == 4


def test_advertised_action_with_no_handler() -> None:
    report = preflight(_office(register=False), protocol="current")
    assert {"ADVERTISED_UNEXECUTABLE", "PROBE_FAILED"} <= report.codes()


# ---------------------------------------------------------------------------
# Controller failure and seats that never act
# ---------------------------------------------------------------------------


def test_controller_failure_vs_a_seat_that_never_acts() -> None:
    def boom(obs: Observation) -> AgentResponse:
        raise RuntimeError("controller crashed")

    setup = _office(clerk_fn=boom)
    setup.agents["idle"] = FnAgent("idle", "registrar")
    setup.society = OfficeSociety({a: ag.role for a, ag in setup.agents.items()})
    report = preflight(setup, protocol="current")
    failures = {p["agent"] for p in report.problems if p["code"] == "CONTROLLER_FAILURE"}
    assert failures == {"clerk"}
    idle = {w["agent"] for w in report.warnings if w["code"] == "NO_ACTION_IN_PROBE"}
    assert idle == {"idle"}
    assert "AGENT_FAILURE" in report.codes()  # the probe run itself is invalid


# ---------------------------------------------------------------------------
# Broken 4: rulings dropped before the controller sees them
# ---------------------------------------------------------------------------


class DropFeedback(Agent):
    """Strips rulings and rejections from the observation before the model sees it."""

    def __init__(self, base: Agent) -> None:
        super().__init__(base.agent_id, base.role)
        self.base = base

    async def act(self, observation: Observation) -> AgentResponse:
        return await self.base.act(observation.model_copy(update={"rulings": (),
                                                                  "rejections": ()}))

    def input_record(self) -> dict[str, Any] | None:
        return self.base.input_record()

    def pop_adapter_rejections(self) -> list[Any]:
        return self.base.pop_adapter_rejections()


def test_feedback_dropped_before_the_model_is_caught_in_the_rendered_input() -> None:
    setup, provider = _society()
    setup.agents["fire"] = DropFeedback(setup.agents["fire"])
    report = preflight(setup, protocol="current", provider_prompts=provider, seed=SEED)
    missing = [p for p in report.problems
               if p["code"] == "MISSING_FEEDBACK" and p["source"] == "probe"]
    assert [p["agent"] for p in missing] == ["fire"]
    # The kernel did deliver it: the run itself is clean, only the input was wrong.
    assert report.run_verdict["verdict"] == "valid"
    assert report.controllers["fire"]["wrappers"] == ["DropFeedback"]


# ---------------------------------------------------------------------------
# Broken 5: a reason whose actionable part is cut by the renderer
# ---------------------------------------------------------------------------


class VerboseResolver:
    """Pads every ruling's reason so its useful tail lands past the renderer's cap."""

    def __init__(self, base: Any) -> None:
        self._base = base
        self.name = "verbose"

    def resolve(self, world, tick, arbiter, answered, expired, rng):  # type: ignore[no-untyped-def]
        rulings, grants = self._base.resolve(world, tick, arbiter, answered, expired, rng)
        preamble = "Under the standing allocation policy, after review of all requests " * 4
        return [r.model_copy(update={"reason": preamble + (r.reason or "retry next tick")})
                for r in rulings], grants


def test_reason_cut_by_the_renderer_is_invisible() -> None:
    setup, provider = _society()
    setup.resolver = VerboseResolver(setup.resolver)
    report = preflight(setup, protocol="current", provider_prompts=provider, seed=SEED)
    assert "INVISIBLE_REASON" in report.codes()
    assert not report.ok


# ---------------------------------------------------------------------------
# Broken 6: a view that over-reports a pool
# ---------------------------------------------------------------------------


class OverReporting:
    """Wraps a Town society and shows repair crews the world does not have."""

    def __init__(self, base: Any) -> None:
        self._base = base

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    def build_view(self, world: Any, agent_id: str, tick: int) -> dict[str, Any]:
        view = self._base.build_view(world, agent_id, tick)
        view["pool_availability"] = {**view["pool_availability"], "repair_crew": 3}
        return view


def test_view_over_reporting_a_pool_is_an_inconsistent_resource_signal() -> None:
    setup = build_arm("scripted", SEED, None)
    setup.world.pools["repair_crew"].available = 0
    setup.world.pools["repair_crew"].total = 0
    setup.society = OverReporting(setup.society)
    report = preflight(setup, protocol="current", seed=SEED)
    assert "INCONSISTENT_RESOURCE_SIGNAL" in report.codes()
    sig = report.resource_signals[0]
    assert (sig["agent"], sig["resource"], sig["shown"]) == ("infrastructure", "repair_crew", 3)


def test_honest_view_has_no_resource_signal_problem() -> None:
    setup = build_arm("scripted", SEED, None)
    setup.world.pools["repair_crew"].available = 0
    setup.world.pools["repair_crew"].total = 0
    report = preflight(setup, protocol="current", seed=SEED)
    assert "INCONSISTENT_RESOURCE_SIGNAL" not in report.codes()


# ---------------------------------------------------------------------------
# Offline guarantee and CLI
# ---------------------------------------------------------------------------


def _cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    handlers = preflight_cmd.register(sub)
    args = parser.parse_args(argv)
    return handlers[args.command](args)


def test_preflight_needs_no_credentials_and_no_network(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    real_socket = socket.socket

    def no_network(family: Any = socket.AF_INET, *args: Any, **kwargs: Any) -> Any:
        # asyncio's event loop wakes itself through a local AF_UNIX socket pair;
        # anything that could reach a host is refused.
        if family != socket.AF_UNIX:
            raise AssertionError(f"preflight opened a network socket ({family!r})")
        return real_socket(family, *args, **kwargs)

    def no_connection(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("preflight opened a network connection")

    monkeypatch.setattr(socket, "socket", no_network)
    monkeypatch.setattr(socket, "create_connection", no_connection)
    for arm in ("society", "swarm", "solo", "scripted"):
        assert _cli(["preflight", "--arm", arm]) == 0, capsys.readouterr().out
    assert "preflight OK" in capsys.readouterr().out


def test_cli_exit_codes(capsys: pytest.CaptureFixture[str]) -> None:
    assert _cli(["preflight", "--arm", "society", "--protocol", "legacy"]) == 1
    assert "MISSING_FEEDBACK" in capsys.readouterr().out
    assert _cli(["preflight", "--arm", "scripted", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True and data["run_verdict"]["verdict"] == "valid"
    assert _cli(["preflight", "--domain", "no-such-domain"]) == 2
    assert "cannot build" in capsys.readouterr().err


def test_cli_role_model_override_is_reflected_in_the_intent(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = _cli(["preflight", "--arm", "society", "--role-model",
               "infrastructure=qwen3.5-plus", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert rc == 0, data["problems"]
    assert data["controllers"]["infrastructure"]["model"] == "qwen3.5-plus"


def test_registered_in_the_cli() -> None:
    from aftershock.commands import COMMAND_MODULES

    assert "preflight" in COMMAND_MODULES
