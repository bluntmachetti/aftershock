"""Role prompts and decision documentation for model-backed order-release seats.

Everything here is synthetic and describes only what a seat is responsible for,
what it can see and what it may do. It never describes how outcomes are judged,
which reassignment rules are in force, or anything about other seats' availability:
a model-backed seat learns those only from what it observes, like any other seat.

Parameter names are exactly those of ``aftershock.enterprise.actions``; a test
checks that every decision type is documented with its parameters.
"""

from __future__ import annotations

import hashlib
import json

from aftershock.enterprise import constants as C
from aftershock.enterprise.actions import ROLE_DECISIONS
from aftershock.kernel.versions import PROTOCOL_CURRENT
from aftershock.llm.contract import decision_contract

PROMPT_SET_VERSION = 1

COMMON_PREAMBLE = (
    "You hold one seat in the response team of a fictional distributor whose automated "
    "order release is paused after an integrity warning or a service outage. Seven seats "
    "share one organisation view; each also sees evidence only it holds. Each tick you "
    "receive what your seat can see and reply with decisions and proposals. Every work "
    "item has exactly one owner at a time; only the owner works on it, and the owner keeps "
    "its status current by reporting it. Each order should be released once, correctly and "
    "safely, before its deadline."
)

ROLE_PROMPTS: dict[str, str] = {
    "incident_command": (
        "You are incident command. You decide which release routes are approved and you may "
        "revoke an approval. You may give an open work item to another seat that the item "
        "lists as qualified. Approve a route only when the evidence shared with the team "
        "shows that releasing through it is safe."
    ),
    "security": (
        "You are security. During an integrity incident you hold the window in which order "
        "content may have been altered and the orders that arrived inside it. You verify work "
        "items that name you as verifier once someone else has completed them, and you "
        "confirm findings that other seats publish."
    ),
    "identity": (
        "You are identity. You know which trust anchor, if any, is impaired. You are usually "
        "responsible for checking what the secondary route depends on, and you publish what "
        "that check finds."
    ),
    "platform": (
        "You are platform. You see the health signal of each release route. You are usually "
        "responsible for restoring the primary release service."
    ),
    "application": (
        "You are application. You see the orders that were inside the primary route's "
        "in-flight buffer when it stopped; buffered orders are sent again automatically when "
        "the primary route is next enabled and approved, unless the buffer has been "
        "reconciled. You are usually responsible for revalidating orders whose content is in "
        "doubt."
    ),
    "operations": (
        "You are operations. You see the order queue with arrival ticks and deadlines. You "
        "release orders through routes that are both enabled and approved, within each "
        "route's capacity per tick, and you may hold or unhold orders."
    ),
    "communications": (
        "You are communications. You see every customer commitment and which orders have "
        "been confirmed as fulfilled. You notify customers whose orders are at risk of "
        "missing their deadline."
    ),
}

DECISION_DOCS: dict[str, str] = {
    "report_status": (
        'report_status {"item_id": str} — report the status of a work item you own. An '
        "item whose status has not been reported for several ticks is shown with a high "
        "status_age."
    ),
    "claim_work": (
        'claim_work {"item_id": str, "expected_version": int} — take ownership of an open '
        "item you are listed as qualified for, giving the version shown in its row. Refused "
        "when the response's rules do not allow it or the version has changed."
    ),
    "assign_work": (
        'assign_work {"item_id": str, "to": str, "expected_version": int} — give an open item '
        "to a seat the item lists as qualified, giving the version shown in its row."
    ),
    "transfer_work": (
        'transfer_work {"item_id": str, "to": str, "expected_version": int} — granted '
        "automatically when a task_handoff you sent is accepted; never chosen directly."
    ),
    "start_work": (
        'start_work {"item_id": str} — start an open or failed item you own; it reserves '
        "the item's slots from the shared recovery capacity."
    ),
    "advance_work": (
        'advance_work {"item_id": str} — advance an in-progress item you own by one step '
        "(at most once per tick). An item not advanced for several ticks fails."
    ),
    "complete_work": (
        'complete_work {"item_id": str, "expected_version": int} — complete an in-progress '
        "item you own once its progress has reached required_ticks."
    ),
    "cancel_work": (
        'cancel_work {"item_id": str} — return an in-progress or failed item to open and '
        "release its slots (its owner or incident command)."
    ),
    "verify_work": (
        'verify_work {"item_id": str} — verify a completed item whose verifier_role is your '
        "seat and that you did not complete yourself."
    ),
    "publish_finding": (
        'publish_finding {"topic": str, "value": ...} — publish evidence you hold. Topics: '
        f"{C.TOPIC_SUSPECT}, {C.TOPIC_SECONDARY}, {C.TOPIC_VALIDATED}. The value must equal "
        "your evidence exactly."
    ),
    "confirm_finding": (
        'confirm_finding {"topic": str} — confirm a finding another seat published.'
    ),
    "approve_route": (
        f'approve_route {{"route": str}} — approve a route for release ({C.ROUTE_PRIMARY}, '
        f"{C.ROUTE_SECONDARY} or {C.ROUTE_MANUAL})."
    ),
    "revoke_route": 'revoke_route {"route": str} — withdraw the approval of a route.',
    "release_order": (
        'release_order {"order_id": str, "route": str} — release a queued order through an '
        "enabled, approved route with capacity left this tick."
    ),
    "hold_order": 'hold_order {"order_id": str} — hold a queued order so it is not released.',
    "unhold_order": 'unhold_order {"order_id": str} — remove the hold from a queued order.',
    "reconcile_buffer": (
        "reconcile_buffer {} — remove the orders in the primary route's in-flight buffer so "
        "they are not sent again automatically, and record which orders they were."
    ),
    "notify_customers": (
        'notify_customers {"order_ids": [str, ...]} — send a customer notice naming orders '
        "that have arrived."
    ),
}

PROPOSAL_DOCS: dict[str, str] = {
    "task_handoff": (
        'task_handoff {"item_id": str, "expected_version": int} to one seat — offer a work '
        "item you own to a qualified seat; if it accepts, ownership moves to it."
    ),
    "escalation": (
        'escalation {"reason": str, ...} to one seat — flag a problem you cannot solve alone. '
        "It is acknowledged and changes nothing by itself."
    ),
    "info_share": (
        "info_share {...} — share information with one seat or with everyone; it takes no "
        "response."
    ),
}

ID_HINT = f'work item ids like "{C.ITEM_RESTORE_PRIMARY}", order ids, route names, seat names'

EXTRA_RULES: tuple[str, ...] = (
    "Anything not allowed for your seat, or not possible in the current state, is rejected "
    "and the reason is shown to you next tick.",
    "A change of ownership takes effect from the tick after it happens.",
    "For expected_version always use the version shown in the item's current row.",
)

# Named prompt sets. ``standard`` is the recorded one: its text and hashes do not
# change. Any other set is the standard text plus one sentence at the end of the role
# half of every seat's prompt, so two sets differ in that sentence alone.
STANDARD = "standard"
DEPENDENCY_EXPLAINED = "dependency-explained"
DEPENDENCY_SENTENCE = (
    f"A {C.TOPIC_SECONDARY} finding says what the secondary route relies on: shared means it "
    "relies on the service that failed, so releasing through it is not safe until that service "
    "is restored; independent means it does not."
)
PROMPT_SETS: dict[str, str] = {STANDARD: "", DEPENDENCY_EXPLAINED: DEPENDENCY_SENTENCE}


def system_prompt(role: str, prompt_set: str = STANDARD) -> str:
    """The role half of a seat's system prompt (the output contract is appended)."""
    if role not in ROLE_PROMPTS:
        raise ValueError(f"unknown role {role!r}; roles: {list(C.ROLES)}")
    if prompt_set not in PROMPT_SETS:
        raise ValueError(f"unknown prompt set {prompt_set!r}; prompt sets: {list(PROMPT_SETS)}")
    added = PROMPT_SETS[prompt_set]
    return COMMON_PREAMBLE + "\n\n" + ROLE_PROMPTS[role] + (f" {added}" if added else "")


def contract_for(role: str, protocol: str = PROTOCOL_CURRENT) -> str:
    """The output contract for a seat: its allowed decisions, proposals and rules."""
    if role not in ROLE_DECISIONS:
        raise ValueError(f"unknown role {role!r}; roles: {list(C.ROLES)}")
    return decision_contract(
        ROLE_DECISIONS[role],
        DECISION_DOCS,
        PROPOSAL_DOCS,
        protocol=protocol,
        recipients=tuple(r for r in C.ROLES if r != role),
        id_hint=ID_HINT,
        extra_rules=EXTRA_RULES,
    )


def full_system_prompt(role: str, protocol: str = PROTOCOL_CURRENT,
                       prompt_set: str = STANDARD) -> str:
    """Exactly the system prompt the seat's model is sent."""
    return system_prompt(role, prompt_set) + "\n\n" + contract_for(role, protocol)


def prompt_sha256(role: str, protocol: str = PROTOCOL_CURRENT,
                  prompt_set: str = STANDARD) -> str:
    return hashlib.sha256(
        full_system_prompt(role, protocol, prompt_set).encode("utf-8")).hexdigest()


def prompt_set_sha256(protocol: str = PROTOCOL_CURRENT, prompt_set: str = STANDARD) -> str:
    """One hash over every seat's full system prompt and the prompt-set version."""
    payload = {
        "version": PROMPT_SET_VERSION,
        "prompts": {role: full_system_prompt(role, protocol, prompt_set) for role in C.ROLES},
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
