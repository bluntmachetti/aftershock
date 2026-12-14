"""Prompt documentation and LLM agent factory for the town society.

DECISION_DOCS        — one usage line per registered decision type (auction-framed; for
                       society arm where dispatch is auction-granted only).
DECISION_DOCS_DIRECT — same decision types but dispatch is documented as directly usable;
                       for swarm/solo arms where agents dispatch without an auction.
PROPOSAL_DOCS        — one usage line per ProposalKind value (four total).
PROPOSAL_DOCS_CURRENT — the same four lines under the current protocol, each stating
                       its addressing rule (who goes in ``recipient``).
build_llm_agents     — constructs six LLMAgents for the town society.
"""

from __future__ import annotations

from aftershock.kernel.agents import Agent
from aftershock.kernel.roles import RoleSpec
from aftershock.kernel.versions import PROTOCOL_CURRENT, PROTOCOL_LEGACY
from aftershock.llm.agent import LLMAgent
from aftershock.llm.contract import decision_contract
from aftershock.llm.digest import render_observation
from aftershock.llm.provider import Provider
from aftershock.town.decisions import (
    BroadcastParams,
    RecallParams,
    RepairRoadParams,
    SetPriorityParams,
)
from aftershock.town.doctrine import Rule, doctrine_blocks, load_doctrine
from aftershock.town.tool_contract import (
    build_role_tools,
    map_tool_calls,
    tool_contract,
)

# ---------------------------------------------------------------------------
# Decision documentation (one line per handler registered in decisions.py)
# ---------------------------------------------------------------------------

DECISION_DOCS: dict[str, str] = {
    # NOTE: 'dispatch' is intentionally documented here but never included in any role's
    # allowed_decisions — dispatch is auction-granted only (decisions.py:10-12) and
    # decision_contract() filters by allowed, so this string never reaches an agent prompt.
    # Do NOT add 'dispatch' to a role's allowed_decisions; that would let agents bypass
    # the auction.  The doc string is kept for completeness (test_prompts.py:33-34 pins the
    # full DECISION_DOCS key set).
    "dispatch": (
        "dispatch {mission_id, resource, qty}: move pool resources to a mission — "
        "auction-granted only; agents must use resource_request proposals instead of issuing "
        "dispatch decisions directly"
    ),
    "recall": (
        "recall {mission_id, resource, qty}: return assigned resources from a mission back "
        "to the shared pool when they are no longer needed"
    ),
    "set_priority": (
        "set_priority {mission_id, priority 0-10}: set a mission's auction priority; "
        "higher priority wins resource_request auctions over lower-priority missions"
    ),
    "repair_road": (
        "repair_road {district_id}: consume one repair_crew for several ticks to unblock "
        "a road, restoring full-speed dispatch to that district"
    ),
    "broadcast": (
        "broadcast {message <= 280 chars}: transmit a public message that reduces panic "
        "by 0.1; keep messages calm and specific"
    ),
}

# ---------------------------------------------------------------------------
# Direct-dispatch decision documentation (swarm / solo arms)
#
# Identical to DECISION_DOCS except dispatch is documented as directly usable
# (move qty of resource from the pool to a mission you can see).  The other
# four lines are shared copy for consistency, but dispatch is the key change.
# ---------------------------------------------------------------------------

DECISION_DOCS_DIRECT: dict[str, str] = {
    "dispatch": (
        "dispatch {mission_id, resource, qty}: move qty of resource from the pool to a "
        "mission you can see — check pool availability first; rejected if pool lacks units"
    ),
    "recall": (
        "recall {mission_id, resource, qty}: return assigned resources from a mission back "
        "to the shared pool when they are no longer needed"
    ),
    "set_priority": (
        "set_priority {mission_id, priority 0-10}: set a mission's priority; "
        "higher priority missions should receive resources first"
    ),
    "repair_road": (
        "repair_road {district_id}: consume one repair_crew for several ticks to unblock "
        "a road, restoring full-speed dispatch to that district"
    ),
    "broadcast": (
        "broadcast {message <= 280 chars}: transmit a public message that reduces panic "
        "by 0.1; keep messages calm and specific"
    ),
}

# ---------------------------------------------------------------------------
# Proposal documentation (one line per ProposalKind value)
# ---------------------------------------------------------------------------

PROPOSAL_DOCS: dict[str, str] = {
    "resource_request": (
        "resource_request body {mission_id, resource, qty, urgency 1-10}: bid for a "
        "contested resource; the auction ranks by priority, severity, deadline, urgency — "
        "if outbid, the ruling names what won, so reassess before re-bidding"
    ),
    "task_handoff": (
        "task_handoff: hand a task to a recipient agent; set recipient to their agent_id"
    ),
    "escalation": (
        "escalation body {mission_id, why}: alert the commander a mission needs "
        "command attention — when deadline pressure is high and staffing far below need"
    ),
    "info_share": (
        "info_share: broadcast situational info to all agents; no recipient, auto-accepted "
        "by the kernel — never grants resources"
    ),
}

# Pre-§21 verbose proposal-doc descriptions, recovered byte-for-byte from 33fe876^.
# Used as the untrimmed control for the contract on/off ablation: build_llm_agents
# selects this map when contract_trim=False so Δ = trimmed − untrimmed isolates the
# §21 cost trim (FIELD-NOTES §21). The trimmed PROPOSAL_DOCS above stays the default.
PROPOSAL_DOCS_VERBOSE: dict[str, str] = {
    "resource_request": (
        "resource_request body {mission_id, resource, qty, urgency 1-10}: bid in the "
        "contested-resource auction; the auction ranks bids by mission priority, severity, "
        "deadline, and urgency — if outbid the ruling names what won, so adjust urgency or "
        "reassess before re-bidding"
    ),
    "task_handoff": (
        "task_handoff: transfer responsibility for a task to a specific recipient agent; "
        "set recipient to the target agent_id"
    ),
    "escalation": (
        "escalation body {mission_id, why}: alert the commander that a mission needs "
        "command-level attention — use when deadline pressure is high and staffing is "
        "critically below requirements"
    ),
    "info_share": (
        "info_share: broadcast situational information to all other agents; no recipient "
        "needed, automatically accepted by the kernel — never grants resources"
    ),
}

# Current-protocol proposal docs. The kernel routes on ``recipient`` (resource_request
# must be null; info_share null broadcasts, an id sends a direct note; escalation and
# task_handoff REQUIRE a known agent id other than the sender), so each line states
# its rule in the same words the tool schema enforces. The published PROPOSAL_DOCS
# never told a model to set ``recipient`` on an escalation; under PROTOCOL_LEGACY
# they are still used byte-for-byte.
PROPOSAL_DOCS_CURRENT: dict[str, str] = {
    "resource_request": (
        "resource_request, recipient null, body {mission_id, resource, qty, urgency 1-10}:"
        " bid for a contested resource; the auction ranks by priority, severity,"
        " deadline, urgency — if outbid, the ruling names what won, so reassess before"
        " re-bidding"
    ),
    "task_handoff": (
        "task_handoff, recipient REQUIRED = agent_id taking the task,"
        " body {mission_id, why}: hand a task to that agent"
    ),
    "escalation": (
        "escalation, recipient REQUIRED = agent_id who should act (commander for"
        " command attention), body {mission_id, why}: use when deadline pressure is"
        " high and staffing far below need"
    ),
    "info_share": (
        "info_share, recipient null = all agents or one agent_id, body {message}:"
        " share situational info; auto-accepted — never grants resources"
    ),
}

# Current-protocol counterpart of PROPOSAL_DOCS_VERBOSE for the contract on/off
# ablation control (contract_trim=False): the verbose wording, with the same
# addressing rules as PROPOSAL_DOCS_CURRENT.
PROPOSAL_DOCS_VERBOSE_CURRENT: dict[str, str] = {
    "resource_request": (
        "resource_request, recipient null, body {mission_id, resource, qty, urgency"
        " 1-10}: bid in the contested-resource auction; the auction ranks bids by mission"
        " priority, severity, deadline, and urgency — if outbid the ruling names what"
        " won, so adjust urgency or reassess before re-bidding"
    ),
    "task_handoff": (
        "task_handoff, recipient REQUIRED = the agent_id taking the task, body"
        " {mission_id, why}: transfer responsibility for a task to that specific agent"
    ),
    "escalation": (
        "escalation, recipient REQUIRED = the agent_id who should act (the commander for"
        " command-level attention), body {mission_id, why}: use when deadline pressure is"
        " high and staffing is critically below requirements"
    ),
    "info_share": (
        "info_share, recipient null = all other agents or one agent_id for a direct note,"
        " body {message}: share situational information; automatically accepted by the"
        " kernel — never grants resources"
    ),
}


def proposal_docs_for(protocol: str, trim: bool = True) -> dict[str, str]:
    """The proposal-doc map for a protocol version and contract-trim setting."""
    if protocol == PROTOCOL_LEGACY:
        return PROPOSAL_DOCS if trim else PROPOSAL_DOCS_VERBOSE
    return PROPOSAL_DOCS_CURRENT if trim else PROPOSAL_DOCS_VERBOSE_CURRENT


# ---------------------------------------------------------------------------
# LLM agent factory
# ---------------------------------------------------------------------------

# The six agent IDs used by TownSociety (role name == agent id)
_TOWN_AGENT_IDS = ("commander", "comms", "fire", "infrastructure", "medical", "rescue")


# Town's wording for the shared output contract (llm.contract names no domain).
TOWN_ID_HINT = 'mission ids like "m3", resource names'
TOWN_CONTRACT_RULES: tuple[str, ...] = (
    "Resources are granted only through resource_request proposals, not dispatch decisions.",
)


def build_llm_agents(
    roles: dict[str, RoleSpec],
    provider: Provider,
    lessons: list[str] | None = None,
    arm: str = "society",
    _doctrine_rules: list[Rule] | None = None,
    force_tools: bool = False,
    engine_seed: int | None = None,
    doctrine: bool = True,
    role_models: dict[str, str] | None = None,
    contract_trim: bool = True,
    protocol: str = PROTOCOL_CURRENT,
) -> dict[str, Agent]:
    """Build one LLMAgent per town role, sharing the same provider instance.

    The contract is built once per role from DECISION_DOCS/PROPOSAL_DOCS filtered
    to the role's allowed_decisions.  Doctrine blocks (from doctrine.yaml) are
    inserted between the role system_prompt and the contract.

    When lessons are provided, the commander's system_prompt gains a final block:
    "LESSONS FROM PREVIOUS DISASTERS (apply where relevant):" + numbered lessons.
    Other roles are unchanged.

    Doctrine load failure raises at build time — a missing or malformed doctrine.yaml
    is a configuration error that must not be silently skipped.

    Args:
        roles: mapping loaded by load_roles() — must contain all six town roles.
        provider: a Provider instance (QwenProvider or MockProvider).
        lessons: optional list of lesson strings from a previous AAR memory loop.
                 Applied to the commander only; other roles are unaffected.
        arm: the benchmark arm name used to filter doctrine rules (default "society").
        _doctrine_rules: pre-loaded rules list; if None, load_doctrine() is called.
                         Exposed for testing only.
        force_tools: opt-in switch (CLI --society-tools). When True, every role is
                     built in native Qwen function-calling mode regardless of its
                     YAML default (which is JSON). Default False keeps JSON mode —
                     the cost-optimal default the published benchmark uses.
        engine_seed: M1 opt-in (CLI --seed-sampler). When set, every agent sends a
                     deterministic per-tick provider seed derived from this value;
                     None (default) sends no seed (legacy behaviour).
        doctrine: when True (default) each role's prompt gains its TEAM/ROLE
                  DOCTRINE blocks (byte-identical to the published behaviour). When
                  False the doctrine layer is omitted entirely (and doctrine.yaml is
                  not even loaded) — the doctrine-naive control for the doctrine
                  on/off ablation (FIELD-NOTES §11).
        role_models: optional {agent_id: model} override applied per role (CLI
                  --role-model). None (default) keeps every role's YAML model — the
                  cost-optimal published mix. Used for operating modes like the
                  high-conformance infra bump (FIELD-NOTES §20:
                  infrastructure=qwen3.5-plus). Keys not matching a town role are
                  ignored (so one override map can be reused across arms).
        contract_trim: when True (default) the JSON-mode decision contract is rendered
                  in the FIELD-NOTES §21 cost-trimmed form (compact JSON skeleton,
                  deduped Hard Rules) using the trimmed PROPOSAL_DOCS — byte-identical
                  to the published behaviour. When False the pre-§21 verbose contract is
                  rendered (multi-line skeleton + un-deduped Hard Rules) using
                  PROPOSAL_DOCS_VERBOSE — the untrimmed control for the contract on/off
                  ablation (FIELD-NOTES §21). No effect on tool-mode roles (the JSON
                  contract is the trimmed surface). Δ = trimmed − untrimmed.
        protocol: the society protocol version (``aftershock.kernel.versions``).
                  ``PROTOCOL_LEGACY`` renders every prompt, contract and tool schema
                  byte-identically to the published studies and keeps the adapter's
                  legacy reply filter. The current protocol (default) states each
                  proposal kind's addressing rule, lists the valid recipient ids (the
                  roster minus the agent itself) and gives escalation/task_handoff
                  tools a required ``recipient`` enum.

    Returns:
        dict mapping agent_id -> LLMAgent for all six town agents.

    Raises:
        ValueError: if doctrine.yaml contains duplicate rule ids (only when
                    doctrine is True).
        FileNotFoundError: if doctrine.yaml is missing (only when doctrine is True).
    """
    # Load doctrine once; failure must raise at build time (not silently skipped).
    # With doctrine=False the layer is dropped wholesale: no load, no blocks.
    rules: list[Rule]
    if not doctrine:
        rules = []
    else:
        rules = _doctrine_rules if _doctrine_rules is not None else load_doctrine()

    decision_param_schemas = {
        "recall": RecallParams.model_json_schema(),
        "set_priority": SetPriorityParams.model_json_schema(),
        "repair_road": RepairRoadParams.model_json_schema(),
        "broadcast": BroadcastParams.model_json_schema(),
    }
    proposal_param_schemas: dict[str, dict] = {}

    # contract_trim selects the §21 trimmed proposal-doc descriptions (default) or the
    # pre-§21 verbose ones (the untrimmed ablation control). Only the JSON-mode
    # decision_contract path consumes this; tool-mode roles keep the trimmed PROPOSAL_DOCS.
    proposal_docs = proposal_docs_for(protocol, trim=contract_trim)
    tool_proposal_docs = proposal_docs_for(protocol, trim=True)

    agents: dict[str, Agent] = {}
    for agent_id in _TOWN_AGENT_IDS:
        role = roles[agent_id]

        blocks = doctrine_blocks(rules, role=agent_id, arm=arm)

        system_prompt = role.system_prompt
        if blocks:
            system_prompt = system_prompt + "\n\n" + blocks

        if lessons and agent_id == "commander":
            numbered = "\n".join(f"{i + 1}. {lesson}" for i, lesson in enumerate(lessons))
            lessons_block = (
                "\n\nLESSONS FROM PREVIOUS DISASTERS (apply where relevant):\n" + numbered
            )
            system_prompt = system_prompt + lessons_block

        updates: dict[str, object] = {}
        if system_prompt != role.system_prompt:
            updates["system_prompt"] = system_prompt
        # role_models (CLI --role-model) overrides this role's model — e.g. the §20
        # high-conformance operating mode (infrastructure=qwen3.5-plus). Default None
        # keeps the YAML model, so the published cost-optimal mix is byte-identical.
        if role_models and agent_id in role_models:
            updates["model"] = role_models[agent_id]
        # force_tools is the opt-in switch (CLI --society-tools): flip every role
        # into native function-calling mode regardless of its YAML default, which
        # is now JSON. The role's YAML use_tools is honored when force_tools is off.
        if force_tools and not role.use_tools:
            updates["use_tools"] = True
        if updates:
            role = role.model_copy(update=updates)

        # Valid recipients for this agent: the roster minus itself (sorted).
        recipients = tuple(a for a in _TOWN_AGENT_IDS if a != agent_id)
        if role.use_tools:
            contract = tool_contract(has_proposals=True, protocol=protocol)
            tool_defs = build_role_tools(
                allowed=role.allowed_decisions,
                decision_docs=DECISION_DOCS,
                proposal_docs=tool_proposal_docs,
                decision_param_schemas=decision_param_schemas,
                proposal_param_schemas=proposal_param_schemas,
                protocol=protocol,
                recipients=recipients,
            )
            agents[agent_id] = LLMAgent(
                agent_id=agent_id,
                role=role,
                provider=provider,
                contract=contract,
                tool_defs=tool_defs,
                tool_mapper=map_tool_calls,
                engine_seed=engine_seed,
                protocol=protocol,
                renderer=render_observation,
            )
        else:
            contract = decision_contract(
                allowed=role.allowed_decisions,
                decision_docs=DECISION_DOCS,
                proposal_docs=proposal_docs,
                trim=contract_trim,
                protocol=protocol,
                recipients=recipients,
                id_hint=TOWN_ID_HINT,
                extra_rules=TOWN_CONTRACT_RULES,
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
    return agents
