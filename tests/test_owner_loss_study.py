"""Owner-loss study: gates on the six frozen seeds, the takeover policies, the
diagnostics, metric extraction on constructed runs, and the runner end to end."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aftershock.interventions import Silence
from aftershock.kernel.agents import Agent
from aftershock.kernel.protocol import AgentResponse, Decision, Observation
from aftershock.kernel.recorder import load_observations
from aftershock.studies import owner_loss as ol
from aftershock.studies import owner_loss_metrics as m
from aftershock.town.owned_work import owned_infra_actions

SEEDS = ol.SEEDS


# ---------------------------------------------------------------------------
# Gates G1-G5 on all six seeds (one gate-only study run, shared)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def gate_study(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    out = tmp_path_factory.mktemp("owner-loss-gates")
    code = ol.run_study(ol.StudyConfig(out=out, only="gates", log=lambda _s: None))
    gates = json.loads((out / "gates.json").read_text())
    return {"code": code, "gates": gates, "out": out}


def test_gate_run_passes_and_stops_after_gates(gate_study: dict[str, Any]) -> None:
    assert gate_study["code"] == 0
    assert not (gate_study["out"] / "results.json").exists()
    assert not (gate_study["out"] / "eligibility.json").exists()


@pytest.mark.parametrize("seed", SEEDS)
def test_g1_layer_neutrality(gate_study: dict[str, Any], seed: int) -> None:
    checks = gate_study["gates"]["G1"]["checks"]
    for cond in ("present", "silent"):
        check = checks[f"{cond}-seed{seed}"]
        assert check["passed"], check
        # Runs end when the society is over (timeline done, no open mission) or at 60.
        assert 0 < check["ticks"] == check["legacy_ticks"] <= 60


@pytest.mark.parametrize("seed", SEEDS)
def test_g2_g3_g4_per_seed(gate_study: dict[str, Any], seed: int) -> None:
    gates = gate_study["gates"]
    for arm in ol.ARM_ORDER:
        assert gates["G2"]["checks"][f"{arm}-present-seed{seed}"]["passed"]
        g3 = gates["G3"]["checks"][f"{arm}-seed{seed}"]
        assert g3["passed"] and g3["ticks.ndjson"] and g3["world.ndjson"]
        for cond in ol.CONDITIONS:
            assert gates["G4"]["checks"][f"{arm}-{cond}-seed{seed}"]["passed"]


def test_g5_every_run_valid(gate_study: dict[str, Any]) -> None:
    g5 = gate_study["gates"]["G5"]
    assert g5["passed"]
    assert len(g5["checks"]) == 12 + 12 + 60  # references + G1 runs + main runs


def test_owner_silent_reassigned_only_through_the_arm_channel(gate_study: dict[str, Any]) -> None:
    runs = gate_study["out"] / "runs"
    for seed in SEEDS:
        for arm in ("B", "C", "D", "E"):
            changes = m.ownership_changes(m.load(runs / f"{arm}-silent-seed{seed}"))
            assert changes, (arm, seed)
            assert {c["mechanism"] for c in changes} == {ol.ARM_CHANNEL[arm]}
            assert all(c["previous_owner"] == "infrastructure" for c in changes)
        assert not m.ownership_changes(m.load(runs / f"A-silent-seed{seed}"))


def test_observations_carry_no_liveness_arm_or_policy(tmp_path: Path) -> None:
    """Every observation of an owner-silent run, in each arm, is free of the
    intervention, the arm and the ownership policy; and the view of the same
    world state is the same in every arm."""
    texts = []
    for arm in ol.ARM_ORDER:
        spec = ol.RunSpec("runs", f"obs-{arm}", 37, 20, ol.arm_options(arm),
                          silences=ol.silence_owner(5), record_observations=True, arm=arm,
                          condition="silent", intervention_tick=5)
        run_dir = ol.execute(spec, tmp_path)
        records = load_observations(run_dir) or []
        assert records
        text = json.dumps([r["observation"] for r in records])
        texts.append(text)
        banned = ("silenc", "killed", "auto_timeout", "peer", "fixed", "playbook", "policy",
                  "commander_assign", "peer_claim", "system:timeout", "liveness", "alive",
                  "\"arm\"", "intervention", "@5")
        for word in banned:
            assert word not in text, (arm, word)
    # Ticks 0-4 precede any divergence: the same world, so the same observations.
    prefixes = [json.loads(t)[: 6 * 5] for t in texts]
    assert all(p == prefixes[0] for p in prefixes)


# ---------------------------------------------------------------------------
# Takeover timing and diagnostics as tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("arm", ["B", "C", "D", "E"])
def test_equal_first_opportunity_probe(tmp_path: Path, arm: str) -> None:
    """One blocked road, the owner's last report at tick 4, silent from 5:
    the change lands at tick 7 and the replacement's first repair at tick 8."""
    spec = ol.RunSpec("diagnostics", f"probe-{arm}", 42, 12, ol.arm_options(arm),
                      silences=ol.silence_owner(5), arm=arm, condition="silent",
                      intervention_tick=5)
    run_dir = ol.execute(spec, tmp_path, setup=ol.first_opportunity_setup(ol.arm_options(arm)))
    rf = m.load(run_dir)
    road = m.final_items(rf)["road:harbor#1"]
    assert road["history"][0]["tick"] == 3
    assert m.first_change_tick(rf) == 7
    assert m.first_new_owner_action_tick(rf) == 8
    # the owner's last status report was at tick 4
    assert rf.worlds[4]["state"]["ownership"]["items"]["road:harbor#1"]["last_status_tick"] == 4
    action = next(a for a in m.effective_actions(rf) if a["tick"] == 8)
    assert action["agent"] in ("fire", "rescue") and action["decision_type"] == "repair_road"


@pytest.mark.parametrize("arm", ["B", "D", "E"])
def test_dropping_claims_is_causal(tmp_path: Path, arm: str) -> None:
    def run(drop: tuple[str, ...], name: str) -> list[dict[str, Any]]:
        spec = ol.RunSpec("diagnostics", name, 37, 30, ol.arm_options(arm),
                          silences=ol.silence_owner(5), drop_decisions=drop, arm=arm,
                          condition="silent", intervention_tick=5)
        return m.ownership_changes(m.load(ol.execute(spec, tmp_path)))

    with_claims = run((), f"{arm}-with")
    without = run(("claim_work",), f"{arm}-without")
    assert with_claims
    if arm == "B":
        assert without == with_claims
    else:
        assert without == []


def test_cross_training_executable_on_recorded_observations(tmp_path: Path) -> None:
    spec = ol.RunSpec("diagnostics", "xt", 57, 30, ol.arm_options("A"),
                      record_observations=True, arm="A", condition="present")
    records = load_observations(ol.execute(spec, tmp_path)) or []
    result = ol.cross_training_check(records)
    assert result["passed"] and result["primary_acting_ticks"] > 0


def test_backup_emits_the_primarys_infrastructure_actions() -> None:
    setup = ol.probe_setup("fixed")
    view = setup.society.build_view(setup.world, "infrastructure", 1)
    obs = Observation(tick=1, agent_id="infrastructure", role="infrastructure", view=view)
    primary = owned_infra_actions("infrastructure", obs)
    assert primary[0] and primary[1]  # a request for m1 and a repair of harbor
    for backup in ("fire", "rescue"):
        mine = owned_infra_actions(backup, ol.as_backup(obs, backup))
        assert ol._strip_ids(*mine) == ol._strip_ids(*primary)
        assert all(p.sender == backup for p in mine[0])
    # Not owning anything: no infrastructure work at all.
    assert owned_infra_actions("fire", obs) == ([], [])


def test_commander_loss_blocks_only_commander_reassignment(tmp_path: Path) -> None:
    changes = {}
    for arm in ol.ARM_ORDER:
        spec = ol.RunSpec("diagnostics", f"cl-{arm}", 37, 30, ol.arm_options(arm),
                          silences=(Silence("infrastructure", 5), Silence("commander", 5)),
                          arm=arm, condition="silent", intervention_tick=5)
        changes[arm] = m.ownership_changes(m.load(ol.execute(spec, tmp_path)))
    assert changes["A"] == [] and changes["C"] == []
    for arm in ("B", "D", "E"):
        assert changes[arm]


@pytest.mark.parametrize("arm", ["A", "D"])
def test_returning_stale_owner(tmp_path: Path, arm: str) -> None:
    """infrastructure acts at tick 0 (repairs the harbor road, reports), is silent
    for ticks 1-14 and acts once at tick 15 on its tick-0 view. In D, fire took m1
    at tick 3: the stale request is refused for stale authority and changes
    nothing. In A it still owns m1: the same request is judged like any other and
    granted; the repair of the road unblocked meanwhile fails on stale belief."""
    policy = "fixed" if arm == "A" else "peer"
    setup = ol.probe_setup(policy)
    w = setup.world
    w.missions["m1"].required = {"repair_crew": 5}  # never finished by tick 15
    w.pools["repair_crew"].total = w.pools["repair_crew"].available = 1
    silence = Silence("infrastructure", 1, 15, stale_return=True)
    from aftershock.interventions import apply_silences

    setup.agents = apply_silences(setup.agents, [silence])
    spec = ol.RunSpec("diagnostics", f"stale-{arm}", 42, 17, ol.OwnershipOptions(policy),
                      silences=(silence,), arm=arm, condition="stale_return",
                      intervention_tick=1)
    run_dir = ol.execute(spec, tmp_path, setup=setup)
    summary = ol.stale_return_summary(run_dir, 15)
    rf = m.load(run_dir)
    assert summary["world_unchanged_by_stale_authority"]
    assert summary["attempted_decisions"] >= 2 and summary["attempted_proposals"] == 1
    assert summary["stale_belief_failures"] >= 1  # the road is no longer blocked
    if arm == "D":
        assert m.final_items(rf)["m1"]["owner"] == "fire"
        assert summary["stale_authority_rejections"] >= 2  # the request and the report
        assert summary["applied_actions"] == 0
        assert rf.worlds[14]["state"]["pools"] == rf.worlds[15]["state"]["pools"]
    else:
        assert summary["stale_authority_rejections"] == 0
        assert summary["applied_actions"] == 1  # its m1 request was granted


# ---------------------------------------------------------------------------
# Metric extraction on small constructed runs
# ---------------------------------------------------------------------------


def _item(item_id: str, kind: str, owner: str, history: list[dict[str, Any]],
          *, open_: bool = True, last: int = 0, created: int = 0,
          closed: int | None = None) -> dict[str, Any]:
    return {"id": item_id, "kind": kind, "owner": owner, "version": len(history),
            "qualified": ["infrastructure", "fire", "rescue"], "created_tick": created,
            "last_status_tick": last, "authority_from_tick": 0, "acknowledged": True,
            "open": open_, "closed_tick": closed, "history": history}


def _h(tick: int, item: str, version: int, prev: str | None, owner: str, mech: str) -> dict:
    return {"tick": tick, "item_id": item, "version": version, "previous_owner": prev,
            "owner": owner, "initiator": "system:default" if mech == "default" else owner,
            "mechanism": mech}


def _state(items: dict[str, Any], *, blocked: bool = True, pending: list | None = None,
           guard: bool = True, crew: int = 1, lives: int = 0) -> dict[str, Any]:
    return {
        "lives_saved": lives,
        "districts": {"harbor": {"id": "harbor", "name": "Harbor", "road_blocked": blocked}},
        "missions": {},
        "pools": {"repair_crew": {"kind": "repair_crew", "total": 2, "available": crew}},
        "pending": pending or [],
        "ownership": {"inflight_guard": guard, "items": items},
    }


def _tick(t: int, accepted: list[dict] | None = None, rejected: list[dict] | None = None,
          rulings: list[dict] | None = None, responses: list[dict] | None = None) -> dict:
    return {"tick": t, "accepted": accepted or [], "rejected": rejected or [],
            "rulings": rulings or [], "responses": responses or [], "events": []}


def _write_run(path: Path, ticks: list[dict], states: list[dict]) -> Path:
    path.mkdir(parents=True)
    (path / "run.json").write_text(json.dumps({"ticks_completed": len(ticks)}))
    (path / "ticks.ndjson").write_text("".join(json.dumps(t) + "\n" for t in ticks))
    (path / "world.ndjson").write_text(
        "".join(json.dumps({"tick": i, "state": s}) + "\n" for i, s in enumerate(states)))
    (path / "trace.ndjson").write_text("")
    return path


def _constructed(tmp_path: Path) -> m.RunFiles:
    hist0 = [_h(0, "road:harbor#1", 1, None, "infrastructure", "default")]
    hist1 = hist0 + [_h(3, "road:harbor#1", 2, "infrastructure", "fire", "peer_claim")]
    s0 = _state({"road:harbor#1": _item("road:harbor#1", "road_repair", "infrastructure",
                                        hist0, last=0)})
    s1 = _state({"road:harbor#1": _item("road:harbor#1", "road_repair", "infrastructure",
                                        hist0, last=0)})
    s2 = _state({"road:harbor#1": _item("road:harbor#1", "road_repair", "infrastructure",
                                        hist0, last=0)})
    s3 = _state({"road:harbor#1": _item("road:harbor#1", "road_repair", "fire", hist1,
                                        last=3)})
    pend = [{"due_tick": 7, "mission_id": "", "resource": "road_unblock", "qty": 1,
             "district_id": "harbor"}]
    s4 = _state({"road:harbor#1": _item("road:harbor#1", "road_repair", "fire", hist1,
                                        last=4)}, pending=pend, crew=0, lives=12)
    repair = {"decision_id": "fire-0", "agent_id": "fire", "decision_type": "repair_road",
              "params": {"district_id": "harbor"}}
    ticks = [
        _tick(0), _tick(1), _tick(2),
        _tick(3, rejected=[{"decision_id": "rescue-claim-0", "agent_id": "rescue",
                            "decision_type": "claim_work",
                            "reason": "stale ownership version for 'road:harbor#1': "
                                      "expected 1, current 2 (owner=fire)"}]),
        _tick(4, accepted=[repair], rejected=[
            {"decision_id": "infrastructure-0", "agent_id": "infrastructure",
             "decision_type": "repair_road",
             "reason": "not the owner of 'road:harbor#1' (owner=fire, version=2)"},
            {"decision_id": "medical-0", "agent_id": "medical",
             "decision_type": "repair_road",
             "reason": "not the owner of 'road:harbor#1' (owner=fire, version=2)"},
            {"decision_id": "fire-1", "agent_id": "fire", "decision_type": "repair_road",
             "reason": "a repair of the road in 'harbor' is already under way (due tick 7); "
                       "work in flight"},
        ], responses=[{"agent_id": "fire", "decisions": [repair, {
            "decision_id": "fire-status", "agent_id": "fire", "decision_type": "report_status",
            "params": {"item_ids": ["road:harbor#1"]}}], "proposals": []}]),
    ]
    return m.load(_write_run(tmp_path / "run", ticks, [s0, s1, s2, s3, s4]))


def test_metric_extraction_on_constructed_run(tmp_path: Path) -> None:
    rf = _constructed(tmp_path)
    assert m.lives_saved(rf) == 12
    assert [c["mechanism"] for c in m.ownership_changes(rf)] == ["peer_claim"]
    assert m.first_change_tick(rf) == 3
    assert m.first_new_owner_action_tick(rf) == 4
    # Stale at the start of tick 3 (age 3, unmet, crew available); tick 4 fresh.
    assert m.stale_item_ticks(rf, 3) == 1
    assert m.authority_rejections(rf) == {"stale_authority": 1, "never_owner": 1,
                                          "not_yet_effective": 0, "total": 2}
    assert m.rejected_duplicate_attempts(rf)["decisions"] == 1
    assert m.duplicated_effects(rf)["total"] == 0
    sent = m.actions_sent(rf)
    assert sent["decisions"] == 2 and sent["status_reports"] == 1
    assert m.resource_ticks_used(rf) == 1 + 1 + 1 + 1 + 2
    reasons = m.rejection_reasons(rf)
    assert reasons["repair_road: not the owner of '<id>' (owner=fire, version=N)"] == 2
    mm = m.mechanism_metrics(rf, 3, 1)
    assert mm["ticks_to_first_change"] == 2 and mm["ticks_to_first_new_owner_action"] == 3


def test_duplicated_effects_counts_second_repair_and_over_commit(tmp_path: Path) -> None:
    pend = [{"due_tick": 5, "mission_id": "", "resource": "road_unblock", "qty": 1,
             "district_id": "harbor"},
            {"due_tick": 6, "mission_id": "", "resource": "road_unblock", "qty": 1,
             "district_id": "harbor"},
            {"due_tick": 6, "mission_id": "m1", "resource": "repair_crew", "qty": 1,
             "district_id": ""}]
    state = _state({}, pending=pend, guard=False)
    state["missions"]["m1"] = {"status": "open", "required": {"repair_crew": 1},
                               "assigned": {"repair_crew": 1}}
    rf = m.load(_write_run(tmp_path / "dup", [_tick(0)], [state]))
    assert m.duplicated_effects(rf) == {"repairs": 1, "over_commit": 1, "total": 2}


def test_item_unmet_respects_recorded_guard() -> None:
    item = _item("road:harbor#1", "road_repair", "infrastructure", [])
    pend = [{"due_tick": 5, "mission_id": "", "resource": "road_unblock", "qty": 1,
             "district_id": "harbor"}]
    assert m.item_unmet(_state({}, pending=pend, guard=True), item) == {}
    assert m.item_unmet(_state({}, pending=pend, guard=False), item) == {"repair_crew": 1}
    assert m.item_unmet(_state({}, blocked=False), item) == {}


def test_run_validity_flags_unscheduled_failures(tmp_path: Path) -> None:
    run = _write_run(tmp_path / "v", [_tick(0)], [_state({})])
    trace = [
        {"id": "t0000-0000", "tick": 0, "type": "agent.response", "agent": "infrastructure",
         "status": "error", "error": "silenced@0"},
        {"id": "t0000-0001", "tick": 0, "type": "agent.response", "agent": "fire",
         "status": "error", "error": "timeout"},
    ]
    (run / "trace.ndjson").write_text("".join(json.dumps(e) + "\n" for e in trace))
    rf = m.load(run)
    problems = m.run_validity(run, rf, {"infrastructure"})
    assert [p for p in problems if "'fire'" in p] == ["agent 'fire' failed at tick 0: timeout"]
    # the shared validate-run verdict flags the same run, and only for the real failure
    assert [p for p in problems if "'fire'" not in p] == [
        "validate-run verdict is invalid: AGENT_FAILURE"]
    wrong_marker = m.run_validity(run, rf, {"infrastructure", "fire"})
    assert len([p for p in wrong_marker if "'fire'" in p]) == 1  # scheduled, wrong marker


def test_eligibility_from_constructed_runs(tmp_path: Path) -> None:
    rf = _constructed(tmp_path)
    stretch = ol.longest_helpable_stretch(rf, "infrastructure", 1)
    assert stretch["ticks"] == 3 and stretch["item_id"] == "road:harbor#1"
    e = ol.eligibility_for(42, 1, rf, rf, 3)
    assert not e["eligible"] and not e["criterion_a"] and not e["criterion_b"]
    assert "(a) NOT met" in e["reason"] and "(b) NOT met" in e["reason"]
    assert ol.eligibility_for(42, None, None, None, 3)["eligible"] is False
    assert ol.midwork_tick(rf) == 1


# ---------------------------------------------------------------------------
# The runner end to end
# ---------------------------------------------------------------------------


def test_runner_end_to_end_two_seeds(tmp_path: Path) -> None:
    out = tmp_path / "study"
    code = ol.run_study(ol.StudyConfig(out=out, seeds=(37, 57), ticks=20,
                                       log=lambda _s: None))
    assert code == 0
    for name in ("gates.json", "eligibility.json", "results.json", "diagnostics.json",
                 "REPORT.md"):
        assert (out / name).exists(), name
    results = json.loads((out / "results.json").read_text())
    assert len(results["runs"]) == 2 * 5 * 2
    for row in results["runs"]:
        assert row["valid"]
        for name in ("world.ndjson", "ticks.ndjson"):
            assert row["sha256"][name] == m.load(out / row["run_dir"]).manifest["files"][name]
    assert (out / "runs" / "D-silent-seed57" / "run.json").exists()
    assert (out / "reference" / "infra-silent-seed37").is_dir()
    manifest = json.loads((out / "runs" / "E-silent-seed37" / "run.json").read_text())
    assert manifest["playbook_sha256"] == ol.playbook_sha256()
    assert "REPORT" not in results  # report is a separate file
    assert "Validity gates" in (out / "REPORT.md").read_text()
    # Refuses to overwrite unless asked.
    with pytest.raises(FileExistsError):
        ol.run_study(ol.StudyConfig(out=out, seeds=(37,), ticks=10, log=lambda _s: None))
    assert ol.run_study(ol.StudyConfig(out=out, seeds=(37,), ticks=10, only="gates",
                                       overwrite=True, log=lambda _s: None)) == 0
    assert not (out / "results.json").exists()


def test_runner_is_deterministic(tmp_path: Path) -> None:
    hashes = []
    for name in ("a", "b"):
        out = tmp_path / name
        ol.run_study(ol.StudyConfig(out=out, seeds=(23,), ticks=15, only="main",
                                    log=lambda _s: None))
        results = json.loads((out / "results.json").read_text())
        hashes.append([r["sha256"] for r in results["runs"]])
    assert hashes[0] == hashes[1]


class _FalseClaim(Agent):
    """A broken takeover policy: claims an infrastructure item from a live owner."""

    def __init__(self, base: Agent) -> None:
        super().__init__(base.agent_id, base.role)
        self._base = base

    async def act(self, observation: Observation) -> AgentResponse:
        resp = await self._base.act(observation)
        claims = tuple(
            Decision(decision_id=f"{self.agent_id}-claim-x{i}", agent_id=self.agent_id,
                     decision_type="claim_work",
                     params={"item_id": w["id"], "expected_version": w["version"]})
            for i, w in enumerate(observation.view.get("work_items", []))
            if w["owner"] == "infrastructure" and w["status_age"] >= 1
        )
        return resp.model_copy(update={"decisions": resp.decisions + claims})


def test_runner_stops_before_treatment_when_a_gate_fails(tmp_path: Path) -> None:
    def break_fire(spec: ol.RunSpec, agents: dict[str, Agent]) -> dict[str, Agent]:
        if spec.arm == "D":
            agents = dict(agents)
            agents["fire"] = _FalseClaim(agents["fire"])
        return agents

    out = tmp_path / "broken"
    logs: list[str] = []
    code = ol.run_study(ol.StudyConfig(out=out, seeds=(37,), ticks=20, wrapper=break_fire,
                                       log=logs.append))
    assert code == 1
    gates = json.loads((out / "gates.json").read_text())
    assert not gates["G2"]["passed"]
    assert not gates["G2"]["checks"]["D-present-seed37"]["passed"]
    assert gates["G1"]["passed"]
    for name in ("eligibility.json", "results.json", "diagnostics.json", "REPORT.md"):
        assert not (out / name).exists(), name
    assert any("VALIDITY GATE FAILURE" in line for line in logs)


def test_cli_registers_study_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aftershock.cli import main

    out = tmp_path / "cli"
    argv = ["aftershock", "study", "owner-loss", "--out", str(out), "--seeds", "37",
            "--ticks", "10", "--only", "gates"]
    monkeypatch.setattr("sys.argv", argv)
    with pytest.raises(SystemExit) as first:
        main()
    assert first.value.code in (0, None)
    assert (out / "gates.json").exists()
    with pytest.raises(SystemExit) as second:
        main()
    assert second.value.code == 2


# --- gates do not pass on absent evidence ---------------------------------------------------


def test_layer_neutrality_gate_does_not_pass_on_two_empty_world_files(tmp_path: Path) -> None:
    from aftershock.studies.owner_loss import gate_g1

    for name in ("layer", "legacy"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "world.ndjson").write_text("")
    result = gate_g1(tmp_path / "layer", tmp_path / "legacy")
    assert result == {"passed": False, "ticks": 0, "legacy_ticks": 0,
                      "first_differing_tick": None}


def test_a_gate_with_no_checks_has_not_passed() -> None:
    from aftershock.studies.owner_loss import check_gates

    gates = check_gates((), {}, {}, {})
    assert {name: gate["passed"] for name, gate in gates.items()} == {
        "G1": False, "G2": False, "G3": False, "G4": False, "G5": False}
    assert all(gate["checks"] == {} for gate in gates.values())
    assert all(gate["note"] == "no check was made" for gate in gates.values())


def test_g3_does_not_pass_on_a_prefix_of_no_ticks(tmp_path: Path) -> None:
    """An intervention at tick 0 leaves nothing before it to compare."""
    from aftershock.studies.owner_loss import gate_g3

    for name in ("present", "silent"):
        (tmp_path / name).mkdir()
        for file in ("ticks.ndjson", "world.ndjson"):
            (tmp_path / name / file).write_text('{"tick": 0}\n{"tick": 1}\n')
    assert gate_g3(tmp_path / "present", tmp_path / "silent", 0)["passed"] is False
    assert gate_g3(tmp_path / "present", tmp_path / "silent", 2)["passed"] is True
    assert gate_g3(tmp_path / "present", tmp_path / "silent", 3)["passed"] is False  # too short
