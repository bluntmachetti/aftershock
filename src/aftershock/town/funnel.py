"""Negotiation funnel and proposal-delivery classification from recorded runs.

Reads ``ticks.ndjson`` as plain JSON (stdlib only) and decides, for every
proposal an agent sent, where it went: broadcast, the arbiter, a recipient's
inbox, or nowhere. The decision uses only what the run record holds, so it works
on legacy runs and on runs recorded under the current protocol alike:

- A proposal with no recipient is routed to the arbiter in the tick it was sent
  (``info_share`` is a broadcast instead). A non-``resource_request`` proposal
  the arbiter refuses there (legacy: ``kernel:default`` "no arbiter configured")
  never reached anyone and is *unrouted*.
- A proposal with a recipient is *unrouted* when the kernel refuses it — a
  ``kernel:*`` refusal (current protocol: ``kernel:addressing``) in the tick it
  was sent — or when the recipient is not an agent of the run (legacy kernels
  drop such proposals without a ruling). Otherwise it was *delivered* to the
  recipient's inbox at the next tick, where the recipient's own ruling
  (accept/decline) or ``kernel:timeout`` closes it; a directed ``info_share``
  (current protocol) is delivered and auto-accepted by ``kernel:direct``.
  Outcomes are read from the next tick only (the default one-tick lifetime); a
  proposal ruled later shows as ``no_ruling``.

Proposal ids are unique within a tick only, so a ruling is matched to a
proposal by id *and* by the tick and decider that can rule on it.

:func:`escalation_funnel` counts messages, not independent trials: one agent
may escalate the same mission on several ticks, and every message is counted.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Delivery statuses.
BROADCAST = "broadcast"
ARBITER = "arbiter"
UNROUTED = "unrouted"
DELIVERED = "delivered"

# Outcomes of a delivered bilateral proposal.
ACCEPTED = "accepted"
DECLINED = "declined"
TIMED_OUT = "timed_out"
PENDING = "pending"  # sent on the last recorded tick: no tick exists to rule on it
NO_RULING = "no_ruling"

_TIMEOUT = "kernel:timeout"
_DIRECT = "kernel:direct"


@dataclass(frozen=True)
class ProposalFate:
    """Where one recorded proposal went and how it ended."""

    tick: int
    proposal_id: str
    sender: str
    recipient: str | None
    kind: str
    body: dict[str, Any]
    status: str  # BROADCAST | ARBITER | UNROUTED | DELIVERED
    outcome: str  # for DELIVERED: ACCEPTED|DECLINED|TIMED_OUT|PENDING|NO_RULING; else ""
    decided_by: str  # the ruling's decider, "" when no ruling was recorded
    reason: str  # why it was unrouted, "" otherwise


def load_ticks(run_dir: Path) -> list[dict[str, Any]]:
    """Return the tick records of a run as plain dicts, in recorded order."""
    path = Path(run_dir) / "ticks.ndjson"
    if not path.exists():
        return []
    ticks: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            ticks.append(json.loads(line))
    return ticks


def run_agents(ticks: list[dict[str, Any]]) -> set[str]:
    """Every agent id that responded or was observed in any tick."""
    agents: set[str] = set()
    for record in ticks:
        for resp in record.get("responses", []):
            agents.add(resp["agent_id"])
        agents.update(record.get("observation_digests", {}).keys())
    return agents


def _rulings_for(record: dict[str, Any] | None, proposal_id: str) -> list[dict[str, Any]]:
    if record is None:
        return []
    return [r for r in record.get("rulings", []) if r.get("proposal_id") == proposal_id]


def classify_proposals(ticks: list[dict[str, Any]]) -> list[ProposalFate]:
    """Classify every proposal in the run, in (tick, agent, emission) order."""
    agents = run_agents(ticks)
    by_tick = {record["tick"]: record for record in ticks}
    fates: list[ProposalFate] = []

    for record in ticks:
        t = record["tick"]
        nxt = by_tick.get(t + 1)
        for resp in record.get("responses", []):
            for prop in resp.get("proposals", []):
                pid = prop.get("proposal_id", "")
                kind = prop.get("kind", "")
                recipient = prop.get("recipient")
                same_tick = _rulings_for(record, pid)
                status, outcome, decided_by, reason = _classify(
                    kind, recipient, same_tick, _rulings_for(nxt, pid), nxt is None, agents
                )
                fates.append(ProposalFate(
                    tick=t,
                    proposal_id=pid,
                    sender=prop.get("sender", resp["agent_id"]),
                    recipient=recipient,
                    kind=kind,
                    body=prop.get("body", {}) or {},
                    status=status,
                    outcome=outcome,
                    decided_by=decided_by,
                    reason=reason,
                ))
    return fates


def _classify(
    kind: str,
    recipient: str | None,
    same_tick: list[dict[str, Any]],
    next_tick: list[dict[str, Any]],
    run_ended: bool,
    agents: set[str],
) -> tuple[str, str, str, str]:
    # Same-tick kernel refusals. kernel:timeout in this tick belongs to a proposal
    # sent the tick before that happens to share this id, so it is ignored here.
    kernel_refusals = [
        r for r in same_tick
        if str(r.get("decided_by", "")).startswith("kernel:")
        and r.get("decided_by") != _TIMEOUT
        and not r.get("accepted", False)
    ]

    if recipient is None:
        if kind == "info_share":
            return BROADCAST, "", "kernel:broadcast", ""
        if kind == "resource_request":
            decided = same_tick[0]["decided_by"] if same_tick else ""
            return ARBITER, "", decided, ""
        arbiter_rulings = [
            r for r in same_tick
            if str(r.get("decided_by", "")).startswith("kernel:")
            and r.get("decided_by") != _TIMEOUT
        ]
        if arbiter_rulings and arbiter_rulings[0].get("accepted", False):
            return ARBITER, "", arbiter_rulings[0]["decided_by"], ""
        if arbiter_rulings:
            ruling = arbiter_rulings[0]
            return UNROUTED, "", ruling["decided_by"], f"no recipient: {ruling.get('reason', '')}"
        return UNROUTED, "", "", "no recipient: no ruling recorded"

    if kernel_refusals:
        ruling = kernel_refusals[0]
        return UNROUTED, "", ruling["decided_by"], ruling.get("reason", "") or "kernel refusal"
    if recipient not in agents:
        return UNROUTED, "", "", f"unknown recipient {recipient!r}"
    direct = [r for r in same_tick if r.get("decided_by") == _DIRECT and r.get("accepted")]
    if direct:
        return DELIVERED, ACCEPTED, _DIRECT, ""

    if run_ended:
        return DELIVERED, PENDING, "", ""
    for ruling in next_tick:
        decided_by = ruling.get("decided_by", "")
        if decided_by == recipient:
            outcome = ACCEPTED if ruling.get("accepted", False) else DECLINED
            return DELIVERED, outcome, decided_by, ""
        if decided_by == _TIMEOUT:
            return DELIVERED, TIMED_OUT, decided_by, ""
    return DELIVERED, NO_RULING, "", ""


def escalation_funnel(run_dir: Path) -> dict[str, Any]:
    """Count the escalation funnel and other proposal kinds for one run.

    These are message counts, not independent trials: an agent that escalates
    the same mission on three ticks contributes three attempts.

    Keys: ``ticks``; ``escalations`` (attempts), ``escalations_unrouted`` (no
    recipient, unknown recipient, or kernel refusal — never reached an inbox),
    ``escalations_delivered``, and of the delivered ``escalations_accepted``,
    ``escalations_declined``, ``escalations_timed_out``, ``escalations_other``
    (no ruling yet: run ended or none recorded); ``escalations_unrouted_by``
    breaks unrouted down by deciding ruling; plus ``task_handoff``,
    ``resource_request`` and ``info_share`` proposal counts.
    """
    ticks = load_ticks(Path(run_dir))
    fates = classify_proposals(ticks)

    counts: dict[str, Any] = {
        "ticks": len(ticks),
        "escalations": 0,
        "escalations_unrouted": 0,
        "escalations_delivered": 0,
        "escalations_accepted": 0,
        "escalations_declined": 0,
        "escalations_timed_out": 0,
        "escalations_other": 0,
        "escalations_unrouted_by": {},
        "task_handoff": 0,
        "resource_request": 0,
        "info_share": 0,
    }
    unrouted_by: dict[str, int] = {}
    for fate in fates:
        if fate.kind in ("task_handoff", "resource_request", "info_share"):
            counts[fate.kind] += 1
        if fate.kind != "escalation":
            continue
        counts["escalations"] += 1
        if fate.status == DELIVERED:
            counts["escalations_delivered"] += 1
            key = {
                ACCEPTED: "escalations_accepted",
                DECLINED: "escalations_declined",
                TIMED_OUT: "escalations_timed_out",
            }.get(fate.outcome, "escalations_other")
            counts[key] += 1
        elif fate.status == UNROUTED:
            counts["escalations_unrouted"] += 1
            label = fate.decided_by or ("unknown_recipient" if fate.recipient else "no_ruling")
            unrouted_by[label] = unrouted_by.get(label, 0) + 1
        else:
            # Accepted by an arbiter: neither unrouted nor bilaterally delivered.
            counts["escalations_other"] += 1
    counts["escalations_unrouted_by"] = dict(sorted(unrouted_by.items()))
    return counts


def sum_funnels(funnels: list[dict[str, Any]]) -> dict[str, Any]:
    """Add per-run funnels into one total (``escalations_unrouted_by`` merged)."""
    total: dict[str, Any] = {}
    by: dict[str, int] = {}
    for f in funnels:
        for key, value in f.items():
            if key == "escalations_unrouted_by":
                for label, n in value.items():
                    by[label] = by.get(label, 0) + n
            else:
                total[key] = total.get(key, 0) + value
    total["escalations_unrouted_by"] = dict(sorted(by.items()))
    return dict(sorted(total.items()))
