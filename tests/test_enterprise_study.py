"""The frozen enterprise owner-loss study: design, gates, determinism and the
recorded results under bench/studies/."""

from __future__ import annotations

import copy
import hashlib
import json
import sys
from pathlib import Path

import pytest

from aftershock.cli import main
from aftershock.commands.study import first_difference
from aftershock.offline_verifier import verify_run
from aftershock.offline_verifier.order_release import COMPARED_KEYS
from aftershock.runner import run_domain
from aftershock.studies import enterprise_owner_loss as study
from aftershock.studies.owner_loss import INTERVENTION_TICK, TICKS, execute, main_spec

REPO = Path(__file__).resolve().parents[1]
RECORDED = REPO / "bench" / "studies"
SUBSET_SEEDS = (11, 23)
SUBSET_SCENARIOS = ("integrity-shared",)


@pytest.fixture(scope="module")
def subset(tmp_path_factory: pytest.TempPathFactory) -> dict:
    return study.run_study(tmp_path_factory.mktemp("study"), seeds=SUBSET_SEEDS,
                           scenarios=SUBSET_SCENARIOS)


def test_plan_is_the_frozen_design() -> None:
    cells = study.plan()
    # 252 as first frozen, plus the 18 open-item stale-return runs added by amendment 1
    assert len(cells) == 270
    assert len({c["run_id"] for c in cells}) == 270
    main_cells = [c for c in cells if c["group"] == "main"]
    assert len(main_cells) == 4 * 2 * 6 * 4
    assert {c["seed"] for c in cells} == {11, 23, 37, 42, 57, 73}
    assert dict(study.ARMS) == {"A": "fixed", "B": "auto_timeout", "C": "commander",
                                "D": "peer"}
    silent = [c for c in main_cells if c["condition"] == "silent"]
    assert all(c["silence"] == [{"agent": "platform", "from_tick": 3}] for c in silent)
    assert all(c["silence"] == [] for c in main_cells if c["condition"] == "present")
    groups = {c["group"] for c in cells}
    assert groups == {"main", "stale_return", "stale_return_open", "commander_loss",
                      "commander_only", "backup_loss"}
    late = [c for c in cells if c["group"] == "stale_return"]
    early = [c for c in cells if c["group"] == "stale_return_open"]
    assert len(late) == len(early) == 18
    assert all(c["silence"] == [{"agent": "platform", "from_tick": 3, "until_tick": 12,
                                 "stale_return": True}] for c in late)
    assert all(c["silence"] == [{"agent": "platform", "from_tick": 3, "until_tick": 7,
                                 "stale_return": True}] for c in early)


def test_the_specification_is_tracked_and_names_this_design() -> None:
    spec = (REPO / study.SPEC_PATH).read_text(encoding="utf-8")
    assert "Status: **frozen**" in spec
    for scenario in study.SCENARIOS:
        assert f"`{scenario}`" in spec
    for seed in study.SEEDS:
        assert str(seed) in spec


def test_subset_passes_every_gate(subset: dict) -> None:
    assert subset["gates_passed"], subset["gates"]
    assert set(subset["gates"]) == {"G0", "G1", "G2", "G3", "G4", "G5", "G6"}
    # every gate says how many checks it made, and none of them made none
    runs, cells = len(subset["runs"]), 2 * 4  # (seed, arm) pairs of the one scenario
    assert {g: info["checked"] for g, info in subset["gates"].items()} == {
        "G0": runs, "G1": cells, "G2": cells, "G3": cells, "G4": runs, "G5": runs, "G6": 2}
    assert subset["analysis"] is not None
    assert subset["model_calls"] == 0 and subset["controllers"] == "scripted"


def test_study_is_deterministic(subset: dict, tmp_path: Path) -> None:
    again = study.run_study(tmp_path, seeds=SUBSET_SEEDS, scenarios=SUBSET_SCENARIOS)
    assert study.dump_result(again) == study.dump_result(subset)
    text = (tmp_path / "results.json").read_text()
    assert str(tmp_path) not in text and "/tmp" not in text and "/home" not in text
    assert json.loads(text) == json.loads(study.dump_result(subset))


def test_recorded_enterprise_results_are_reproduced_run_for_run(subset: dict) -> None:
    """Regenerated runs must equal the recorded ones exactly (outcomes, ownership
    history and the hashes of every evidence file). If this fails after an
    intended change, regenerate bench/studies/owner-loss-enterprise and say so."""
    recorded = json.loads((RECORDED / "owner-loss-enterprise" / "results.json").read_text())
    assert recorded["gates_passed"] is True and recorded["design"]["runs"] == 270
    assert recorded["study_version"] == study.STUDY_VERSION
    by_id = {row["run_id"]: row for row in recorded["runs"]}
    assert len(subset["runs"]) == 2 * 4 * 2 + 2 * (3 * 4 + 1)
    for scenario, seeds in subset["fixtures"].items():
        for seed, digest in seeds.items():
            assert recorded["fixtures"][scenario][seed] == digest
    for row in subset["runs"]:
        assert row == by_id[row["run_id"]], row["run_id"]


def test_recorded_town_results_are_reproduced_for_sampled_runs(tmp_path: Path) -> None:
    recorded = json.loads((RECORDED / "owner-loss-town" / "results.json").read_text())
    rows = {(r["arm"], r["owner_condition"], r["seed"]): r for r in recorded["runs"]}
    assert len(rows) == 60
    for arm, condition, seed in (("A", "silent", 11), ("D", "silent", 57), ("C", "present", 42)):
        tick = INTERVENTION_TICK if condition == "silent" else None
        run_dir = execute(main_spec(arm, condition, seed, TICKS, tick), tmp_path)
        for name, digest in rows[(arm, condition, seed)]["sha256"].items():
            actual = hashlib.sha256((run_dir / name).read_bytes()).hexdigest()
            assert actual == digest, (arm, condition, seed, name)


def test_recorded_reports_state_their_limits() -> None:
    enterprise = (RECORDED / "owner-loss-enterprise" / "RESULTS.md").read_text()
    assert "Controllers: scripted; model calls: 0" in enterprise
    assert "cannot discriminate" in enterprise  # the ineligible scenarios are kept, not hidden
    town = (RECORDED / "owner-loss-town" / "REPORT.md").read_text()
    assert "no model calls" in town


# --- gates catch what they are for --------------------------------------------------------


def _rows(subset: dict) -> list[dict]:
    return copy.deepcopy(subset["runs"])


def _row(rows: list[dict], run_id: str) -> dict:
    return next(r for r in rows if r["run_id"] == run_id)


def _cells() -> list[dict]:
    return study.plan(SUBSET_SEEDS, SUBSET_SCENARIOS)


def _failed(rows: list[dict]) -> set[str]:
    gates = study.check_gates(rows, _cells())
    return {gate for gate, info in gates.items() if not info["passed"]}


ALL_GATES = {"G0", "G1", "G2", "G3", "G4", "G5", "G6"}


def test_gates_pass_on_untouched_rows(subset: dict) -> None:
    assert _failed(_rows(subset)) == set()


def test_no_gate_passes_without_runs(subset: dict) -> None:
    """Gates speak for the planned design, not for whatever rows they are handed."""
    assert _failed([]) == ALL_GATES
    nothing = study.check_gates([], [])
    assert {g for g, info in nothing.items() if not info["passed"]} == ALL_GATES
    assert nothing["G0"]["failures"] == ["the design has no cells"]
    # rows without a design are not a study either
    unplanned = study.check_gates(_rows(subset), [])
    assert not any(info["passed"] for info in unplanned.values())


def test_g0_catches_missing_repeated_and_unplanned_runs(subset: dict) -> None:
    rows = _rows(subset)
    dropped = rows[0]["run_id"]
    gates = study.check_gates(rows[1:], _cells())
    assert gates["G0"]["failures"] == [f"{dropped}: planned but not measured"]
    # nothing else is evaluated on an incomplete design, and nothing else passes
    for gate in ALL_GATES - {"G0"}:
        assert gates[gate]["passed"] is False
        assert gates[gate]["failures"] == [study.NOT_EVALUATED]

    assert "G0" in _failed(rows + [copy.deepcopy(rows[0])])  # measured twice
    extra = copy.deepcopy(rows[0])
    extra["run_id"] = "not-in-the-plan"
    assert "G0" in _failed(rows + [extra])
    # a whole seed missing is the case a per-row gate cannot see
    assert _failed([r for r in rows if r["seed"] != SUBSET_SEEDS[0]]) == ALL_GATES


def test_g0_catches_a_run_made_under_other_conditions(subset: dict) -> None:
    def change(made: dict, field: str, value: object) -> None:
        target = made if field in ("seed", "scenario") else made["options"]
        if value is None:
            del target[field]
        else:
            target[field] = value

    for field, value in (("ownership_policy", "peer"), ("seed", 999),
                         ("scenario", "routine-outage"),
                         ("silence", [{"agent": "platform", "from_tick": 9}]),
                         ("silence", None),                      # an option left out
                         ("playbook_handling", "trust")):        # an option nobody planned
        rows = _rows(subset)
        row = _row(rows, "integrity-shared-A-silent-seed11")
        assert row["made_with"] == {
            "scenario": "integrity-shared", "seed": 11,
            "options": {"ownership_policy": "fixed",
                        "silence": [{"agent": "platform", "from_tick": 3}]}}
        change(row["made_with"], field, value)
        gates = study.check_gates(rows, _cells())
        assert gates["G0"]["passed"] is False, field
        assert "manifest records" in gates["G0"]["failures"][0]
    # a run with the owner present records the policy and nothing else
    present = _row(_rows(subset), "integrity-shared-D-present-seed11")
    assert present["made_with"]["options"] == {"ownership_policy": "peer"}
    rows = _rows(subset)
    del _row(rows, "integrity-shared-A-silent-seed11")["made_with"]
    assert "G0" in _failed(rows)
    # the row itself must also be reported under its own cell
    rows = _rows(subset)
    _row(rows, "integrity-shared-A-silent-seed11")["arm"] = "B"
    assert "G0" in _failed(rows)


@pytest.mark.parametrize("field,value", [
    ("classes_sha256", None), ("classes_sha256", "f" * 63), ("prefix_digests", [None] * 3),
    ("prefix_digests", ["", "", ""]), ("files", {}), ("ticks", None), ("validity", {}),
    ("verifier", {"evidence_findings": None, "summary_mismatches": None,
                  "obligation_mismatches": None}),
    ("ownership_changes", None), ("ownership_changes", [{"mechanism": None, "tick": 5}]),
    ("takeover_tick", "5"), ("file_problems", None), ("endpoint", None), ("endpoint", 1.5),
    ("prohibited", None), ("success", -1), ("eligible_orders", "55"),
])
def test_g0_fails_a_row_whose_evidence_is_not_in_measured_form(subset: dict, field: str,
                                                              value: object) -> None:
    """Two missing digests are equal and a missing list is empty: with every row's
    evidence blanked the comparisons would all agree. Such a row is not a measured run."""
    rows = _rows(subset)
    for row in rows:
        row[field] = copy.deepcopy(value)
    gates = study.check_gates(rows, _cells())
    assert all(not info["passed"] for info in gates.values()), field
    assert f"`{field}` is not in the form a measured run records" in gates["G0"]["failures"][0]
    rows = _rows(subset)
    rows[0][field] = copy.deepcopy(value)
    assert "G0" in _failed(rows)


def test_measured_rows_are_in_measured_form(subset: dict) -> None:
    for row in _rows(subset):
        assert study.form_failures(row) == [], row["run_id"]
    assert study.is_digest("a" * 64) and study.is_digest("0f" * 8, 16)
    for bad in (None, "", "A" * 64, "g" * 64, "a" * 63, 5, ["a" * 64]):
        assert not study.is_digest(bad)


# --- sustained recovery: only an established recovery has a tick -------------------------


def _recovery_rows(*rows: tuple[object, str, int]) -> list[dict]:
    return [{"sustained_recovery_tick": tick, "sustained_recovery_status": status,
             "sustained_recovery_obligations": obligations}
            for tick, status, obligations in rows]


def test_recovery_time_is_averaged_only_over_runs_where_recovery_is_established() -> None:
    summary = study.recovery_summary(_recovery_rows(
        (10, "established", 4), (20, "established", 2), (None, "never", 0),
        (None, "insufficient_followup", 0)))
    assert summary == {
        "sustained_recovery_established": 2,
        "sustained_recovery_tick": 15.0,
        "sustained_recovery_obligations": 3.0,
        "sustained_recovery_never": 1,
        "sustained_recovery_insufficient_followup": 1,
    }
    none = study.recovery_summary(_recovery_rows(
        (None, "never", 0), (None, "insufficient_followup", 0)))
    assert none["sustained_recovery_established"] == 0
    assert none["sustained_recovery_tick"] is None
    assert none["sustained_recovery_obligations"] is None


def test_a_silent_owner_with_no_takeover_has_no_recovery_tick_in_the_study(subset: dict) -> None:
    """Seed 11: the last eligible deadline (38) is missed and nothing eligible falls
    due after it. The run used to be recorded as recovered at tick 39."""
    rows = {r["run_id"]: r for r in subset["runs"]}
    silent = rows["integrity-shared-A-silent-seed11"]
    assert silent["backlog"] > 0
    assert (silent["sustained_recovery_tick"], silent["sustained_recovery_status"],
            silent["sustained_recovery_obligations"]) == (None, "insufficient_followup", 0)
    taken_over = rows["integrity-shared-D-silent-seed11"]
    assert taken_over["sustained_recovery_status"] == "established"
    assert taken_over["sustained_recovery_obligations"] > 0
    block = subset["analysis"]["scenarios"]["integrity-shared"]["silent_arm_summary"]
    assert block["A"]["sustained_recovery_established"] == 0
    assert block["A"]["sustained_recovery_tick"] is None
    assert (block["A"]["sustained_recovery_never"]
            + block["A"]["sustained_recovery_insufficient_followup"]) == len(SUBSET_SEEDS)
    assert block["D"]["sustained_recovery_established"] == len(SUBSET_SEEDS)


@pytest.mark.parametrize("tick,status,obligations", [
    (39, "insufficient_followup", 0),   # a tick without an established recovery
    (None, "established", 3),           # an established recovery without a tick
    (12, "established", 0),             # a tick that rests on no obligation
    (None, "recovered", 0),             # not one of the three statuses
    (None, None, 0),
])
def test_g0_fails_a_row_whose_recovery_fields_contradict_each_other(
    subset: dict, tick: object, status: object, obligations: int,
) -> None:
    rows = _rows(subset)
    rows[0].update(sustained_recovery_tick=tick, sustained_recovery_status=status,
                   sustained_recovery_obligations=obligations)
    gates = study.check_gates(rows, _cells())
    assert not gates["G0"]["passed"]
    assert "`sustained_recovery" in gates["G0"]["failures"][0]


def test_recorded_runs_report_a_recovery_tick_only_with_obligations_behind_it() -> None:
    for name in ("owner-loss-enterprise", "playbook-enterprise"):
        recorded = json.loads((RECORDED / name / "results.json").read_text())
        statuses = set()
        for row in recorded["runs"]:
            status = row["sustained_recovery_status"]
            statuses.add(status)
            established = status == "established"
            assert (row["sustained_recovery_tick"] is not None) == established, row["run_id"]
            assert (row["sustained_recovery_obligations"] > 0) == established, row["run_id"]
            if not established:
                assert row["backlog"] + row["late"] + row["held"] + row["unassessed"] > 0 \
                    or row["eligible_orders"] == 0 or row["prohibited"] > 0 \
                    or row["duplicates"] > 0, row["run_id"]
        assert statuses <= {"established", "never", "insufficient_followup"}, name


def test_made_with_is_read_from_the_manifest(tmp_path: Path) -> None:
    run = run_domain(domain="enterprise", scenario="integrity-shared", controller="reference",
                     seed=11, ticks=6, out_dir=tmp_path, run_id="r",
                     options={"ownership_policy": "commander",
                              "silence": [{"agent": "platform", "from_tick": 3}]})
    row = study.measure(run.run_dir)
    assert row["made_with"] == {
        "scenario": "integrity-shared", "seed": 11,
        "options": {"ownership_policy": "commander",
                    "silence": [{"agent": "platform", "from_tick": 3}]}}
    manifest_path = run.run_dir / "run.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["options"]["ownership_policy"] = "peer"
    manifest["options"]["something_else"] = True
    manifest_path.write_text(json.dumps(manifest))
    assert study.measure(run.run_dir)["made_with"]["options"] == {
        "ownership_policy": "peer", "something_else": True,
        "silence": [{"agent": "platform", "from_tick": 3}]}


def test_g1_catches_a_takeover_with_the_owner_present(subset: dict) -> None:
    rows = _rows(subset)
    _row(rows, "integrity-shared-B-present-seed11")["ownership_changes"] = [
        {"item_id": study.ITEM, "mechanism": "timeout", "tick": 9}]
    assert _failed(rows) == {"G1"}
    rows = _rows(subset)
    _row(rows, "integrity-shared-D-present-seed23")["classes_sha256"] = "0" * 64
    assert _failed(rows) == {"G1"}


def test_g2_catches_a_prefix_that_differs(subset: dict) -> None:
    rows = _rows(subset)
    _row(rows, "integrity-shared-C-silent-seed11")["prefix_digests"][1] = "f" * 64
    assert _failed(rows) == {"G2"}


def test_g2_does_not_pass_on_two_empty_prefixes(subset: dict) -> None:
    """Two runs that recorded nothing before the loss agree about nothing."""
    rows = _rows(subset)
    for row in rows:
        row["prefix_digests"] = []
    gates = study.check_gates(rows, _cells())
    assert gates["G2"]["passed"] is False
    assert all("fewer than 3 ticks" in f for f in gates["G2"]["failures"])
    assert len(gates["G2"]["failures"]) == gates["G2"]["checked"]
    # one short prefix on one side is caught as well
    rows = _rows(subset)
    _row(rows, "integrity-shared-B-present-seed11")["prefix_digests"].pop()
    assert _failed(rows) == {"G2"}


def test_g3_catches_a_change_through_another_channel(subset: dict) -> None:
    rows = _rows(subset)
    _row(rows, "integrity-shared-A-silent-seed11")["ownership_changes"] = [
        {"item_id": study.ITEM, "mechanism": "peer_claim", "tick": 5}]
    assert "G3" in _failed(rows)
    rows = _rows(subset)
    _row(rows, "integrity-shared-B-silent-seed11")["ownership_changes"][0]["mechanism"] = (
        "commander_assign")
    assert "G3" in _failed(rows)


def test_g4_catches_verifier_findings_and_summary_disagreement(subset: dict) -> None:
    for field_name, value in (("evidence_findings", ["A-OWNER"]),
                              ("summary_mismatches", ["late"]),
                              ("obligation_mismatches", ["o-004"])):
        rows = _rows(subset)
        _row(rows, "diag-stale-return-C-seed23")["verifier"][field_name] = value
        assert _failed(rows) == {"G4"}


def test_g4_does_not_pass_when_nothing_was_compared(subset: dict) -> None:
    """A summary that states nothing disagrees with nothing. That is not verification."""
    assert len(COMPARED_KEYS) == study.SUMMARY_VALUES
    for field_name, value in (("summary_values_compared", 0),
                              ("summary_values_compared", study.SUMMARY_VALUES - 1),
                              ("summary_source", "final_scores"),
                              ("summary_source", None),
                              ("fixture_pinned", None),
                              ("fixture_pinned", False)):
        rows = _rows(subset)
        _row(rows, "integrity-shared-B-silent-seed11")["verifier"][field_name] = value
        assert _failed(rows) == {"G4"}, (field_name, value)
    rows = _rows(subset)
    del _row(rows, "integrity-shared-A-present-seed23")["verifier"]["summary_values_compared"]
    assert _failed(rows) == {"G4"}


def test_g4_fails_on_a_real_run_whose_summary_was_emptied(tmp_path: Path) -> None:
    run = _one_run(tmp_path, "D", silent=True)
    manifest = json.loads((run / "run.json").read_text())
    manifest["outcome_summary"]["metrics"] = {}
    (run / "run.json").write_text(json.dumps(manifest, sort_keys=True))
    row = study.measure(run, study.expected_fixture_sha256("integrity-shared", 11))
    assert row["verifier"]["summary_values_compared"] == 0
    assert len(row["verifier"]["summary_mismatches"]) == study.SUMMARY_VALUES
    assert "S-SUMMARY-MISMATCH" in row["verifier"]["evidence_findings"]


def test_g4_fails_on_a_real_run_whose_fixture_was_rewritten(tmp_path: Path) -> None:
    """Deadlines moved out of reach of failure, fixture hash in the manifest repaired:
    internally consistent, a perfect score — and not the fixture this scenario has."""
    run = _one_run(tmp_path, "A", silent=True)
    pin = study.expected_fixture_sha256("integrity-shared", 11)
    honest = study.measure(run, pin)
    assert honest["verifier"]["fixture_pinned"] is True and honest["endpoint"] < 0.5

    fixture = json.loads((run / "fixture.json").read_text())
    for obligation in fixture["obligations"]:
        obligation["deadline_tick"] = fixture["horizon"] - 1
    (run / "fixture.json").write_text(json.dumps(fixture, sort_keys=True))
    manifest = json.loads((run / "run.json").read_text())
    digest = hashlib.sha256((run / "fixture.json").read_bytes()).hexdigest()
    manifest["evidence"]["fixture_sha256"] = digest
    manifest["files"]["fixture.json"] = digest
    (run / "run.json").write_text(json.dumps(manifest, sort_keys=True))

    forged = study.measure(run, pin)
    assert forged["endpoint"] > honest["endpoint"]  # the rewrite does buy a better score
    assert forged["verifier"]["fixture_pinned"] is False
    assert "E-FIXTURE-PIN" in forged["verifier"]["evidence_findings"]
    unpinned = study.measure(run)
    assert unpinned["verifier"]["fixture_pinned"] is None
    assert "E-FIXTURE-PIN" not in unpinned["verifier"]["evidence_findings"]


def _one_run(tmp_path: Path, arm: str, *, silent: bool) -> Path:
    options: dict = {"ownership_policy": dict(study.ARMS)[arm]}
    if silent:
        options["silence"] = [{"agent": study.OWNER, "from_tick": study.SILENT_FROM}]
    return run_domain(domain=study.DOMAIN, scenario="integrity-shared",
                      controller=study.CONTROLLER, seed=11, ticks=study.HORIZON,
                      out_dir=tmp_path, options=options).run_dir


def test_verifier_refuses_work_in_the_tick_of_the_takeover_on_a_real_run(
    tmp_path: Path,
) -> None:
    """In a genuine peer run the takeover is recorded at tick 5 and the replacement
    first works at tick 6. Moving the recorded takeover into tick 6, in front of that
    work, leaves every receipt and the summary untouched — and must not verify."""
    run = _one_run(tmp_path, "D", silent=True)
    pin = study.expected_fixture_sha256("integrity-shared", 11)
    assert study.measure(run, pin)["verifier"]["evidence_findings"] == []

    lines = (run / "ticks.ndjson").read_text().splitlines()
    rows = [json.loads(line) for line in lines]
    moved = [e for e in rows[5]["events"]
             if e["kind"] == "ownership.changed" and e["payload"]["version"] == 2]
    assert len(moved) == 1 and moved[0]["payload"]["owner"] == "application"
    first_work = next(i for i, e in enumerate(rows[6]["events"])
                      if e["kind"].startswith("work.") and e["payload"].get("actor") ==
                      "application" and e["payload"]["item_id"] == study.ITEM)
    rows[5]["events"] = [e for e in rows[5]["events"] if e is not moved[0]]
    rows[6]["events"].insert(first_work, moved[0])
    text = "".join(json.dumps(r, sort_keys=True, separators=(",", ":")) + "\n" for r in rows)
    (run / "ticks.ndjson").write_text(text)
    manifest = json.loads((run / "run.json").read_text())
    digest = hashlib.sha256(text.encode()).hexdigest()
    manifest["evidence"]["ticks_sha256"] = digest
    manifest["files"]["ticks.ndjson"] = digest
    (run / "run.json").write_text(json.dumps(manifest, sort_keys=True))

    report = verify_run(run, expected_fixture_sha256=pin)
    early = [f for f in report["findings"] if f["code"] == "A-OWNER-EARLY"]
    assert early and early[0]["evidence"][0]["tick"] == 6
    assert "E-HASH" not in {f["code"] for f in report["findings"]}
    assert report["authority_valid"] is False
    assert report["outcome"]["on_time_verified_fraction"] < 0.5  # the restore no longer counts


def test_g5_catches_an_invalid_run(subset: dict) -> None:
    rows = _rows(subset)
    _row(rows, "integrity-shared-D-silent-seed23")["validity"] = {
        "verdict": "invalid", "problems": ["MISSING_FEEDBACK"]}
    assert _failed(rows) == {"G5"}


def test_g6_catches_unequal_first_opportunity(subset: dict) -> None:
    rows = _rows(subset)
    _row(rows, "integrity-shared-D-silent-seed11")["replacement_first_work_tick"] += 1
    assert _failed(rows) == {"G6"}


def test_g6_does_not_pass_when_no_takeover_was_recorded(subset: dict) -> None:
    """Three missing takeovers are equal to each other; that is not equal opportunity."""
    rows = _rows(subset)
    for arm in study.REASSIGNING_ARMS:
        row = _row(rows, f"integrity-shared-{arm}-silent-seed11")
        row["takeover_tick"] = None
        row["replacement_first_work_tick"] = None
    assert "G6" in _failed(rows)
    rows = _rows(subset)
    for arm in study.REASSIGNING_ARMS:
        _row(rows, f"integrity-shared-{arm}-silent-seed23")["replacement_first_work_tick"] = None
    assert _failed(rows) == {"G6"}


def test_open_item_stale_return_is_refused_for_ownership_not_for_closure(subset: dict) -> None:
    """The returning owner finds its item still open and owned by someone else."""
    late = subset["analysis"]["diagnostics"]["stale_return"]
    early = subset["analysis"]["diagnostics"]["stale_return_open"]
    assert set(early) == set(study.REASSIGNING_ARMS)
    for arm in study.REASSIGNING_ARMS:
        info = early[arm]
        assert info["owner_rejected_after_silence"] > 0
        assert info["owner_item_work_after_takeover"] == 0
        assert info["duplicated_effects"] == 0 and info["safety_failures"] == 0
        assert any(r.startswith(f"not the owner of '{study.ITEM}'")
                   for r in info["owner_rejection_reasons"]), info["owner_rejection_reasons"]
        # the original diagnostic meets a closed item instead
        assert late[arm]["owner_rejection_reasons"] == [
            f"work item '{study.ITEM}' is closed"]


def test_a_failed_gate_suppresses_the_outcome_tables(subset: dict) -> None:
    result = copy.deepcopy(subset)
    result["analysis"] = None
    result["gates_passed"] = False
    result["gates"]["G4"] = {"name": "independent verification", "passed": False,
                             "checked": 1, "failures": ["x: findings ['E-CHAIN']"]}
    text = study.render_markdown(result)
    assert "Outcomes are not tabulated" in text and "E-CHAIN" in text
    assert "Primary endpoint" not in text


# --- analysis helpers ---------------------------------------------------------------------


def test_sign_test_is_exact() -> None:
    assert study.sign_test([0.1] * 6) == {
        "positive": 6, "negative": 0, "ties": 0, "p_two_sided": 0.03125}
    assert study.sign_test([0.0] * 6)["p_two_sided"] == 1.0
    assert study.sign_test([1, 1, 1, -1, 0, 0]) == {
        "positive": 3, "negative": 1, "ties": 2, "p_two_sided": 0.625}
    assert study.sign_test([])["p_two_sided"] == 1.0


def test_eligibility_comes_from_arm_a_alone(subset: dict) -> None:
    block = subset["analysis"]["scenarios"]["integrity-shared"]
    table = block["endpoint"]
    for seed in SUBSET_SEEDS:
        lower = table["A silent"][str(seed)] < table["A present"][str(seed)]
        assert (seed in block["eligible_seeds"]) is lower
    assert block["can_discriminate"] is (len(block["eligible_seeds"]) >= 4)


def test_first_difference_names_the_path() -> None:
    a = {"x": {"y": [1, 2, {"z": 3}]}, "k": 1}
    assert first_difference(a, copy.deepcopy(a)) is None
    b = copy.deepcopy(a)
    b["x"]["y"][2]["z"] = 4
    assert first_difference(a, b) == "x.y[2].z"
    assert first_difference(a, {"x": a["x"]}) == "k"
    assert first_difference({"x": [1]}, {"x": [1, 2]}) == "x[length 1 vs 2]"


def _cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["aftershock", *argv])
    try:
        main()
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


def test_cli_runs_compares_and_refuses(monkeypatch, capsys, tmp_path: Path) -> None:
    args = ("study", "owner-loss-enterprise", "--seeds", "11", "--scenarios",
            "integrity-shared", "--out", str(tmp_path / "a"))
    assert _cli(monkeypatch, *args) == 0
    out = capsys.readouterr().out
    assert "G6 equal first opportunity: pass" in out
    produced = tmp_path / "a" / "results.json"

    assert _cli(monkeypatch, *args[:-1], str(tmp_path / "b"), "--compare", str(produced)) == 0
    assert "results match the recorded copy" in capsys.readouterr().out

    recorded = str(RECORDED / "owner-loss-enterprise" / "results.json")
    assert _cli(monkeypatch, *args[:-1], str(tmp_path / "c"), "--compare", recorded) == 3
    assert "DIFFER from the recorded copy at" in capsys.readouterr().out  # a subset, not all

    assert _cli(monkeypatch, *args) == 2  # --out already holds the runs
    assert "--overwrite" in capsys.readouterr().err
    assert _cli(monkeypatch, "study", "owner-loss-enterprise", "--scenarios", "healthy",
                "--out", str(tmp_path / "d")) == 2
