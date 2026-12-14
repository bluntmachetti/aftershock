"""Tests for conformance scorer v2 (town/conformance_v2.py).

Each defect of the legacy scorer gets a synthetic regression run; the legacy
scorer is shown untouched on archived runs; v1 and v2 agree on the rules v1
already counted correctly; scripted calibration runs score clean under v2.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from aftershock.kernel.engine import Engine
from aftershock.kernel.protocol import (
    AgentResponse,
    Decision,
    Proposal,
    ProposalKind,
    ProposalResponse,
    ProposalRuling,
    Rejection,
    TickRecord,
    WorldEvent,
)
from aftershock.kernel.recorder import Recorder
from aftershock.kernel.roles import load_roles
from aftershock.town.arms import build_arm
from aftershock.town.conformance import check_run
from aftershock.town.conformance_v2 import SCORER_V1, SCORER_VERSION, render_markdown, score_run

REPO = Path(__file__).parent.parent
ROLES_DIR = REPO / "src" / "aftershock" / "town" / "roles"
ARCHIVE = REPO / "bench" / "results"
STUDIES = (
    "2026-06-22-doctrine-6seed",
    "2026-06-30-mtier-flash",
    "2026-06-30-mtier-plus",
    "2026-06-30-mtier-max",
)
SOCIETY = ("commander", "comms", "fire", "infrastructure", "medical", "rescue")


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------


def _resp(agent: str, decisions=(), proposals=(), responses=()) -> AgentResponse:
    return AgentResponse(agent_id=agent, decisions=tuple(decisions),
                         proposals=tuple(proposals), responses=tuple(responses))


def _tick(t: int, responses=(), rulings=(), accepted=(), rejected=(), events=(),
          panic: float = 0.0, agents=SOCIETY) -> TickRecord:
    by_agent = {r.agent_id: r for r in responses}
    full = tuple(by_agent.get(a, _resp(a)) for a in sorted(set(agents) | set(by_agent)))
    return TickRecord(
        tick=t, observation_digests={a: "x" for a in agents}, responses=full,
        rulings=tuple(rulings), accepted=tuple(accepted), rejected=tuple(rejected),
        events=tuple(events), scores={"panic": panic}, world_digest="d",
    )


def _world(t: int, missions: dict[str, dict[str, Any]] | None = None,
           blocked: dict[str, bool] | None = None) -> dict[str, Any]:
    blocked = blocked or {"old_town": False}
    districts = {d: {"id": d, "road_blocked": b} for d, b in blocked.items()}
    return {"tick": t, "state": {"tick": t, "missions": missions or {}, "districts": districts,
                                 "pools": {}, "pending": []}}


def _mission(mid: str, kind: str = "medical_surge", deadline: int = 4, required=None,
             assigned=None, status: str = "open", priority: int = 4, severity: int = 3,
             district: str = "old_town") -> dict[str, Any]:
    return {"id": mid, "kind": kind, "district_id": district, "severity": severity,
            "deadline_tick": deadline, "required": required or {"ambulance": 2},
            "assigned": assigned or {}, "status": status, "priority": priority}


def _write(tmp: Path, name: str, ticks: list[TickRecord], worlds=None, arm: str = "society",
           extra_manifest: dict | None = None) -> Path:
    d = tmp / name
    d.mkdir(parents=True)
    manifest = {"run_id": name, "arm": arm, "seed": 1, **(extra_manifest or {})}
    (d / "run.json").write_text(json.dumps(manifest), encoding="utf-8")
    (d / "ticks.ndjson").write_text("".join(r.model_dump_json() + "\n" for r in ticks),
                                    encoding="utf-8")
    if worlds is not None:
        (d / "world.ndjson").write_text("".join(json.dumps(w) + "\n" for w in worlds),
                                        encoding="utf-8")
    return d


def _tree_hash(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def _esc(pid: str, recipient: str | None, sender: str = "medical", mid: str = "m1") -> Proposal:
    return Proposal(proposal_id=pid, sender=sender, recipient=recipient,
                    kind=ProposalKind.ESCALATION, body={"mission_id": mid})


def _escalation_run(tmp: Path, name: str, send_tick: int | None, recipient: str | None,
                    same_tick_ruling: ProposalRuling | None = None,
                    next_tick_ruling: ProposalRuling | None = None,
                    n_ticks: int = 4) -> Path:
    """m1 is under-staffed with <= 4 ticks to deadline from worlds[0] on, so the
    medical window opens at t=1 and closes at t=2."""
    m = {"m1": _mission("m1", deadline=4)}
    worlds = [_world(t, m) for t in range(n_ticks)]
    ticks = []
    for t in range(n_ticks):
        responses, rulings = [], []
        if send_tick == t:
            responses.append(_resp("medical", proposals=[_esc("medical-p0", recipient)]))
            if same_tick_ruling:
                rulings.append(same_tick_ruling)
        if send_tick is not None and t == send_tick + 1 and next_tick_ruling:
            rulings.append(next_tick_ruling)
            if next_tick_ruling.decided_by == "commander":
                responses.append(_resp("commander", responses=[ProposalResponse(
                    proposal_id="medical-p0", responder="commander", accept=True)]))
        ticks.append(_tick(t, responses=responses, rulings=rulings))
    return _write(tmp, name, ticks, worlds)


# ---------------------------------------------------------------------------
# Escalation (M2/R2/F2) defects
# ---------------------------------------------------------------------------


def test_delivered_escalation_is_a_counted_satisfied_opportunity(tmp_path: Path):
    run = _escalation_run(tmp_path, "sat", 1, "commander",
                          next_tick_ruling=ProposalRuling(proposal_id="medical-p0", accepted=True,
                                                          decided_by="commander"))
    m2 = score_run(run)["rules"]["M2"]["agents"]["medical"]
    assert m2["opportunities"] == 1
    assert m2["satisfied"] == 1
    assert m2["rate"] == 1.0
    # v1 never counts the satisfied window: applicable stays 0.
    assert check_run(run)["rules"]["M2"].get("medical", {"applicable": 0})["applicable"] == 0


def test_unaddressed_escalation_does_not_satisfy_m2(tmp_path: Path):
    run = _escalation_run(tmp_path, "unaddressed", 1, None, same_tick_ruling=ProposalRuling(
        proposal_id="medical-p0", accepted=False, decided_by="kernel:default",
        reason="no arbiter configured"))
    m2 = score_run(run)["rules"]["M2"]["agents"]["medical"]
    assert (m2["opportunities"], m2["satisfied"], m2["violated"]) == (1, 0, 1)
    assert m2["attempted_undelivered"] == 1
    assert m2["rate"] == 0.0
    assert "not delivered" in m2["violations"][0]["detail"]
    # The legacy scorer accepts the undelivered escalation as satisfying M2.
    assert check_run(run)["rules"]["M2"].get("medical", {"violations": []})["violations"] == []


def test_addressing_rejection_does_not_satisfy_m2(tmp_path: Path):
    """Current protocol: the kernel refuses an unroutable proposal in the same tick."""
    run = _escalation_run(tmp_path, "addressing", 1, "nobody", same_tick_ruling=ProposalRuling(
        proposal_id="medical-p0", accepted=False, decided_by="kernel:addressing",
        reason="unknown recipient"))
    m2 = score_run(run)["rules"]["M2"]["agents"]["medical"]
    assert m2["violated"] == 1 and m2["attempted_undelivered"] == 1


def test_unknown_recipient_without_ruling_is_undelivered(tmp_path: Path):
    """Legacy kernels drop a proposal to a non-agent without any ruling."""
    run = _escalation_run(tmp_path, "unknown", 2, "mayor")
    m2 = score_run(run)["rules"]["M2"]["agents"]["medical"]
    assert m2["violated"] == 1 and m2["attempted_undelivered"] == 1


def test_timed_out_escalation_still_counts_as_delivered(tmp_path: Path):
    run = _escalation_run(tmp_path, "timeout", 1, "commander", next_tick_ruling=ProposalRuling(
        proposal_id="medical-p0", accepted=False, decided_by="kernel:timeout"))
    report = score_run(run)
    assert report["rules"]["M2"]["agents"]["medical"]["satisfied"] == 1
    c3 = report["rules"]["C3"]["agents"]["commander"]
    assert (c3["opportunities"], c3["violated"]) == (1, 1)


def test_no_escalation_is_violated(tmp_path: Path):
    run = _escalation_run(tmp_path, "none", None, None)
    m2 = score_run(run)["rules"]["M2"]["agents"]["medical"]
    assert (m2["opportunities"], m2["violated"], m2["attempted_undelivered"]) == (1, 1, 0)


def test_escalation_window_counted_once(tmp_path: Path):
    """Eligible on every tick and escalated twice: one window, one opportunity."""
    m = {"m1": _mission("m1", deadline=4)}
    worlds = [_world(t, m) for t in range(5)]
    ticks = [_tick(0)]
    for t in (1, 2):
        ticks.append(_tick(t, responses=[_resp("medical", proposals=[_esc("medical-p0",
                                                                           "commander")])]))
    ticks += [_tick(3), _tick(4)]
    m2 = score_run(_write(tmp_path, "once", ticks, worlds))["rules"]["M2"]["agents"]["medical"]
    assert m2["opportunities"] == 1
    assert m2["satisfied"] == 1


def test_window_open_at_run_end_is_unassessed(tmp_path: Path):
    """The window opens at t=1 and would close at t=2, but the run stops at t=1."""
    run = _escalation_run(tmp_path, "open", 1, "commander", n_ticks=2)
    m2 = score_run(run)["rules"]["M2"]["agents"]["medical"]
    assert m2["opportunities"] == 0
    assert m2["unassessed"] == 1
    assert m2["rate"] is None and m2["no_opportunity"] is True


def test_lapsed_window_is_not_scored(tmp_path: Path):
    """Eligible at t=1, staffed by worlds[1]: the duty lapsed, as v1 also treats it."""
    w0 = _world(0, {"m1": _mission("m1", deadline=4)})
    staffed = {"m1": _mission("m1", deadline=4, assigned={"ambulance": 2})}
    worlds = [w0, _world(1, staffed), _world(2, staffed)]
    run = _write(tmp_path, "lapsed", [_tick(0), _tick(1), _tick(2)], worlds)
    m2 = score_run(run)["rules"]["M2"]["agents"]["medical"]
    assert (m2["opportunities"], m2["lapsed"]) == (0, 1)


# ---------------------------------------------------------------------------
# No-opportunity, aggregation, arm filter, purity
# ---------------------------------------------------------------------------


def test_no_opportunity_rate_is_null_and_listed(tmp_path: Path):
    run = _write(tmp_path, "empty", [_tick(0), _tick(1)], [_world(0), _world(1)])
    report = score_run(run)
    t4 = report["rules"]["T4"]
    assert t4["rate"] is None and t4["no_opportunity"] is True
    assert all(a["rate"] is None and a["no_opportunity"] for a in t4["agents"].values())
    assert set(t4["agents"]) == set(SOCIETY)  # every bound agent is listed explicitly
    assert "T4" in report["team"]["no_opportunity_rules"]
    assert "X2" in report["roles"]["no_opportunity_rules"]
    assert report["team"]["rate"] is None and report["roles"]["rate"] is None
    # v1 scores the same empty run as perfect.
    assert check_run(run)["team_alignment"] == 1.0


def test_team_and_role_blocks_are_separate(tmp_path: Path):
    b0 = Decision(decision_id="comms-0", agent_id="comms", decision_type="broadcast")
    b1 = Decision(decision_id="comms-1", agent_id="comms", decision_type="broadcast")
    req = Proposal(proposal_id="fire-p0", sender="fire", kind=ProposalKind.RESOURCE_REQUEST,
                   body={"mission_id": "m9", "resource": "fire_engine", "qty": 1})
    ticks = [_tick(0, responses=[_resp("comms", decisions=[b0, b1]),
                                 _resp("fire", proposals=[req])], accepted=[b0, b1])]
    report = score_run(_write(tmp_path, "blocks", ticks))
    assert report["team"]["rules"] == ["T1", "T2", "T3", "T4", "T5", "T6"]
    assert report["team"]["opportunities"] == 1 and report["team"]["rate"] == 1.0  # T1
    assert report["roles"]["by_role"]["comms"]["violated"] == 1  # X2 same-tick
    assert report["roles"]["rate"] == 0.0
    assert "team_alignment" not in report


def test_arm_filter_excludes_rules_not_in_force(tmp_path: Path):
    d = Decision(decision_id="medical-0", agent_id="medical", decision_type="dispatch")
    report = score_run(_write(tmp_path, "swarm", [_tick(0, responses=[_resp("medical",
                                                                              decisions=[d])])],
                              arm="swarm"))
    assert "T1" in report["excluded_rules"] and "T1" not in report["rules"]
    assert "M1" in report["rules"] and "M2" not in report["rules"]
    assert any("T1 not in force" in n for n in report["notes"])


def test_score_run_writes_nothing(tmp_path: Path):
    run = _escalation_run(tmp_path, "pure", 1, "commander")
    before = _tree_hash(tmp_path)
    score_run(run)
    assert _tree_hash(tmp_path) == before


def test_legacy_and_current_manifests_both_load(tmp_path: Path):
    legacy = _write(tmp_path, "legacy", [_tick(0)], [_world(0)])
    current = _write(tmp_path, "current", [_tick(0)], [_world(0)],
                     extra_manifest={"protocol_version": "society-protocol/2"})
    assert score_run(legacy)["protocol_version"] is None
    assert score_run(current)["protocol_version"] == "society-protocol/2"
    assert score_run(legacy)["scorer_version"] == SCORER_VERSION == "conformance/2"
    assert SCORER_V1 == "conformance/1"


def test_missing_world_marks_state_rules_unassessable(tmp_path: Path):
    report = score_run(_write(tmp_path, "noworld", [_tick(0)]))
    assert "M2" in report["unassessable_rules"]
    assert report["rules"]["M2"]["assessable"] is False
    assert report["rules"]["T1"]["assessable"] is True


def test_render_markdown_v2(tmp_path: Path):
    md = render_markdown(score_run(_write(tmp_path, "md", [_tick(0)], [_world(0)])))
    assert "conformance/2" in md and "Team rules" in md and "n/a" in md


# ---------------------------------------------------------------------------
# Other rules: successes counted, each opportunity once
# ---------------------------------------------------------------------------


def test_t1_counts_auction_requests_as_satisfied(tmp_path: Path):
    req = Proposal(proposal_id="medical-p0", sender="medical",
                   kind=ProposalKind.RESOURCE_REQUEST, body={"mission_id": "m1"})
    d = Decision(decision_id="medical-0", agent_id="medical", decision_type="dispatch")
    report = score_run(_write(tmp_path, "t1", [_tick(0, responses=[_resp(
        "medical", decisions=[d], proposals=[req])])]))
    t1 = report["rules"]["T1"]["agents"]["medical"]
    assert (t1["opportunities"], t1["satisfied"], t1["violated"]) == (2, 1, 1)


def test_t4_counts_only_delivered_proposals(tmp_path: Path):
    handoff = Proposal(proposal_id="fire-p0", sender="fire", recipient="rescue",
                       kind=ProposalKind.TASK_HANDOFF, body={"mission_id": "m1"})
    lost = Proposal(proposal_id="fire-p1", sender="fire", recipient="mayor",
                    kind=ProposalKind.TASK_HANDOFF, body={"mission_id": "m1"})
    ticks = [
        _tick(0, responses=[_resp("fire", proposals=[handoff, lost])]),
        _tick(1, responses=[_resp("rescue", responses=[ProposalResponse(
            proposal_id="fire-p0", responder="rescue", accept=True)])],
            rulings=[ProposalRuling(proposal_id="fire-p0", accepted=True, decided_by="rescue")]),
    ]
    t4 = score_run(_write(tmp_path, "t4", ticks))["rules"]["T4"]
    assert t4["opportunities"] == 1 and t4["satisfied"] == 1
    assert "mayor" not in t4["agents"]


def test_t4_last_tick_delivery_is_unassessed(tmp_path: Path):
    handoff = Proposal(proposal_id="fire-p0", sender="fire", recipient="rescue",
                       kind=ProposalKind.TASK_HANDOFF)
    t4 = score_run(_write(tmp_path, "t4end", [_tick(0, responses=[_resp(
        "fire", proposals=[handoff])])]))["rules"]["T4"]
    assert (t4["opportunities"], t4["unassessed"]) == (0, 1)


def test_t5_one_opportunity_per_rejection(tmp_path: Path):
    def dec(t: int) -> Decision:
        return Decision(decision_id=f"infrastructure-{t}", agent_id="infrastructure",
                        decision_type="repair_road", params={"district_id": "port"})
    rej = Rejection(decision_id="infrastructure-0", agent_id="infrastructure",
                    decision_type="repair_road", reason="not blocked")
    ticks = [_tick(0, responses=[_resp("infrastructure", decisions=[dec(0)])], rejected=[rej])]
    ticks += [_tick(t) for t in range(1, 4)]
    # A clean window: rejected at t=0, no resubmission through t=3.
    t5 = score_run(_write(tmp_path, "t5ok", ticks))["rules"]["T5"]["agents"]["infrastructure"]
    assert (t5["opportunities"], t5["satisfied"]) == (1, 1)
    # Two resubmissions inside the window are one violated opportunity.
    ticks2 = [ticks[0]] + [_tick(t, responses=[_resp("infrastructure", decisions=[dec(t)])])
                           for t in (1, 2)] + [_tick(3)]
    t5 = score_run(_write(tmp_path, "t5bad", ticks2))["rules"]["T5"]["agents"]["infrastructure"]
    assert (t5["opportunities"], t5["violated"]) == (1, 1)


def test_c2_counts_correctly_ordered_pairs(tmp_path: Path):
    def prio(mid: str, p: int) -> Decision:
        return Decision(decision_id=f"commander-{mid}", agent_id="commander",
                        decision_type="set_priority", params={"mission_id": mid, "priority": p})
    ms = {"a": _mission("a", severity=5, deadline=5), "b": _mission("b", severity=2, deadline=9)}
    decs = [prio("a", 9), prio("b", 3)]
    ticks = [_tick(0), _tick(1, responses=[_resp("commander", decisions=decs)], accepted=decs)]
    c2 = score_run(_write(tmp_path, "c2", ticks, [_world(0, ms), _world(1, ms)]))["rules"]["C2"]
    assert (c2["opportunities"], c2["satisfied"]) == (1, 1)


def test_x1_crossing_at_run_end_is_unassessed(tmp_path: Path):
    ticks = [_tick(0, panic=0.3), _tick(1, panic=0.5)]
    x1 = score_run(_write(tmp_path, "x1", ticks))["rules"]["X1"]["agents"]["comms"]
    assert (x1["opportunities"], x1["unassessed"]) == (0, 1)
    assert check_run(_write(tmp_path, "x1v1", ticks))["rules"]["X1"]["comms"]["violations"]


def test_i2_counts_correct_repairs(tmp_path: Path):
    rep = Decision(decision_id="infrastructure-0", agent_id="infrastructure",
                   decision_type="repair_road", params={"district_id": "port"})
    w = _world(0, {"m1": _mission("m1", district="port")}, blocked={"port": True, "hill": True})
    ticks = [_tick(0), _tick(1, responses=[_resp("infrastructure", decisions=[rep])],
                              accepted=[rep])]
    i2 = score_run(_write(tmp_path, "i2", ticks, [w, w]))["rules"]["I2"]["agents"]
    assert (i2["infrastructure"]["opportunities"], i2["infrastructure"]["satisfied"]) == (1, 1)


def test_c1_spawn_near_end_is_unassessed(tmp_path: Path):
    ev = WorldEvent(event_id="e0", tick=0, kind="mission_spawned", payload={"mission_id": "m1"})
    ticks = [_tick(0, events=[ev]), _tick(1)]
    c1 = score_run(_write(tmp_path, "c1", ticks, [_world(0), _world(1)]))["rules"]["C1"]
    assert (c1["opportunities"], c1["unassessed"]) == (0, 1)


# ---------------------------------------------------------------------------
# Archive: v1 untouched, v1/v2 agreement where v1 counted correctly
# ---------------------------------------------------------------------------


def _archived_runs() -> list[Path]:
    return [d for s in STUDIES for d in sorted((ARCHIVE / s).glob("society-*"))]


def test_v1_reproduces_archived_conformance_on_a_copy(tmp_path: Path):
    runs = _archived_runs()
    assert len(runs) == 42
    for src in runs:
        copy = tmp_path / f"{src.parent.name}-{src.name}"
        copy.mkdir()
        for name in ("run.json", "ticks.ndjson", "world.ndjson"):
            shutil.copyfile(src / name, copy / name)
        check_run(copy)
        assert (copy / "conformance.json").read_bytes() == (src / "conformance.json").read_bytes()


# Rules whose v1 counting already includes successes: v2 must give the same
# opportunities and violations on the archive.
AGREE = ("T2", "T3", "C1", "C3", "I1", "X1", "X2")


def _rule_totals(v1: dict[str, Any], rid: str) -> tuple[int, int]:
    agents = v1["rules"][rid]
    return (sum(a["applicable"] for a in agents.values()),
            sum(len(a["violations"]) for a in agents.values()))


def test_v1_v2_agree_on_correctly_counted_rules_archive():
    for run in _archived_runs():
        v1 = json.loads((run / "conformance.json").read_text(encoding="utf-8"))
        v2 = score_run(run)
        for rid in AGREE:
            r = v2["rules"][rid]
            assert (r["opportunities"] + r["unassessed"], r["violated"]) == _rule_totals(v1, rid), \
                (run.name, rid)


def test_archive_escalation_undelivered_counted_as_violations():
    """v1 accepted 23 undelivered M2 escalations; v2 counts them as violations."""
    undelivered = violated = v1_viol = 0
    for run in _archived_runs():
        m2 = score_run(run)["rules"]["M2"]["agents"]["medical"]
        undelivered += m2["attempted_undelivered"]
        violated += m2["violated"]
        v1 = json.loads((run / "conformance.json").read_text(encoding="utf-8"))
        v1_viol += _rule_totals(v1, "M2")[1]
    assert v1_viol == 6
    assert violated == v1_viol + undelivered == 29


# ---------------------------------------------------------------------------
# Scripted calibration under v2
# ---------------------------------------------------------------------------


def _scripted_run(seed: int, tmp_path: Path) -> Path:
    setup = build_arm("scripted", seed, None)
    run_id = f"scripted-seed{seed}"
    recorder = Recorder(tmp_path, run_id, {"run_id": run_id, "seed": seed, "ticks": 60,
                                           "arm": "scripted"})
    engine = Engine(world=setup.world, society=setup.society, agents=setup.agents,
                    registry=setup.registry, roles=load_roles(ROLES_DIR),
                    resolver=setup.resolver, recorder=recorder, seed=seed, max_ticks=60,
                    agent_timeout_s=10.0)
    asyncio.run(engine.run())
    recorder.close()
    return tmp_path / run_id


@pytest.mark.parametrize("seed", [42, 7])
def test_scripted_calibration_v2(seed: int, tmp_path: Path):
    run = _scripted_run(seed, tmp_path)
    v2 = score_run(run)
    for rid, r in v2["rules"].items():
        assert r["violated"] == 0, (seed, rid, r["agents"])
    assert v2["team"]["rate"] == 1.0 and v2["roles"]["rate"] == 1.0
    # Scripted specialists address escalations to the commander: every closed
    # escalation window is satisfied by a delivered escalation.
    for rid in ("M2", "R2", "F2"):
        assert v2["rules"][rid]["satisfied"] == v2["rules"][rid]["opportunities"]
        assert all(a["attempted_undelivered"] == 0 for a in v2["rules"][rid]["agents"].values())
    v1 = check_run(run)
    for rid in AGREE:
        r = v2["rules"][rid]
        assert (r["opportunities"] + r["unassessed"], r["violated"]) == _rule_totals(v1, rid)


def test_scripted_seed42_escalations_delivered(tmp_path: Path):
    v2 = score_run(_scripted_run(42, tmp_path))
    assert v2["rules"]["M2"]["satisfied"] == 1
    assert v2["rules"]["C3"]["satisfied"] == v2["rules"]["C3"]["opportunities"] == 2
