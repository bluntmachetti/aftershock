"""The operations seat that releases orders by a rule, under a waiting allowance.

Everything but the order is the scripted seat's: which orders are candidates, the wait
for the suspect list, the routes and their order, that every usable slot is filled
while an order waits, and when an escalation is sent.

**Waiting allowance ``W``.** The seat keeps a *shadow* queue: the original order
(deadline, then id) applied to every candidate it has seen, with the same slots each
tick. The shadow has its own released set, so an order released early by the rule
stays in the shadow until the shadow releases it. An order the shadow releases at
tick ``s`` must be released by ``s + W``; one that reaches that tick goes first, in
shadow order. ``W = 0`` is the original. ``None`` switches the guard off; the shadow is
still kept, for the record.

The seat holds this state for one run and must act on every tick of it. The engine
turns an exception in a seat into a failed tick, so the first failure is kept in
``failure`` and every later tick fails too; whoever runs the seat must check it.
"""

from __future__ import annotations

import copy
from typing import Any

from aftershock.enterprise import constants as C
from aftershock.enterprise.controllers import EnterpriseSeat, _Out
from aftershock.kernel.protocol import AgentResponse, Observation, ProposalKind
from aftershock.playbooks import document_sha256
from aftershock.studies.release_order.rules import (
    Evaluator,
    RuleError,
    Waiting,
    check_permutation,
    order_by_rule,
    validate_rule,
)

SEAT = "operations"


def original_key(order: Waiting) -> tuple[int, str]:
    """The scripted seat's order: earliest deadline, then id."""
    return order.deadline, order.id


class RuleSeat(EnterpriseSeat):
    """Operations, releasing in the order a rule gives."""

    def __init__(self, base: EnterpriseSeat, rule: dict[str, Any], allowance: int | None,
                 evaluator: Evaluator = order_by_rule) -> None:
        if type(base) is not EnterpriseSeat or base.role != SEAT:
            raise ValueError(f"only the plain scripted {SEAT} seat can be replaced")
        if allowance is not None and (not isinstance(allowance, int)
                                      or isinstance(allowance, bool) or allowance < 0):
            raise ValueError("the waiting allowance is an integer >= 0, or None for no limit")
        validate_rule(rule)
        super().__init__(base.role, base.controller, base.takeover, base.playbook_handling)
        self.rule = copy.deepcopy(rule)
        self.allowance = allowance
        self._evaluator = evaluator
        self.failure: str | None = None
        self._next_tick = 0
        self.seen: dict[str, Waiting] = {}
        self.first_seen: dict[str, int] = {}
        self.shadow: dict[str, int] = {}  # order id -> tick, in shadow release order
        self.released: dict[str, tuple[int, str]] = {}  # order id -> (tick, route)
        self.slots: list[int] = []  # usable slots per tick
        self.forced: list[dict[str, Any]] = []  # releases put first by the guard

    def controller_record(self) -> dict[str, Any]:
        """What the manifest and the fingerprint say about this seat."""
        return {
            "kind": "scripted",
            "rule_sha256": document_sha256(self.rule),
            "waiting_allowance": "unrestricted" if self.allowance is None else self.allowance,
        }

    def act_sync(self, observation: Observation) -> AgentResponse:
        if self.failure is not None:
            raise RuleError(f"the seat failed earlier in this run: {self.failure}")
        try:
            if observation.tick != self._next_tick:
                raise RuleError(f"expected tick {self._next_tick}, got {observation.tick}: "
                                "the seat must act on every tick")
            self._next_tick += 1
            response = super().act_sync(observation)
            if len(self.slots) < self._next_tick:
                self.slots.append(0)  # the suspect list is not published: nothing is usable
            return response
        except Exception as exc:
            self.failure = repr(exc)
            raise

    # ------------------------------------------------------------------
    def _advance_shadow(self, tick: int, slots: int) -> None:
        queue = sorted((o for i, o in self.seen.items() if i not in self.shadow),
                       key=original_key)
        for order in queue[:slots]:
            self.shadow[order.id] = tick

    def _due(self, tick: int, waiting: dict[str, Waiting]) -> list[str]:
        if self.allowance is None:
            return []
        return [i for i, at in self.shadow.items()
                if i in waiting and at + self.allowance <= tick]

    def _step_operations(self, tick: int, view: dict[str, Any], org: dict[str, Any],
                         out: _Out) -> None:
        # Candidates, the suspect wait and the slots: as in EnterpriseSeat.
        findings = org["findings"]
        if org["incident"]["kind"] == "integrity" and C.TOPIC_SUSPECT not in findings:
            return
        suspect = set(findings.get(C.TOPIC_SUSPECT, {}).get("value") or [])
        validated = set(findings.get(C.TOPIC_VALIDATED, {}).get("value") or [])
        waiting = {
            q["id"]: Waiting(q["id"], q["deadline"], q["arrival"])
            for q in view["role"]["queue"]
            if q["status"] != "quarantined" and not q["held"]
            and (q["id"] not in suspect or q["id"] in validated)
        }
        slots: list[str] = []
        for name in (C.ROUTE_PRIMARY, C.ROUTE_SECONDARY, C.ROUTE_MANUAL):
            route = org["routes"][name]
            if route["enabled"] and route["approved"]:
                slots.extend([name] * route["capacity"])

        for order_id, order in waiting.items():
            if order_id not in self.seen:
                self.seen[order_id] = order
                self.first_seen[order_id] = tick
        # The guard rests on two facts; a run in which either fails is not a result.
        if set(waiting) != set(self.seen) - set(self.released):
            raise RuleError("the waiting orders are not those seen and not yet released")

        self._advance_shadow(tick, len(slots))
        self.slots.append(len(slots))
        due = self._due(tick, waiting)
        rest = sorted((o for i, o in waiting.items() if i not in set(due)), key=original_key)
        ordered = due + check_permutation(self._evaluator(self.rule, tick, tuple(rest)), rest)

        for order_id, route_name in zip(ordered, slots, strict=False):
            out.decide("release_order", order_id=order_id, route=route_name)
            self.released[order_id] = (tick, route_name)
        self.forced.extend({"tick": tick, "order_id": i} for i in due[:len(slots)])
        left = sorted((waiting[i] for i in ordered[len(slots):]), key=original_key)
        at_risk = [o.id for o in left if o.deadline - tick == 1]
        if at_risk:
            out.propose(ProposalKind.ESCALATION, "incident_command", {
                "order_ids": at_risk,
                "reason": "orders due next tick and no approved route has capacity",
            })

    # ------------------------------------------------------------------
    def guard_report(self, ticks: int) -> dict[str, Any]:
        """Whether every promise that falls inside a run of ``ticks`` ticks was kept."""
        broken, untestable, tested = [], [], 0
        if self.allowance is not None:
            for order_id, at in self.shadow.items():
                limit = at + self.allowance
                actual = self.released.get(order_id)
                if limit > ticks - 1:
                    untestable.append(order_id)
                    continue
                tested += 1
                if actual is None or actual[0] > limit:
                    broken.append({"order_id": order_id, "limit": limit,
                                   "released": actual[0] if actual else None})
        return {
            "kept": not broken, "broken": broken, "tested": tested,
            "untestable": sorted(untestable), "forced": len(self.forced),
            "slots_fell_at": [t for t in range(1, len(self.slots))
                              if self.slots[t] < self.slots[t - 1]],
        }
