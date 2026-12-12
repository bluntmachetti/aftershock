"""Model-backed order-release seats and role-level model selection.

:func:`live_seats` builds an :class:`~aftershock.llm.agent.LLMAgent` for each chosen
role; :func:`seat_factory` returns a ``run_domain(agent_factory=...)`` hook that
replaces ONLY those roles and leaves every other seat exactly as the domain built
it (the scripted reference seats). A replaced seat that the domain had wrapped in a
scheduled intervention is wrapped again in the same intervention, so choosing a
model for a seat never changes the experiment's schedule. Model-backed and scripted
seats go through the same kernel path, validation and evidence.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from aftershock.domains import DomainSetup
from aftershock.enterprise import constants as C
from aftershock.enterprise.actions import ROLE_DECISIONS
from aftershock.enterprise_llm.prompts import contract_for, prompt_sha256, system_prompt
from aftershock.enterprise_llm.render import render_enterprise
from aftershock.interventions import SilencedAgent
from aftershock.kernel.agents import Agent
from aftershock.kernel.roles import RoleSpec
from aftershock.kernel.versions import PROTOCOL_CURRENT
from aftershock.llm.agent import LLMAgent
from aftershock.llm.provider import Provider

DEFAULT_TEMPERATURE = 0.2


def resolve_role_models(
    roles: Iterable[str], role_models: Mapping[str, str], default_model: str | None = None
) -> dict[str, str]:
    """{role: model} for the chosen roles; unknown roles or a role with no model refuse."""
    chosen = list(dict.fromkeys(roles))
    unknown = sorted(set(chosen) - set(C.ROLES))
    if unknown:
        raise ValueError(f"unknown role(s) {unknown}; roles: {list(C.ROLES)}")
    stray = sorted(set(role_models) - set(chosen))
    if stray:
        raise ValueError(f"a model is given for role(s) {stray} that are not model-backed")
    out: dict[str, str] = {}
    for role in chosen:
        model = role_models.get(role) or default_model
        if not model:
            raise ValueError(f"no model chosen for role {role!r}")
        out[role] = model
    return out


def live_seats(
    roles: Iterable[str],
    role_models: Mapping[str, str],
    provider: Provider,
    protocol: str = PROTOCOL_CURRENT,
    *,
    temperature: float = DEFAULT_TEMPERATURE,
) -> dict[str, LLMAgent]:
    """One model-backed seat per role in ``roles``, each on its own model."""
    models = resolve_role_models(roles, role_models)
    seats: dict[str, LLMAgent] = {}
    for role, model in models.items():
        spec = RoleSpec(
            name=role,
            display_name=C.ROLE_DISPLAY_NAMES[role],
            allowed_decisions=ROLE_DECISIONS[role],
            system_prompt=system_prompt(role),
            model=model,
            temperature=temperature,
        )
        seats[role] = LLMAgent(
            role, spec, provider, contract_for(role, protocol),
            protocol=protocol, renderer=render_enterprise,
        )
    return seats


def seat_factory(
    roles: Iterable[str],
    role_models: Mapping[str, str],
    provider: Provider,
    protocol: str = PROTOCOL_CURRENT,
    *,
    temperature: float = DEFAULT_TEMPERATURE,
) -> Callable[[DomainSetup], dict[str, Agent]]:
    """A ``run_domain(agent_factory=...)`` hook replacing only the chosen roles."""
    models = resolve_role_models(roles, role_models)

    def factory(setup: DomainSetup) -> dict[str, Agent]:
        replaced = live_seats(models, models, provider, protocol, temperature=temperature)
        agents: dict[str, Agent] = dict(setup.agents)
        for role, seat in replaced.items():
            if role not in agents:
                raise ValueError(f"role {role!r} is not a seat of this setup")
            existing = agents[role]
            if isinstance(existing, SilencedAgent):
                agents[role] = SilencedAgent(seat, existing.silence)
            else:
                agents[role] = seat
        return agents

    return factory


def intended_controllers(
    role_models: Mapping[str, str], roles: Iterable[str] = C.ROLES, *,
    protocol: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Seat -> {"kind", "model"} intent: ``llm`` for chosen roles, ``scripted`` otherwise.

    With ``protocol`` a model-backed seat's intent also names the hash of the system
    prompt it must be built with, so a seat on another prompt is not the intended one.
    """
    out: dict[str, dict[str, Any]] = {}
    for role in sorted(roles):
        if role not in role_models:
            out[role] = {"kind": "scripted", "model": None}
            continue
        out[role] = {"kind": "llm", "model": role_models[role]}
        if protocol is not None:
            out[role]["prompt_sha256"] = prompt_sha256(role, protocol)
    return out


def controller_plan(
    role_models: Mapping[str, str], protocol: str = PROTOCOL_CURRENT
) -> dict[str, dict[str, Any]]:
    """Per seat: kind, model and prompt hash (model-backed) or ``scripted``."""
    return {
        role: (
            {"kind": "llm", "model": role_models[role],
             "prompt_sha256": prompt_sha256(role, protocol)}
            if role in role_models else {"kind": "scripted"}
        )
        for role in C.ROLES
    }
