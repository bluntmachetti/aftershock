"""Test helpers for the order-release domain (not a test module)."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Callable
from pathlib import Path
from typing import Any

from aftershock.enterprise.actions import build_registry
from aftershock.enterprise.domain import DOMAIN
from aftershock.enterprise.state import EnterpriseWorld, new_world, world_state
from aftershock.kernel.agents import Agent, ScriptedAgent
from aftershock.kernel.engine import Engine
from aftershock.kernel.protocol import AgentResponse, Decision, Observation, WorldEvent
from aftershock.kernel.recorder import Recorder, digest
from aftershock.kernel.registry import DecisionRegistry

REGISTRY: DecisionRegistry = build_registry()


def world(scenario: str = "integrity-shared", seed: int = 11, policy: str = "fixed"
          ) -> EnterpriseWorld:
    return new_world(scenario, seed, ownership_policy=policy)


def wdigest(w: EnterpriseWorld) -> str:
    return digest(world_state(w))


def check(w: EnterpriseWorld, actor: str, decision_type: str, **params: Any) -> str | None:
    """The kernel's validate-at-apply check (no role envelope) — reason or None."""
    dec = Decision(decision_id="t", agent_id=actor, decision_type=decision_type, params=params)
    _params, reason, _stage = REGISTRY.validate_staged(w, dec, None)
    return reason


def do(w: EnterpriseWorld, actor: str, decision_type: str, **params: Any) -> list[WorldEvent]:
    """Validate then apply one decision as ``actor`` at ``w.tick``; fail on rejection."""
    dec = Decision(decision_id="t", agent_id=actor, decision_type=decision_type, params=params)
    parsed, reason, _stage = REGISTRY.validate_staged(w, dec, None)
    assert reason is None, reason
    return REGISTRY.apply(w, dec, parsed, w.tick, random.Random(0))


class Planned(ScriptedAgent):
    """A seat that emits whatever a test planned for each tick."""

    def __init__(self, agent_id: str,
                 plan: Callable[[Observation], AgentResponse] | None = None) -> None:
        super().__init__(agent_id, agent_id)
        self._plan = plan

    def act_sync(self, observation: Observation) -> AgentResponse:
        if self._plan is None:
            return AgentResponse(agent_id=self.agent_id)
        return self._plan(observation)


def engine_for(
    tmp: Path, *, scenario: str = "integrity-shared", seed: int = 11,
    controller: str = "reference", options: dict[str, Any] | None = None,
    agents: dict[str, Agent] | None = None, record_observations: bool = False,
    mutate: Callable[[EnterpriseWorld], None] | None = None,
) -> tuple[Engine, Any]:
    """An engine over a real domain build; ``agents`` replaces some seats."""
    setup = DOMAIN.build(scenario=scenario, controller=controller, seed=seed, options=options)
    if mutate is not None:
        mutate(setup.world)
    seats = dict(setup.agents)
    seats.update(agents or {})
    recorder = Recorder(tmp, "run", {}, record_observations=record_observations)
    engine = Engine(
        world=setup.world, society=setup.society, agents=seats, registry=setup.registry,
        roles=setup.roles, resolver=setup.resolver, recorder=recorder, seed=seed,
        max_ticks=40, agent_timeout_s=5.0,
    )
    return engine, setup


def step(engine: Engine, tick: int) -> Any:
    return asyncio.run(engine.step(tick))
