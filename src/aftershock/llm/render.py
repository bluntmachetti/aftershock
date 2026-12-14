"""Domain-neutral rendering of an Observation for a model-backed agent.

Three pieces, none of which knows any domain:

* :func:`sanitize` — make agent-authored text safe to show to another agent.
* :func:`render_protocol_sections` — the inbox, rulings, recent rejections and
  allowed decisions, which mean the same thing in every domain.
* :func:`render_generic` — a complete rendering for a domain that supplies no
  renderer of its own: the view as bounded JSON lines followed by the protocol
  sections. Truncation is always marked, never silent.

A domain normally supplies its own renderer (Town's is ``llm.digest``) and may
reuse the protocol sections so feedback looks the same everywhere.
"""

from __future__ import annotations

import json
import re
from typing import Any

from aftershock.kernel.protocol import Observation

# Regex patterns compiled once
_CONTROL_SEQ = re.compile(r"<\|[^|>]*\|>")  # <|...|> tokens
_BACKTICK = re.compile(r"`+")
_ROLE_PREFIX = re.compile(r"^(system|assistant|user)\s*:\s*", re.IGNORECASE)
_WHITESPACE = re.compile(r"\s+")

# Per top-level view key, the most characters the generic renderer will show.
GENERIC_VALUE_CAP = 1600


def sanitize(text: str, cap: int = 200) -> str:
    """Sanitize agent-authored text for safe inclusion in another agent's prompt.

    Steps (in order):
    1. Strip <|...|> control sequences.
    2. Remove backticks.
    3. Collapse all whitespace (newlines, tabs, multiple spaces) to a single space.
    4. Strip leading "system:", "assistant:", "user:" prefixes (case-insensitive).
    5. Strip surrounding whitespace.
    6. Cap to `cap` characters.
    """
    text = _CONTROL_SEQ.sub("", text)
    text = _BACKTICK.sub("", text)
    text = _WHITESPACE.sub(" ", text)
    text = text.strip()
    while True:
        new = _ROLE_PREFIX.sub("", text)
        if new == text:
            break
        text = new.strip()
    if len(text) > cap:
        text = text[:cap]
    return text


def _render_dict(d: dict) -> str:
    """Render a dict to a compact key=value string for display."""
    return " ".join(f"{k}={v}" for k, v in sorted(d.items()))


def render_protocol_sections(obs: Observation) -> list[str]:
    """Lines for YOUR INBOX, RULINGS, RECENTLY REJECTED and ALLOWED DECISIONS."""
    lines: list[str] = []

    lines.append("YOUR INBOX")
    if obs.inbox:
        for proposal in obs.inbox:
            body_str = _render_dict(proposal.body)
            sanitized_body = sanitize(body_str, cap=200)
            recipient_str = proposal.recipient or "all"
            # Sanitize kernel-controlled fields too (defense-in-depth: a future change
            # making kind a free str or admitting custom recipient labels would otherwise
            # silently open a prompt-injection hole — DESIGN.md:403).
            safe_sender = sanitize(proposal.sender, cap=64)
            safe_kind = sanitize(str(proposal.kind), cap=32)
            safe_recipient = sanitize(recipient_str, cap=64)
            lines.append(
                f"  [{proposal.proposal_id}] from={safe_sender}"
                f" kind={safe_kind} to={safe_recipient}"
            )
            lines.append(f"    body: {sanitized_body}")
    else:
        lines.append("  (empty)")
    lines.append("")

    lines.append("RULINGS")
    if obs.rulings:
        for ruling in obs.rulings:
            outcome = "accepted" if ruling.accepted else "declined"
            reason_str = sanitize(ruling.reason, cap=200) if ruling.reason else ""
            if reason_str:
                lines.append(f"  [{ruling.proposal_id}] {outcome}: {reason_str}")
            else:
                lines.append(f"  [{ruling.proposal_id}] {outcome}")
    else:
        lines.append("  (none)")
    lines.append("")

    lines.append("RECENTLY REJECTED (last 3 ticks)")
    if obs.rejections:
        lines.append("  do not repeat these")
        for rej in obs.rejections:
            reason_str = sanitize(rej.reason, cap=200)
            lines.append(f"  [{rej.decision_id}] {rej.decision_type}: {reason_str}")
    else:
        lines.append("  (none)")
    lines.append("")

    lines.append("ALLOWED DECISIONS")
    if obs.allowed_decisions:
        lines.append("  " + "  ".join(obs.allowed_decisions))
    else:
        lines.append("  (none)")
    return lines


def _compact(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def render_generic(obs: Observation, value_cap: int = GENERIC_VALUE_CAP) -> str:
    """Render any domain's observation: identity, the view, then the protocol sections.

    Each top-level key of the view becomes one line of compact JSON. A value longer
    than ``value_cap`` characters is cut and the cut is stated, so a reader can tell
    something is missing. View content is world-controlled; text that other agents
    wrote reaches a model only through the protocol sections, which sanitize it.
    """
    lines: list[str] = [f"TICK {obs.tick}  ROLE {obs.role}  AGENT {obs.agent_id}", "", "VIEW"]
    if obs.view:
        for key in sorted(obs.view):
            text = _compact(obs.view[key])
            if len(text) > value_cap:
                text = f"{text[:value_cap]} …(+{len(text) - value_cap} chars not shown)"
            lines.append(f"  {key}: {text}")
    else:
        lines.append("  (empty)")
    lines.append("")
    lines.extend(render_protocol_sections(obs))
    return "\n".join(lines)
