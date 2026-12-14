"""LLM-backed agent: calls a Provider, parses the output, maps it to protocol types.

System prompt = role.system_prompt + "\\n\\n" + contract
User prompt   = renderer(obs) — supplied by the domain; the default is the
                domain-neutral llm.render.render_generic (Town passes its digest)
IDs           = f"{agent_id}-t{tick}-{i}" (decisions) / f"{agent_id}-t{tick}-p{i}" (proposals)
Identity      = forced on every decision/proposal/response produced
Inbox filter  = PROTOCOL_LEGACY only: responses whose proposal_id is not in the inbox
                are dropped. Under the current protocol they reach the kernel, which
                rejects them with a reason the model sees next tick.
Unknown kinds = PROTOCOL_LEGACY: dropped. Current: an adapter Rejection, returned once
                by pop_adapter_rejections().
Recipients    = current protocol: "null"/"none"/"" (any case) normalised to None.
Input record  = input_record(): hashes of exactly what the model was sent last call.
Errors        = AgentResponse(error=...) with usage attached when available — never raises
Tool mode     = when role.use_tools, calls provider with tools, maps via tool_mapper
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

from aftershock.kernel.agents import Agent
from aftershock.kernel.protocol import (
    AgentResponse,
    Decision,
    Observation,
    Proposal,
    ProposalKind,
    ProposalResponse,
    Rejection,
    TokenUsage,
)
from aftershock.kernel.roles import RoleSpec
from aftershock.kernel.versions import PROTOCOL_CURRENT, PROTOCOL_LEGACY
from aftershock.llm.parse import LLMParseError, normalise_recipient, parse_llm_output
from aftershock.llm.provider import Provider
from aftershock.llm.render import render_generic


def sample_seed(engine_seed: int, agent_id: str, tick: int) -> int:
    """Deterministic per-(engine_seed, agent, tick) sampling seed for M1.

    Uses SHA-256, NOT Python's built-in ``hash()`` — string hashing is salted
    per process (PYTHONHASHSEED), so ``hash()`` would give different seeds on
    every run and silently defeat reproducibility. Returns a 31-bit non-negative
    int, comfortably inside the OpenAI/DashScope ``seed`` integer range.
    """
    h = hashlib.sha256(f"{engine_seed}:{agent_id}:{tick}".encode()).digest()
    return int.from_bytes(h[:4], "big") & 0x7FFFFFFF


_VALID_KINDS = ", ".join(sorted(k.value for k in ProposalKind))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class LLMAgent(Agent):
    """An agent driven by a language model via a Provider."""

    def __init__(
        self,
        agent_id: str,
        role: RoleSpec,
        provider: Provider,
        contract: str,
        tool_defs: list[dict] | None = None,
        tool_mapper: Callable[..., AgentResponse] | None = None,
        engine_seed: int | None = None,
        protocol: str = PROTOCOL_CURRENT,
        renderer: Callable[[Observation], str] | None = None,
    ) -> None:
        super().__init__(agent_id, role.name)
        # How an Observation becomes the user prompt. A domain passes its own
        # renderer; with none, the domain-neutral rendering is used so a seat is
        # never shown another domain's vocabulary by accident.
        self._renderer: Callable[[Observation], str] = renderer or render_generic
        self._role = role
        self._provider = provider
        self._system = role.system_prompt + "\n\n" + contract
        self._tool_defs = tool_defs
        self._tool_mapper = tool_mapper
        # M1: when set (the --seed-sampler opt-in), each provider call gets a
        # deterministic per-tick seed. None ⇒ no seed sent (the legacy default).
        self._engine_seed = engine_seed
        self._protocol = protocol
        self._legacy = protocol == PROTOCOL_LEGACY
        self._input_record: dict[str, Any] | None = None
        self._adapter_rejections: list[Rejection] = []

    def input_record(self) -> dict[str, Any] | None:
        """What the model was sent on the most recent act() call (None before any).

        Hashes and sizes only — never prompt text, endpoint URL or key: ``model``
        (the effective model id), ``system_sha256``/``user_sha256`` (UTF-8 SHA-256),
        ``system_chars``/``user_chars``, ``tools_sha256`` (SHA-256 of the canonical
        JSON of the tool definitions, or None in JSON mode), ``mode`` ("json" or
        "tools") and the provider ``seed`` (or None). Recorded just before the provider
        call, so it is present even when that call fails.
        """
        return None if self._input_record is None else dict(self._input_record)

    def controller_record(self) -> dict[str, Any]:
        """The resolved controller behind this seat, for manifests and fingerprints.

        Identifiers and hashes only — never prompt text, an endpoint or a key.
        """
        tools = self._tool_defs
        renderer = self._renderer
        return {
            "kind": "llm",
            "model": self._role.model,
            "mode": "tools" if self._role.use_tools else "json",
            "prompt_sha256": _sha256(self._system),
            "tools_sha256": (
                _sha256(json.dumps(tools, sort_keys=True, separators=(",", ":")))
                if tools
                else None
            ),
            "renderer": f"{renderer.__module__}.{getattr(renderer, '__qualname__', '?')}",
            # Every sampling parameter this seat passes to the provider, so two seats
            # that differ only in how they sample never share a fingerprint.
            "temperature": self._role.temperature,
            "engine_seeded": self._engine_seed is not None,
            "protocol": self._protocol,
        }

    def pop_adapter_rejections(self) -> list[Rejection]:
        """Model output the adapter could not turn into protocol objects, last act().

        Returned once: the list is cleared on read (and reset at the start of each
        act). Always empty under PROTOCOL_LEGACY, which drops such output silently.
        """
        out, self._adapter_rejections = self._adapter_rejections, []
        return out

    def _record_input(self, user: str, seed: int | None, tools: list[dict] | None) -> None:
        tools_sha = (
            _sha256(json.dumps(tools, sort_keys=True, separators=(",", ":")))
            if tools is not None
            else None
        )
        self._input_record = {
            "model": self._role.model,
            "system_sha256": _sha256(self._system),
            "user_sha256": _sha256(user),
            "user_chars": len(user),
            "system_chars": len(self._system),
            "tools_sha256": tools_sha,
            "mode": "tools" if tools is not None else "json",
            "seed": seed,
        }

    async def act(self, observation: Observation) -> AgentResponse:
        """Call the provider, parse output, return a fully typed AgentResponse.

        Never raises. Provider or parse failure returns AgentResponse(error=...).
        Usage is attached when the provider call succeeded but parsing failed.
        """
        tick = observation.tick
        self._adapter_rejections = []
        user = self._renderer(observation)
        inbox_ids: frozenset[str] = frozenset(p.proposal_id for p in observation.inbox)
        seed: int | None = (
            sample_seed(self._engine_seed, self.agent_id, tick)
            if self._engine_seed is not None
            else None
        )

        usage: TokenUsage | None = None
        try:
            if self._role.use_tools:
                if not self._tool_defs or not self._tool_mapper:
                    return AgentResponse(
                        agent_id=self.agent_id,
                        error="tool mode: role configured for tools but no "
                        "tool_defs or tool_mapper provided",
                    )
                self._record_input(user, seed, self._tool_defs)
                result = await self._provider.chat(
                    model=self._role.model,
                    system=self._system,
                    user=user,
                    temperature=self._role.temperature,
                    json_mode=False,
                    tools=self._tool_defs,
                    tool_choice="auto",
                    seed=seed,
                )
                usage = result.usage
                if self._legacy:
                    response = self._tool_mapper(
                        result.tool_calls or [], self.agent_id, tick, inbox_ids
                    )
                else:
                    response = self._tool_mapper(
                        result.tool_calls or [],
                        self.agent_id,
                        tick,
                        inbox_ids,
                        protocol=self._protocol,
                        adapter_rejections=self._adapter_rejections,
                    )
                return response.model_copy(update={"usage": usage})
            else:
                self._record_input(user, seed, None)
                result = await self._provider.chat(
                    model=self._role.model,
                    system=self._system,
                    user=user,
                    temperature=self._role.temperature,
                    json_mode=True,
                    seed=seed,
                )
                usage = result.usage
                text = result.text
        except Exception as exc:  # spec: act() must never raise (DESIGN.md:450)
            return AgentResponse(
                agent_id=self.agent_id,
                error=f"provider error: {exc!s:.200}",
            )

        # --- Parse ---
        try:
            llm_out = parse_llm_output(text)
        except LLMParseError as exc:
            return AgentResponse(
                agent_id=self.agent_id,
                usage=usage,
                error=f"parse error: {exc!s:.200}",
            )

        # --- Map LLMOutput -> protocol types ---
        # (inbox_ids computed once at the top of act(), reused here for inbox filtering)
        decisions: list[Decision] = []
        proposals: list[Proposal] = []
        responses: list[ProposalResponse] = []

        for i, llm_dec in enumerate(llm_out.decisions):
            decisions.append(
                Decision(
                    decision_id=f"{self.agent_id}-t{tick}-{i}",
                    agent_id=self.agent_id,  # force identity
                    decision_type=llm_dec.decision_type,
                    params=llm_dec.params,
                    rationale=llm_dec.rationale,
                )
            )

        for i, llm_prop in enumerate(llm_out.proposals):
            # Validate kind: Proposal.kind is a frozen StrEnum field that re-validates on
            # construction, so a raw unknown str would raise and violate the never-raises
            # contract. The entry is skipped individually (valid proposals are kept);
            # under the current protocol the model is told why via an adapter rejection.
            proposal_id = f"{self.agent_id}-t{tick}-p{i}"
            try:
                kind = ProposalKind(llm_prop.kind)
            except ValueError:
                if not self._legacy:
                    self._adapter_rejections.append(
                        Rejection(
                            decision_id=proposal_id,
                            agent_id=self.agent_id,
                            decision_type="proposal",
                            reason=(
                                f"unknown proposal kind '{llm_prop.kind}'; "
                                f"valid kinds: {_VALID_KINDS}"
                            ),
                        )
                    )
                continue
            recipient = (
                llm_prop.recipient
                if self._legacy
                else normalise_recipient(llm_prop.recipient)
            )
            proposals.append(
                Proposal(
                    proposal_id=proposal_id,
                    sender=self.agent_id,  # force identity
                    recipient=recipient,
                    kind=kind,
                    body=llm_prop.body,
                )
            )

        for llm_resp in llm_out.responses:
            # Legacy: drop responses whose proposal_id is not in the inbox. Current: pass
            # them through — the kernel rejects them with a reason the model will see.
            if self._legacy and llm_resp.proposal_id not in inbox_ids:
                continue
            responses.append(
                ProposalResponse(
                    proposal_id=llm_resp.proposal_id,
                    responder=self.agent_id,  # force identity
                    accept=llm_resp.accept,
                    note=llm_resp.note,
                )
            )

        return AgentResponse(
            agent_id=self.agent_id,
            decisions=tuple(decisions),
            proposals=tuple(proposals),
            responses=tuple(responses),
            usage=usage,
        )
