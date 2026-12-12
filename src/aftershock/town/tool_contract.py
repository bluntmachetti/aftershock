"""Tool definitions and tool-call mapping for Qwen Cloud function calling.

Three exports:
  build_role_tools   — builds OpenAI-format tool definitions filtered by role
  map_tool_calls     — maps tool_call response array → AgentResponse
  tool_contract       — behavioral-only system-prompt contract for tool-mode agents
"""

from __future__ import annotations

import copy
import json
from typing import Any

from aftershock.kernel.protocol import (
    AgentResponse,
    Decision,
    Proposal,
    ProposalKind,
    ProposalResponse,
    Rejection,
)
from aftershock.kernel.versions import PROTOCOL_CURRENT, PROTOCOL_LEGACY
from aftershock.llm.parse import normalise_recipient

_DECISION_TOOLS = frozenset({"set_priority", "recall", "repair_road", "broadcast"})
_PROPOSAL_KINDS = frozenset({"resource_request", "task_handoff", "escalation", "info_share"})
_DISPATCH = "dispatch"

# Addressing rule per proposal kind under the current protocol (the kernel enforces
# the same table): "null" = arbitrated, no recipient; "optional" = null broadcasts,
# an agent id sends a direct note; "required" = a known agent id other than the sender.
RECIPIENT_RULE: dict[str, str] = {
    "escalation": "required",
    "info_share": "optional",
    "resource_request": "null",
    "task_handoff": "required",
}
_VALID_KINDS = ", ".join(sorted(k.value for k in ProposalKind))


def build_role_tools(
    allowed: tuple[str, ...],
    decision_docs: dict[str, str],
    proposal_docs: dict[str, str],
    decision_param_schemas: dict[str, dict[str, Any]],
    proposal_param_schemas: dict[str, dict[str, Any]],
    protocol: str = PROTOCOL_CURRENT,
    recipients: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Build the role's native tool definitions.

    Under ``PROTOCOL_LEGACY`` the proposal tools keep the published schemas (an
    optional free-text ``recipient`` on every kind). Under the current protocol the
    ``recipient`` parameter follows RECIPIENT_RULE: required with an ``enum`` of
    ``recipients`` for escalation/task_handoff, optional with the same enum for
    info_share, absent for resource_request.
    """
    tools: list[dict[str, Any]] = []
    default_params = (
        _proposal_default_params
        if protocol == PROTOCOL_LEGACY
        else lambda kind: _proposal_params_current(kind, recipients)
    )

    for dtype in allowed:
        if dtype == _DISPATCH:
            continue
        if dtype not in decision_docs or dtype not in decision_param_schemas:
            continue
        tools.append(
            _make_decision_tool(
                name=dtype,
                description=decision_docs[dtype],
                params_schema=decision_param_schemas[dtype],
            )
        )

    for kind in sorted(_PROPOSAL_KINDS):
        if kind in proposal_docs:
            tools.append(
                _make_proposal_tool(
                    kind=kind,
                    description=proposal_docs[kind],
                    params_schema=proposal_param_schemas.get(kind, default_params(kind)),
                )
            )

    tools.append(
        {
            "type": "function",
            "function": {
                "name": "accept_proposal",
                "description": (
                    "Accept a proposal from your inbox. Use exact proposal_id from the inbox."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "proposal_id": {
                            "type": "string",
                            "description": "The proposal ID from your inbox",
                        },
                        "note": {
                            "type": "string",
                            "description": "Optional acknowledgment note",
                        },
                    },
                    "required": ["proposal_id"],
                },
            },
        }
    )
    tools.append(
        {
            "type": "function",
            "function": {
                "name": "decline_proposal",
                "description": "Decline a proposal from your inbox.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "proposal_id": {
                            "type": "string",
                            "description": "The proposal ID from your inbox",
                        },
                        "note": {
                            "type": "string",
                            "description": "Optional reason for declining",
                        },
                    },
                    "required": ["proposal_id"],
                },
            },
        }
    )

    tools.append(
        {
            "type": "function",
            "function": {
                "name": "no_op",
                "description": (
                    "Take no action this tick — call when you have nothing to contribute."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "rationale": {
                            "type": "string",
                            "description": "Why no action this tick",
                        },
                    },
                },
            },
        }
    )

    return tools


def _make_decision_tool(
    name: str, description: str, params_schema: dict[str, Any]
) -> dict[str, Any]:
    """Build a single decision tool definition with rationale field added."""
    # deepcopy: the same params_schema dict is shared across roles (built once in
    # prompts.py, passed to build_role_tools per role) — mutating nested "properties"
    # in place would leak the rationale field back into the caller's schema.
    params = copy.deepcopy(params_schema)
    props = params.setdefault("properties", {})
    props["rationale"] = {"type": "string", "description": "Under 25 words, why this decision"}
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": params,
        },
    }


def _make_proposal_tool(
    kind: str, description: str, params_schema: dict[str, Any]
) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": f"propose_{kind}",
            "description": description,
            "parameters": params_schema,
        },
    }


def _proposal_default_params(kind: str) -> dict[str, Any]:
    """Minimal params schema for proposal kinds when no explicit schema is provided."""
    base: dict[str, Any] = {
        "type": "object",
        "properties": {
            "recipient": {
                "type": "string",
                "description": "Target agent_id, or null for auction-routed proposals",
            },
        },
    }
    if kind == "resource_request":
        base["properties"].update(
            {
                "mission_id": {"type": "string"},
                "resource": {"type": "string"},
                "qty": {"type": "integer", "minimum": 1},
                "urgency": {"type": "integer", "minimum": 1, "maximum": 10},
            }
        )
        base["required"] = ["mission_id", "resource", "qty", "urgency"]
    elif kind in ("escalation", "task_handoff"):
        base["properties"].update(
            {
                "mission_id": {
                    "type": "string",
                    "description": "Mission ID from the observation",
                },
                "why": {
                    "type": "string",
                    "description": "Reason for escalation or handoff",
                },
            }
        )
        base["required"] = ["mission_id", "why"]
    elif kind == "info_share":
        base["properties"].update(
            {
                "message": {
                    "type": "string",
                    "description": "Concise factual information to share",
                },
            }
        )
        base["required"] = ["message"]
    return base


def _proposal_params_current(kind: str, recipients: tuple[str, ...]) -> dict[str, Any]:
    """Current-protocol params schema: the recipient parameter follows RECIPIENT_RULE."""
    base = _proposal_default_params(kind)
    props: dict[str, Any] = base["properties"]
    rule = RECIPIENT_RULE[kind]
    if rule == "null":
        del props["recipient"]
        return base
    recipient: dict[str, Any] = {"type": "string"}
    if rule == "required":
        recipient["description"] = (
            "agent_id of whoever takes the task"
            if kind == "task_handoff"
            else "agent_id of whoever should act (commander for command attention)"
        )
        base["required"] = ["recipient", *base.get("required", [])]
    else:
        recipient["description"] = "One agent_id for a direct note; omit to tell everyone"
    if recipients:
        recipient["enum"] = list(recipients)
    props["recipient"] = recipient
    return base


# ---------------------------------------------------------------------------
# map_tool_calls — always returns AgentResponse
# ---------------------------------------------------------------------------


def map_tool_calls(
    tool_calls: list[dict[str, Any]],
    agent_id: str,
    tick: int,
    inbox_ids: frozenset[str],
    *,
    protocol: str = PROTOCOL_CURRENT,
    adapter_rejections: list[Rejection] | None = None,
) -> AgentResponse:
    """Map a tool_call array to an AgentResponse; never raises.

    Under ``PROTOCOL_LEGACY`` behaviour is exactly as published: unknown tools,
    unparsable arguments and unknown proposal kinds are skipped, and replies whose
    proposal_id is not in ``inbox_ids`` are dropped. Under the current protocol
    nothing is dropped silently: each unmappable call appends a Rejection to
    ``adapter_rejections`` (so the agent can tell the model), replies are passed to
    the kernel to accept or reject with a reason, and null-like recipient strings
    are normalised to None.
    """
    current = protocol != PROTOCOL_LEGACY

    def _reject(decision_id: str, decision_type: str, reason: str) -> None:
        if current and adapter_rejections is not None:
            adapter_rejections.append(
                Rejection(
                    decision_id=decision_id,
                    agent_id=agent_id,
                    decision_type=decision_type,
                    reason=reason,
                )
            )

    if not tool_calls:
        return AgentResponse(
            agent_id=agent_id,
            error="tool mode: no tool_calls returned",
        )

    decisions: list[Decision] = []
    proposals: list[Proposal] = []
    responses: list[ProposalResponse] = []
    # A call is "recognized" when its name matches a known tool and its arguments
    # parse — even if the engine later drops it (e.g. an accept_proposal for a
    # proposal_id not in the inbox). recognized == 0 with a non-empty tool_calls
    # list means the model emitted only garbage (unknown names / unparsable args /
    # invalid proposal kinds); without this signal that case is indistinguishable
    # from a legitimate no_op idle and the failure is silently swallowed.
    recognized = 0

    for i, tc in enumerate(tool_calls):
        fn = tc.get("function", {})
        name = fn.get("name", "")
        args_str = fn.get("arguments", "{}")

        try:
            args: dict[str, Any] = json.loads(args_str)
        except (json.JSONDecodeError, TypeError):
            _reject(
                f"{agent_id}-t{tick}-d{i}",
                "tool_call",
                f"tool '{name}': arguments are not valid JSON",
            )
            continue
        if current and not isinstance(args, dict):
            _reject(
                f"{agent_id}-t{tick}-d{i}",
                "tool_call",
                f"tool '{name}': arguments must be a JSON object",
            )
            continue

        if name in _DECISION_TOOLS:
            recognized += 1
            decisions.append(
                Decision(
                    decision_id=f"{agent_id}-t{tick}-d{i}",
                    agent_id=agent_id,
                    decision_type=name,
                    params={k: v for k, v in args.items() if k != "rationale"},
                    rationale=str(args.get("rationale", "")),
                )
            )
        elif name.startswith("propose_"):
            kind_str = name[len("propose_") :]
            try:
                kind = ProposalKind(kind_str)
            except ValueError:
                _reject(
                    f"{agent_id}-t{tick}-p{i}",
                    "proposal",
                    f"unknown proposal kind '{kind_str}'; valid kinds: {_VALID_KINDS}",
                )
                continue
            recognized += 1
            recipient = args.get("recipient")
            if current:
                recipient = normalise_recipient(None if recipient is None else str(recipient))
            proposals.append(
                Proposal(
                    proposal_id=f"{agent_id}-t{tick}-p{i}",
                    sender=agent_id,
                    recipient=recipient,
                    kind=kind,
                    body={k: v for k, v in args.items() if k != "recipient"},
                )
            )
        elif name == "accept_proposal":
            recognized += 1
            pid = args.get("proposal_id", "")
            if current:
                pid = str(pid)
            elif pid not in inbox_ids:
                continue
            responses.append(
                ProposalResponse(
                    proposal_id=pid,
                    responder=agent_id,
                    accept=True,
                    note=str(args.get("note", "")),
                )
            )
        elif name == "decline_proposal":
            recognized += 1
            pid = args.get("proposal_id", "")
            if current:
                pid = str(pid)
            elif pid not in inbox_ids:
                continue
            responses.append(
                ProposalResponse(
                    proposal_id=pid,
                    responder=agent_id,
                    accept=False,
                    note=str(args.get("note", "")),
                )
            )
        elif name == "no_op":
            recognized += 1
        else:
            _reject(f"{agent_id}-t{tick}-d{i}", "tool_call", f"unknown tool '{name}'")
            continue

    if recognized == 0:
        return AgentResponse(
            agent_id=agent_id,
            error=f"tool mode: {len(tool_calls)} tool_call(s) but none recognized",
        )

    return AgentResponse(
        agent_id=agent_id,
        decisions=tuple(decisions),
        proposals=tuple(proposals),
        responses=tuple(responses),
    )


# ---------------------------------------------------------------------------
# tool_contract — behavioral-only system-prompt contract for tool-mode agents
# ---------------------------------------------------------------------------


def tool_contract(has_proposals: bool, protocol: str = PROTOCOL_CURRENT) -> str:
    """Behavioural contract for tool-mode agents; legacy text is the published one.

    Under the current protocol the escalation line names the recipient explicitly
    and a rule says a missing or unknown recipient is rejected and reported back
    (the valid ids themselves are the ``enum`` on each tool's recipient parameter).
    """
    lines = [
        "## How to Act",
        "",
        "You have function tools available. Call them to make decisions and propose actions.",
        "Call no_op if you have nothing to contribute this tick.",
        "",
        "- Use EXACT ids from the observation. Never invent mission or proposal ids.",
        "- Keep rationales under 25 words.",
    ]
    if has_proposals:
        lines.extend(
            [
                "- Respond to inbox messages via accept_proposal or decline_proposal.",
                "- Resources come only through propose_resource_request — never dispatch",
                "  decisions.",
            ]
        )
        if protocol == PROTOCOL_LEGACY:
            lines.extend(
                [
                    "- Answer every proposal in your inbox via accept_proposal or"
                    " decline_proposal.",
                    "- Escalate critical missions to the commander via propose_escalation.",
                ]
            )
        else:
            lines.extend(
                [
                    "- Answer every escalation and task_handoff in your inbox via"
                    " accept_proposal or decline_proposal; info_share takes no response.",
                    "- Escalate critical missions via propose_escalation with"
                    ' recipient="commander".',
                    "- A proposal with a missing or unknown recipient is rejected and"
                    " reported back in RULINGS.",
                ]
            )
    return "\n".join(lines)
