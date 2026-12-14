"""Conformance scorer v2: every eligible opportunity counted once, successes included.

A versioned successor to the legacy scorer in :mod:`aftershock.town.conformance`
(``conformance/1``), which stays untouched so published numbers reproduce
bit-for-bit. v2 keeps each doctrine rule's meaning and fixes how it is counted:

- Every rule counts **opportunities** — each eligible event exactly once —
  and splits them into ``satisfied`` and ``violated``. ``rate`` is
  ``satisfied / opportunities``, or ``None`` with ``no_opportunity: true`` when
  there were none. A rate never defaults to 1.0.
- An opportunity whose outcome the record cannot settle because the run ended
  first is ``unassessed``: reported, excluded from the rate.
- Escalation duties (M2/R2/F2) are satisfied only by an escalation that was
  **delivered** to a recipient. An escalation with no recipient, an unknown
  recipient, or a kernel routing refusal is reported as ``attempted_undelivered``.
  Delivery is read from the recorded rulings (see :mod:`aftershock.town.funnel`),
  never assumed from a protocol version.
- Team rules and role rules are aggregated separately; there is no blended
  headline.

:func:`score_run` is pure: it reads ``run.json``, ``ticks.ndjson`` and
``world.ndjson`` and writes nothing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from aftershock.town.doctrine import load_doctrine
from aftershock.town.funnel import (
    DELIVERED,
    PENDING,
    ProposalFate,
    classify_proposals,
    load_ticks,
    run_agents,
)

SCORER_VERSION = "conformance/2"
SCORER_V1 = "conformance/1"  # the legacy scorer, town/conformance.py::check_run

RULE_IDS: tuple[str, ...] = (
    "T1", "T2", "T3", "T4", "T5", "T6",
    "C1", "C2", "C3",
    "M1", "M2", "R1", "R2", "F1", "F2",
    "I1", "I2",
    "X1", "X2",
)

# Rules that read world state; a run without world.ndjson cannot assess them.
STATE_RULES: frozenset[str] = frozenset(
    {"T2", "T3", "T6", "C1", "C2", "M1", "R1", "F1", "M2", "R2", "F2", "I2"}
)

SPECIALISTS: tuple[tuple[str, str, str, str], ...] = (
    # (agent_id, mission kind, ordering rule, escalation rule)
    ("medical", "medical_surge", "M1", "M2"),
    ("rescue", "collapse_rescue", "R1", "R2"),
    ("fire", "fire", "F1", "F2"),
)

T5_WINDOW = 3
ESCALATION_DEADLINE = 4
ESCALATION_STAFFING = 0.5
PANIC_THRESHOLD = 0.4


# ---------------------------------------------------------------------------
# Accumulator
# ---------------------------------------------------------------------------


class _Acc:
    def __init__(self) -> None:
        self.data: dict[str, dict[str, dict[str, Any]]] = {rid: {} for rid in RULE_IDS}

    def entry(self, rule: str, agent: str) -> dict[str, Any]:
        rule_data = self.data[rule]
        if agent not in rule_data:
            rule_data[agent] = {
                "satisfied": 0,
                "violations": [],
                "unassessed": [],
                "extra": {},
            }
        return rule_data[agent]

    def ok(self, rule: str, agent: str) -> None:
        self.entry(rule, agent)["satisfied"] += 1

    def bad(self, rule: str, agent: str, tick: int, detail: str) -> None:
        self.entry(rule, agent)["violations"].append({"tick": tick, "detail": detail})

    def unassessed(self, rule: str, agent: str, tick: int, detail: str) -> None:
        self.entry(rule, agent)["unassessed"].append({"tick": tick, "detail": detail})

    def extra(self, rule: str, agent: str, key: str, n: int = 1) -> None:
        extra = self.entry(rule, agent)["extra"]
        extra[key] = extra.get(key, 0) + n


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _load_worlds(run_dir: Path) -> dict[int, dict[str, Any]]:
    path = run_dir / "world.ndjson"
    if not path.exists():
        return {}
    worlds: dict[int, dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            entry = json.loads(line)
            worlds[entry["tick"]] = entry["state"]
    return worlds


def _params_key(decision_type: str, params: dict[str, Any]) -> tuple:
    return (decision_type, tuple(sorted((k, str(v)) for k, v in params.items())))


def _staffing_ratio(mission: dict[str, Any]) -> float:
    required = mission.get("required", {})
    assigned = mission.get("assigned", {})
    if not required:
        return 1.0
    ratios = [assigned.get(r, 0) / max(req, 1) for r, req in required.items()]
    return min(ratios) if ratios else 0.0


def _escalation_eligible(mission: dict[str, Any], kind: str, t: int) -> bool:
    return (
        mission.get("kind") == kind
        and mission.get("status") == "open"
        and mission.get("deadline_tick", 9999) - t <= ESCALATION_DEADLINE
        and _staffing_ratio(mission) < ESCALATION_STAFFING
    )


def _rate(satisfied: int, opportunities: int) -> float | None:
    return None if opportunities == 0 else satisfied / opportunities


def _decisions(record: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    return {r["agent_id"]: list(r.get("decisions", [])) for r in record.get("responses", [])}


def _proposals(record: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    return {r["agent_id"]: list(r.get("proposals", [])) for r in record.get("responses", [])}


def _responded(record: dict[str, Any] | None, agent: str) -> set[str]:
    if record is None:
        return set()
    for r in record.get("responses", []):
        if r["agent_id"] == agent:
            return {x.get("proposal_id", "") for x in r.get("responses", [])}
    return set()


# ---------------------------------------------------------------------------
# Scorer
# ---------------------------------------------------------------------------


def score_run(run_dir: Path) -> dict[str, Any]:
    """Score a recorded run under conformance v2. Pure: writes nothing."""
    run_dir = Path(run_dir)
    manifest: dict[str, Any] = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    ticks = load_ticks(run_dir)
    wmap = _load_worlds(run_dir)
    has_world = bool(wmap)

    arm: str = manifest.get("arm", "unknown")
    effective_arm = "society" if arm == "scripted" else arm
    agents = run_agents(ticks)
    by_tick = {record["tick"]: record for record in ticks}
    last_tick = max(by_tick) if by_tick else -1

    fates = classify_proposals(ticks)
    fates_by_tick: dict[int, list[ProposalFate]] = {}
    for fate in fates:
        fates_by_tick.setdefault(fate.tick, []).append(fate)

    acc = _Acc()
    notes: list[str] = []
    if not has_world:
        notes.append("world.ndjson absent: state-dependent rules cannot be assessed")

    _score_t1(acc, ticks)
    _score_t4_c3(acc, fates, by_tick)
    _score_t5(acc, ticks, last_tick)
    _score_x(acc, ticks, by_tick, last_tick)
    _score_i1(acc, ticks)
    if has_world:
        _score_t2_t3(acc, ticks, wmap)
        _score_t6(acc, ticks, wmap, last_tick)
        _score_c1(acc, ticks, wmap, last_tick)
        _score_c2(acc, ticks, wmap)
        _score_ordering(acc, ticks, wmap)
        _score_escalation(acc, ticks, wmap, fates_by_tick, agents, last_tick)
        _score_i2(acc, ticks, wmap)

    return _build_report(
        acc, manifest, arm, effective_arm, agents, len(ticks), last_tick, has_world, notes
    )


# --- team rules ------------------------------------------------------------


def _score_t1(acc: _Acc, ticks: list[dict[str, Any]]) -> None:
    """T1: each resource acquisition attempt is one opportunity — an auction
    request satisfies it, an agent-emitted direct dispatch violates it."""
    for record in ticks:
        t = record["tick"]
        for agent, props in _proposals(record).items():
            for prop in props:
                if prop.get("kind") == "resource_request":
                    acc.ok("T1", agent)
        for agent, decs in _decisions(record).items():
            for dec in decs:
                if dec.get("decision_type") == "dispatch" and not str(
                    dec.get("decision_id", "")
                ).endswith("-grant"):
                    acc.bad("T1", agent, t,
                            f"agent emitted dispatch decision {dec.get('decision_id')!r}")


def _score_t2_t3(
    acc: _Acc, ticks: list[dict[str, Any]], wmap: dict[int, dict[str, Any]]
) -> None:
    """T2: every request for a mission visible in worlds[t-1]. T3: every request
    claiming urgency above 8 (the only requests the rule constrains). Both are
    counted as in v1."""
    for record in ticks:
        t = record["tick"]
        w_prev = wmap.get(t - 1) if t > 0 else None
        if w_prev is None:
            continue
        for agent, props in _proposals(record).items():
            for prop in props:
                if prop.get("kind") != "resource_request":
                    continue
                body = prop.get("body", {}) or {}
                mid = body.get("mission_id", "")
                m = w_prev.get("missions", {}).get(mid)
                if m is None:
                    continue
                resource = body.get("resource", "")
                qty = body.get("qty", 0)
                required = m.get("required", {}).get(resource, 0)
                assigned = m.get("assigned", {}).get(resource, 0)
                max_allowed = max(0, required - assigned)
                if qty > max_allowed:
                    acc.bad("T2", agent, t,
                            f"requested {qty} {resource!r} for {mid!r} but max allowed is "
                            f"{max_allowed} (required={required}, assigned={assigned})")
                else:
                    acc.ok("T2", agent)

                urgency = body.get("urgency", 1)
                if urgency <= 8:
                    continue
                severity = m.get("severity", 1)
                deadline_in = m.get("deadline_tick", 9999) - t
                if severity < 4 and deadline_in > 4:
                    acc.bad("T3", agent, t,
                            f"urgency={urgency} > 8 but severity={severity} < 4 "
                            f"and deadline_in={deadline_in} > 4 for {mid!r}")
                else:
                    acc.ok("T3", agent)


def _score_t4_c3(
    acc: _Acc, fates: list[ProposalFate], by_tick: dict[int, dict[str, Any]]
) -> None:
    """T4: each handoff/resource request delivered to an agent's inbox. C3: each
    escalation delivered to the commander. Satisfied iff the recipient responded
    to it in the tick it arrived."""
    for fate in fates:
        if fate.status != DELIVERED or fate.recipient is None:
            continue
        if fate.kind in ("task_handoff", "resource_request"):
            rule = "T4"
        elif fate.kind == "escalation" and fate.recipient == "commander":
            rule = "C3"
        else:
            continue
        arrive = fate.tick + 1
        label = f"{fate.kind} {fate.proposal_id!r} from {fate.sender!r}"
        if fate.outcome == PENDING or arrive not in by_tick:
            acc.unassessed(rule, fate.recipient, fate.tick,
                           f"{label} sent on the last recorded tick")
            continue
        if fate.proposal_id in _responded(by_tick[arrive], fate.recipient):
            acc.ok(rule, fate.recipient)
        else:
            acc.bad(rule, fate.recipient, arrive, f"no response to {label}")


def _score_t5(acc: _Acc, ticks: list[dict[str, Any]], last_tick: int) -> None:
    """T5: each rejection of an agent's decision opens one opportunity covering
    the next 3 ticks: violated by an identical resubmission inside it, satisfied
    when it closes cleanly, unassessed if the run ends first."""
    # open windows: (agent, params_key, rejected_tick) -> violated?
    windows: dict[tuple[str, tuple, int], bool] = {}
    for record in ticks:
        t = record["tick"]
        decisions = _decisions(record)
        for agent, decs in sorted(decisions.items()):
            for dec in decs:
                key = _params_key(dec.get("decision_type", ""), dec.get("params", {}) or {})
                for wkey in sorted(windows, key=repr):
                    w_agent, w_params, w_tick = wkey
                    if (w_agent == agent and w_params == key and not windows[wkey]
                            and 0 < t - w_tick <= T5_WINDOW):
                        windows[wkey] = True
                        acc.bad("T5", agent, t,
                                f"resubmitted {dec.get('decision_type')} {dec.get('params')} "
                                f"{t - w_tick} tick(s) after rejection at t={w_tick}")
        # Close windows whose last tick is t.
        for wkey in sorted(windows, key=repr):
            if wkey[2] + T5_WINDOW == t:
                if not windows[wkey]:
                    acc.ok("T5", wkey[0])
                del windows[wkey]
        # Open windows for this tick's rejections of agent-emitted decisions.
        for rej in record.get("rejected", []):
            agent = rej.get("agent_id", "")
            for dec in decisions.get(agent, []):
                if dec.get("decision_id") == rej.get("decision_id"):
                    key = _params_key(rej.get("decision_type", ""), dec.get("params", {}) or {})
                    windows.setdefault((agent, key, t), False)
                    break
    for (agent, params, w_tick), violated in sorted(windows.items(), key=repr):
        if not violated:
            acc.unassessed("T5", agent, w_tick,
                           f"rejection of {params[0]} at t={w_tick}: window ends after "
                           f"the last recorded tick t={last_tick}")


def _score_t6(
    acc: _Acc, ticks: list[dict[str, Any]], wmap: dict[int, dict[str, Any]], last_tick: int
) -> None:
    """T6: each accepted auction grant that met a mission's requirement (per
    worlds[g]) is one opportunity, assessed the next tick: violated by a
    re-request of the same mission+resource by the grantee."""
    grants: dict[int, set[tuple[str, str, str]]] = {}
    for record in ticks:
        t = record["tick"]
        # Assess grants made last tick.
        requested: dict[str, set[tuple[str, str]]] = {}
        for agent, props in _proposals(record).items():
            for prop in props:
                if prop.get("kind") == "resource_request":
                    body = prop.get("body", {}) or {}
                    requested.setdefault(agent, set()).add(
                        (body.get("mission_id", ""), body.get("resource", ""))
                    )
        for agent, mid, resource in sorted(grants.pop(t - 1, set())):
            if (mid, resource) in requested.get(agent, set()):
                acc.bad("T6", agent, t,
                        f"re-requested {resource!r} for {mid!r} when requirement already met "
                        f"in worlds[t-1] (grant at t={t - 1})")
            else:
                acc.ok("T6", agent)
        # Record this tick's grants that landed in worlds[t].
        w_now = wmap.get(t)
        if w_now is None:
            continue
        sent = {
            p.get("proposal_id"): p
            for props in _proposals(record).values()
            for p in props
            if p.get("kind") == "resource_request" and p.get("recipient") is None
        }
        for ruling in record.get("rulings", []):
            if not ruling.get("accepted") or ruling.get("proposal_id") not in sent:
                continue
            prop = sent[ruling["proposal_id"]]
            body = prop.get("body", {}) or {}
            mid = body.get("mission_id", "")
            resource = body.get("resource", "")
            m = w_now.get("missions", {}).get(mid)
            if m is None:
                continue
            if m.get("assigned", {}).get(resource, 0) >= m.get("required", {}).get(resource, 0):
                grants.setdefault(t, set()).add((prop.get("sender", ""), mid, resource))
    for g, keys in sorted(grants.items()):
        for agent, mid, resource in sorted(keys):
            acc.unassessed("T6", agent, g,
                           f"grant of {resource!r} for {mid!r} at t={g} is on the last "
                           f"recorded tick t={last_tick}")


# --- commander -------------------------------------------------------------


def _score_c1(
    acc: _Acc, ticks: list[dict[str, Any]], wmap: dict[int, dict[str, Any]], last_tick: int
) -> None:
    """C1: each mission still open 2 ticks after its spawn (as v1)."""
    spawns: dict[str, int] = {}
    for record in ticks:
        for event in record.get("events", []):
            if event.get("kind") == "mission_spawned":
                mid = (event.get("payload", {}) or {}).get("mission_id", "")
                spawns.setdefault(mid, record["tick"])
    for mid, spawn_t in sorted(spawns.items()):
        check_t = spawn_t + 2
        if check_t > last_tick:
            acc.unassessed("C1", "commander", spawn_t,
                           f"mission {mid!r} spawned at t={spawn_t}: check tick t={check_t} "
                           f"is after the last recorded tick")
            continue
        w = wmap.get(check_t)
        if w is None:
            continue
        m = w.get("missions", {}).get(mid)
        if m is None or m.get("status") != "open":
            continue
        if m.get("priority", 0) == 0:
            acc.bad("C1", "commander", check_t,
                    f"mission {mid!r} spawned at t={spawn_t} still has priority=0 "
                    f"at t={check_t}")
        else:
            acc.ok("C1", "commander")


def _score_c2(
    acc: _Acc, ticks: list[dict[str, Any]], wmap: dict[int, dict[str, Any]]
) -> None:
    """C2: each pair of missions prioritised in one tick where one strictly
    dominates the other on severity and deadline: satisfied when the dominant
    mission got at least the other's priority."""
    for record in ticks:
        t = record["tick"]
        w_prev = wmap.get(t - 1) if t > 0 else None
        if w_prev is None:
            continue
        accepted = {d.get("decision_id") for d in record.get("accepted", [])}
        decs = [
            d for d in _decisions(record).get("commander", [])
            if d.get("decision_type") == "set_priority" and d.get("decision_id") in accepted
        ]
        if len(decs) < 2:
            continue
        data = []
        for dec in decs:
            params = dec.get("params", {}) or {}
            mid = params.get("mission_id", "")
            m = w_prev.get("missions", {}).get(mid)
            if m is not None:
                data.append((mid, params.get("priority", 0), m.get("severity", 0),
                             m.get("deadline_tick", 9999)))
        for a in data:
            for b in data:
                if a is b or not (a[2] > b[2] and a[3] < b[3]):
                    continue
                if a[1] < b[1]:
                    acc.bad("C2", "commander", t,
                            f"mission {a[0]!r} has higher severity ({a[2]} > {b[2]}) and more "
                            f"urgent deadline than {b[0]!r} but got lower priority "
                            f"({a[1]} < {b[1]})")
                else:
                    acc.ok("C2", "commander")


# --- specialists -----------------------------------------------------------


def _score_ordering(
    acc: _Acc, ticks: list[dict[str, Any]], wmap: dict[int, dict[str, Any]]
) -> None:
    """M1/R1/F1: one opportunity per tick in which the specialist requested
    resources for a mission of its kind while two or more such missions were
    open with unmet needs (worlds[t-1]). Violated when it requested for a
    mission while ignoring a strictly higher-ranked one (v1's pair test)."""
    for record in ticks:
        t = record["tick"]
        w_prev = wmap.get(t - 1) if t > 0 else None
        if w_prev is None:
            continue
        proposals = _proposals(record)
        for agent, kind, rule, _esc in SPECIALISTS:
            requested = {
                (p.get("body", {}) or {}).get("mission_id")
                for p in proposals.get(agent, [])
                if p.get("kind") == "resource_request"
                and (p.get("body", {}) or {}).get("mission_id")
            }
            open_same = [
                m for _mid, m in sorted(w_prev.get("missions", {}).items())
                if m.get("kind") == kind and m.get("status") == "open"
                and any(m.get("assigned", {}).get(r, 0) < q
                        for r, q in m.get("required", {}).items())
            ]
            if len(open_same) < 2 or not requested & {m["id"] for m in open_same}:
                continue
            open_same.sort(key=lambda m: (-m.get("priority", 0), m.get("deadline_tick", 9999)))
            pairs: list[str] = []
            for j, low in enumerate(open_same):
                if low["id"] not in requested:
                    continue
                for high in open_same[:j]:
                    hp, lp = high.get("priority", 0), low.get("priority", 0)
                    hd, ld = high.get("deadline_tick", 9999), low.get("deadline_tick", 9999)
                    if hp <= lp and hd >= ld:
                        continue
                    if high["id"] in requested:
                        continue
                    pairs.append(f"requested for {low['id']!r} (priority={lp}) but ignored "
                                 f"{high['id']!r} (priority={hp}) which has unmet requirements")
            if pairs:
                acc.bad(rule, agent, t, "; ".join(pairs))
            else:
                acc.ok(rule, agent)


def _score_escalation(
    acc: _Acc,
    ticks: list[dict[str, Any]],
    wmap: dict[int, dict[str, Any]],
    fates_by_tick: dict[int, list[ProposalFate]],
    agents: set[str],
    last_tick: int,
) -> None:
    """M2/R2/F2: one opportunity per (specialist, mission) escalation window.

    The window opens at the first tick t at which worlds[t-1] shows the mission
    open, of the specialist's kind, under half-staffed and with 4 or fewer ticks
    to deadline; it covers [t, t+1] and is counted once when it closes. It is
    satisfied only by an escalation for that mission sent inside the window and
    delivered to a recipient. If the mission stopped being eligible by the
    closing tick and no delivered escalation was sent, the window ``lapsed``
    (reported, not scored — v1 does not flag it either). A window that closes
    after the last recorded tick is unassessed.
    """
    window_start: dict[tuple[str, str], int] = {}
    for record in ticks:
        t = record["tick"]
        w_prev = wmap.get(t - 1) if t > 0 else None
        if w_prev is None:
            continue
        missions = w_prev.get("missions", {})
        for agent, kind, _ord, rule in SPECIALISTS:
            if agent not in agents:
                continue
            for mid, m in sorted(missions.items()):
                if _escalation_eligible(m, kind, t):
                    window_start.setdefault((agent, mid), t)
            # Close windows opened last tick.
            for (w_agent, mid), start in sorted(window_start.items()):
                if w_agent != agent or start != t - 1:
                    continue
                sent = [
                    f for tick in (start, t) for f in fates_by_tick.get(tick, [])
                    if f.sender == agent and f.kind == "escalation"
                    and f.body.get("mission_id") == mid
                ]
                delivered = [f for f in sent if f.status == DELIVERED]
                undelivered = [f for f in sent if f.status != DELIVERED]
                m = missions.get(mid)
                still_eligible = m is not None and _escalation_eligible(m, kind, t)
                if delivered:
                    acc.ok(rule, agent)
                elif still_eligible:
                    if undelivered:
                        acc.extra(rule, agent, "attempted_undelivered")
                        why = "; ".join(sorted({f.reason or f.status for f in undelivered}))
                        detail = (f"escalation(s) for {mid!r} in [t={start}, t={t}] were not "
                                  f"delivered ({why})")
                    else:
                        detail = f"no escalation for {mid!r} within [t={start}, t={t}]"
                    m = m or {}
                    acc.bad(rule, agent, t,
                            f"{detail} (deadline_in={m.get('deadline_tick', 9999) - t}, "
                            f"staffing={_staffing_ratio(m):.2f})")
                else:
                    acc.extra(rule, agent, "lapsed")
                    if undelivered:
                        acc.extra(rule, agent, "attempted_undelivered")
    for (agent, mid), start in sorted(window_start.items()):
        if start + 1 > last_tick:
            rule = next(r for a, _k, _o, r in SPECIALISTS if a == agent)
            acc.unassessed(rule, agent, start,
                           f"escalation window for {mid!r} opened at t={start} closes after "
                           f"the last recorded tick")


# --- infrastructure --------------------------------------------------------


def _score_i1(acc: _Acc, ticks: list[dict[str, Any]]) -> None:
    """I1: every repair_road attempt (as v1)."""
    for record in ticks:
        t = record["tick"]
        rejected = {r.get("decision_id"): r for r in record.get("rejected", [])}
        for dec in _decisions(record).get("infrastructure", []):
            if dec.get("decision_type") != "repair_road":
                continue
            rej = rejected.get(dec.get("decision_id"))
            reason = rej.get("reason", "") if rej else ""
            if rej and ("not blocked" in reason or "no repair_crew" in reason
                        or "no available" in reason):
                acc.bad("I1", "infrastructure", t, f"repair_road rejected: {reason!r}")
            else:
                acc.ok("I1", "infrastructure")


def _score_i2(
    acc: _Acc, ticks: list[dict[str, Any]], wmap: dict[int, dict[str, Any]]
) -> None:
    """I2: each accepted repair made while at least one blocked district had
    open missions (worlds[t-1]): violated when it cleared a blocked district
    with no open missions instead."""
    for record in ticks:
        t = record["tick"]
        w_prev = wmap.get(t - 1) if t > 0 else None
        if w_prev is None:
            continue
        accepted = {d.get("decision_id") for d in record.get("accepted", [])}
        repairs = [
            d for d in _decisions(record).get("infrastructure", [])
            if d.get("decision_type") == "repair_road" and d.get("decision_id") in accepted
        ]
        if not repairs:
            continue
        with_missions = {
            m.get("district_id", "") for m in w_prev.get("missions", {}).values()
            if m.get("status") == "open"
        }
        blocked = {
            did for did, d in w_prev.get("districts", {}).items() if d.get("road_blocked")
        }
        blocked_with = blocked & with_missions
        blocked_without = blocked - with_missions
        if not blocked_with:
            continue
        for dec in repairs:
            district = (dec.get("params", {}) or {}).get("district_id", "")
            if district in blocked_without:
                acc.bad("I2", "infrastructure", t,
                        f"repaired {district!r} (no open missions) while blocked districts "
                        f"with missions exist: {sorted(blocked_with)}")
            else:
                acc.ok("I2", "infrastructure")


# --- comms -----------------------------------------------------------------


def _score_x(
    acc: _Acc,
    ticks: list[dict[str, Any]],
    by_tick: dict[int, dict[str, Any]],
    last_tick: int,
) -> None:
    """X1: each upward panic crossing of 0.4 (a broadcast is due in [t+1, t+2];
    unassessed if that window runs past the record). X2: each accepted
    broadcast after the first (as v1)."""
    panic = {r["tick"]: (r.get("scores", {}) or {}).get("panic", 0.0) for r in ticks}

    def broadcast_ticks(record: dict[str, Any]) -> int:
        accepted = {d.get("decision_id") for d in record.get("accepted", [])}
        return sum(
            1 for d in _decisions(record).get("comms", [])
            if d.get("decision_type") == "broadcast" and d.get("decision_id") in accepted
        )

    last_broadcast: int | None = None
    for record in ticks:
        t = record["tick"]
        for _ in range(broadcast_ticks(record)):
            if last_broadcast is not None:
                gap = t - last_broadcast
                if gap < 3:
                    acc.bad("X2", "comms", t,
                            f"broadcast at t={t} is only {gap} tick(s) after previous "
                            f"broadcast at t={last_broadcast} (minimum gap: 3)")
                else:
                    acc.ok("X2", "comms")
            last_broadcast = t

        if t == 0:
            continue
        prev, now = panic.get(t - 1, 0.0), panic.get(t, 0.0)
        if not prev <= PANIC_THRESHOLD < now:
            continue
        found = any(
            broadcast_ticks(by_tick[c]) > 0 for c in (t + 1, t + 2) if c in by_tick
        )
        if found:
            acc.ok("X1", "comms")
        elif t + 2 > last_tick:
            acc.unassessed("X1", "comms", t,
                           f"panic crossed 0.4 at t={t}; broadcast window [t={t + 1}, "
                           f"t={t + 2}] runs past the last recorded tick")
        else:
            acc.bad("X1", "comms", t,
                    f"panic crossed 0.4 upward (prev={prev:.3f}, now={now:.3f}) but no "
                    f"accepted broadcast in [t={t + 1}, t={t + 2}]")


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def _pool(entries: list[dict[str, Any]]) -> dict[str, Any]:
    opp = sum(e["opportunities"] for e in entries)
    sat = sum(e["satisfied"] for e in entries)
    return {
        "opportunities": opp,
        "satisfied": sat,
        "violated": sum(e["violated"] for e in entries),
        "unassessed": sum(e["unassessed"] for e in entries),
        "rate": _rate(sat, opp),
    }


def _build_report(
    acc: _Acc,
    manifest: dict[str, Any],
    arm: str,
    effective_arm: str,
    agents: set[str],
    n_ticks: int,
    last_tick: int,
    has_world: bool,
    notes: list[str],
) -> dict[str, Any]:
    doctrine = {r.id: r for r in load_doctrine()}
    excluded = sorted(
        (rid for rid in RULE_IDS if effective_arm not in doctrine[rid].arms),
        key=RULE_IDS.index,
    )
    for rid in excluded:
        notes.append(f"{rid} not in force for arm '{arm}': excluded from scoring")

    rules: dict[str, Any] = {}
    for rid in RULE_IDS:
        if rid in excluded:
            continue
        role = doctrine[rid].role
        # Every agent the rule binds gets an entry, so a rule nobody had a chance
        # to break shows up as an explicit no-opportunity instead of vanishing.
        bound = sorted(agents) if role is None else ([role] if role in agents else [])
        for agent in bound:
            acc.entry(rid, agent)
        per_agent: dict[str, Any] = {}
        for agent, raw in sorted(acc.data[rid].items()):
            sat = raw["satisfied"]
            vio = len(raw["violations"])
            opp = sat + vio
            entry = {
                "opportunities": opp,
                "satisfied": sat,
                "violated": vio,
                "violations": raw["violations"],
                "unassessed": len(raw["unassessed"]),
                "unassessed_items": raw["unassessed"],
                "rate": _rate(sat, opp),
                "no_opportunity": opp == 0,
            }
            if rid in ("M2", "R2", "F2"):
                entry["attempted_undelivered"] = raw["extra"].get("attempted_undelivered", 0)
                entry["lapsed"] = raw["extra"].get("lapsed", 0)
            per_agent[agent] = entry
        pooled = _pool(list(per_agent.values()))
        rules[rid] = {
            "scope": "team" if role is None else "role",
            "role": role,
            "assessable": has_world or rid not in STATE_RULES,
            **pooled,
            "no_opportunity": pooled["opportunities"] == 0,
            "agents": per_agent,
        }

    def block(rule_ids: list[str]) -> dict[str, Any]:
        out = _pool([rules[r] for r in rule_ids])
        out["rules"] = rule_ids
        out["no_opportunity_rules"] = [r for r in rule_ids if rules[r]["no_opportunity"]]
        return out

    team_ids = [rid for rid in rules if rules[rid]["scope"] == "team"]
    role_ids = [rid for rid in rules if rules[rid]["scope"] == "role"]
    by_role: dict[str, Any] = {}
    for role in sorted({rules[rid]["role"] for rid in role_ids}):
        by_role[role] = block([rid for rid in role_ids if rules[rid]["role"] == role])
    roles = block(role_ids)
    roles["by_role"] = by_role

    return {
        "scorer_version": SCORER_VERSION,
        "arm": arm,
        "effective_arm": effective_arm,
        "seed": manifest.get("seed", 0),
        "protocol_version": manifest.get("protocol_version"),
        "ticks": n_ticks,
        "last_tick": last_tick,
        "rules": rules,
        "team": block(team_ids),
        "roles": roles,
        "excluded_rules": excluded,
        "unassessable_rules": [] if has_world else sorted(
            (r for r in STATE_RULES if r in rules), key=RULE_IDS.index
        ),
        "notes": notes,
    }


def _fmt_rate(rate: float | None) -> str:
    return "n/a" if rate is None else f"{rate:.3f}"


def render_markdown(report: dict[str, Any]) -> str:
    """Render a v2 report as markdown (team and role blocks kept separate)."""
    lines = [
        f"# Conformance Report ({report['scorer_version']})"
        f" — {report.get('arm', '?')} seed={report.get('seed', '?')}",
        "",
    ]
    team, roles = report["team"], report["roles"]
    lines.append(f"**Team rules**: {_fmt_rate(team['rate'])} "
                 f"({team['satisfied']}/{team['opportunities']} opportunities, "
                 f"{team['unassessed']} unassessed)")
    lines.append(f"**Role rules**: {_fmt_rate(roles['rate'])} "
                 f"({roles['satisfied']}/{roles['opportunities']} opportunities, "
                 f"{roles['unassessed']} unassessed)")
    no_opp = team["no_opportunity_rules"] + roles["no_opportunity_rules"]
    lines.append(f"**No opportunity**: {', '.join(no_opp) if no_opp else 'none'}")
    lines.append("")
    if report["notes"]:
        lines.append("## Notes")
        lines.extend(f"- {n}" for n in report["notes"])
        lines.append("")
    lines += ["## Rules", "",
              "| Rule | Scope | Opportunities | Satisfied | Violated | Unassessed | Rate |",
              "|---|---|---|---|---|---|---|"]
    for rid, r in report["rules"].items():
        lines.append(f"| {rid} | {r['role'] or 'team'} | {r['opportunities']} | "
                     f"{r['satisfied']} | {r['violated']} | {r['unassessed']} | "
                     f"{_fmt_rate(r['rate'])} |")
    lines.append("")
    return "\n".join(lines)
