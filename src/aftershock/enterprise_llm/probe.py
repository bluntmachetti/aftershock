"""An offline stand-in for a model: answers each seat as the scripted reference would.

:func:`reference_probe_provider` returns a :class:`~aftershock.llm.provider.MockProvider`
that reads ONLY the rendered prompt a seat was sent, rebuilds the observation from
it (:func:`parse_rendered`) and replies with the JSON the scripted reference seat
would emit for that observation. It is used by the live pilot's offline preflight
and by tests: it exercises the whole model-backed path (system prompt, renderer,
JSON parsing, the kernel's validation and feedback) without calling any model, and
it proves the rendered prompt carries everything the reference seat needs.
"""

from __future__ import annotations

import json
import re
from typing import Any

from aftershock.enterprise.actions import ROLE_DECISIONS
from aftershock.enterprise.controllers import EnterpriseSeat
from aftershock.enterprise_llm.render import (
    HEADER_EVIDENCE,
    HEADER_ORG,
    HEADER_OTHER,
    HEADER_PUBLIC,
    HEADER_WORK,
)
from aftershock.kernel.protocol import AgentResponse, Observation, Proposal, ProposalKind
from aftershock.llm.provider import MockProvider

_HEAD_RE = re.compile(r"^TICK (\d+)  ROLE (\S+)  AGENT (\S+)$")
_KEY_RE = re.compile(r"^  (\w+): (.*)$")
_INBOX_RE = re.compile(r"^  \[([^\]]+)\] from=(\S+) kind=(\S+) to=(\S+)$")
_BODY_ITEM_RE = re.compile(r"\bitem_id=(\S+)")
_BODY_VERSION_RE = re.compile(r"\bexpected_version=(-?\d+)\b")


def parse_rendered(user: str) -> Observation:
    """Rebuild the observation from a prompt written by ``render_enterprise``.

    Inbox bodies are recovered only as far as the reference seat reads them
    (``item_id``, ``expected_version``); rulings and rejections are not needed.
    """
    lines = user.splitlines()
    head = _HEAD_RE.match(lines[0])
    if head is None:
        raise ValueError("not a rendered order-release prompt")
    tick, role, agent_id = int(head.group(1)), head.group(2), head.group(3)
    view: dict[str, Any] = {"tick": tick, "public": {}, "org": {"work": []}, "role": {}}
    inbox: list[Proposal] = []
    section = ""
    pending: dict[str, Any] | None = None
    for line in lines[1:]:
        if line in (HEADER_PUBLIC, HEADER_ORG, HEADER_EVIDENCE, HEADER_OTHER, "YOUR INBOX",
                    "RULINGS"):
            section = line
            continue
        if line == HEADER_WORK:
            section = "work"
            continue
        if line.startswith("RECENTLY REJECTED") or line == "ALLOWED DECISIONS":
            section = "rest"
            continue
        if not line.strip() or line.strip() in ("(none)", "(empty)"):
            continue
        if section == "work":
            view["org"]["work"].append(json.loads(line.strip()))
        elif section == HEADER_EVIDENCE:
            view["role"] = json.loads(line.strip())
        elif section in (HEADER_PUBLIC, HEADER_ORG, HEADER_OTHER):
            match = _KEY_RE.match(line)
            if match is None:
                raise ValueError(f"unparseable line: {line[:60]}")
            target = {HEADER_PUBLIC: view["public"], HEADER_ORG: view["org"],
                      HEADER_OTHER: view}[section]
            target[match.group(1)] = json.loads(match.group(2))
        elif section == "YOUR INBOX":
            match = _INBOX_RE.match(line)
            if match is not None:
                pending = {"proposal_id": match.group(1), "sender": match.group(2),
                           "kind": ProposalKind(match.group(3)),
                           "recipient": None if match.group(4) == "all" else match.group(4),
                           "body": {}}
                inbox.append(Proposal(**pending))
            elif line.startswith("    body:") and pending is not None:
                body: dict[str, Any] = {}
                item = _BODY_ITEM_RE.search(line)
                version = _BODY_VERSION_RE.search(line)
                if item:
                    body["item_id"] = item.group(1)
                if version:
                    body["expected_version"] = int(version.group(1))
                inbox[-1] = Proposal(**{**pending, "body": body})
    return Observation(
        tick=tick, agent_id=agent_id, role=role, view=view, inbox=tuple(inbox),
        allowed_decisions=ROLE_DECISIONS.get(role, ()),
    )


def response_json(response: AgentResponse) -> dict[str, Any]:
    """The model-output JSON that maps back to ``response``."""
    return {
        "decisions": [
            {"decision_type": d.decision_type, "params": dict(d.params), "rationale": ""}
            for d in response.decisions
        ],
        "proposals": [
            {"kind": p.kind.value, "recipient": p.recipient, "body": dict(p.body)}
            for p in response.proposals
        ],
        "responses": [
            {"proposal_id": r.proposal_id, "accept": r.accept, "note": r.note}
            for r in response.responses
        ],
    }


def reference_probe_provider(ownership_policy: str, controller: str = "reference"
                             ) -> MockProvider:
    """A provider whose every answer is the scripted reference seat's, for this policy."""
    seats: dict[str, EnterpriseSeat] = {}

    def respond(model: str, system: str, user: str) -> str:  # noqa: ARG001
        observation = parse_rendered(user)
        seat = seats.setdefault(
            observation.agent_id,
            EnterpriseSeat(observation.agent_id, controller, ownership_policy),
        )
        return json.dumps(response_json(seat.act_sync(observation)), sort_keys=True)

    return MockProvider(respond)
