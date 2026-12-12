"""Arm factory for the benchmark harness.

Four arms run identical seeded worlds so results are directly comparable:
  scripted — six heuristic agents + TownResolver  ($0, the baseline)
  solo     — one qwen3-max LLMAgent + DefaultResolver
  swarm    — five qwen3.5-flash LLMAgents + DefaultResolver (direct dispatch)
  society  — six qwen3.5-flash/plus LLMAgents + TownResolver (auction protocol)

build_arm is the single entry point used by bench.py and the CLI.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aftershock.kernel.agents import Agent, ScriptedAgent
from aftershock.kernel.negotiation import DefaultResolver
from aftershock.kernel.registry import DecisionRegistry
from aftershock.kernel.roles import RoleSpec, load_roles
from aftershock.kernel.versions import PROTOCOL_CURRENT
from aftershock.llm.agent import LLMAgent
from aftershock.llm.contract import decision_contract
from aftershock.llm.digest import render_observation
from aftershock.ownership import POLICY_COMMANDER, POLICY_PEER
from aftershock.town.counterfactual import GatedAgent, Intervention, SwitchingResolver
from aftershock.town.decisions import register_all
from aftershock.town.doctrine import doctrine_blocks, load_doctrine
from aftershock.town.heuristics import (
    CommanderScripted,
    CommsScripted,
    FireScripted,
    InfraScripted,
    MedicalScripted,
    RescueScripted,
)
from aftershock.town.owned_work import (
    TAKEOVER_COMMANDER,
    TAKEOVER_COMMANDER_DECLARED,
    TAKEOVER_NONE,
    TAKEOVER_PEER,
    TAKEOVER_PLAYBOOK,
    OwnedWorkAgent,
    TakeoverPolicy,
)
from aftershock.town.prompts import (  # noqa: E402
    DECISION_DOCS_DIRECT,
    TOWN_ID_HINT,
    build_llm_agents,
)
from aftershock.town.scenario import ScenarioPack, town_from_scenario
from aftershock.town.society import TownResolver, TownSociety
from aftershock.town.state import TownState, new_town
from aftershock.town.work import (
    OwnershipOptions,
    attach_work,
    extend_envelopes,
    register_ownership_handlers,
)

ARMS = ("scripted", "solo", "swarm", "society")

_TOWN_DIR = Path(__file__).parent


# ---------------------------------------------------------------------------
# ArmSetup dataclass
# ---------------------------------------------------------------------------


@dataclass
class ArmSetup:
    world: TownState
    society: Any  # Society protocol
    agents: dict[str, Agent]
    registry: DecisionRegistry
    roles: dict[str, RoleSpec]
    resolver: Any  # Resolver protocol
    default_timeout_s: float


# ---------------------------------------------------------------------------
# build_arm
# ---------------------------------------------------------------------------


def build_arm(
    arm: str,
    seed: int,
    provider: Any | None,
    lessons: list[str] | None = None,
    scenario: ScenarioPack | None = None,
    society_tools: bool = False,
    seed_sampler: bool = False,
    pool_sizes: dict[str, int] | None = None,
    doctrine: bool = True,
    role_models: dict[str, str] | None = None,
    contract_trim: bool = True,
    intervention: Intervention | None = None,
    protocol: str = PROTOCOL_CURRENT,
    ownership: OwnershipOptions | None = None,
) -> ArmSetup:
    """Build all components for one (arm, seed) benchmark cell.

    Args:
        arm:      one of ARMS ("scripted", "solo", "swarm", "society")
        seed:     the scenario seed passed to new_town and Engine
        provider: a Provider instance for LLM arms; None for scripted.
                  Passing None for an LLM arm raises ValueError.
        lessons:  optional lesson strings from a prior AAR memory loop.
                  Only accepted for the society arm; all other arms raise
                  ValueError to enforce the bench fairness invariant (benchmark
                  arms must run memory-free so comparisons measure architecture,
                  not accumulated hints).
        scenario: optional validated ScenarioPack. When given, the world is built
                  from the pack (districts/pools/timeline from real data) via
                  town_from_scenario(scenario, seed); otherwise new_town(seed).
                  `seed` keeps its meaning for every other rng_for stream + replay.
        seed_sampler: M1 opt-in (CLI --seed-sampler). When True, LLM arms thread
                  the engine seed into a deterministic per-tick provider seed
                  (see llm.agent.sample_seed). No effect on the scripted arm.
        pool_sizes: D2 opt-in (CLI --pools). An override merged onto POOL_SIZES to
                  harden the synthetic world. Ignored on the scenario path (a pack
                  defines its own pools). None reproduces the canonical world.
        doctrine: when True (default) the LLM arms (society/swarm/solo) receive their
                  doctrine prompt blocks — byte-identical to the published behaviour.
                  When False the doctrine layer is dropped for those arms, giving the
                  doctrine-naive control for the doctrine on/off ablation
                  (FIELD-NOTES §11). No effect on the scripted arm (it has no prompts).
        role_models: optional {role: model} override for the LLM arms (CLI
                  --role-model). None (default) keeps each role's YAML model — the
                  cost-optimal published mix. Enables operating modes like the §20
                  high-conformance infra bump (infrastructure=qwen3.5-plus). No effect
                  on the scripted arm.
        contract_trim: when True (default) the JSON-mode LLM arms (society/swarm/solo)
                  render the FIELD-NOTES §21 cost-trimmed decision contract —
                  byte-identical to the published behaviour. When False they render the
                  pre-§21 verbose contract (the untrimmed control for the contract
                  on/off ablation, FIELD-NOTES §21). Δ = trimmed − untrimmed. No effect
                  on the scripted arm (it has no prompts).
        protocol: the society protocol version (``aftershock.kernel.versions``)
                  the LLM arms' prompts, tool schemas and adapters are built for.
                  ``PROTOCOL_LEGACY`` reproduces the published prompts byte-for-byte.
                  No effect on the scripted arm.
        ownership: the opt-in ownership layer (``aftershock.town.work``), scripted
                  arm only. ``None`` (default) adds no ledger, no view keys and no
                  decision types, so every recorded byte is unchanged. When given,
                  the world owns an ownership ledger, the four ownership decision
                  types are registered, envelopes are extended programmatically and
                  every scripted agent runs under :class:`OwnedWorkAgent` with the
                  takeover policy the options select.

    Returns:
        ArmSetup with fully wired world, society, agents, registry, roles,
        resolver, and default_timeout_s.
    """
    if arm not in ARMS:
        raise ValueError(f"unknown arm {arm!r}; valid: {ARMS}")

    if lessons is not None and arm != "society":
        raise ValueError(
            f"lessons are only accepted for arm 'society'; got arm={arm!r}. "
            "The bench fairness invariant requires all other arms to run memory-free."
        )

    if ownership is not None and arm != "scripted":
        raise ValueError(
            f"the ownership layer is implemented for the scripted arm only; got arm={arm!r}"
        )

    if arm != "scripted" and provider is None:
        raise ValueError(
            f"arm {arm!r} requires a Provider — set DASHSCOPE_API_KEY and pass a provider"
        )

    world = (
        town_from_scenario(scenario, seed)
        if scenario
        else new_town(seed, pool_sizes=pool_sizes)
    )
    registry = DecisionRegistry()
    register_all(registry)

    # M1: the engine seed only flows to the LLM agents when the sampler is on.
    engine_seed = seed if seed_sampler else None

    if arm == "scripted":
        setup = _build_scripted(world, registry, seed)
    elif arm == "society":
        setup = _build_society(
            world, registry, seed, provider, lessons=lessons, use_tools=society_tools,
            engine_seed=engine_seed, doctrine=doctrine, role_models=role_models,
            contract_trim=contract_trim, protocol=protocol,
        )
    elif arm == "swarm":
        setup = _build_swarm(
            world, registry, seed, provider, engine_seed=engine_seed, doctrine=doctrine,
            role_models=role_models, contract_trim=contract_trim, protocol=protocol,
        )
    elif arm == "solo":
        setup = _build_solo(
            world, registry, seed, provider, engine_seed=engine_seed, doctrine=doctrine,
            role_models=role_models, contract_trim=contract_trim, protocol=protocol,
        )
    else:
        raise ValueError(f"unhandled arm {arm!r}")  # unreachable

    if ownership is not None:
        setup = _apply_ownership(setup, ownership)
    if intervention is not None:
        setup = _apply_intervention(setup, intervention)
    return setup


def takeover_for(options: OwnershipOptions) -> TakeoverPolicy:
    """The programmed takeover policy an ownership configuration selects.

    ``fixed`` and ``auto_timeout``: none (in B the world's timer reassigns).
    ``commander``: the commander assigns (declared order only when constrained).
    ``peer``: every qualified non-owner claims at ``status_age >= T``; with a
    playbook, the playbook supplies ``T`` and the claim order.
    """
    if options.policy == POLICY_COMMANDER:
        kind = TAKEOVER_COMMANDER_DECLARED if options.commander_constrained else TAKEOVER_COMMANDER
        return TakeoverPolicy(kind, options.timeout_ticks)
    if options.policy == POLICY_PEER:
        if options.playbook is not None:
            return TakeoverPolicy(
                TAKEOVER_PLAYBOOK, int(options.playbook["status_timeout_ticks"])
            )
        return TakeoverPolicy(TAKEOVER_PEER, options.timeout_ticks)
    return TakeoverPolicy(TAKEOVER_NONE, options.timeout_ticks)


def _apply_ownership(setup: ArmSetup, options: OwnershipOptions) -> ArmSetup:
    """Switch the scripted arm onto the ownership layer."""
    attach_work(setup.world, options)
    register_ownership_handlers(setup.registry)
    setup.roles = extend_envelopes(setup.roles)
    takeover = takeover_for(options)
    agents: dict[str, Agent] = {}
    for agent_id in sorted(setup.agents):
        base = setup.agents[agent_id]
        native = None if agent_id == "infrastructure" else base
        if native is not None and not isinstance(native, ScriptedAgent):
            raise ValueError(f"agent {agent_id!r} is not scripted")
        agents[agent_id] = OwnedWorkAgent(agent_id, base.role, native, takeover)
    setup.agents = agents
    return setup


def _apply_intervention(setup: ArmSetup, intervention: Intervention) -> ArmSetup:
    """Wrap the arm's resolver/agents for a counterfactual run.

    ``none`` and ``inject_event`` leave the wiring untouched (inject_event is
    scheduled by the runner via society.inject_event); ``drop_protocol`` swaps the
    resolver at the branch tick; ``kill_agent`` gates the named agent.
    """
    if intervention.kind in ("none", "inject_event"):
        return setup
    if intervention.kind == "drop_protocol":
        setup.resolver = SwitchingResolver(setup.resolver, intervention.at_tick)
        return setup
    if intervention.kind == "kill_agent":
        target = intervention.target
        if target not in setup.agents:
            raise ValueError(
                f"kill_agent target {target!r} not in roster {sorted(setup.agents)}"
            )
        setup.agents[target] = GatedAgent(setup.agents[target], intervention.at_tick)
        return setup
    raise ValueError(f"unhandled intervention kind {intervention.kind!r}")  # unreachable


# ---------------------------------------------------------------------------
# Per-arm builders
# ---------------------------------------------------------------------------


def _build_scripted(
    world: TownState,
    registry: DecisionRegistry,
    seed: int,  # noqa: ARG001 — kept for uniform signature
) -> ArmSetup:
    roles = load_roles(_TOWN_DIR / "roles")
    # Default six-role roster: role name == agent id
    _six = ("commander", "comms", "fire", "infrastructure", "medical", "rescue")
    roster = {aid: aid for aid in _six}
    # max_ticks is intentionally omitted: the engine loop (`while tick < max_ticks`)
    # is the sole tick-budget bound. TownSociety.is_over() is checked by the engine
    # for mission-complete early exits only; it does not need the tick budget here.
    society = TownSociety(roster=roster)
    agents: dict[str, Agent] = {
        "commander": CommanderScripted("commander", "commander"),
        "medical": MedicalScripted("medical", "medical"),
        "rescue": RescueScripted("rescue", "rescue"),
        "fire": FireScripted("fire", "fire"),
        "infrastructure": InfraScripted("infrastructure", "infrastructure"),
        "comms": CommsScripted("comms", "comms"),
    }
    return ArmSetup(
        world=world,
        society=society,
        agents=agents,
        registry=registry,
        roles=roles,
        resolver=TownResolver(),
        default_timeout_s=5.0,
    )


def _build_society(
    world: TownState,
    registry: DecisionRegistry,
    seed: int,  # noqa: ARG001
    provider: Any,
    lessons: list[str] | None = None,
    use_tools: bool = False,
    engine_seed: int | None = None,
    doctrine: bool = True,
    role_models: dict[str, str] | None = None,
    contract_trim: bool = True,
    protocol: str = PROTOCOL_CURRENT,
) -> ArmSetup:
    roles = load_roles(_TOWN_DIR / "roles")
    _six = ("commander", "comms", "fire", "infrastructure", "medical", "rescue")
    roster = {aid: aid for aid in _six}
    society = TownSociety(roster=roster)
    agents = build_llm_agents(
        roles, provider, lessons=lessons, arm="society", force_tools=use_tools,
        engine_seed=engine_seed, doctrine=doctrine, role_models=role_models,
        contract_trim=contract_trim, protocol=protocol,
    )
    return ArmSetup(
        world=world,
        society=society,
        agents=agents,
        registry=registry,
        roles=roles,
        resolver=TownResolver(),
        default_timeout_s=45.0,
    )


def _build_swarm(
    world: TownState,
    registry: DecisionRegistry,
    seed: int,  # noqa: ARG001
    provider: Any,
    engine_seed: int | None = None,
    doctrine: bool = True,
    role_models: dict[str, str] | None = None,
    contract_trim: bool = True,
    protocol: str = PROTOCOL_CURRENT,
) -> ArmSetup:
    roles = load_roles(_TOWN_DIR / "roles_swarm")
    # Roster: agent_id == role name for the five swarm roles
    roster = {name: name for name in roles}
    society = TownSociety(roster=roster)
    # Load doctrine once; failure raises at build time. doctrine=False (the ablation
    # control) drops the layer wholesale — no load, no blocks (FIELD-NOTES §11).
    rules = load_doctrine() if doctrine else []
    agents: dict[str, Agent] = {}
    for agent_id, role in roles.items():
        blocks = doctrine_blocks(rules, role=agent_id, arm="swarm")
        if blocks:
            role = role.model_copy(
                update={"system_prompt": role.system_prompt + "\n\n" + blocks}
            )
        # --role-model override (e.g. §20 operating mode); default keeps the YAML model.
        if role_models and agent_id in role_models:
            role = role.model_copy(update={"model": role_models[agent_id]})
        contract = decision_contract(
            allowed=role.allowed_decisions,
            decision_docs=DECISION_DOCS_DIRECT,
            proposal_docs={},  # swarm has no proposals — decisions-only contract
            trim=contract_trim,
            protocol=protocol,
            id_hint=TOWN_ID_HINT,
        )
        agents[agent_id] = LLMAgent(
            agent_id=agent_id,
            role=role,
            provider=provider,
            contract=contract,
            engine_seed=engine_seed,
            protocol=protocol,
            renderer=render_observation,
        )
    return ArmSetup(
        world=world,
        society=society,
        agents=agents,
        registry=registry,
        roles=roles,
        resolver=DefaultResolver(),
        default_timeout_s=45.0,
    )


def _build_solo(
    world: TownState,
    registry: DecisionRegistry,
    seed: int,  # noqa: ARG001
    provider: Any,
    engine_seed: int | None = None,
    doctrine: bool = True,
    role_models: dict[str, str] | None = None,
    contract_trim: bool = True,
    protocol: str = PROTOCOL_CURRENT,
) -> ArmSetup:
    roles = load_roles(_TOWN_DIR / "roles_solo")
    solo_role = roles["solo"]
    roster = {"solo": "solo"}
    society = TownSociety(roster=roster)
    # Load doctrine once; failure raises at build time. doctrine=False (the ablation
    # control) drops the layer wholesale — no load, no blocks (FIELD-NOTES §11).
    rules = load_doctrine() if doctrine else []
    blocks = doctrine_blocks(rules, role="solo", arm="solo")
    if blocks:
        solo_role = solo_role.model_copy(
            update={"system_prompt": solo_role.system_prompt + "\n\n" + blocks}
        )
    # --role-model override (e.g. §20 operating mode); default keeps the YAML model.
    if role_models and "solo" in role_models:
        solo_role = solo_role.model_copy(update={"model": role_models["solo"]})
    contract = decision_contract(
        allowed=solo_role.allowed_decisions,
        decision_docs=DECISION_DOCS_DIRECT,
        proposal_docs={},  # solo has no proposals — decisions-only contract
        trim=contract_trim,
        protocol=protocol,
        id_hint=TOWN_ID_HINT,
    )
    agents: dict[str, Agent] = {
        "solo": LLMAgent(
            agent_id="solo",
            role=solo_role,
            provider=provider,
            contract=contract,
            engine_seed=engine_seed,
            protocol=protocol,
            renderer=render_observation,
        )
    }
    return ArmSetup(
        world=world,
        society=society,
        agents=agents,
        registry=registry,
        roles=roles,
        resolver=DefaultResolver(),
        default_timeout_s=90.0,
    )
