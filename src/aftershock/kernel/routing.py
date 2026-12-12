"""Versioned proposal-routing policy (pure, no IO).

``LEGACY`` reproduces the routing the published 2026 runs used: an unaddressed
non-info proposal fell through to the arbiter, any addressed proposal was
bilateral (unknown recipients were dropped silently on delivery), any agent
could answer a bilateral proposal, and a bilateral outcome never reached its
sender. ``CURRENT`` enforces the typed addressing table below, binds every reply
to its proposal, recipient and lifetime, and returns exactly one outcome to the
original sender, and validates each decision against the live world at the
moment it is applied (``validate_at_apply``).

CURRENT addressing table:

================  ===============================  ===============================
kind              recipient None                   recipient = known other agent
================  ===============================  ===============================
resource_request  ARBITRATED (resolver, same tick) rejected (arbitrated)
info_share        BROADCAST (all others, next)     DIRECT (that agent, next tick)
escalation        rejected (recipient required)    BILATERAL
task_handoff      rejected (recipient required)    BILATERAL
================  ===============================  ===============================
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from aftershock.kernel.protocol import Proposal, ProposalKind
from aftershock.kernel.versions import PROTOCOL_CURRENT, PROTOCOL_LEGACY


class Route(StrEnum):
    ARBITRATED = "arbitrated"  # handed to the resolver in the same tick
    BROADCAST = "broadcast"  # every other agent's inbox next tick, auto-accepted
    DIRECT = "direct"  # one agent's inbox next tick, auto-accepted, no reply expected
    BILATERAL = "bilateral"  # recipient's inbox next tick, answered or expired


@dataclass(frozen=True)
class ProtocolPolicy:
    version: str
    typed_addressing: bool  # enforce the addressing table
    bind_responses: bool  # a reply must come from the recipient, once, within the lifetime
    sender_feedback: bool  # every proposal outcome reaches its original sender exactly once
    bilateral_ttl_ticks: int = 1  # response opportunities after delivery (>= 1)
    # Re-validate each decision against the live world immediately before applying
    # it, so two individually valid but conflicting decisions cannot both apply.
    validate_at_apply: bool = False

    def __post_init__(self) -> None:
        if self.bilateral_ttl_ticks < 1:
            raise ValueError("bilateral_ttl_ticks must be >= 1")


LEGACY = ProtocolPolicy(PROTOCOL_LEGACY, False, False, False)
CURRENT = ProtocolPolicy(PROTOCOL_CURRENT, True, True, True, validate_at_apply=True)

_BY_NAME = {
    "legacy": LEGACY,
    "current": CURRENT,
    PROTOCOL_LEGACY: LEGACY,
    PROTOCOL_CURRENT: CURRENT,
}


def policy_for(name_or_version: str) -> ProtocolPolicy:
    """Resolve ``"legacy"``/``"current"`` or a protocol version string."""
    try:
        return _BY_NAME[name_or_version]
    except KeyError:
        valid = ", ".join(sorted(_BY_NAME))
        raise ValueError(f"unknown protocol {name_or_version!r}; valid: {valid}") from None


def valid_recipients(sender: str, agent_ids: Iterable[str]) -> str:
    """Sorted, comma-joined agent ids a sender may address (itself excluded)."""
    return ", ".join(sorted(a for a in agent_ids if a != sender))


def classify(
    policy: ProtocolPolicy, proposal: Proposal, agent_ids: Iterable[str]
) -> tuple[Route | None, str | None]:
    """Route a proposal: ``(route, None)`` when routable, ``(None, reason)`` when not.

    Duplicate proposal ids are a stateful check made by the engine, not here.
    """
    recipient = proposal.recipient
    kind = proposal.kind
    if not policy.typed_addressing:
        if recipient is None:
            return (Route.BROADCAST if kind == ProposalKind.INFO_SHARE else Route.ARBITRATED), None
        return Route.BILATERAL, None

    ids = tuple(agent_ids)
    if kind == ProposalKind.RESOURCE_REQUEST:
        if recipient is None:
            return Route.ARBITRATED, None
        return None, "resource_request is arbitrated; omit the recipient"
    if recipient is None:
        if kind == ProposalKind.INFO_SHARE:
            return Route.BROADCAST, None
        return None, (
            f"{kind.value} requires a recipient; "
            f"valid recipients: {valid_recipients(proposal.sender, ids)}"
        )
    if recipient == proposal.sender:
        return None, (
            "cannot address a proposal to yourself; "
            f"valid recipients: {valid_recipients(proposal.sender, ids)}"
        )
    if recipient not in ids:
        return None, (
            f"unknown recipient {recipient!r}; "
            f"valid recipients: {valid_recipients(proposal.sender, ids)}"
        )
    if kind == ProposalKind.INFO_SHARE:
        return Route.DIRECT, None
    return Route.BILATERAL, None
