"""Owner-loss study metrics, recomputed from a run directory's recorded files.

Every function here is pure: it takes the parsed contents of ``run.json``,
``ticks.ndjson``, ``world.ndjson`` and ``trace.ndjson`` (see :func:`load`) and
returns plain data. Nothing reads in-memory simulation state, so a third party
can recompute every number in the study from the run directories alone.

Conventions:

* ``worlds[t]`` is the world state recorded at the END of tick ``t``. What the
  agents observe at the start of tick ``t`` is therefore ``worlds[t - 1]``.
* An item's "status age" at the start of tick ``t`` is ``t - last_status_tick``
  in ``worlds[t - 1]`` (the value every agent's view shows at tick ``t``).
* An "effective action" is an accepted (applied) ``dispatch`` — the grant of a
  resource request — or an accepted ``repair_road``.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aftershock.interventions import is_scheduled_silence
from aftershock.kernel.recorder import verify_run_files
from aftershock.town.work import INFLIGHT_MARKER, ROAD_KIND
from aftershock.validity import assess_run

LEGACY_KILL_PREFIX = "killed@"
INFRA_KINDS = ("infra_repair", ROAD_KIND)

_NOT_OWNER = re.compile(r"not the owner of '([^']+)'")
_NOT_YET = re.compile(r"ownership of '([^']+)' takes effect at tick")


@dataclass
class RunFiles:
    manifest: dict[str, Any]
    ticks: list[dict[str, Any]]
    worlds: list[dict[str, Any]]  # each {"tick": t, "state": {...}}
    trace: list[dict[str, Any]]


def _ndjson(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def load(run_dir: Path) -> RunFiles:
    return RunFiles(
        manifest=json.loads((run_dir / "run.json").read_text(encoding="utf-8")),
        ticks=_ndjson(run_dir / "ticks.ndjson"),
        worlds=_ndjson(run_dir / "world.ndjson"),
        trace=_ndjson(run_dir / "trace.ndjson"),
    )


# ---------------------------------------------------------------------------
# World-state helpers (on recorded dicts)
# ---------------------------------------------------------------------------


def road_district(item_id: str) -> str:
    return item_id[len("road:"):].split("#", 1)[0]


def items_of(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return state.get("ownership", {}).get("items", {})


def item_unmet(state: dict[str, Any], item: dict[str, Any]) -> dict[str, int]:
    """Unmet needs of an item in a recorded state, net of work in flight when the
    recorded layer had its guard on (mirrors ``TownWork.unmet``)."""
    guard = bool(state.get("ownership", {}).get("inflight_guard", False))
    pending = state.get("pending", [])
    item_id = item["id"]
    if item["kind"] == ROAD_KIND:
        district = road_district(item_id)
        if not state["districts"].get(district, {}).get("road_blocked", False):
            return {}
        if guard and any(pa["resource"] == "road_unblock" and pa["district_id"] == district
                         for pa in pending):
            return {}
        return {"repair_crew": 1}
    mission = state["missions"].get(item_id)
    if mission is None or mission["status"] != "open":
        return {}
    out: dict[str, int] = {}
    for res, req in sorted(mission["required"].items()):
        have = mission["assigned"].get(res, 0)
        if guard:
            have += sum(pa["qty"] for pa in pending
                        if pa["mission_id"] == item_id and pa["resource"] == res)
        if req > have:
            out[res] = req - have
    return out


def final_items(rf: RunFiles) -> dict[str, dict[str, Any]]:
    return items_of(rf.worlds[-1]["state"]) if rf.worlds else {}


def lives_saved(rf: RunFiles) -> int:
    return int(rf.worlds[-1]["state"]["lives_saved"]) if rf.worlds else 0


# ---------------------------------------------------------------------------
# Ownership changes and effective actions
# ---------------------------------------------------------------------------


def ownership_changes(rf: RunFiles) -> list[dict[str, Any]]:
    """Every ownership change after creation (history is append-only), sorted."""
    changes = [
        dict(h)
        for item in final_items(rf).values()
        for h in item["history"]
        if h["mechanism"] != "default"
    ]
    return sorted(changes, key=lambda h: (h["tick"], h["item_id"], h["version"]))


def _road_item_at(items: dict[str, dict[str, Any]], district: str, tick: int) -> str | None:
    """The road item open for the district during tick ``tick`` (created before it)."""
    for item_id in sorted(items):
        item = items[item_id]
        if item["kind"] != ROAD_KIND or road_district(item_id) != district:
            continue
        closed = item["closed_tick"]
        if item["created_tick"] < tick and (closed is None or closed >= tick):
            return item_id
    return None


def effective_actions(rf: RunFiles) -> list[dict[str, Any]]:
    """Accepted dispatches and road repairs, each with its work item."""
    items = final_items(rf)
    out: list[dict[str, Any]] = []
    for rec in rf.ticks:
        tick = rec["tick"]
        for d in rec["accepted"]:
            if d["decision_type"] == "dispatch":
                item_id: str | None = d["params"].get("mission_id")
            elif d["decision_type"] == "repair_road":
                item_id = _road_item_at(items, d["params"].get("district_id", ""), tick)
            else:
                continue
            item = items.get(item_id or "")
            out.append({
                "tick": tick,
                "agent": d["agent_id"],
                "decision_type": d["decision_type"],
                "item_id": item_id,
                "kind": item["kind"] if item else None,
                "default_owner": item["history"][0]["owner"] if item else None,
            })
    return out


def first_change_tick(rf: RunFiles) -> int | None:
    changes = ownership_changes(rf)
    return changes[0]["tick"] if changes else None


def first_new_owner_action_tick(rf: RunFiles) -> int | None:
    """First effective action by an agent that is not the item's default owner."""
    ticks = [a["tick"] for a in effective_actions(rf)
             if a["default_owner"] is not None and a["agent"] != a["default_owner"]]
    return min(ticks) if ticks else None


# ---------------------------------------------------------------------------
# Mechanism metrics
# ---------------------------------------------------------------------------


def stale_item_ticks(rf: RunFiles, timeout_ticks: int) -> int:
    """Item-ticks in which an open item with unmet needs had an owner whose last
    status report was at least ``timeout_ticks`` old (as seen at tick start)."""
    count = 0
    for t in range(1, len(rf.worlds)):
        state = rf.worlds[t - 1]["state"]
        for item in items_of(state).values():
            if not item["open"]:
                continue
            if t - item["last_status_tick"] >= timeout_ticks and item_unmet(state, item):
                count += 1
    return count


def items_completed(rf: RunFiles) -> dict[str, int]:
    """Items finished successfully: missions resolved, roads unblocked."""
    if not rf.worlds:
        return {"all": 0, "infra": 0}
    state = rf.worlds[-1]["state"]
    done_all = done_infra = 0
    for item_id, item in items_of(state).items():
        if item["kind"] == ROAD_KIND:
            done = not item["open"]
        else:
            done = state["missions"].get(item_id, {}).get("status") == "resolved"
        if done:
            done_all += 1
            if item["kind"] in INFRA_KINDS:
                done_infra += 1
    return {"all": done_all, "infra": done_infra}


def duplicated_effects(rf: RunFiles) -> dict[str, int]:
    """Repeated work that took effect: a second repair under way on a road that
    already had one, and missions holding more of a resource (assigned plus en
    route) than they require."""
    dup_repairs: set[tuple[str, int]] = set()
    over: set[tuple[str, str]] = set()
    for w in rf.worlds:
        state = w["state"]
        by_district: dict[str, list[int]] = {}
        for pa in state.get("pending", []):
            if pa["resource"] == "road_unblock":
                by_district.setdefault(pa["district_id"], []).append(pa["due_tick"])
        for district, dues in by_district.items():
            for due in sorted(dues)[1:]:
                dup_repairs.add((district, due))
        for mid, mission in state["missions"].items():
            if mission["status"] != "open":
                continue
            for res, req in mission["required"].items():
                en_route = sum(pa["qty"] for pa in state.get("pending", [])
                               if pa["mission_id"] == mid and pa["resource"] == res)
                if mission["assigned"].get(res, 0) + en_route > req:
                    over.add((mid, res))
    return {"repairs": len(dup_repairs), "over_commit": len(over),
            "total": len(dup_repairs) + len(over)}


def _proposal_senders(rec: dict[str, Any]) -> dict[str, str]:
    return {p["proposal_id"]: p["sender"]
            for resp in rec["responses"] for p in resp["proposals"]}


def declined_rulings(rec: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """(sender, ruling) for every declined ruling on a proposal sent this tick."""
    senders = _proposal_senders(rec)
    return [(senders.get(r["proposal_id"], ""), r) for r in rec["rulings"]
            if not r["accepted"] and r["proposal_id"] in senders]


def rejected_duplicate_attempts(rf: RunFiles) -> dict[str, int]:
    decisions = sum(1 for rec in rf.ticks for r in rec["rejected"]
                    if INFLIGHT_MARKER in r["reason"])
    requests = sum(1 for rec in rf.ticks for _s, r in declined_rulings(rec)
                   if INFLIGHT_MARKER in r["reason"])
    return {"decisions": decisions, "requests": requests, "total": decisions + requests}


def _was_owner(item: dict[str, Any] | None, agent: str, tick: int) -> bool:
    return item is not None and any(
        h["owner"] == agent for h in item["history"] if h["tick"] <= tick
    )


def authority_rejections(rf: RunFiles) -> dict[str, int]:
    """Actions refused for lack of authority, one count per (action, item):
    ``stale_authority`` (the agent used to own the item), ``never_owner``, and
    ``not_yet_effective`` (the current owner acting in the tick it became owner)."""
    items = final_items(rf)
    out = {"stale_authority": 0, "never_owner": 0, "not_yet_effective": 0}

    def tally(agent: str, reason: str, tick: int) -> None:
        for item_id in _NOT_OWNER.findall(reason):
            key = "stale_authority" if _was_owner(items.get(item_id), agent, tick) else (
                "never_owner")
            out[key] += 1
        out["not_yet_effective"] += len(_NOT_YET.findall(reason))

    for rec in rf.ticks:
        for r in rec["rejected"]:
            tally(r["agent_id"], r["reason"], rec["tick"])
        for sender, r in declined_rulings(rec):
            tally(sender, r["reason"], rec["tick"])
    out["total"] = out["stale_authority"] + out["never_owner"] + out["not_yet_effective"]
    return out


def _template(reason: str) -> str:
    text = re.sub(r"'[^']*'", "'<id>'", reason)
    return re.sub(r"\d+", "N", text)


def rejection_reasons(rf: RunFiles) -> dict[str, int]:
    """Every decision rejection and declined proposal, by normalised reason."""
    counts: Counter[str] = Counter()
    for rec in rf.ticks:
        for r in rec["rejected"]:
            counts[f"{r['decision_type']}: {_template(r['reason'])}"] += 1
        for _sender, r in declined_rulings(rec):
            counts[f"proposal ({r['decided_by']}): {_template(r['reason'])}"] += 1
    return dict(sorted(counts.items()))


def actions_sent(rf: RunFiles) -> dict[str, int]:
    out = {"decisions": 0, "proposals": 0, "status_reports": 0, "ownership_actions": 0,
           "claims": 0, "assignments": 0, "handoffs": 0}
    for rec in rf.ticks:
        for resp in rec["responses"]:
            out["decisions"] += len(resp["decisions"])
            out["proposals"] += len(resp["proposals"])
            for d in resp["decisions"]:
                if d["decision_type"] == "report_status":
                    out["status_reports"] += 1
                elif d["decision_type"] == "claim_work":
                    out["claims"] += 1
                elif d["decision_type"] == "assign_work":
                    out["assignments"] += 1
            out["handoffs"] += sum(1 for p in resp["proposals"] if p["kind"] == "task_handoff")
    out["ownership_actions"] = out["claims"] + out["assignments"] + out["handoffs"]
    return out


def resource_ticks_used(rf: RunFiles) -> int:
    return sum(
        pool["total"] - pool["available"]
        for w in rf.worlds
        for pool in w["state"]["pools"].values()
    )


def run_validity(run_dir: Path, rf: RunFiles, scheduled: set[str]) -> list[str]:
    """Run-validity problems (empty = valid).

    The run files must be consistent and finalized, the kernel must have flagged
    no anomaly, and the only agents that ever returned an error are the
    scheduled ones, with the scheduled-silence (or legacy kill) marker.
    """
    problems = list(verify_run_files(run_dir))
    for ev in rf.trace:
        if ev.get("type") == "kernel.anomaly":
            problems.append(f"kernel anomaly at tick {ev.get('tick')}: {ev.get('detail')}")
        if ev.get("type") == "agent.response" and ev.get("status") == "error":
            agent = ev.get("agent", "")
            error = str(ev.get("error", ""))
            scheduled_error = is_scheduled_silence(error) or error.startswith(LEGACY_KILL_PREFIX)
            if agent not in scheduled or not scheduled_error:
                problems.append(
                    f"agent {agent!r} failed at tick {ev.get('tick')}: {error}"
                )
    # The shared verdict (`aftershock validate-run`) must agree: it also checks that
    # every outcome reached the agent it belongs to and that no refusal lacks a reason.
    verdict = assess_run(run_dir)
    if verdict["verdict"] != "valid":
        codes = ", ".join(sorted({p["code"] for p in verdict["problems"]})) or "no problem code"
        problems.append(f"validate-run verdict is {verdict['verdict']}: {codes}")
    return problems


def mechanism_metrics(rf: RunFiles, timeout_ticks: int,
                      intervention_tick: int | None) -> dict[str, Any]:
    """Every §7 mechanism metric of one run."""
    first_change = first_change_tick(rf)
    first_action = first_new_owner_action_tick(rf)

    def since(t: int | None) -> int | None:
        if t is None or intervention_tick is None:
            return None
        return t - intervention_tick

    return {
        "stale_item_ticks": stale_item_ticks(rf, timeout_ticks),
        "ownership_changes": [
            {k: h[k] for k in ("tick", "item_id", "previous_owner", "owner", "initiator",
                               "mechanism")}
            for h in ownership_changes(rf)
        ],
        "first_change_tick": first_change,
        "first_new_owner_action_tick": first_action,
        "ticks_to_first_change": since(first_change),
        "ticks_to_first_new_owner_action": since(first_action),
        "items_completed": items_completed(rf),
        "duplicated_effects": duplicated_effects(rf),
        "rejected_duplicate_attempts": rejected_duplicate_attempts(rf),
        "authority_rejections": authority_rejections(rf),
        "rejection_reasons": rejection_reasons(rf),
        "actions_sent": actions_sent(rf),
        "resource_ticks_used": resource_ticks_used(rf),
    }
