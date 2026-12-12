"""Observation -> user prompt for a model-backed order-release seat.

Built only from the :class:`~aftershock.kernel.protocol.Observation`: nothing here
can see the world. Every value is shown as compact JSON on its own line, in a fixed
order, and any view key this renderer does not know is still shown (under its own
name) rather than dropped, so the prompt never hides or adds information. The
prompt ends with :func:`aftershock.llm.render.render_protocol_sections`, so inbox,
rulings and rejections look the same as in every other domain.
"""

from __future__ import annotations

import json
from typing import Any

from aftershock.kernel.protocol import Observation
from aftershock.llm.render import render_protocol_sections

PUBLIC_KEYS: tuple[str, ...] = ("status_page", "notices")
ORG_KEYS: tuple[str, ...] = ("incident", "routes", "capacity", "queue", "findings")
KNOWN_VIEW_KEYS = frozenset({"tick", "public", "org", "role"})

HEADER_PUBLIC = "PUBLIC (what customers can see)"
HEADER_ORG = "ORGANISATION (shared by every seat)"
HEADER_WORK = "  work (one item per line):"
HEADER_EVIDENCE = "YOUR SEAT'S OWN EVIDENCE"
HEADER_OTHER = "OTHER"


def compact(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      default=str)


def _keyed(block: dict[str, Any], first: tuple[str, ...]) -> list[str]:
    keys = [k for k in first if k in block] + sorted(k for k in block if k not in first)
    return [f"  {key}: {compact(block[key])}" for key in keys]


def render_enterprise(obs: Observation) -> str:
    view = obs.view or {}
    public = view.get("public") or {}
    org = dict(view.get("org") or {})
    work = org.pop("work", [])
    lines: list[str] = [f"TICK {obs.tick}  ROLE {obs.role}  AGENT {obs.agent_id}", ""]
    lines.append(HEADER_PUBLIC)
    lines.extend(_keyed(public, PUBLIC_KEYS) or ["  (none)"])
    lines.append("")
    lines.append(HEADER_ORG)
    lines.extend(_keyed(org, ORG_KEYS))
    lines.append(HEADER_WORK)
    lines.extend(f"    {compact(row)}" for row in work)
    if not work:
        lines.append("    (none)")
    lines.append("")
    lines.append(HEADER_EVIDENCE)
    lines.append(f"  {compact(view.get('role') or {})}")
    lines.append("")
    other = {k: v for k, v in view.items() if k not in KNOWN_VIEW_KEYS}
    if other:
        lines.append(HEADER_OTHER)
        lines.extend(_keyed(other, ()))
        lines.append("")
    lines.extend(render_protocol_sections(obs))
    return "\n".join(lines)
