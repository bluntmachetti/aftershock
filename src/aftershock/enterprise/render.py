"""Plain-text rendering of an observation for a model-backed seat.

Built only from the ``Observation``: nothing here can see the world.
"""

from __future__ import annotations

import json
from typing import Any

from aftershock.kernel.protocol import Observation


def _dump(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(", ", ": "), ensure_ascii=True)


def render_observation(observation: Observation) -> str:
    view = observation.view
    org = view.get("org", {})
    lines = [
        f"Tick {observation.tick}. You are {observation.agent_id} (role {observation.role}).",
        "",
        "PUBLIC (what customers can see):",
        f"  status page: {view.get('public', {}).get('status_page', '')}",
        f"  notices sent: {_dump(view.get('public', {}).get('notices', []))}",
    ]
    if "architecture_revision" in view.get("public", {}):
        lines.append(f"  architecture revision: {view['public']['architecture_revision']}")
    if "playbook" in org:
        lines.append("")
        lines.append(f"PLAYBOOK (shared by the whole response): {_dump(org['playbook'])}")
    lines += [
        "",
        "ORGANISATION (shared by the whole response):",
        f"  incident: {_dump(org.get('incident', {}))}",
        f"  routes: {_dump(org.get('routes', {}))}",
        f"  recovery capacity: {_dump(org.get('capacity', {}))}",
        f"  order queue: {_dump(org.get('queue', {}))}",
        f"  findings: {_dump(org.get('findings', {}))}",
        "  work items:",
    ]
    for row in org.get("work", []):
        lines.append(f"    - {_dump(row)}")
    lines += ["", "YOUR PRIVATE EVIDENCE:", f"  {_dump(view.get('role', {}))}", ""]
    if observation.inbox:
        lines.append("INBOX:")
        for proposal in observation.inbox:
            lines.append(
                f"  - {proposal.proposal_id} from {proposal.sender} "
                f"({proposal.kind.value}): {_dump(proposal.body)}"
            )
    if observation.rulings:
        lines.append("OUTCOMES OF YOUR PROPOSALS:")
        for ruling in observation.rulings:
            verdict = "accepted" if ruling.accepted else "declined"
            lines.append(f"  - {ruling.proposal_id}: {verdict} by {ruling.decided_by} "
                         f"{ruling.reason}".rstrip())
    if observation.rejections:
        lines.append("YOUR REJECTED DECISIONS:")
        for rejection in observation.rejections:
            lines.append(f"  - {rejection.decision_id} ({rejection.decision_type}): "
                         f"{rejection.reason}")
    lines.append(f"ALLOWED DECISIONS: {', '.join(observation.allowed_decisions)}")
    return "\n".join(lines) + "\n"
