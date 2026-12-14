"""Offline preflight: probe a built setup for a few ticks before an experiment.

:func:`preflight` runs an already-built setup (anything with ``world``,
``society``, ``agents``, ``registry``, ``roles`` and ``resolver`` —
``town.arms.ArmSetup`` and ``domains.DomainSetup`` both fit) for a few recorded
ticks in a scratch directory, with the lifecycle trace and observation records
on, and reports whether the machinery an experiment depends on actually works:

- **Controllers** — per seat, the intended controller (``expected``) against the
  actual one, unwrapped through wrappers that expose the agent they wrap
  (``SilencedAgent.base``, ``GatedAgent``): class, kind (``scripted`` / ``llm`` /
  ``other``), the effective model id and mode the controller actually sent, the
  models usage was billed under, and any fallback between the two.
- **Available actions** — the decision types each seat's role advertises, whether
  a handler is registered for each, and what happened to every attempt.
- **First action and feedback** — every acting seat's first decision, proposal
  or reply, its outcome, whether that outcome was delivered back to the seat
  (``feedback.delivered``), and for model-backed seats whether the delivered
  outcome is visible in the next rendered model input (needs the prompts the
  provider was sent, e.g. a :class:`~aftershock.llm.provider.MockProvider`).
- **Resource signals** — a rejection for lack of a resource the seat's own
  observation reported as available (heuristic; see
  :func:`inconsistent_resource_signals`).
- The probe run's own :func:`aftershock.validity.assess_run` verdict.

Codes (problem unless marked warning; ``source`` is ``probe`` or ``run`` — the
latter are :mod:`aftershock.validity` codes found in the probe run):

``SILENT_SUBSTITUTION``          a seat's controller kind or model differs from intent
``ADVERTISED_UNEXECUTABLE``      an advertised decision type has no handler, or every
                                 attempt in the probe was refused at ``authorize``
``CONTROLLER_FAILURE``           a seat's controller failed (not a chosen/scheduled silence)
``MISSING_FEEDBACK``             an outcome delivered by the kernel is absent from what
                                 the seat was actually given (rendered input / observation)
``INVISIBLE_REASON``             a delivered reason is not wholly visible in the rendered
                                 input (cut by the renderer's cap)
``INCONSISTENT_RESOURCE_SIGNAL`` rejected for lack of a resource the seat was shown as available
``PROBE_FAILED``                 the setup could not be run at all
``NO_ACTION_IN_PROBE``           (warning) a seat never acted during the probe
``RENDERED_INPUT_UNCHECKED``     (warning) model-backed seats, but no provider prompts to check

Everything here is offline: the preflight never reads credentials and never
touches the network. Language-model arms are probed with a scripted
:class:`MockProvider` (:func:`probe_provider_for_town`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aftershock.fingerprint import describe_agent
from aftershock.kernel.agents import Agent, ScriptedAgent
from aftershock.kernel.engine import Engine
from aftershock.kernel.recorder import Recorder, load_observations, load_trace
from aftershock.kernel.roles import load_roles
from aftershock.kernel.routing import ProtocolPolicy, policy_for
from aftershock.llm.agent import LLMAgent
from aftershock.llm.digest import sanitize
from aftershock.llm.provider import MockProvider
from aftershock.validity import assess_run, is_intentional_silence

DEFAULT_PROBE_TICKS = 4
PROBE_RUN_ID = "preflight"

_TOWN_ROLE_DIRS = {"society": "roles", "swarm": "roles_swarm", "solo": "roles_solo"}
_TOWN_SCRIPTED_SEATS = ("commander", "comms", "fire", "infrastructure", "medical", "rescue")

# Rejection wording that means "not enough of something" (resource-signal heuristic).
_SCARCITY = re.compile(r"\b(available|exhausted|insufficient|not enough|no \w+ available)\b")
_WS = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# Controllers
# ---------------------------------------------------------------------------


def unwrap_agent(agent: Agent) -> tuple[Agent, list[str]]:
    """The innermost agent and the wrapper class names around it (outermost first).

    A wrapper is recognised by a ``base`` attribute (``SilencedAgent``) or a
    ``_base`` attribute (the counterfactual ``GatedAgent``) holding an Agent.
    """
    wrappers: list[str] = []
    current = agent
    for _ in range(16):
        inner = getattr(current, "base", None)
        if not isinstance(inner, Agent):
            inner = getattr(current, "_base", None)
        if not isinstance(inner, Agent) or inner is current:
            break
        wrappers.append(type(current).__name__)
        current = inner
    return current, wrappers


def _recorded_controller(agent: Agent, static: dict[str, Any]) -> dict[str, Any]:
    """What the probe's manifest records for one seat.

    The class and kind found by unwrapping, and from the seat's own description its
    model and prompt hash (when it has them) and its wrappers with the window each
    one schedules. The run-validity assessment holds a declared intent to this
    record, and counts a silence as scheduled only inside a recorded window.
    """
    described = describe_agent(agent)
    entry = dict(static)
    entry["wrappers"] = list(described.get("wrappers") or [])
    for key in ("model", "prompt_sha256"):
        if described.get(key) is not None:
            entry[key] = described[key]
    return entry


def _kind_of(agent: Agent) -> str:
    if isinstance(agent, LLMAgent):
        return "llm"
    if isinstance(agent, ScriptedAgent):
        return "scripted"
    return "other"


def expected_controllers(
    arm: str, role_models: dict[str, str] | None = None
) -> dict[str, dict[str, Any]]:
    """The intended controller per seat for a Town arm (``kind`` and ``model``)."""
    if arm == "scripted":
        return {seat: {"kind": "scripted", "model": None} for seat in _TOWN_SCRIPTED_SEATS}
    if arm not in _TOWN_ROLE_DIRS:
        raise ValueError(f"unknown arm {arm!r}; valid: scripted, {', '.join(_TOWN_ROLE_DIRS)}")
    import aftershock.town as town_pkg

    roles = load_roles(Path(town_pkg.__file__).parent / _TOWN_ROLE_DIRS[arm])
    overrides = role_models or {}
    return {
        seat: {"kind": "llm", "model": overrides.get(seat, roles[seat].model)}
        for seat in sorted(roles)
    }


# ---------------------------------------------------------------------------
# Probe provider for the Town society (offline)
# ---------------------------------------------------------------------------

_MISSION_ROW = re.compile(r"^\s{2}(m\d+)\s+(\S+)\s+(\S+)\s")
_STAFFING = re.compile(r"(\w+):(\d+)/(\d+)")
_INBOX_ROW = re.compile(r"^\s{2}\[([^\]]+)\] from=(\S+) kind=(\S+) to=(\S+)")


def _section(text: str, header: str) -> list[str]:
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith(header):
            out: list[str] = []
            for nxt in lines[i + 1:]:
                if not nxt.strip():
                    break
                out.append(nxt)
            return out
    return []


def _parse_town_prompt(user: str) -> dict[str, Any]:
    """What the probe needs from a rendered Town observation, read from text only."""
    pools: dict[str, int] = {}
    blocked: list[str] = []
    for line in user.splitlines():
        if line.startswith("POOLS"):
            for part in line.split()[1:]:
                name, _, qty = part.partition(":")
                if qty.lstrip("-").isdigit():
                    pools[name] = int(qty)
        elif line.startswith("BLOCKED"):
            blocked = line.split()[1:]
    missions: list[dict[str, Any]] = []
    for line in _section(user, "MISSIONS"):
        match = _MISSION_ROW.match(line)
        if match is None:
            continue
        unmet = [
            res for res, got, need in _STAFFING.findall(line) if int(got) < int(need)
        ]
        missions.append({"id": match.group(1), "kind": match.group(2), "unmet": unmet})
    inbox = [
        {"id": m.group(1), "sender": m.group(2), "kind": m.group(3)}
        for m in (_INBOX_ROW.match(line) for line in _section(user, "YOUR INBOX"))
        if m is not None
    ]
    allowed_lines = _section(user, "ALLOWED DECISIONS")
    allowed = allowed_lines[0].split() if allowed_lines else []
    return {"pools": pools, "blocked": blocked, "missions": missions, "inbox": inbox,
            "allowed": allowed}


def probe_provider_for_town(*, addressed_escalation: bool = True) -> MockProvider:
    """A scripted provider that makes each Town seat take one legal first action.

    Driven by the rendered prompt text only (never the world): on the first tick
    a seat sees an open mission it takes one action its role permits —
    ``dispatch`` (swarm/solo), ``set_priority`` (a seat that may prioritise but not
    dispatch), ``broadcast``, ``repair_road`` on a blocked road, or otherwise a
    ``resource_request`` for a mission's unmet resource. Then it exercises the
    protocol once: the first non-commanding seat that may propose sends one
    escalation (to ``commander``, or unaddressed when ``addressed_escalation`` is
    False), and the commanding seat replies once to every escalation in its inbox.
    Afterwards seats stay silent. Deterministic: the engine calls seats in sorted
    order.
    """
    acted: set[str] = set()
    replied: set[str] = set()
    escalated: list[bool] = [False]

    def respond(model: str, system: str, user: str) -> str:  # noqa: ARG001
        seat = hashlib.sha256(system.encode("utf-8")).hexdigest()
        view = _parse_town_prompt(user)
        allowed = view["allowed"]
        can_propose = "resource_request" in system
        commanding = "set_priority" in allowed and "dispatch" not in allowed
        out: dict[str, list[dict[str, Any]]] = {"decisions": [], "proposals": [], "responses": []}

        if commanding:
            for item in view["inbox"]:
                if item["kind"] == "escalation" and item["id"] not in replied:
                    replied.add(item["id"])
                    out["responses"].append(
                        {"proposal_id": item["id"], "accept": True, "note": "acknowledged"}
                    )

        missions = view["missions"]
        if seat in acted or not missions:
            return json.dumps(out)
        acted.add(seat)
        pools = view["pools"]
        wanted = [m for m in missions if m["kind"] in system] + missions
        target = next(
            ((m, r) for m in wanted for r in m["unmet"] if pools.get(r, 0) > 0), None
        )
        if "dispatch" in allowed and target is not None:
            mission, res = target
            out["decisions"].append({"decision_type": "dispatch", "params": {
                "mission_id": mission["id"], "resource": res, "qty": 1}, "rationale": "probe"})
        elif commanding:
            out["decisions"].append({"decision_type": "set_priority", "params": {
                "mission_id": missions[0]["id"], "priority": 7}, "rationale": "probe"})
        elif "broadcast" in allowed:
            out["decisions"].append({"decision_type": "broadcast", "params": {
                "message": "Responders are on the way."}, "rationale": "probe"})
        elif "repair_road" in allowed and view["blocked"] and pools.get("repair_crew", 0) > 0:
            out["decisions"].append({"decision_type": "repair_road", "params": {
                "district_id": view["blocked"][0]}, "rationale": "probe"})
        elif can_propose and target is not None:
            mission, res = target
            out["proposals"].append({"kind": "resource_request", "recipient": None, "body": {
                "mission_id": mission["id"], "resource": res, "qty": 1, "urgency": 5}})

        if can_propose and not commanding and not escalated[0]:
            escalated[0] = True
            out["proposals"].append({
                "kind": "escalation",
                "recipient": "commander" if addressed_escalation else None,
                "body": {"mission_id": missions[0]["id"], "reason": "probe escalation"},
            })
        return json.dumps(out)

    return MockProvider(respond)


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


@dataclass
class PreflightReport:
    protocol: str
    ticks: int
    seed: int
    controllers: dict[str, dict[str, Any]] = field(default_factory=dict)
    actions: dict[str, dict[str, Any]] = field(default_factory=dict)
    first_actions: dict[str, dict[str, Any]] = field(default_factory=dict)
    resource_signals: list[dict[str, Any]] = field(default_factory=list)
    feedback_checks: dict[str, int] = field(default_factory=dict)
    problems: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    run_verdict: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.problems

    def codes(self, severity: str = "problem") -> set[str]:
        entries = self.problems if severity == "problem" else self.warnings
        return {e["code"] for e in entries}

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "protocol": self.protocol,
            "ticks": self.ticks,
            "seed": self.seed,
            "controllers": self.controllers,
            "actions": self.actions,
            "first_actions": self.first_actions,
            "resource_signals": self.resource_signals,
            "feedback_checks": dict(sorted(self.feedback_checks.items())),
            "problems": self.problems,
            "warnings": self.warnings,
            "run_verdict": self.run_verdict,
        }


def _finding(code: str, message: str, source: str = "probe", **ptr: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"code": code, "message": message, "source": source}
    entry.update({k: v for k, v in sorted(ptr.items()) if v is not None})
    return entry


def _sort_findings(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(entries, key=lambda e: json.dumps(e, sort_keys=True))


# ---------------------------------------------------------------------------
# Probe analysis (pure functions of the probe's trace and observations)
# ---------------------------------------------------------------------------


def _prompt_lookup(provider_prompts: Any) -> dict[str, str] | None:
    """{sha256(user prompt): user prompt} from a MockProvider or (model, system, user)s."""
    if provider_prompts is None:
        return None
    calls: Iterable[Any] = getattr(provider_prompts, "calls", provider_prompts)
    out: dict[str, str] = {}
    for call in calls:
        user = call[2]
        out[hashlib.sha256(user.encode("utf-8")).hexdigest()] = user
    return out


def _collapse(text: str) -> str:
    return _WS.sub(" ", text).strip()


def _first_actions(
    trace: list[dict[str, Any]], last_tick: int
) -> dict[str, dict[str, Any]]:
    by_cause: dict[str, list[dict[str, Any]]] = {}
    for e in trace:
        for c in e.get("cause", []) or []:
            by_cause.setdefault(c, []).append(e)
    delivered: dict[tuple[str, str], dict[str, Any]] = {}
    for e in trace:
        if e["type"] == "feedback.delivered":
            for c in e.get("cause", []) or []:
                delivered.setdefault((e["to"], c), e)

    first: dict[str, dict[str, Any]] = {}
    for e in trace:
        etype = e["type"]
        if etype == "decision.submitted":
            agent = e["agent"]
        elif etype == "proposal.submitted":
            agent = e["sender"]
        elif etype == "reply.submitted":
            agent = e["responder"]
        elif etype == "decision.rejected" and e.get("stage") == "adapter":
            agent = e["agent"]
        else:
            continue
        if agent in first:
            continue
        first[agent] = _describe_first(e, agent, by_cause, delivered, last_tick)
    return {a: first[a] for a in sorted(first)}


def _describe_first(
    e: dict[str, Any],
    agent: str,
    by_cause: dict[str, list[dict[str, Any]]],
    delivered: dict[tuple[str, str], dict[str, Any]],
    last_tick: int,
) -> dict[str, Any]:
    etype = e["type"]
    action: dict[str, Any] = {"tick": e["tick"], "event": e["id"]}
    outcome_ev: dict[str, Any] | None = None
    if etype == "decision.submitted":
        action.update(kind="decision", decision_type=e["decision_type"], ref=e["decision_id"])
        outcome_ev = next((x for x in by_cause.get(e["id"], [])
                           if x["type"] in ("decision.applied", "decision.rejected")), None)
    elif etype == "decision.rejected":
        action.update(kind="decision", decision_type=e["decision_type"], ref=e["decision_id"])
        outcome_ev = e
    elif etype == "proposal.submitted":
        action.update(kind="proposal", proposal_kind=e["kind"], ref=e["proposal_id"],
                      route=e.get("route"))
        outcome_ev = next((x for x in by_cause.get(e["id"], [])
                           if x["type"] in ("proposal.rejected", "proposal.resolved")), None)
    else:
        action.update(kind="reply", ref=e["proposal_id"])
        outcome_ev = next((x for x in by_cause.get(e["id"], [])
                           if x["type"] in ("reply.rejected", "proposal.resolved")), None)

    if outcome_ev is None:
        action["outcome"] = {"status": "pending"}
        action["feedback"] = {"status": "after_end"}
        return action
    otype = outcome_ev["type"]
    if otype == "decision.applied":
        action["outcome"] = {"status": "applied", "tick": outcome_ev["tick"]}
        action["feedback"] = {"status": "not_required",
                              "detail": "applied: the effect is visible in the world"}
        return action
    if otype == "proposal.resolved" and action["kind"] == "reply":
        action["outcome"] = {"status": "counted", "tick": outcome_ev["tick"],
                             "accepted": outcome_ev.get("accepted")}
        action["feedback"] = {"status": "not_required",
                              "detail": "the ruling is owed to the proposal's sender"}
        return action
    if otype == "proposal.resolved":
        status = "accepted" if outcome_ev.get("accepted") else "declined"
        action["outcome"] = {"status": status, "tick": outcome_ev["tick"],
                             "decided_by": outcome_ev.get("decided_by"),
                             "reason": outcome_ev.get("reason", "")}
    else:
        action["outcome"] = {"status": "rejected", "tick": outcome_ev["tick"],
                             "stage": outcome_ev.get("stage"),
                             "reason": outcome_ev.get("reason", "")}
    fb = delivered.get((agent, outcome_ev["id"]))
    if fb is not None:
        action["feedback"] = {"status": "delivered", "tick": fb["tick"], "event": fb["id"]}
    elif outcome_ev["tick"] >= last_tick:
        action["feedback"] = {"status": "after_end"}
    else:
        action["feedback"] = {"status": "missing"}
    return action


def check_rendered_feedback(
    trace: list[dict[str, Any]],
    observations: list[dict[str, Any]],
    prompts: dict[str, str] | None,
) -> tuple[list[dict[str, Any]], dict[str, int], bool]:
    """Every outcome the kernel delivered, checked against what the seat was given.

    For a model-backed seat (its observation record carries a rendered input with a
    ``user_sha256``) the delivered reference and the whole reason must appear in the
    rendered prompt; for any other seat they must appear in the Observation itself.
    Returns (findings, counts, whether some model-backed seat could not be checked).
    """
    by_id = {e["id"]: e for e in trace}
    obs_by = {(r["tick"], r["agent_id"]): r for r in observations}
    findings: list[dict[str, Any]] = []
    counts = {"delivered": 0, "checked_rendered": 0, "checked_observation": 0}
    unchecked = False
    for fb in trace:
        if fb["type"] != "feedback.delivered":
            continue
        counts["delivered"] += 1
        cause = by_id.get((fb.get("cause") or [""])[0], {})
        reason = str(cause.get("reason") or "")
        ref = str(fb.get("ref"))
        record = obs_by.get((fb["tick"], fb["to"]))
        if record is None:
            continue
        rendered = record.get("rendered")
        user_sha = rendered.get("user_sha256") if isinstance(rendered, dict) else None
        ptr = {"agent": fb["to"], "tick": fb["tick"], "event": fb["id"], "detail": ref}
        if user_sha is not None:
            text = (prompts or {}).get(user_sha)
            if text is None:
                unchecked = True
                continue
            counts["checked_rendered"] += 1
            if ref not in text:
                findings.append(_finding(
                    "MISSING_FEEDBACK",
                    "the kernel delivered an outcome that is absent from the rendered input",
                    **ptr))
                continue
            want = _collapse(sanitize(reason, cap=len(reason) + 1)) if reason else ""
            if want and want not in _collapse(text):
                findings.append(_finding(
                    "INVISIBLE_REASON",
                    "a delivered reason is not wholly visible in the rendered input "
                    "(cut by the renderer's cap)",
                    **ptr))
            continue
        counts["checked_observation"] += 1
        observation = record.get("observation") or {}
        items = (
            [r.get("proposal_id") for r in observation.get("rulings", [])]
            if fb.get("kind") == "ruling"
            else [r.get("decision_id") for r in observation.get("rejections", [])]
        )
        if ref not in items:
            findings.append(_finding(
                "MISSING_FEEDBACK",
                "the kernel delivered an outcome that is absent from the observation",
                **ptr))
    return findings, counts, unchecked


def _int_maps(view: dict[str, Any]) -> dict[str, int]:
    """Top-level mappings of name -> int in a view (candidate resource counts)."""
    out: dict[str, int] = {}
    for value in view.values():
        if isinstance(value, dict) and value and all(
            isinstance(v, int) and not isinstance(v, bool) for v in value.values()
        ):
            for k, v in value.items():
                out[str(k)] = v
    return out


def inconsistent_resource_signals(
    trace: list[dict[str, Any]], observations: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Rejections for lack of a resource the seat's own view showed as available.

    Generic heuristic: a ``decision.rejected`` whose reason uses scarcity wording
    (available / exhausted / insufficient / not enough) and names a key of a
    top-level name→int mapping in the agent's observation view for that tick, where
    the view showed a positive count — and the rejection was made against the
    world the observation was built from (stage ``validate``), or at ``apply`` with
    no decision applied earlier in the tick (so no competing consumer explains it).
    Limits: it cannot see quantities it does not parse, resources a view does not
    expose as a flat mapping, or consumption by scheduled events; a domain can
    replace it with a precise check.
    """
    obs_by = {(r["tick"], r["agent_id"]): r for r in observations}
    applied_before: set[str] = set()
    tick_seen: int | None = None
    out: list[dict[str, Any]] = []
    for e in trace:
        if e["tick"] != tick_seen:
            tick_seen, applied_before = e["tick"], set()
        if e["type"] == "decision.applied":
            applied_before.add(e["id"])
            continue
        if e["type"] != "decision.rejected" or e.get("stage") not in ("validate", "apply"):
            continue
        if e.get("stage") == "apply" and applied_before:
            continue
        reason = str(e.get("reason") or "")
        if not _SCARCITY.search(reason.lower()):
            continue
        record = obs_by.get((e["tick"], e["agent"]))
        if record is None:
            continue
        shown = _int_maps((record.get("observation") or {}).get("view") or {})
        for name in sorted(shown):
            if shown[name] > 0 and re.search(rf"\b{re.escape(name)}\b", reason):
                out.append({"agent": e["agent"], "tick": e["tick"], "event": e["id"],
                            "resource": name, "shown": shown[name], "reason": reason})
                break
    return out


# ---------------------------------------------------------------------------
# preflight
# ---------------------------------------------------------------------------


def _policy(protocol: str | ProtocolPolicy) -> ProtocolPolicy:
    return protocol if isinstance(protocol, ProtocolPolicy) else policy_for(protocol)


def preflight(
    setup: Any,
    *,
    protocol: str | ProtocolPolicy,
    ticks: int = DEFAULT_PROBE_TICKS,
    expected: dict[str, dict[str, Any]] | None = None,
    provider_prompts: Any = None,
    seed: int = 0,
    out_dir: Path | None = None,
) -> PreflightReport:
    """Probe ``setup`` for ``ticks`` recorded ticks and report what an experiment needs.

    ``expected`` maps seat → ``{"kind": ..., "model": ...}`` (see
    :func:`expected_controllers`). ``provider_prompts`` is the provider the
    model-backed seats called (anything with ``.calls`` of ``(model, system,
    user)``) or those calls directly; without it rendered inputs are not checked.
    ``out_dir`` keeps the probe run there (run id ``preflight``); otherwise a
    scratch directory is used and removed. ``seed`` drives the engine's per-tick
    randomness (the world is already built). The setup is consumed: build a fresh
    one for the real run.
    """
    policy = _policy(protocol)
    report = PreflightReport(protocol=policy.version, ticks=ticks, seed=seed)
    agents: dict[str, Agent] = dict(setup.agents)
    roles = setup.roles
    registry_types = set(setup.registry.decision_types())

    static: dict[str, dict[str, Any]] = {}
    for aid in sorted(agents):
        base, wrappers = unwrap_agent(agents[aid])
        static[aid] = {"class": type(base).__name__, "wrappers": wrappers,
                       "kind": _kind_of(base)}

    manifest: dict[str, Any] = {
        "preflight": True,
        "seed": seed,
        "ticks": ticks,
        "protocol_version": policy.version,
        "roster": {aid: setup.society.role_of(aid) for aid in sorted(agents)},
        "actual_controllers": {
            aid: _recorded_controller(agents[aid], static[aid]) for aid in sorted(static)
        },
    }
    if expected is not None:
        manifest["intended_controllers"] = expected

    with tempfile.TemporaryDirectory(prefix="aftershock-preflight-") as scratch:
        root = Path(out_dir) if out_dir is not None else Path(scratch)
        root.mkdir(parents=True, exist_ok=True)
        run_dir = root / PROBE_RUN_ID
        try:
            if getattr(setup, "prepare", None) is not None:
                run_dir.mkdir(parents=True, exist_ok=True)
                setup.prepare(run_dir)
            recorder = Recorder(root, PROBE_RUN_ID, manifest, record_observations=True)
            engine = Engine(
                world=setup.world, society=setup.society, agents=agents,
                registry=setup.registry, roles=roles, resolver=setup.resolver,
                recorder=recorder, seed=seed, max_ticks=ticks,
                agent_timeout_s=float(getattr(setup, "default_timeout_s", 5.0)),
                protocol=policy,
            )
        except (ValueError, KeyError, TypeError) as exc:
            report.problems.append(_finding(
                "PROBE_FAILED", "the setup could not be run", detail=str(exc)[:300]))
            _static_actions(report, agents, setup, registry_types)
            report.problems = _sort_findings(report.problems)
            return report
        asyncio.run(engine.run())
        if getattr(setup, "finalize", None) is not None:
            setup.finalize(run_dir)
        trace = load_trace(run_dir) or []
        observations = load_observations(run_dir) or []
        ticks_rows = [
            json.loads(line)
            for line in (run_dir / "ticks.ndjson").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        report.run_verdict = assess_run(run_dir)

    last_tick = ticks - 1
    _controllers(report, static, observations, ticks_rows, trace, expected)
    _static_actions(report, agents, setup, registry_types)
    _probe_actions(report, trace)
    report.first_actions = _first_actions(trace, last_tick)
    acting = set(report.first_actions)
    failed = {
        e["agent"] for e in trace
        if e["type"] == "agent.response" and e["status"] == "error"
        and not is_intentional_silence(str(e.get("error") or ""))
    }
    for aid in sorted(agents):
        if aid not in acting and aid not in failed:
            report.warnings.append(_finding(
                "NO_ACTION_IN_PROBE", "the seat never acted during the probe", agent=aid))
    for aid, first in report.first_actions.items():
        if first["feedback"]["status"] == "missing":
            report.problems.append(_finding(
                "MISSING_FEEDBACK", "the seat's first action's outcome was never delivered",
                agent=aid, tick=first["tick"], event=first["event"], detail=first["ref"]))

    findings, counts, unchecked = check_rendered_feedback(
        trace, observations, _prompt_lookup(provider_prompts))
    report.problems.extend(findings)
    report.feedback_checks = counts
    if unchecked:
        report.warnings.append(_finding(
            "RENDERED_INPUT_UNCHECKED",
            "model-backed seats were probed but their rendered inputs were not available; "
            "pass provider_prompts to check them"))

    report.resource_signals = inconsistent_resource_signals(trace, observations)
    for sig in report.resource_signals:
        report.problems.append(_finding(
            "INCONSISTENT_RESOURCE_SIGNAL",
            "rejected for lack of a resource the seat's own observation showed as available",
            agent=sig["agent"], tick=sig["tick"], event=sig["event"],
            detail=f"{sig['resource']} shown {sig['shown']}: {sig['reason']}"))

    for key, target in (("problems", report.problems), ("warnings", report.warnings)):
        for entry in report.run_verdict.get(key, []):
            target.append(_finding(entry["code"], entry["message"], source="run",
                                   detail=f"count={entry['count']}",
                                   pointers=entry["pointers"][:5]))
    report.problems = _sort_findings(report.problems)
    report.warnings = _sort_findings(report.warnings)
    return report


def _controllers(
    report: PreflightReport,
    static: dict[str, dict[str, Any]],
    observations: list[dict[str, Any]],
    ticks_rows: list[dict[str, Any]],
    trace: list[dict[str, Any]],
    expected: dict[str, dict[str, Any]] | None,
) -> None:
    sent: dict[str, set[str]] = {}
    modes: dict[str, set[str]] = {}
    for r in observations:
        rendered = r.get("rendered")
        if isinstance(rendered, dict):
            if rendered.get("model"):
                sent.setdefault(r["agent_id"], set()).add(str(rendered["model"]))
            if rendered.get("mode"):
                modes.setdefault(r["agent_id"], set()).add(str(rendered["mode"]))
    billed: dict[str, set[str]] = {}
    for row in ticks_rows:
        for resp in row.get("responses", []):
            usage = resp.get("usage")
            if isinstance(usage, dict) and usage.get("model"):
                billed.setdefault(resp["agent_id"], set()).add(str(usage["model"]))
    for e in trace:
        if e["type"] == "agent.response" and e["status"] == "error" and not (
            is_intentional_silence(str(e.get("error") or ""))
        ):
            report.problems.append(_finding(
                "CONTROLLER_FAILURE", "the seat's controller failed during the probe",
                agent=e["agent"], tick=e["tick"], event=e["id"],
                detail=f"{e.get('error_class')}: {str(e.get('error'))[:160]}"))

    for aid in sorted(static):
        models = sorted(sent.get(aid, set()) | billed.get(aid, set()))
        entry = dict(static[aid])
        entry["model"] = models[0] if len(models) == 1 else (models or None)
        entry["mode"] = sorted(modes[aid])[0] if len(modes.get(aid, ())) == 1 else (
            sorted(modes.get(aid, ())) or None)
        entry["billed_models"] = sorted(billed.get(aid, set()))
        entry["fallback"] = None
        if sent.get(aid) and billed.get(aid) and sent[aid] != billed[aid]:
            entry["fallback"] = (
                f"prompted as {sorted(sent[aid])}, billed as {sorted(billed[aid])}")
        if entry["kind"] == "other" and sent.get(aid):
            entry["kind"] = "llm"
        want = (expected or {}).get(aid)
        entry["intended"] = want
        report.controllers[aid] = entry
        if expected is None:
            continue
        if want is None:
            report.problems.append(_finding(
                "SILENT_SUBSTITUTION", "a seat the intent does not name is in the setup",
                agent=aid, detail=f"actual {entry['kind']}"))
            continue
        if want.get("kind") and want["kind"] != entry["kind"]:
            report.problems.append(_finding(
                "SILENT_SUBSTITUTION", "the seat's controller kind differs from the intent",
                agent=aid, detail=f"intended {want['kind']}, actual {entry['kind']} "
                                  f"({entry['class']})"))
        elif want.get("model") and models and models != [want["model"]]:
            report.problems.append(_finding(
                "SILENT_SUBSTITUTION", "the seat's model differs from the intent",
                agent=aid, detail=f"intended {want['model']}, actual {models}"))
    for aid in sorted(set(expected or {}) - set(static)):
        report.problems.append(_finding(
            "SILENT_SUBSTITUTION", "an intended seat is missing from the setup", agent=aid))


def _static_actions(
    report: PreflightReport, agents: dict[str, Agent], setup: Any, registry_types: set[str]
) -> None:
    for aid in sorted(agents):
        role = setup.society.role_of(aid)
        spec = setup.roles.get(role)
        advertised = tuple(spec.allowed_decisions) if spec is not None else ()
        row = report.actions.setdefault(aid, {"role": role, "advertised": {}})
        for dt in advertised:
            has = dt in registry_types
            row["advertised"].setdefault(dt, {
                "handler": has, "attempted": 0, "applied": 0, "rejected": {}})
            if not has and not any(
                p["code"] == "ADVERTISED_UNEXECUTABLE" and p.get("agent") == aid
                and p.get("detail", "").startswith(f"{dt}:") for p in report.problems
            ):
                report.problems.append(_finding(
                    "ADVERTISED_UNEXECUTABLE", "an advertised action cannot be executed",
                    agent=aid, detail=f"{dt}: no handler is registered"))


def _probe_actions(report: PreflightReport, trace: list[dict[str, Any]]) -> None:
    for e in trace:
        if e["type"] not in ("decision.applied", "decision.rejected"):
            continue
        if e.get("granted_by"):
            continue  # a resolver grant, not the seat's own advertised action
        row = report.actions.get(e["agent"], {}).get("advertised", {}).get(e["decision_type"])
        if row is None:
            continue
        row["attempted"] += 1
        if e["type"] == "decision.applied":
            row["applied"] += 1
        else:
            stage = str(e.get("stage"))
            row["rejected"][stage] = row["rejected"].get(stage, 0) + 1
    for aid in sorted(report.actions):
        for dt, row in sorted(report.actions[aid]["advertised"].items()):
            row["rejected"] = dict(sorted(row["rejected"].items()))
            if row["attempted"] and not row["applied"] and (
                row["rejected"].get("authorize", 0) == row["attempted"]
            ):
                report.problems.append(_finding(
                    "ADVERTISED_UNEXECUTABLE",
                    "an advertised action was refused to this seat at authorization on "
                    "every attempt",
                    agent=aid, detail=f"{dt}: authorize refused {row['attempted']}x"))
