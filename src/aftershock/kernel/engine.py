"""The tick engine: Society Protocol, RunSummary, and Engine.

The 8-phase tick pipeline is deterministic: one rng_for(seed, "tick", tick)
per tick, threaded through phases in order. asyncio.gather results are consumed
in sorted agent order regardless of completion order.

Proposal routing, reply binding, sender feedback and decision application follow
a versioned ``ProtocolPolicy`` (``kernel/routing.py``): ``LEGACY`` reproduces the
records of runs made before protocol v2 byte-for-byte; ``CURRENT`` is the
default. Every lifecycle step is also emitted as a trace event
(``kernel/trace.py``), written by the Recorder to ``trace.ndjson``.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from aftershock.kernel.agents import Agent
from aftershock.kernel.ledger import CostLedger
from aftershock.kernel.negotiation import Resolver
from aftershock.kernel.protocol import (
    AgentResponse,
    Decision,
    Observation,
    Proposal,
    ProposalResponse,
    ProposalRuling,
    Rejection,
    TickRecord,
    WorldEvent,
)
from aftershock.kernel.recorder import Recorder, digest
from aftershock.kernel.registry import DecisionRegistry
from aftershock.kernel.rng import rng_for
from aftershock.kernel.roles import RoleSpec
from aftershock.kernel.routing import CURRENT, ProtocolPolicy, Route, classify
from aftershock.kernel.trace import TraceLog
from aftershock.kernel.versions import RUN_FORMAT_VERSION, TICK_ACCOUNTING_VERSION

# decision_type carried by a Rejection fed back for a refused proposal reply
REPLY_REJECTION_TYPE = "proposal_response"
# Most rejections shown to an agent in one observation (a prompt budget).
REJECTION_FEEDBACK_CAP = 12


@runtime_checkable
class Society(Protocol):
    def agent_ids(self) -> tuple[str, ...]: ...
    def role_of(self, agent_id: str) -> str: ...
    def build_view(self, world: Any, agent_id: str, tick: int) -> dict[str, Any]: ...
    def scheduled_events(self, world: Any, tick: int, rng: Any) -> list[WorldEvent]: ...
    def score(self, world: Any, tick: int) -> dict[str, float]: ...
    def is_over(self, world: Any, tick: int) -> bool: ...
    def world_state(self, world: Any) -> dict[str, Any]: ...


@dataclass
class RunSummary:
    run_id: str
    seed: int
    ticks_run: int  # completed steps (tick accounting v2)
    final_scores: dict[str, float]
    cost: dict[str, Any]
    run_dir: str
    end_reason: str = "cap"  # "empty" | "cap" | "terminated"


@dataclass(frozen=True)
class _Pending:
    """A delivered bilateral proposal awaiting its recipient's reply."""

    proposal: Proposal
    sent_tick: int
    deliver_tick: int
    last_response_tick: int
    submitted_eid: str


def _dump(item: Any) -> dict[str, Any]:
    """A submitted item exactly as the agent sent it. The tick record keeps only what
    survived the kernel's checks, so the trace carries what was refused; together
    they are everything a seat submitted, in order (``index``)."""
    return item.model_dump(mode="json")


class Engine:
    def __init__(
        self,
        *,
        world: Any,
        society: Society,
        agents: dict[str, Agent],
        registry: DecisionRegistry,
        roles: dict[str, RoleSpec],
        resolver: Resolver,
        recorder: Recorder,
        seed: int,
        max_ticks: int,
        agent_timeout_s: float = 30.0,
        rejection_memory_ticks: int = 3,
        tick_listener: Callable[[TickRecord, dict[str, Any]], None] | None = None,
        protocol: ProtocolPolicy = CURRENT,
    ) -> None:
        # Boot validation
        soc_ids = set(society.agent_ids())
        agent_keys = set(agents.keys())
        if soc_ids != agent_keys:
            raise ValueError(
                f"agent ids mismatch: society={sorted(soc_ids)}, agents={sorted(agent_keys)}"
            )

        for agent_id, _agent in agents.items():
            role_name = society.role_of(agent_id)
            if role_name not in roles:
                raise ValueError(f"agent {agent_id!r} has unknown role {role_name!r}")

        for role_name, role_spec in roles.items():
            for dt in role_spec.allowed_decisions:
                if dt not in registry.decision_types():
                    raise ValueError(
                        f"role {role_name!r} allows unknown decision type {dt!r}"
                    )

        self._world = world
        self._society = society
        self._agents = agents
        self._registry = registry
        self._roles = roles
        self._resolver = resolver
        self._recorder = recorder
        self._seed = seed
        self._max_ticks = max_ticks
        self._agent_timeout_s = agent_timeout_s
        self._rejection_memory_ticks = rejection_memory_ticks
        self._tick_listener = tick_listener
        self._protocol = protocol
        self._ledger = CostLedger()
        self._trace = TraceLog()

        # Feedback buffers filled at end of tick, consumed at start of next.
        # Each buffer has a parallel list of trace causes (same length, same order).
        # inbox: agent_id -> proposals for next tick, with (delivery mode, cause)
        self._next_inbox: dict[str, list[Proposal]] = {aid: [] for aid in soc_ids}
        self._next_inbox_meta: dict[str, list[tuple[str, str]]] = {aid: [] for aid in soc_ids}
        # rulings: agent_id -> ProposalRulings that agent is owed, with causes
        self._next_rulings: dict[str, list[ProposalRuling]] = {aid: [] for aid in soc_ids}
        self._next_ruling_causes: dict[str, list[str]] = {aid: [] for aid in soc_ids}
        # rejection history: agent_id -> deque of (tick, Rejection), oldest first
        # trimmed to rejection_memory_ticks horizon at the end of each tick
        self._rejection_history: dict[str, deque[tuple[int, Rejection]]] = {
            aid: deque() for aid in soc_ids
        }
        # rejections recorded last tick (first delivery is traced), with causes
        self._fresh_rejections: dict[str, list[tuple[Rejection, str]]] = {
            aid: [] for aid in soc_ids
        }
        # delivered bilateral proposals awaiting a reply, by proposal_id
        self._pending: dict[str, _Pending] = {}
        # CURRENT only: closed bilaterals (tick, "answered"|"expired") and the ids of
        # delivered info_shares, so late or misdirected replies get a precise reason
        self._closed: dict[str, tuple[int, str]] = {}
        self._no_reply: set[str] = set()
        # CURRENT only: the tick each routed proposal id was first used. An id names
        # one proposal for the whole run, so a reply can never bind to a later reuse.
        self._proposal_ticks: dict[str, int] = {}

    @property
    def protocol(self) -> ProtocolPolicy:
        return self._protocol

    async def run(self, *, inter_tick_delay_s: float = 0.0) -> RunSummary:
        """Run the deterministic tick loop to completion.

        ``inter_tick_delay_s`` is an OPTIONAL wall-clock pause between ticks, used
        only by the live observatory to pace a fast (scripted) stream at a
        watchable cadence. It defaults to 0.0 — the cli/bench/verify paths never
        pass it, so it cannot affect any recorded digest (the pause adds no state;
        determinism is unchanged).

        ``RunSummary.ticks_run`` counts completed steps: 0 when ``max_ticks <= 0``,
        N when the run stops at its cap of N, k when the society ends it after k.
        """
        tick = 0
        steps = 0
        end_reason = "empty" if self._max_ticks <= 0 else "cap"
        last_scores: dict[str, float] = {}
        while tick < self._max_ticks:
            record = await self.step(tick)
            steps += 1
            last_scores = dict(record.scores)
            if self._society.is_over(self._world, tick):
                end_reason = "terminated"
                break
            if inter_tick_delay_s > 0.0:
                await asyncio.sleep(inter_tick_delay_s)
            tick += 1
        cost = self._ledger.totals()
        self._recorder.write_final_summary(
            last_scores,
            cost,
            extra={
                "ticks_completed": steps,
                "end_reason": end_reason,
                "tick_accounting_version": TICK_ACCOUNTING_VERSION,
                "protocol_version": self._protocol.version,
                "run_format_version": RUN_FORMAT_VERSION,
            },
        )
        self._recorder.close()
        return RunSummary(
            run_id=self._recorder.run_dir.name,
            seed=self._seed,
            ticks_run=steps,
            final_scores=last_scores,
            cost=cost,
            run_dir=str(self._recorder.run_dir),
            end_reason=end_reason,
        )

    def _anomaly(self, where: str, detail: str) -> None:
        self._trace.emit("kernel.anomaly", where=where, detail=detail)

    async def step(self, tick: int) -> TickRecord:
        rng = rng_for(self._seed, "tick", tick)
        sorted_ids = sorted(self._agents.keys())
        policy = self._protocol
        trace = self._trace
        trace.begin_tick(tick)

        # ---------------------------------------------------------------
        # Phase 1: OBSERVE
        # ---------------------------------------------------------------
        observations: dict[str, Observation] = {}
        observation_digests: dict[str, str] = {}

        for agent_id in sorted_ids:
            role_name = self._society.role_of(agent_id)
            role_spec = self._roles[role_name]
            # Build rejections from the last rejection_memory_ticks ticks,
            # most recent first, capped at 12 entries total.
            # Include ticks t where t >= tick - rejection_memory_ticks.
            cutoff = tick - self._rejection_memory_ticks
            recent: list[Rejection] = []
            for t, rej in reversed(self._rejection_history[agent_id]):
                if t < cutoff:
                    break
                recent.append(rej)
                if len(recent) == REJECTION_FEEDBACK_CAP:
                    break
            obs = Observation(
                tick=tick,
                agent_id=agent_id,
                role=role_name,
                view=self._society.build_view(self._world, agent_id, tick),
                inbox=tuple(self._next_inbox[agent_id]),
                rulings=tuple(self._next_rulings[agent_id]),
                rejections=tuple(recent),
                allowed_decisions=role_spec.allowed_decisions,
            )
            observations[agent_id] = obs
            observation_digests[agent_id] = digest(obs)

            for prop, (mode, cause) in zip(
                self._next_inbox[agent_id], self._next_inbox_meta[agent_id], strict=True
            ):
                trace.emit(
                    "proposal.delivered", [cause],
                    proposal_id=prop.proposal_id, to=agent_id, mode=mode,
                )
            for ruling, cause in zip(
                self._next_rulings[agent_id], self._next_ruling_causes[agent_id], strict=True
            ):
                trace.emit(
                    "feedback.delivered", [cause],
                    kind="ruling", ref=ruling.proposal_id, to=agent_id,
                )
            for rej, cause in self._fresh_rejections[agent_id]:
                if any(r is rej for r in recent):
                    trace.emit(
                        "feedback.delivered", [cause],
                        kind="rejection", ref=rej.decision_id, to=agent_id,
                    )
                else:
                    # Never drop feedback silently: the cap is a prompt budget, and a
                    # rejection it cuts is feedback the agent did not receive.
                    trace.emit(
                        "feedback.dropped", [cause],
                        kind="rejection", ref=rej.decision_id, to=agent_id,
                        reason=f"more than {REJECTION_FEEDBACK_CAP} rejections in the "
                               "feedback window; only the most recent are shown",
                    )

        # ---------------------------------------------------------------
        # Phase 2: ACT
        # ---------------------------------------------------------------
        async def _act_safe(agent_id: str) -> tuple[AgentResponse, str | None]:
            agent = self._agents[agent_id]
            obs = observations[agent_id]
            try:
                result = await asyncio.wait_for(
                    agent.act(obs), timeout=self._agent_timeout_s
                )
                return result, None
            except TimeoutError:
                return AgentResponse(agent_id=agent_id, error="timeout"), "timeout"
            except Exception as exc:
                return AgentResponse(agent_id=agent_id, error=repr(exc)), "exception"

        # Gather in any order, then reassemble in sorted agent order
        raw_results = await asyncio.gather(*[_act_safe(aid) for aid in sorted_ids])
        responses_by_id: dict[str, AgentResponse] = {}
        observation_records: list[dict[str, Any]] = []
        # Rejections outside the decision pipeline (adapter skips, refused replies):
        # recorded after the decision rejections and fed back like any rejection.
        side_rejections: dict[str, list[tuple[Rejection, str]]] = {
            aid: [] for aid in sorted_ids
        }

        for agent_id, (raw, kernel_error) in zip(sorted_ids, raw_results, strict=True):
            responses_by_id[agent_id] = raw
            agent = self._agents[agent_id]
            if raw.error:
                trace.emit(
                    "agent.response", agent=agent_id, status="error",
                    error_class=kernel_error or "agent", error=raw.error,
                )
            elif raw.decisions or raw.proposals or raw.responses:
                trace.emit("agent.response", agent=agent_id, status="ok")
            else:
                trace.emit("agent.response", agent=agent_id, status="silent")

            rendered: dict[str, Any] | None = None
            try:
                rendered = agent.input_record()
            except Exception as exc:
                self._anomaly("agent.input_record", f"{agent_id}: {exc!r}")
            if self._recorder.records_observations:
                obs = observations[agent_id]
                observation_records.append({
                    "tick": tick,
                    "agent_id": agent_id,
                    "role": obs.role,
                    "digest": observation_digests[agent_id],
                    "observation": obs.model_dump(mode="json"),
                    "rendered": rendered,
                })

            try:
                adapter_items = list(agent.pop_adapter_rejections())
            except Exception as exc:
                self._anomaly("agent.pop_adapter_rejections", f"{agent_id}: {exc!r}")
                adapter_items = []
            for item in adapter_items:
                if not isinstance(item, Rejection):
                    self._anomaly(
                        "agent.pop_adapter_rejections",
                        f"{agent_id}: ignored non-Rejection {type(item).__name__}",
                    )
                    continue
                if item.agent_id != agent_id:
                    item = item.model_copy(update={"agent_id": agent_id})
                eid = trace.emit(
                    "decision.rejected", decision_id=item.decision_id, agent=agent_id,
                    decision_type=item.decision_type, stage="adapter", reason=item.reason,
                )
                side_rejections[agent_id].append((item, eid))

        # Identity check + duplicate decision_id rejection
        tick_decision_ids: set[str] = set()
        cleaned_responses: dict[str, AgentResponse] = {}
        this_tick_rejections: dict[str, list[Rejection]] = {aid: [] for aid in sorted_ids}
        this_tick_proposal_rulings: dict[str, list[ProposalRuling]] = {
            aid: [] for aid in sorted_ids
        }
        # trace bookkeeping, keyed by object identity (objects live for the tick)
        rejection_cause: dict[int, str] = {}  # id(Rejection fed back) -> event id
        ruling_cause: dict[int, str] = {}  # id(ProposalRuling) -> resolved/rejected id
        decision_eid: dict[int, str] = {}  # id(Decision) -> decision.submitted id
        reply_eid: dict[int, str] = {}  # id(ProposalResponse) -> reply.submitted id
        # (submitter, ruling) pairs for kernel:identity rulings
        identity_feedback: list[tuple[str, ProposalRuling]] = []
        # routed proposals this tick, in submission order: (proposal, route, submitted id)
        routed: list[tuple[Proposal, Route, str]] = []
        # kernel:addressing rejections (CURRENT): (sender, ruling)
        addressing_feedback: list[tuple[str, ProposalRuling]] = []
        seen_proposal_ids: set[str] = set()

        for agent_id in sorted_ids:
            raw = responses_by_id[agent_id]

            # Filter decisions: identity + duplicate
            valid_decisions: list[Decision] = []
            for d_index, dec in enumerate(raw.decisions):
                d_eid = trace.emit(
                    "decision.submitted", decision_id=dec.decision_id, agent=agent_id,
                    decision_type=dec.decision_type,
                )
                if dec.agent_id != agent_id:
                    rej = Rejection(
                        decision_id=dec.decision_id,
                        agent_id=agent_id,
                        decision_type=dec.decision_type,
                        reason="identity mismatch",
                    )
                    this_tick_rejections[agent_id].append(rej)
                    rejection_cause[id(rej)] = trace.emit(
                        "decision.rejected", [d_eid], decision_id=dec.decision_id,
                        agent=agent_id, decision_type=dec.decision_type, stage="identity",
                        reason=rej.reason, index=d_index, submitted=_dump(dec),
                    )
                    continue
                if dec.decision_id in tick_decision_ids:
                    rej = Rejection(
                        decision_id=dec.decision_id,
                        agent_id=agent_id,
                        decision_type=dec.decision_type,
                        reason="duplicate decision_id",
                    )
                    this_tick_rejections[agent_id].append(rej)
                    rejection_cause[id(rej)] = trace.emit(
                        "decision.rejected", [d_eid], decision_id=dec.decision_id,
                        agent=agent_id, decision_type=dec.decision_type, stage="duplicate",
                        reason=rej.reason, index=d_index, submitted=_dump(dec),
                    )
                    continue
                tick_decision_ids.add(dec.decision_id)
                valid_decisions.append(dec)
                decision_eid[id(dec)] = d_eid

            # Filter proposals: identity (sender mismatch → declined ruling), then
            # route; CURRENT also refuses unroutable and duplicate-id proposals.
            valid_proposals: list[Proposal] = []
            for p_index, prop in enumerate(raw.proposals):
                route: Route | None = None
                reason: str | None = None
                if prop.sender == agent_id:
                    route, reason = classify(policy, prop, sorted_ids)
                    if route is not None and policy.typed_addressing:
                        if prop.proposal_id in seen_proposal_ids:
                            route, reason = None, f"duplicate proposal_id {prop.proposal_id!r}"
                        elif prop.proposal_id in self._proposal_ticks:
                            route, reason = None, (
                                f"duplicate proposal_id {prop.proposal_id!r} (already used "
                                f"at tick {self._proposal_ticks[prop.proposal_id]})"
                            )
                p_eid = trace.emit(
                    "proposal.submitted", proposal_id=prop.proposal_id, sender=prop.sender,
                    recipient=prop.recipient, kind=prop.kind.value,
                    route=route.value if route is not None else None,
                )
                if prop.sender != agent_id:
                    ruling = ProposalRuling(
                        proposal_id=prop.proposal_id,
                        accepted=False,
                        decided_by="kernel:identity",
                        reason="identity mismatch",
                    )
                    this_tick_proposal_rulings[agent_id].append(ruling)
                    identity_feedback.append((agent_id, ruling))
                    ruling_cause[id(ruling)] = trace.emit(
                        "proposal.rejected", [p_eid], proposal_id=prop.proposal_id,
                        sender=agent_id, by="kernel:identity", reason=ruling.reason,
                        index=p_index, submitted=_dump(prop),
                    )
                    continue
                if route is None:
                    ruling = ProposalRuling(
                        proposal_id=prop.proposal_id,
                        accepted=False,
                        decided_by="kernel:addressing",
                        reason=reason or "",
                    )
                    addressing_feedback.append((agent_id, ruling))
                    ruling_cause[id(ruling)] = trace.emit(
                        "proposal.rejected", [p_eid], proposal_id=prop.proposal_id,
                        sender=agent_id, by="kernel:addressing", reason=ruling.reason,
                        index=p_index, submitted=_dump(prop),
                    )
                    continue
                seen_proposal_ids.add(prop.proposal_id)
                if policy.typed_addressing:
                    self._proposal_ticks[prop.proposal_id] = tick
                valid_proposals.append(prop)
                routed.append((prop, route, p_eid))

            # Filter responses: responder mismatch → declined ruling on the proposal
            valid_responses: list[ProposalResponse] = []
            for r_index, resp in enumerate(raw.responses):
                r_eid = trace.emit(
                    "reply.submitted", proposal_id=resp.proposal_id,
                    responder=resp.responder, accept=resp.accept,
                )
                if resp.responder != agent_id:
                    ruling = ProposalRuling(
                        proposal_id=resp.proposal_id,
                        accepted=False,
                        decided_by="kernel:identity",
                        reason="identity mismatch",
                    )
                    this_tick_proposal_rulings[agent_id].append(ruling)
                    identity_feedback.append((agent_id, ruling))
                    ruling_cause[id(ruling)] = trace.emit(
                        "reply.rejected", [r_eid], proposal_id=resp.proposal_id,
                        responder=agent_id, reason=ruling.reason,
                        index=r_index, submitted=_dump(resp),
                    )
                    continue
                valid_responses.append(resp)
                reply_eid[id(resp)] = r_eid

            cleaned_responses[agent_id] = AgentResponse(
                agent_id=agent_id,
                decisions=tuple(valid_decisions),
                proposals=tuple(valid_proposals),
                responses=tuple(valid_responses),
                usage=raw.usage,
                error=raw.error,
            )

        # ---------------------------------------------------------------
        # Phase 3: RESOLVE — route proposals, pair replies, call the resolver
        # ---------------------------------------------------------------
        all_proposals: list[Proposal] = [p for p, _route, _eid in routed]
        submitted_eid: dict[str, str] = {}  # proposal_id -> submitted id (handed ones)
        arbiter_proposals: list[Proposal] = []
        auto_proposals: list[tuple[Proposal, Route, str]] = []  # broadcast + direct
        new_bilateral: list[tuple[Proposal, str]] = []  # bilateral sent this tick
        for prop, route, p_eid in routed:
            if route == Route.ARBITRATED:
                arbiter_proposals.append(prop)
                submitted_eid[prop.proposal_id] = p_eid
            elif route in (Route.BROADCAST, Route.DIRECT):
                auto_proposals.append((prop, route, p_eid))
            else:
                new_bilateral.append((prop, p_eid))

        answered: list[tuple[Proposal, ProposalResponse]] = []
        expired: list[Proposal] = []
        answer_eid: dict[str, str] = {}  # proposal_id -> reply.submitted id of the answer

        if not policy.bind_responses:
            # LEGACY: any agent's reply counts; last one wins
            all_responses_by_proposal: dict[str, ProposalResponse] = {}
            for agent_id in sorted_ids:
                for resp in cleaned_responses[agent_id].responses:
                    all_responses_by_proposal[resp.proposal_id] = resp
            for prop_id, pend in sorted(self._pending.items()):
                submitted_eid[prop_id] = pend.submitted_eid
                if prop_id in all_responses_by_proposal:
                    resp = all_responses_by_proposal[prop_id]
                    answered.append((pend.proposal, resp))
                    answer_eid[prop_id] = reply_eid.get(id(resp), "")
                else:
                    expired.append(pend.proposal)
        else:
            valid_reply: dict[str, ProposalResponse] = {}
            for agent_id in sorted_ids:
                for resp in cleaned_responses[agent_id].responses:
                    pid = resp.proposal_id
                    pend = self._pending.get(pid)
                    if pend is not None and pend.deliver_tick <= tick <= pend.last_response_tick:
                        if resp.responder != pend.proposal.recipient:
                            reason = (
                                f"you are not the recipient of {pid!r} "
                                f"(addressed to {pend.proposal.recipient})"
                            )
                        elif pid in valid_reply:
                            reason = f"duplicate response to {pid!r}"
                        else:
                            valid_reply[pid] = resp
                            continue
                    elif pid in self._closed:
                        closed_tick, how = self._closed[pid]
                        reason = (
                            f"proposal {pid!r} was already resolved at tick "
                            f"{closed_tick} ({how})"
                        )
                    elif pid in self._no_reply:
                        reason = f"proposal {pid!r} does not take a response"
                    else:
                        reason = f"no proposal {pid!r} is awaiting a response"
                    rej = Rejection(
                        decision_id=pid,
                        agent_id=agent_id,
                        decision_type=REPLY_REJECTION_TYPE,
                        reason=reason,
                    )
                    eid = trace.emit(
                        "reply.rejected", [reply_eid.get(id(resp), "")], proposal_id=pid,
                        responder=agent_id, reason=reason,
                    )
                    side_rejections[agent_id].append((rej, eid))
            for prop_id, pend in sorted(self._pending.items()):
                if prop_id in valid_reply:
                    submitted_eid[prop_id] = pend.submitted_eid
                    resp = valid_reply[prop_id]
                    answered.append((pend.proposal, resp))
                    answer_eid[prop_id] = reply_eid.get(id(resp), "")
                elif tick >= pend.last_response_tick:
                    submitted_eid[prop_id] = pend.submitted_eid
                    expired.append(pend.proposal)

        # Call resolver
        resolver_rulings, granted_decisions = self._resolver.resolve(
            self._world, tick, arbiter_proposals, answered, expired, rng
        )

        handed: list[Proposal] = arbiter_proposals + [p for p, _ in answered] + expired
        handed_by_id: dict[str, Proposal] = {}
        for prop in handed:
            handed_by_id.setdefault(prop.proposal_id, prop)

        if policy.sender_feedback:
            # Exactly one ruling per handed proposal: keep the first, synthesize
            # a missing one, flag extras and strays as anomalies.
            kept: list[ProposalRuling] = []
            ruled: set[str] = set()
            for ruling in resolver_rulings:
                pid = ruling.proposal_id
                if pid not in handed_by_id:
                    self._anomaly(
                        "resolver",
                        f"dropped ruling for {pid!r}, which was not handed to the resolver",
                    )
                    continue
                if pid in ruled:
                    self._anomaly("resolver", f"several rulings for {pid!r}; kept the first")
                    continue
                ruled.add(pid)
                kept.append(ruling)
            for prop in handed:
                if prop.proposal_id not in ruled:
                    ruled.add(prop.proposal_id)
                    kept.append(ProposalRuling(
                        proposal_id=prop.proposal_id,
                        accepted=False,
                        decided_by="kernel:unresolved",
                        reason="resolver returned no ruling",
                    ))
            resolver_rulings = kept

        resolved_eid: dict[str, str] = {}  # proposal_id -> first proposal.resolved id
        for ruling in resolver_rulings:
            pid = ruling.proposal_id
            cause = [submitted_eid.get(pid, ""), answer_eid.get(pid, "")]
            eid = trace.emit(
                "proposal.resolved", cause, proposal_id=pid, accepted=ruling.accepted,
                decided_by=ruling.decided_by, reason=ruling.reason,
            )
            ruling_cause[id(ruling)] = eid
            resolved_eid.setdefault(pid, eid)

        # Broadcast / direct info_shares get automatic accepted rulings
        auto_rulings: list[ProposalRuling] = []
        for prop, route, p_eid in auto_proposals:
            ruling = ProposalRuling(
                proposal_id=prop.proposal_id,
                accepted=True,
                decided_by="kernel:broadcast" if route == Route.BROADCAST else "kernel:direct",
                reason="",
            )
            auto_rulings.append(ruling)
            ruling_cause[id(ruling)] = trace.emit(
                "proposal.resolved", [p_eid], proposal_id=prop.proposal_id, accepted=True,
                decided_by=ruling.decided_by, reason="",
            )

        all_rulings: list[ProposalRuling] = (
            resolver_rulings
            + auto_rulings
            + [r for _sender, r in addressing_feedback]
            + [r for rlist in this_tick_proposal_rulings.values() for r in rlist]
        )

        # ---------------------------------------------------------------
        # Phase 4: VALIDATE (against the pre-apply world)
        # ---------------------------------------------------------------
        # Agent decisions sorted by (agent_id, decision_id), then resolver grants
        agent_decisions_sorted: list[tuple[str, Decision]] = []
        for agent_id in sorted_ids:
            for dec in cleaned_responses[agent_id].decisions:
                agent_decisions_sorted.append((agent_id, dec))
        agent_decisions_sorted.sort(key=lambda x: (x[0], x[1].decision_id))

        def _granted_by(dec: Decision) -> str | None:
            if dec.decision_id.endswith("-grant"):
                pid = dec.decision_id[: -len("-grant")]
                if pid in handed_by_id:
                    return pid
            return None

        # (decision, allowed, cause id, granted_by), in application order
        queue: list[tuple[Decision, tuple[str, ...] | None, str, str | None]] = []
        for agent_id, dec in agent_decisions_sorted:
            role_name = self._society.role_of(agent_id)
            allowed = self._roles[role_name].allowed_decisions
            queue.append((dec, allowed, decision_eid.get(id(dec), ""), None))
        for granted_dec in granted_decisions:
            pid = _granted_by(granted_dec)
            cause = resolved_eid.get(pid, "") if pid is not None else ""
            queue.append((granted_dec, None, cause, pid))

        pre_checks = [
            self._registry.validate_staged(self._world, dec, allowed)
            for dec, allowed, _cause, _pid in queue
        ]

        accepted_decisions: list[Decision] = []
        rejected_decisions: list[Rejection] = []
        all_events: list[WorldEvent] = []

        def _reject(dec: Decision, cause: str, stage: str, reason: str,
                    granted_by: str | None) -> None:
            rejected_decisions.append(
                Rejection(
                    decision_id=dec.decision_id,
                    agent_id=dec.agent_id,
                    decision_type=dec.decision_type,
                    reason=reason,
                )
            )
            fed_back = Rejection(
                decision_id=dec.decision_id,
                agent_id=dec.agent_id,
                decision_type=dec.decision_type,
                reason=reason,
            )
            eid = trace.emit(
                "decision.rejected", [cause], decision_id=dec.decision_id,
                agent=dec.agent_id, decision_type=dec.decision_type, stage=stage,
                reason=reason, **({"granted_by": granted_by} if granted_by else {}),
            )
            if dec.agent_id in this_tick_rejections:
                this_tick_rejections[dec.agent_id].append(fed_back)
                rejection_cause[id(fed_back)] = eid

        def _apply(dec: Decision, params: Any, cause: str, granted_by: str | None) -> None:
            accepted_decisions.append(dec)
            events = self._registry.apply(self._world, dec, params, tick, rng)
            all_events.extend(events)
            applied_eid = trace.emit(
                "decision.applied", [cause], decision_id=dec.decision_id,
                agent=dec.agent_id, decision_type=dec.decision_type,
                world_events=[e.event_id for e in events],
                **({"granted_by": granted_by} if granted_by else {}),
            )
            for ev in events:
                trace.emit(
                    "world.event", [applied_eid], event_id=ev.event_id, kind=ev.kind,
                    source="decision",
                )

        # ---------------------------------------------------------------
        # Phase 5: APPLY
        # ---------------------------------------------------------------
        if not policy.validate_at_apply:
            # LEGACY: validate everything against the pre-apply world, then apply
            # every accepted decision in order.
            to_apply: list[tuple[Decision, Any, str, str | None]] = []
            for (dec, _allowed, cause, pid), (params, reason, stage) in zip(
                queue, pre_checks, strict=True
            ):
                if reason is not None:
                    _reject(dec, cause, stage or "validate", reason, pid)
                else:
                    to_apply.append((dec, params, cause, pid))
            for dec, params, cause, pid in to_apply:
                _apply(dec, params, cause, pid)
        else:
            # CURRENT: one interleaved pass; each decision is re-validated against
            # the live world immediately before it is applied.
            for (dec, allowed, cause, pid), (_p0, pre_reason, _s0) in zip(
                queue, pre_checks, strict=True
            ):
                params, reason, stage = self._registry.validate_staged(
                    self._world, dec, allowed
                )
                if reason is not None:
                    stage = "apply" if pre_reason is None else (stage or "validate")
                    _reject(dec, cause, stage, reason, pid)
                else:
                    _apply(dec, params, cause, pid)

        # Also add identity-check rejections to the rejected list for the record
        for agent_id in sorted_ids:
            for rej in this_tick_rejections[agent_id]:
                # Avoid double-adding registry rejections (already added above)
                if not any(r.decision_id == rej.decision_id for r in rejected_decisions):
                    rejected_decisions.append(rej)
        # Adapter and reply rejections are recorded as they are (no dedupe)
        for agent_id in sorted_ids:
            rejected_decisions.extend(rej for rej, _eid in side_rejections[agent_id])

        # ---------------------------------------------------------------
        # Phase 6: WORLD — scheduled events
        # ---------------------------------------------------------------
        world_events = self._society.scheduled_events(self._world, tick, rng)
        all_events.extend(world_events)
        for ev in world_events:
            trace.emit("world.event", event_id=ev.event_id, kind=ev.kind, source="scheduled")

        # ---------------------------------------------------------------
        # Phase 7: SCORE
        # ---------------------------------------------------------------
        scores = self._society.score(self._world, tick)

        # ---------------------------------------------------------------
        # Phase 8: RECORD — ledger, TickRecord, trace, refill feedback buffers
        # ---------------------------------------------------------------
        for agent_id in sorted_ids:
            agent_resp = cleaned_responses[agent_id]
            if agent_resp.usage is not None:
                self._ledger.record(tick, agent_id, agent_resp.usage)

        world_state_dict = self._society.world_state(self._world)
        world_dig = digest(world_state_dict)

        # Build sorted responses tuple
        sorted_responses = tuple(cleaned_responses[aid] for aid in sorted_ids)

        record = TickRecord(
            tick=tick,
            observation_digests=observation_digests,
            responses=sorted_responses,
            rulings=tuple(all_rulings),
            accepted=tuple(accepted_decisions),
            rejected=tuple(rejected_decisions),
            events=tuple(all_events),
            scores=scores,
            world_digest=world_dig,
        )
        self._recorder.write_tick(record, world_state_dict)
        for obs_record in observation_records:
            self._recorder.write_observation(obs_record)
        self._recorder.write_trace(trace.drain())

        # Call tick_listener if provided; swallow exceptions so they never kill the tick
        if self._tick_listener is not None:
            with contextlib.suppress(Exception):
                self._tick_listener(record, world_state_dict)

        # Refill feedback buffers for next tick
        # Reset inbox and rulings; rejection history is appended, not reset
        for aid in sorted_ids:
            self._next_inbox[aid] = []
            self._next_inbox_meta[aid] = []
            self._next_rulings[aid] = []
            self._next_ruling_causes[aid] = []

        def _deliver(to: str, prop: Proposal, mode: str, cause: str) -> None:
            self._next_inbox[to].append(prop)
            self._next_inbox_meta[to].append((mode, cause))

        def _owe(to: str, ruling: ProposalRuling) -> None:
            if to in self._next_rulings:
                self._next_rulings[to].append(ruling)
                self._next_ruling_causes[to].append(ruling_cause.get(id(ruling), ""))

        if not policy.bind_responses:
            # LEGACY: pending = exactly this tick's bilaterals to known agents
            self._pending = {}
            for prop, p_eid in new_bilateral:
                recipient = prop.recipient
                if recipient is not None and recipient in self._next_inbox:
                    _deliver(recipient, prop, Route.BILATERAL.value, p_eid)
                    self._pending[prop.proposal_id] = _Pending(
                        prop, tick, tick + 1, tick + 1, p_eid
                    )
        else:
            for prop, _resp in answered:
                self._pending.pop(prop.proposal_id, None)
                self._closed[prop.proposal_id] = (tick, "answered")
            for prop in expired:
                self._pending.pop(prop.proposal_id, None)
                self._closed[prop.proposal_id] = (tick, "expired")
            # still-open bilaterals stay in the recipient's inbox until answered
            for pid in sorted(self._pending):
                pend = self._pending[pid]
                recipient = pend.proposal.recipient
                if recipient is not None:
                    _deliver(recipient, pend.proposal, Route.BILATERAL.value,
                             pend.submitted_eid)
            for prop, p_eid in new_bilateral:
                recipient = prop.recipient
                if recipient is not None and recipient in self._next_inbox:
                    _deliver(recipient, prop, Route.BILATERAL.value, p_eid)
                    self._pending[prop.proposal_id] = _Pending(
                        prop, tick, tick + 1, tick + policy.bilateral_ttl_ticks, p_eid
                    )

        # Broadcasts to every OTHER agent; directs to their recipient only
        for prop, route, p_eid in auto_proposals:
            if route == Route.BROADCAST:
                for aid in sorted_ids:
                    if aid != prop.sender:
                        _deliver(aid, prop, Route.BROADCAST.value, p_eid)
            elif prop.recipient is not None:
                _deliver(prop.recipient, prop, Route.DIRECT.value, p_eid)
            if policy.bind_responses:
                self._no_reply.add(prop.proposal_id)

        if not policy.sender_feedback:
            # LEGACY: only this tick's proposals, matched by id (last ruling wins)
            rulings_by_proposal: dict[str, ProposalRuling] = {
                r.proposal_id: r for r in all_rulings
            }
            for prop in all_proposals:
                ruling = rulings_by_proposal.get(prop.proposal_id)
                if ruling is not None:
                    _owe(prop.sender, ruling)
        else:
            # Explicit (recipient, ruling) pairs: each outcome reaches the agent
            # that originated it exactly once, never matched by id.
            for ruling in resolver_rulings:
                _owe(handed_by_id[ruling.proposal_id].sender, ruling)
            for (prop, _route, _eid), ruling in zip(auto_proposals, auto_rulings, strict=True):
                _owe(prop.sender, ruling)
            for sender, ruling in addressing_feedback:
                _owe(sender, ruling)
            for submitter, ruling in identity_feedback:
                _owe(submitter, ruling)

        # Append this tick's rejections to each agent's history, then trim
        # entries that fall outside the memory window (tick <= tick - memory_ticks).
        horizon = tick - self._rejection_memory_ticks
        for agent_id in sorted_ids:
            hist = self._rejection_history[agent_id]
            fresh: list[tuple[Rejection, str]] = []
            for rej in this_tick_rejections[agent_id]:
                hist.append((tick, rej))
                fresh.append((rej, rejection_cause.get(id(rej), "")))
            for rej, eid in side_rejections[agent_id]:
                hist.append((tick, rej))
                fresh.append((rej, eid))
            self._fresh_rejections[agent_id] = fresh
            # Trim from the left: remove entries too old to ever appear again
            while hist and hist[0][0] <= horizon:
                hist.popleft()

        return record
