"""Scripted controllers: seven per-role seats acting only on their Observation.

A seat is constructed from configuration alone — its role, the controller set
it belongs to and the takeover channel its arm uses — and never holds a
reference to the world, the fixture or another agent. It emits exactly the
decisions and proposals a model-backed seat would, through the same kernel path.

The work-item lifecycle, finding publication, handoff replies and takeover
behaviour are the SAME code for every seat, parameterised by role, so a backup
behaves identically whichever arm it is in.
"""

from __future__ import annotations

from typing import Any

from aftershock.enterprise import constants as C
from aftershock.kernel.agents import ScriptedAgent
from aftershock.kernel.protocol import (
    AgentResponse,
    Decision,
    Observation,
    Proposal,
    ProposalKind,
    ProposalResponse,
)
from aftershock.ownership import POLICY_COMMANDER, POLICY_PEER

# Work priority: the order the playbook lists recovery items (configuration, not truth).
ITEM_PRIORITY: tuple[str, ...] = tuple(spec[0] for spec in C.WORK_ITEM_SPECS)


def _priority(item_id: str) -> int:
    return ITEM_PRIORITY.index(item_id) if item_id in ITEM_PRIORITY else len(ITEM_PRIORITY)


class _Out:
    """Collects one tick's output with tick-qualified, sortable ids."""

    def __init__(self, agent_id: str, tick: int) -> None:
        self.agent_id = agent_id
        self.tick = tick
        self.decisions: list[Decision] = []
        self.proposals: list[Proposal] = []
        self.responses: list[ProposalResponse] = []

    def decide(self, decision_type: str, **params: Any) -> None:
        self.decisions.append(Decision(
            decision_id=f"{self.agent_id}-t{self.tick:02d}-d{len(self.decisions):02d}",
            agent_id=self.agent_id, decision_type=decision_type, params=params,
        ))

    def propose(self, kind: ProposalKind, recipient: str | None, body: dict[str, Any]) -> None:
        self.proposals.append(Proposal(
            proposal_id=f"{self.agent_id}-t{self.tick:02d}-p{len(self.proposals):02d}",
            sender=self.agent_id, recipient=recipient, kind=kind, body=body,
        ))

    def respond(self, proposal_id: str, accept: bool, note: str = "") -> None:
        self.responses.append(ProposalResponse(
            proposal_id=proposal_id, responder=self.agent_id, accept=accept, note=note,
        ))

    def response(self) -> AgentResponse:
        return AgentResponse(
            agent_id=self.agent_id, decisions=tuple(self.decisions),
            proposals=tuple(self.proposals), responses=tuple(self.responses),
        )


class EnterpriseSeat(ScriptedAgent):
    """One scripted seat. ``takeover`` is the reassignment channel this arm uses."""

    def __init__(self, role: str, controller: str = "reference", takeover: str = "fixed",
                 playbook_handling: str = C.PLAYBOOK_DEFAULT_HANDLING) -> None:
        if role not in C.ROLES:
            raise ValueError(f"unknown role {role!r}; roles: {list(C.ROLES)}")
        if controller not in C.CONTROLLERS:
            raise ValueError(f"unknown controller {controller!r}; valid: {list(C.CONTROLLERS)}")
        if playbook_handling not in C.PLAYBOOK_HANDLINGS:
            raise ValueError(f"unknown playbook_handling {playbook_handling!r}; "
                             f"valid: {list(C.PLAYBOOK_HANDLINGS)}")
        super().__init__(role, role)
        self.controller = controller
        self.takeover = takeover
        self.playbook_handling = playbook_handling

    # ------------------------------------------------------------------
    def act_sync(self, observation: Observation) -> AgentResponse:
        out = _Out(self.agent_id, observation.tick)
        if self.controller == "no_response":
            return out.response()
        view = observation.view
        org = view["org"]
        self._reply(observation, org, out)
        self._publish(view, org, out)
        self._own_work(observation.tick, org, out)
        self._take_over(org, out)
        role_step = getattr(self, f"_step_{self.role}", None)
        if role_step is not None:
            role_step(observation.tick, view, org, out)
        return out.response()

    async def act_stale(self, remembered: Observation, current: Observation) -> AgentResponse:
        """On returning from a silence: one action from pre-outage knowledge.

        The seat tries to finish what it remembers owning, with the ownership
        version it remembers. The world must judge that against current state.
        """
        out = _Out(self.agent_id, current.tick)
        for row in remembered.view["org"]["work"]:
            if row["owner"] == self.agent_id and row["open"] and row["state"] != "verified":
                out.decide("complete_work", item_id=row["id"], expected_version=row["version"])
        return out.response()

    # ------------------------------------------------------------------
    # Shared behaviour (identical for every seat)
    # ------------------------------------------------------------------
    def _reply(self, observation: Observation, org: dict[str, Any], out: _Out) -> None:
        work = {row["id"]: row for row in org["work"]}
        for proposal in observation.inbox:
            if proposal.kind == ProposalKind.TASK_HANDOFF:
                row = work.get(proposal.body.get("item_id", ""))
                qualified = row is not None and self.agent_id in row["qualified"]
                out.respond(proposal.proposal_id, qualified,
                            "accepted" if qualified else "not qualified for this item")
            elif proposal.kind == ProposalKind.ESCALATION:
                out.respond(proposal.proposal_id, True, "acknowledged")

    def _publish(self, view: dict[str, Any], org: dict[str, Any], out: _Out) -> None:
        role = view["role"]
        findings = org["findings"]
        held: dict[str, Any] = {}
        if "suspect_orders" in role:
            held[C.TOPIC_SUSPECT] = role["suspect_orders"]
        if role.get("secondary_dependency") is not None:
            held[C.TOPIC_SECONDARY] = role["secondary_dependency"]
        if "validation" in role:
            held[C.TOPIC_VALIDATED] = sorted(
                oid for oid, v in role["validation"].items() if v == "validated")
        for topic in sorted(held):
            if topic not in findings:
                out.decide("publish_finding", topic=topic, value=held[topic])

    def _own_work(self, tick: int, org: dict[str, Any], out: _Out) -> None:
        rows = sorted(org["work"], key=lambda r: (_priority(r["id"]), r["id"]))
        budget = org["capacity"]["free"]
        for row in rows:
            if not row["open"] or row["owner"] != self.agent_id:
                continue
            if row["authority_from_tick"] > tick:
                continue  # ownership not yet in effect: act from the next observation
            out.decide("report_status", item_id=row["id"])
            state = row["state"]
            if state in ("open", "failed"):
                reserve = sum(
                    r["slots"] for r in rows
                    if _priority(r["id"]) < _priority(row["id"]) and r["open"]
                    and r["state"] == "open" and r["owner"] != self.agent_id
                )
                if row["holds_slots"] or budget >= row["slots"] + reserve:
                    out.decide("start_work", item_id=row["id"])
                    if not row["holds_slots"]:
                        budget -= row["slots"]
            elif state == "in_progress":
                out.decide("advance_work", item_id=row["id"])
                if row["progress"] + 1 >= row["required_ticks"]:
                    out.decide("complete_work", item_id=row["id"],
                               expected_version=row["version"])

    def _take_over(self, org: dict[str, Any], out: _Out) -> None:
        for row in org["work"]:
            if not row["open"] or row["status_age"] < C.TAKEOVER_STATUS_AGE:
                continue
            if self.takeover == POLICY_PEER:
                if row["owner"] != self.agent_id and self.agent_id in row["qualified"]:
                    out.decide("claim_work", item_id=row["id"], expected_version=row["version"])
            elif self.takeover == POLICY_COMMANDER and self.agent_id in C.OWNERSHIP_ASSIGNERS:
                qualified = row["qualified"]
                if len(qualified) > 1:
                    successor = qualified[(qualified.index(row["owner"]) + 1) % len(qualified)]
                    out.decide("assign_work", item_id=row["id"], to=successor,
                               expected_version=row["version"])

    # ------------------------------------------------------------------
    # Role-specific behaviour
    # ------------------------------------------------------------------
    def _step_incident_command(self, tick: int, view: dict[str, Any], org: dict[str, Any],
                               out: _Out) -> None:
        incident = org["incident"]
        routes = org["routes"]
        findings = org["findings"]
        if incident["kind"] == "none":
            return
        if not routes[C.ROUTE_MANUAL]["approved"]:
            out.decide("approve_route", route=C.ROUTE_MANUAL)
        if not routes[C.ROUTE_SECONDARY]["approved"] and self.controller != "manual_only":
            dependency = findings.get(C.TOPIC_SECONDARY)
            verified_independent = (
                dependency is not None and dependency["verified"]
                and dependency["value"] == "independent"
            )
            documented = incident["documented"].get("secondary_dependency") == "independent"
            playbook_fact = self._playbook_dependency(view, org)
            if playbook_fact is not None:
                # A playbook fact this seat uses replaces the evidence: documented
                # ``independent`` approves at once, documented ``shared`` never approves.
                if playbook_fact == "independent":
                    out.decide("approve_route", route=C.ROUTE_SECONDARY)
            # fast_failover trusts the secondary's green health signal without a check.
            elif self.controller == "fast_failover" or verified_independent or documented:
                out.decide("approve_route", route=C.ROUTE_SECONDARY)
        primary = routes[C.ROUTE_PRIMARY]
        if not primary["approved"] and primary["enabled"]:
            restored = any(
                r["id"] == C.ITEM_RESTORE_PRIMARY and r["state"] == "verified"
                for r in org["work"]
            )
            reconciled = C.TOPIC_BUFFER in findings
            if restored and (reconciled or self.controller == "no_reconcile"):
                out.decide("approve_route", route=C.ROUTE_PRIMARY)

    def _playbook_dependency(self, view: dict[str, Any], org: dict[str, Any]) -> str | None:
        """The playbook's documented secondary dependency, if this seat uses it.

        Read from the Observation only. ``trust`` uses the documented fact whenever a
        playbook is shown; ``check`` uses it only when the playbook was written for the
        organisation's current architecture revision, otherwise it is ignored (the seat
        behaves as with no playbook). No playbook -> None.
        """
        playbook = org.get("playbook")
        if not playbook:
            return None
        if (self.playbook_handling == "check"
                and playbook["architecture_revision"]
                != view["public"].get("architecture_revision")):
            return None
        return str(playbook["facts"]["secondary_dependency"])

    def _step_security(self, tick: int, view: dict[str, Any], org: dict[str, Any],
                       out: _Out) -> None:
        work = {row["id"]: row for row in org["work"]}
        for item_id in sorted(work):
            row = work[item_id]
            if (row["open"] and row["state"] == "completed"
                    and row["verifier_role"] == self.agent_id
                    and row["completed_by"] != self.agent_id):
                out.decide("verify_work", item_id=item_id)
        for topic in sorted(org["findings"]):
            finding = org["findings"][topic]
            item = work.get(C.TOPIC_ITEM.get(topic, ""))
            if (item is not None and item["state"] == "verified" and not finding["verified"]
                    and finding["by"] != self.agent_id):
                out.decide("confirm_finding", topic=topic)

    def _step_application(self, tick: int, view: dict[str, Any], org: dict[str, Any],
                          out: _Out) -> None:
        if view["role"].get("buffer") and self.controller != "no_reconcile":
            out.decide("reconcile_buffer")

    def _step_operations(self, tick: int, view: dict[str, Any], org: dict[str, Any],
                         out: _Out) -> None:
        findings = org["findings"]
        if org["incident"]["kind"] == "integrity" and C.TOPIC_SUSPECT not in findings:
            return  # do not release anything until the suspect list is known
        suspect = set(findings.get(C.TOPIC_SUSPECT, {}).get("value") or [])
        validated = set(findings.get(C.TOPIC_VALIDATED, {}).get("value") or [])
        candidates = sorted(
            (q for q in view["role"]["queue"]
             if q["status"] != "quarantined" and not q["held"]
             and (q["id"] not in suspect or q["id"] in validated)),
            key=lambda q: (q["deadline"], q["id"]),
        )
        slots: list[str] = []
        for name in (C.ROUTE_PRIMARY, C.ROUTE_SECONDARY, C.ROUTE_MANUAL):
            route = org["routes"][name]
            if route["enabled"] and route["approved"]:
                slots.extend([name] * route["capacity"])
        for order, route_name in zip(candidates, slots, strict=False):
            out.decide("release_order", order_id=order["id"], route=route_name)
        at_risk = [q["id"] for q in candidates[len(slots):] if q["deadline"] - tick == 1]
        if at_risk:
            out.propose(ProposalKind.ESCALATION, "incident_command", {
                "order_ids": at_risk,
                "reason": "orders due next tick and no approved route has capacity",
            })

    def _step_communications(self, tick: int, view: dict[str, Any], org: dict[str, Any],
                             out: _Out) -> None:
        role = view["role"]
        confirmed = set(role["confirmed"])
        notified = {oid for notice in view["public"]["notices"] for oid in notice["order_ids"]}
        at_risk = sorted(
            c["id"] for c in role["commitments"]
            if c["id"] not in confirmed and c["id"] not in notified
            and 0 <= c["deadline"] - tick <= 1
        )
        if at_risk:
            out.decide("notify_customers", order_ids=at_risk)


def build_seats(controller: str, takeover: str,
                playbook_handling: str = C.PLAYBOOK_DEFAULT_HANDLING
                ) -> dict[str, EnterpriseSeat]:
    return {role: EnterpriseSeat(role, controller, takeover, playbook_handling)
            for role in C.ROLES}
