"""Proposal resolution: nothing is auctioned; an accepted handoff becomes a transfer.

A ``task_handoff`` from the current owner, accepted by its recipient, is granted
a ``transfer_work`` decision authorized as the SENDER (the kernel validates it
again against the live world when it is applied). A handoff that cannot
transfer — the sender is not the owner, the version is stale, the policy
forbids handoffs, the body is malformed — is ruled declined and grants nothing.
Escalations are acknowledged and change nothing by themselves.
"""

from __future__ import annotations

import random
from typing import Any

from aftershock.enterprise.state import EnterpriseWorld
from aftershock.kernel.protocol import (
    Decision,
    Proposal,
    ProposalKind,
    ProposalResponse,
    ProposalRuling,
)

RESOLVER_NAME = "kernel:enterprise"


def handoff_error(world: EnterpriseWorld, proposal: Proposal) -> str | None:
    body = proposal.body
    item_id = body.get("item_id")
    version = body.get("expected_version")
    if not isinstance(item_id, str) or not isinstance(version, int) or isinstance(version, bool):
        return "a handoff body needs item_id (string) and expected_version (integer)"
    if item_id not in world.items:
        return f"unknown work item {item_id!r}"
    return world.ledger.transfer_error(item_id, proposal.sender, proposal.recipient or "", version)


class EnterpriseResolver:
    name = "enterprise"

    def resolve(
        self,
        world: Any,
        tick: int,
        arbiter: list[Proposal],
        answered: list[tuple[Proposal, ProposalResponse]],
        expired: list[Proposal],
        rng: random.Random,
    ) -> tuple[list[ProposalRuling], list[Decision]]:
        rulings: list[ProposalRuling] = []
        grants: list[Decision] = []
        for proposal, response in answered:
            if proposal.kind == ProposalKind.TASK_HANDOFF and response.accept:
                reason = handoff_error(world, proposal)
                if reason is not None:
                    rulings.append(ProposalRuling(
                        proposal_id=proposal.proposal_id, accepted=False,
                        decided_by=RESOLVER_NAME, reason=f"handoff not transferred: {reason}",
                    ))
                    continue
                rulings.append(ProposalRuling(
                    proposal_id=proposal.proposal_id, accepted=True,
                    decided_by=response.responder, reason=response.note,
                ))
                grants.append(Decision(
                    decision_id=f"{proposal.proposal_id}-grant",
                    agent_id=proposal.sender,
                    decision_type="transfer_work",
                    params={
                        "item_id": proposal.body["item_id"],
                        "to": proposal.recipient,
                        "expected_version": proposal.body["expected_version"],
                    },
                ))
                continue
            rulings.append(ProposalRuling(
                proposal_id=proposal.proposal_id, accepted=response.accept,
                decided_by=response.responder, reason=response.note,
            ))
        for proposal in expired:
            rulings.append(ProposalRuling(
                proposal_id=proposal.proposal_id, accepted=False,
                decided_by="kernel:timeout", reason="no response",
            ))
        for proposal in arbiter:
            rulings.append(ProposalRuling(
                proposal_id=proposal.proposal_id, accepted=False, decided_by=RESOLVER_NAME,
                reason="nothing is auctioned here: request work by handoff or escalation",
            ))
        return rulings, grants
