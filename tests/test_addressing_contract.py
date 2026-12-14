"""Current-protocol model-facing path: explicit recipients, no silent drops, input record.

The routing table below is written out independently of the code under test — it is
the oracle the contract text, the native tool schemas and the adapter must all agree
with (the kernel enforces the same table under PROTOCOL_CURRENT):

  resource_request  recipient must be null (arbitrated)
  info_share        null = broadcast, or one agent id (direct note)
  escalation        recipient REQUIRED: a known agent id other than the sender
  task_handoff      recipient REQUIRED: a known agent id other than the sender
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from aftershock.kernel.protocol import (
    Observation,
    Proposal,
    ProposalKind,
    ProposalRuling,
    Rejection,
)
from aftershock.kernel.roles import RoleSpec, load_roles
from aftershock.kernel.versions import PROTOCOL_CURRENT, PROTOCOL_LEGACY
from aftershock.llm.agent import LLMAgent
from aftershock.llm.contract import decision_contract
from aftershock.llm.digest import render_observation
from aftershock.llm.parse import normalise_recipient
from aftershock.llm.provider import MockProvider
from aftershock.town import arms as _arms
from aftershock.town.prompts import (
    DECISION_DOCS,
    PROPOSAL_DOCS,
    build_llm_agents,
    proposal_docs_for,
)
from aftershock.town.tool_contract import build_role_tools, map_tool_calls, tool_contract

ROUTING: dict[str, str] = {
    "resource_request": "null",
    "info_share": "optional",
    "escalation": "required",
    "task_handoff": "required",
}
ROSTER = ("commander", "comms", "fire", "infrastructure", "medical", "rescue")
SELF = "medical"
OTHERS = tuple(a for a in ROSTER if a != SELF)
VALID_KINDS_MSG = "valid kinds: escalation, info_share, resource_request, task_handoff"

_BODY: dict[str, dict[str, Any]] = {
    "resource_request": {"mission_id": "m1", "resource": "ambulance", "qty": 1, "urgency": 5},
    "info_share": {"message": "road 3 clear"},
    "escalation": {"mission_id": "m1", "why": "deadline"},
    "task_handoff": {"mission_id": "m1", "why": "out of lane"},
}


def _role(use_tools: bool = False) -> RoleSpec:
    return RoleSpec(
        name=SELF, display_name=SELF, description="", allowed_decisions=("recall",),
        system_prompt="You are a test agent.", model="qwen3.5-flash", temperature=0.3,
        use_tools=use_tools,
    )


def _obs(tick: int = 3, inbox: tuple[Proposal, ...] = (), **kw: Any) -> Observation:
    return Observation(
        tick=tick, agent_id=SELF, role=SELF,
        view={"tick": tick, "panic": 0.1, "open_missions": [], "pool_availability": {}},
        inbox=inbox, allowed_decisions=("recall",), **kw,
    )


def _current_contract() -> str:
    return decision_contract(
        allowed=("recall",), decision_docs=DECISION_DOCS,
        proposal_docs=proposal_docs_for(PROTOCOL_CURRENT, trim=True),
        protocol=PROTOCOL_CURRENT, recipients=OTHERS,
    )


def _current_tools() -> dict[str, dict[str, Any]]:
    tools = build_role_tools(
        allowed=("recall",), decision_docs=DECISION_DOCS,
        proposal_docs=proposal_docs_for(PROTOCOL_CURRENT, trim=True),
        decision_param_schemas={}, proposal_param_schemas={},
        protocol=PROTOCOL_CURRENT, recipients=OTHERS,
    )
    return {t["function"]["name"]: t["function"]["parameters"] for t in tools}


def _schema_allows(params: dict[str, Any], args: dict[str, Any]) -> bool:
    """Minimal JSON-schema check for the recipient dimension of a proposal tool."""
    props = params.get("properties", {})
    if any(r not in args for r in params.get("required", [])):
        return False
    if "recipient" in args:
        if "recipient" not in props:
            return False
        enum = props["recipient"].get("enum")
        if enum is not None and args["recipient"] not in enum:
            return False
    return True


def _kind_line(contract: str, kind: str) -> str:
    lines = [ln for ln in contract.splitlines() if ln.startswith(f"- {kind}")]
    assert len(lines) == 1, (kind, lines)
    return lines[0]


# ---------------------------------------------------------------------------
# The table-driven agreement test: contract text x tool schema x adapter x routing
# ---------------------------------------------------------------------------

CASES = [
    (kind, variant)
    for kind in sorted(ROUTING)
    for variant in ("omitted", "valid", "unknown")
]


@pytest.mark.parametrize(("kind", "variant"), CASES)
@pytest.mark.asyncio
async def test_contract_schema_adapter_agree_with_routing(kind: str, variant: str) -> None:
    rule = ROUTING[kind]
    recipient = {"omitted": None, "valid": "commander", "unknown": "mayor"}[variant]

    # (a) what the contract text tells the model
    contract = _current_contract()
    line = _kind_line(contract, kind).lower()
    if rule == "null":
        assert "recipient null" in line
    elif rule == "optional":
        assert "recipient null" in line and "agent_id" in line
    else:
        assert "recipient required" in line
    assert "valid recipients: " + ", ".join(OTHERS) in contract.lower()
    assert "missing or unknown recipient is rejected" in contract.lower()

    # (b) what the tool schema allows
    params = _current_tools()[f"propose_{kind}"]
    args = dict(_BODY[kind])
    if recipient is not None:
        args["recipient"] = recipient
    allowed = _schema_allows(params, args)
    expect_allowed = {
        ("null", "omitted"): True, ("null", "valid"): False, ("null", "unknown"): False,
        ("optional", "omitted"): True, ("optional", "valid"): True,
        ("optional", "unknown"): False,
        ("required", "omitted"): False, ("required", "valid"): True,
        ("required", "unknown"): False,
    }[(rule, variant)]
    assert allowed is expect_allowed

    # (c) what the parser/adapter emits — always passed through so the kernel can rule
    prop_json: dict[str, Any] = {"kind": kind, "body": _BODY[kind]}
    if recipient is not None:
        prop_json["recipient"] = recipient
    provider = MockProvider([json.dumps({"proposals": [prop_json]})])
    agent = LLMAgent(SELF, _role(), provider, contract, protocol=PROTOCOL_CURRENT)
    resp = await agent.act(_obs())
    assert resp.error == ""
    assert len(resp.proposals) == 1
    assert resp.proposals[0].recipient == recipient
    assert resp.proposals[0].kind == ProposalKind(kind)
    assert agent.pop_adapter_rejections() == []

    rej: list[Rejection] = []
    mapped = map_tool_calls(
        [{"function": {"name": f"propose_{kind}", "arguments": json.dumps(args)}}],
        SELF, 3, frozenset(), protocol=PROTOCOL_CURRENT, adapter_rejections=rej,
    )
    assert len(mapped.proposals) == 1
    assert mapped.proposals[0].recipient == recipient
    assert "recipient" not in mapped.proposals[0].body
    assert rej == []


def test_tool_schema_recipient_shapes() -> None:
    tools = _current_tools()
    for kind in ("escalation", "task_handoff"):
        p = tools[f"propose_{kind}"]
        assert "recipient" in p["required"]
        assert p["properties"]["recipient"]["enum"] == list(OTHERS)
    assert "recipient" not in tools["propose_resource_request"]["properties"]
    info = tools["propose_info_share"]
    assert "recipient" not in info.get("required", [])
    assert info["properties"]["recipient"]["enum"] == list(OTHERS)


def test_tool_contract_current_names_recipient_rule() -> None:
    text = tool_contract(True, protocol=PROTOCOL_CURRENT)
    assert 'recipient="commander"' in text
    assert "missing or unknown recipient is rejected" in text.lower()


def test_build_llm_agents_current_lists_roster_without_self() -> None:
    roles = load_roles(_arms._TOWN_DIR / "roles")
    agents = build_llm_agents(roles, MockProvider(["{}"]), protocol=PROTOCOL_CURRENT)
    for aid, agent in agents.items():
        others = ", ".join(a for a in ROSTER if a != aid)
        assert f"valid recipients: {others}" in agent._system.lower(), aid
    tool_agents = build_llm_agents(
        roles, MockProvider(["{}"]), protocol=PROTOCOL_CURRENT, force_tools=True
    )
    for aid, agent in tool_agents.items():
        by_name = {t["function"]["name"]: t["function"]["parameters"] for t in agent._tool_defs}
        enum = by_name["propose_escalation"]["properties"]["recipient"]["enum"]
        assert aid not in enum and len(enum) == len(ROSTER) - 1


def test_legacy_docs_unchanged() -> None:
    assert proposal_docs_for(PROTOCOL_LEGACY, trim=True) is PROPOSAL_DOCS


# ---------------------------------------------------------------------------
# Recipient normalisation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", [None, "null", "NULL", " None ", "none", "", "   "])
def test_normalise_recipient_null_like(raw: str | None) -> None:
    assert normalise_recipient(raw) is None


@pytest.mark.parametrize("raw", ["commander", "Commander", " fire", "mayor", "nil"])
def test_normalise_recipient_passes_others_through(raw: str) -> None:
    assert normalise_recipient(raw) == raw


@pytest.mark.asyncio
async def test_adapter_normalises_null_string_recipient() -> None:
    out = {"proposals": [{"kind": "resource_request", "recipient": "null",
                          "body": _BODY["resource_request"]}]}
    agent = LLMAgent(SELF, _role(), MockProvider([json.dumps(out)]), "",
                     protocol=PROTOCOL_CURRENT)
    resp = await agent.act(_obs())
    assert resp.proposals[0].recipient is None


@pytest.mark.asyncio
async def test_legacy_adapter_does_not_normalise() -> None:
    out = {"proposals": [{"kind": "resource_request", "recipient": "null",
                          "body": _BODY["resource_request"]}]}
    agent = LLMAgent(SELF, _role(), MockProvider([json.dumps(out)]), "",
                     protocol=PROTOCOL_LEGACY)
    resp = await agent.act(_obs())
    assert resp.proposals[0].recipient == "null"


# ---------------------------------------------------------------------------
# No silent drops
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unknown_kind_becomes_adapter_rejection_once() -> None:
    out = {"proposals": [
        {"kind": "info_share", "body": {"message": "x"}},
        {"kind": "alliance", "recipient": "fire", "body": {}},
    ]}
    agent = LLMAgent(SELF, _role(), MockProvider([json.dumps(out)]), "",
                     protocol=PROTOCOL_CURRENT)
    resp = await agent.act(_obs(tick=4))
    assert [p.proposal_id for p in resp.proposals] == [f"{SELF}-t4-p0"]
    rej = agent.pop_adapter_rejections()
    assert rej == [Rejection(
        decision_id=f"{SELF}-t4-p1", agent_id=SELF, decision_type="proposal",
        reason=f"unknown proposal kind 'alliance'; {VALID_KINDS_MSG}",
    )]
    assert agent.pop_adapter_rejections() == []


@pytest.mark.asyncio
async def test_adapter_rejections_reset_each_act() -> None:
    bad = json.dumps({"proposals": [{"kind": "alliance"}]})
    agent = LLMAgent(SELF, _role(), MockProvider([bad, "{}"]), "",
                     protocol=PROTOCOL_CURRENT)
    await agent.act(_obs(tick=1))
    await agent.act(_obs(tick=2))
    assert agent.pop_adapter_rejections() == []


@pytest.mark.asyncio
async def test_legacy_unknown_kind_still_dropped_silently() -> None:
    bad = json.dumps({"proposals": [{"kind": "alliance"}]})
    agent = LLMAgent(SELF, _role(), MockProvider([bad]), "", protocol=PROTOCOL_LEGACY)
    resp = await agent.act(_obs())
    assert resp.proposals == ()
    assert agent.pop_adapter_rejections() == []


_INBOX = (Proposal(proposal_id="commander-t2-p0", sender="commander", recipient=SELF,
                   kind=ProposalKind.TASK_HANDOFF, body={"mission_id": "m1"}),)
_REPLIES = json.dumps({"responses": [
    {"proposal_id": "commander-t2-p0", "accept": True},
    {"proposal_id": "fire-t1-p9", "accept": False, "note": "stale"},
]})


@pytest.mark.asyncio
async def test_current_passes_replies_outside_inbox_to_kernel() -> None:
    agent = LLMAgent(SELF, _role(), MockProvider([_REPLIES]), "", protocol=PROTOCOL_CURRENT)
    resp = await agent.act(_obs(inbox=_INBOX))
    assert [r.proposal_id for r in resp.responses] == ["commander-t2-p0", "fire-t1-p9"]
    assert all(r.responder == SELF for r in resp.responses)


@pytest.mark.asyncio
async def test_legacy_keeps_inbox_filter() -> None:
    agent = LLMAgent(SELF, _role(), MockProvider([_REPLIES]), "", protocol=PROTOCOL_LEGACY)
    resp = await agent.act(_obs(inbox=_INBOX))
    assert [r.proposal_id for r in resp.responses] == ["commander-t2-p0"]


def _tc(name: str, args: Any) -> dict[str, Any]:
    raw = args if isinstance(args, str) else json.dumps(args)
    return {"function": {"name": name, "arguments": raw}}


def test_map_tool_calls_current_rejects_unknown_and_unmappable() -> None:
    rej: list[Rejection] = []
    resp = map_tool_calls(
        [
            _tc("no_op", {}),
            _tc("propose_alliance", {"recipient": "fire"}),
            _tc("teleport", {}),
            _tc("set_priority", "{not json"),
            _tc("recall", "[1, 2]"),
            _tc("accept_proposal", {"proposal_id": "fire-t1-p9"}),
        ],
        SELF, 5, frozenset(), protocol=PROTOCOL_CURRENT, adapter_rejections=rej,
    )
    assert resp.error == ""
    assert [r.proposal_id for r in resp.responses] == ["fire-t1-p9"]
    assert [(r.decision_id, r.decision_type) for r in rej] == [
        (f"{SELF}-t5-p1", "proposal"),
        (f"{SELF}-t5-d2", "tool_call"),
        (f"{SELF}-t5-d3", "tool_call"),
        (f"{SELF}-t5-d4", "tool_call"),
    ]
    assert rej[0].reason == f"unknown proposal kind 'alliance'; {VALID_KINDS_MSG}"
    assert "teleport" in rej[1].reason
    assert "set_priority" in rej[2].reason and "arguments" in rej[2].reason
    assert all(r.agent_id == SELF for r in rej)


def test_map_tool_calls_legacy_unchanged() -> None:
    rej: list[Rejection] = []
    resp = map_tool_calls(
        [_tc("propose_alliance", {}), _tc("accept_proposal", {"proposal_id": "x"}),
         _tc("propose_info_share", {"recipient": "null", "message": "m"})],
        SELF, 5, frozenset(), protocol=PROTOCOL_LEGACY, adapter_rejections=rej,
    )
    assert resp.responses == ()
    assert resp.proposals[0].recipient == "null"
    assert rej == []


@pytest.mark.asyncio
async def test_tool_mode_agent_surfaces_mapper_rejections() -> None:
    calls = [_tc("teleport", {}), _tc("no_op", {})]
    agent = LLMAgent(
        SELF, _role(use_tools=True), MockProvider([{"tool_calls": calls}]), "c",
        tool_defs=[{"type": "function", "function": {"name": "no_op", "parameters": {}}}],
        tool_mapper=map_tool_calls, protocol=PROTOCOL_CURRENT,
    )
    resp = await agent.act(_obs(tick=6))
    assert resp.error == ""
    rej = agent.pop_adapter_rejections()
    assert [r.decision_id for r in rej] == [f"{SELF}-t6-d0"]


@pytest.mark.asyncio
async def test_act_never_raises_on_garbage_tool_args() -> None:
    calls = [_tc("propose_escalation", "null"), _tc("decline_proposal", "7")]
    agent = LLMAgent(
        SELF, _role(use_tools=True), MockProvider([{"tool_calls": calls}]), "c",
        tool_defs=[{"type": "function", "function": {"name": "no_op", "parameters": {}}}],
        tool_mapper=map_tool_calls, protocol=PROTOCOL_CURRENT,
    )
    resp = await agent.act(_obs())
    assert "none recognized" in resp.error
    assert len(agent.pop_adapter_rejections()) == 2


# ---------------------------------------------------------------------------
# What the model was actually sent
# ---------------------------------------------------------------------------


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


@pytest.mark.asyncio
async def test_input_record_json_mode() -> None:
    provider = MockProvider(["{}"])
    agent = LLMAgent(SELF, _role(), provider, "CONTRACT", engine_seed=7)
    assert agent.input_record() is None
    obs = _obs()
    await agent.act(obs)
    rec = agent.input_record()
    _, system, user = provider.calls[0]
    assert rec == {
        "model": "qwen3.5-flash",
        "system_sha256": _sha(system),
        "user_sha256": _sha(user),
        "user_chars": len(user),
        "system_chars": len(system),
        "tools_sha256": None,
        "mode": "json",
        "seed": provider.seed_calls[0],
    }
    assert isinstance(rec["seed"], int)
    assert "CONTRACT" not in json.dumps(rec)


@pytest.mark.asyncio
async def test_input_record_tool_mode_and_failed_call() -> None:
    tool_defs = [{"type": "function", "function": {"name": "no_op", "parameters": {}}}]
    provider = MockProvider([])  # exhausted: the call raises inside the provider
    agent = LLMAgent(SELF, _role(use_tools=True), provider, "c",
                     tool_defs=tool_defs, tool_mapper=map_tool_calls)
    resp = await agent.act(_obs())
    assert resp.error.startswith("provider error")
    rec = agent.input_record()
    assert rec is not None
    assert rec["mode"] == "tools"
    assert rec["seed"] is None
    canonical = json.dumps(tool_defs, sort_keys=True, separators=(",", ":"))
    assert rec["tools_sha256"] == _sha(canonical)


# ---------------------------------------------------------------------------
# Kernel feedback survives rendering
# ---------------------------------------------------------------------------

_SEVEN = ("commander", "comms", "fire", "infrastructure", "logistics", "medical", "rescue")


def test_addressing_ruling_survives_render() -> None:
    sender = "rescue"
    valid = ", ".join(a for a in _SEVEN if a != sender)
    reasons = [
        f"escalation requires a recipient; valid recipients: {valid}",
        f"unknown recipient 'the-commander-on-duty'; valid recipients: {valid}",
        f"cannot address a proposal to yourself; valid recipients: {valid}",
    ]
    for reason in reasons:
        pid = "rescue-t12-p3"
        obs = _obs(rulings=(ProposalRuling(proposal_id=pid, accepted=False,
                                           decided_by="kernel:addressing", reason=reason),))
        text = render_observation(obs)
        line = next(ln for ln in text.splitlines() if pid in ln)
        assert f"[{pid}] declined:" in line
        assert f"valid recipients: {valid}" in line


def test_proposal_response_rejection_survives_render() -> None:
    pid = "infrastructure-t11-p2"
    reasons = [
        f"no proposal '{pid}' is awaiting a response",
        f"proposal '{pid}' was already resolved at tick 11 (expired)",
        f"you are not the recipient of '{pid}' (addressed to commander)",
    ]
    for reason in reasons:
        obs = _obs(rejections=(Rejection(decision_id=pid, agent_id=SELF,
                                         decision_type="proposal_response", reason=reason),))
        text = render_observation(obs)
        line = next(ln for ln in text.splitlines() if ln.startswith(f"  [{pid}]"))
        assert line == f"  [{pid}] proposal_response: {reason}"


def test_current_answer_rule_excludes_info_share() -> None:
    """The kernel rejects replies to info_share; the contracts must not ask for them."""
    for text in (_current_contract(), tool_contract(True, protocol=PROTOCOL_CURRENT)):
        assert "escalation and task_handoff" in text
        assert "info_share takes no response" in text
        assert "Answer every proposal" not in text
