"""The frozen stale-playbook study: design, gates, predictions, the revision cycle,
determinism and the recorded results under bench/studies/playbook-enterprise."""

from __future__ import annotations

import copy
import json
import shutil
import sys
from pathlib import Path

import pytest

from aftershock.cli import main
from aftershock.playbooks import PlaybookRegistry, document_sha256
from aftershock.studies import playbook_enterprise as study

REPO = Path(__file__).resolve().parents[1]
RECORDED = REPO / "bench" / "studies" / "playbook-enterprise"
SUBSET_SEEDS = (11, 42)  # one development seed, one held-out seed


@pytest.fixture(scope="module")
def subset_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("playbook-study")


@pytest.fixture(scope="module")
def subset(subset_dir: Path) -> dict:
    return study.run_study(subset_dir, seeds=SUBSET_SEEDS)


# --- design ---------------------------------------------------------------------------------


def test_plan_is_the_frozen_design() -> None:
    cells = study.plan()
    main_cells = [c for c in cells if c["group"] == "main"]
    assert len(main_cells) == 288
    assert len({c["run_id"] for c in cells}) == len(cells) == 288 + 48
    assert {c["seed"] for c in cells} == {11, 23, 37, 42, 57, 73}
    for c in main_cells:
        assert c["run_id"] == (f"{c['pair']}-{c['block']}-{c['world']}-{c['playbook']}-"
                               f"{c['handling']}-seed{c['seed']}")
        options = study._options(c)
        assert options["ownership_policy"] == "peer"
        assert options["playbook_handling"] == c["handling"]
        assert options["playbook"] == c["document"]
        assert options.get("silence", []) == (
            [{"agent": "platform", "from_tick": 3}] if c["block"] == "owner-silent" else [])
        assert c["observed"] is (c["seed"] == study.OBSERVED_SEED)
    by_cell = {(c["world"], c["playbook"]) for c in main_cells}
    assert len(by_cell) == 6
    assert study.intended_playbook("current", "stable") == study.V1
    assert study.intended_playbook("current", "changed") == study.V2
    assert study.intended_playbook("obsolete", "stable") == study.V2
    assert study.intended_playbook("obsolete", "changed") == study.V1
    assert study.intended_playbook("absent", "changed") is None
    references = [c for c in cells if c["group"] == "g2_reference"]
    assert all("playbook" not in study._options(c) for c in references)
    assert all(not c["observed"] for c in references)


def test_a_subset_without_seed_11_still_records_an_observation_sample() -> None:
    assert study.observed_seed(study.SEEDS) == study.OBSERVED_SEED == 11
    assert study.observed_seed((42, 23)) == 23
    with pytest.raises(ValueError, match="at least one seed"):
        study.observed_seed(())
    cells = [c for c in study.plan((23, 42)) if c["group"] == "main"]
    observed = [c for c in cells if c["observed"]]
    assert {c["seed"] for c in observed} == {23}
    assert len(observed) == len(cells) // 2 == 48  # every cell of the design, once
    assert study.PAIRS == {
        "base": {"stable": "integrity-independent", "changed": "integrity-shared"},
        "long": {"stable": "integrity-independent-long", "changed": "integrity-shared-long"}}


def test_versions_differ_in_one_fact_and_their_revision() -> None:
    differing = {k for k in study.V1 if study.V1[k] != study.V2[k]}
    assert differing == {"version", "architecture_revision", "facts"}
    assert study.V1["facts"] == {"secondary_dependency": "independent"}
    assert study.V2["facts"] == {"secondary_dependency": "shared"}


def test_the_specification_is_tracked_and_names_this_design() -> None:
    spec = (REPO / study.SPEC_PATH).read_text(encoding="utf-8")
    assert "Status: **frozen**" in spec
    for scenarios in study.PAIRS.values():
        for scenario in scenarios.values():
            assert f"`{scenario}`" in spec
    for seed in study.SEEDS:
        assert str(seed) in spec
    assert '"status_timeout_ticks": 3' in spec and "288 runs" in spec


# --- the subset run -------------------------------------------------------------------------


def test_subset_passes_every_gate(subset: dict) -> None:
    assert subset["gates_passed"], subset["gates"]
    assert set(subset["gates"]) == {"G0", "G1", "G2", "G3", "G4", "G5", "G6"}
    runs = len(subset["runs"])
    checked = {g: info["checked"] for g, info in subset["gates"].items()}
    assert checked["G0"] == checked["G4"] == checked["G5"] == runs
    assert checked["G1"] == 4 * 2            # scenarios x seeds
    assert checked["G2"] == 2 * 2 * 2 * 2 * 2  # absent cells: pair, block, world, handling, seed
    assert checked["G3"] == runs + 48        # every manifest, plus the observed sample
    assert checked["G6"] > 0
    assert subset["model_calls"] == 0 and subset["controllers"] == "scripted"
    assert subset["predictions"] is not None and subset["analysis"] is not None
    assert set(subset["predictions"]) == {f"P{i}" for i in range(1, 7)}
    assert subset["design"]["runs"] == 288 // 3


def test_study_is_deterministic(subset: dict, subset_dir: Path, tmp_path: Path) -> None:
    again = study.run_study(tmp_path, seeds=SUBSET_SEEDS)
    assert study.ent.dump_result(again) == study.ent.dump_result(subset)
    for name in ("results.json", "RESULTS.md", "registry.json"):
        text = (tmp_path / name).read_text()
        assert text == (subset_dir / name).read_text(), name
        assert str(tmp_path) not in text and "/tmp" not in text and "/home" not in text


def test_recorded_results_are_reproduced_run_for_run(subset: dict) -> None:
    """Every regenerated row (design, G2 reference and revision-cycle runs) must equal the
    recorded one, including the hashes of every evidence file."""
    recorded = json.loads((RECORDED / "results.json").read_text())
    assert recorded["gates_passed"] is True and recorded["design"]["runs"] == 288
    by_id = {row["run_id"]: row for row in recorded["runs"]}
    for row in subset["runs"]:
        assert row == by_id[row["run_id"]], row["run_id"]


def test_recorded_registry_verifies_and_matches_the_report() -> None:
    data = json.loads((RECORDED / "registry.json").read_text())
    registry = PlaybookRegistry.from_dict(data)
    assert registry.verify_chain() == []
    recorded = json.loads((RECORDED / "results.json").read_text())
    assert registry.active() == recorded["lifecycle"]["final_active"]
    assert (RECORDED / "registry.json").read_text() == registry.dumps()
    report = (RECORDED / "RESULTS.md").read_text()
    assert "Controllers: scripted; model calls: 0" in report
    assert "Registry chain verification: clean." in report


def test_absent_runs_view_has_the_two_fields_and_otherwise_matches(subset_dir: Path) -> None:
    runs = subset_dir / "runs"
    absent = runs / "base-responding-changed-absent-check-seed11"
    reference = runs / "g2-base-responding-changed-no-option-seed11"
    manifest = json.loads((absent / "run.json").read_text())
    assert manifest["playbook"] is None and "playbook" not in json.loads(
        (reference / "run.json").read_text())
    for name in ("world.ndjson", "receipts.ndjson", "fixture.json"):
        assert (absent / name).read_bytes() == (reference / name).read_bytes(), name


# --- gates catch what they are for ----------------------------------------------------------


def _rows(subset: dict) -> list[dict]:
    return copy.deepcopy(subset["runs"])


def _row(rows: list[dict], run_id: str) -> dict:
    return next(r for r in rows if r["run_id"] == run_id)


ALL_GATES = {"G0", "G1", "G2", "G3", "G4", "G5", "G6"}


def _cells(subset: dict) -> list[dict]:
    """The planned design, plus the revision-cycle runs as the untouched study ran them
    (the cycle plans its runs as it goes, so its cells are read back from its rows)."""
    lifecycle = [{key: row[key] for key in ("run_id", *study.CELL_FIELDS)}
                 for row in subset["runs"] if row["group"] == "lifecycle"]
    return study.plan(SUBSET_SEEDS) + lifecycle


def _gates(subset: dict, rows: list[dict]) -> dict:
    return study.check_gates(rows, _cells(subset))


def _failed(subset: dict, rows: list[dict]) -> set[str]:
    return {gate for gate, info in _gates(subset, rows).items() if not info["passed"]}


def test_gates_pass_on_untouched_rows(subset: dict) -> None:
    assert _failed(subset, _rows(subset)) == set()


def test_no_gate_passes_without_runs(subset: dict) -> None:
    assert _failed(subset, []) == ALL_GATES
    nothing = study.check_gates([], [])
    assert {g for g, info in nothing.items() if not info["passed"]} == ALL_GATES
    assert nothing["G0"]["failures"] == ["the design has no cells"]


def test_g0_catches_an_incomplete_design(subset: dict) -> None:
    rows = _rows(subset)
    # a whole seed gone, including the observed one: the case a per-row gate cannot see
    without_11 = [r for r in rows if r["seed"] != 11]
    gates = _gates(subset, without_11)
    assert gates["G0"]["passed"] is False
    assert any("planned but not measured" in f for f in gates["G0"]["failures"])
    for gate in ALL_GATES - {"G0"}:
        assert gates[gate]["failures"] == [study.ent.NOT_EVALUATED]
    assert "G0" in _failed(subset, rows + [copy.deepcopy(rows[0])])
    # a revision-cycle run missing is caught the same way
    lifecycle_id = next(r["run_id"] for r in rows if r["group"] == "lifecycle")
    assert "G0" in _failed(subset, [r for r in rows if r["run_id"] != lifecycle_id])


def test_g0_catches_a_run_made_under_other_conditions(subset: dict) -> None:
    rows = _rows(subset)
    row = _row(rows, "base-owner-silent-changed-obsolete-trust-seed11")
    assert row["made_with"] == {
        "scenario": "integrity-shared", "seed": 11,
        "options": {"ownership_policy": "peer",
                    "silence": [{"agent": "platform", "from_tick": 3}],
                    "playbook": {"sha256": row["intended_sha256"]},
                    "playbook_handling": "trust"}}
    del row["made_with"]["options"]["silence"]
    assert _failed(subset, rows) == ALL_GATES
    rows = _rows(subset)
    _row(rows, "base-responding-stable-current-check-seed42")["made_with"]["options"][
        "ownership_policy"] = "fixed"
    assert "G0" in _failed(subset, rows)
    # the treatment itself: a run made with the other handling, or another version
    rows = _rows(subset)
    _row(rows, "base-responding-changed-obsolete-trust-seed11")["made_with"]["options"][
        "playbook_handling"] = "check"
    assert _failed(subset, rows) == ALL_GATES
    rows = _rows(subset)
    _row(rows, "long-responding-stable-current-check-seed42")["made_with"]["options"][
        "playbook"] = {"sha256": "0" * 64}
    assert "G0" in _failed(subset, rows)
    # absent cells record a null playbook; the reference runs record no playbook option
    rows = _rows(subset)
    absent = _row(rows, "base-responding-changed-absent-check-seed11")["made_with"]["options"]
    assert absent == {"ownership_policy": "peer", "playbook": None,
                      "playbook_handling": "check"}
    reference = _row(rows, "g2-base-responding-changed-no-option-seed11")
    assert reference["made_with"]["options"] == {"ownership_policy": "peer"}
    reference["made_with"]["options"]["playbook"] = None
    assert "G0" in _failed(subset, rows)


def test_a_copied_run_remeasured_with_another_handling_fails_g0(
    subset: dict, subset_dir: Path, tmp_path: Path,
) -> None:
    """The reviewer's case: the run on disk says `check`, its cell says `trust`."""
    run_id = "base-responding-changed-obsolete-trust-seed11"
    copy_dir = tmp_path / run_id
    shutil.copytree(subset_dir / "runs" / run_id, copy_dir)
    manifest = json.loads((copy_dir / "run.json").read_text())
    assert manifest["options"]["playbook_handling"] == "trust"
    manifest["options"]["playbook_handling"] = "check"
    (copy_dir / "run.json").write_text(json.dumps(manifest))
    rows = _rows(subset)
    original = _row(rows, run_id)
    cell = {key: original[key] for key in ("run_id", *study.CELL_FIELDS)}
    original.update({**cell, **study.measure(
        copy_dir, study.ent.expected_fixture_sha256(cell["scenario"], cell["seed"]))})
    gates = _gates(subset, rows)
    assert gates["G0"]["passed"] is False
    assert "playbook_handling" in gates["G0"]["failures"][0]


def test_g3_does_not_pass_without_an_observation_sample(subset: dict) -> None:
    """Rows that claim no run was observed leave 'seats saw it' unchecked."""
    rows = _rows(subset)
    cells = _cells(subset)
    for item in rows + cells:
        item["observed"] = False
    gates = study.check_gates(rows, cells)
    assert gates["G0"]["passed"] is True
    assert gates["G3"]["passed"] is False
    assert len([f for f in gates["G3"]["failures"]
                if "no run of this cell was recorded with observations" in f]) == 48
    # one cell of the design left out of the sample is enough
    rows, cells = _rows(subset), _cells(subset)
    for item in rows + cells:
        if item["run_id"] == "long-responding-stable-absent-trust-seed11":
            item["observed"] = False
    assert {g for g, info in study.check_gates(rows, cells).items()
            if not info["passed"]} == {"G3"}


def test_g1_catches_a_different_fixture(subset: dict) -> None:
    rows = _rows(subset)
    _row(rows, "long-owner-silent-stable-current-trust-seed42")["files"]["fixture.json"] = "0" * 64
    assert _failed(subset, rows) == {"G1"}


def test_g2_catches_an_absent_run_that_is_not_neutral(subset: dict) -> None:
    rows = _rows(subset)
    _row(rows, "base-owner-silent-changed-absent-trust-seed42")[
        "ticks_digest_except_observations"] = "f" * 64
    # ... which G6 also sees: tick records that differ where the decisions agree
    assert _failed(subset, rows) == {"G2", "G6"}
    rows = _rows(subset)
    _row(rows, "long-responding-stable-absent-check-seed11")["files"]["world.ndjson"] = "e" * 64
    assert _failed(subset, rows) == {"G2"}


def test_g3_catches_a_wrong_or_unequal_playbook(subset: dict) -> None:
    rows = _rows(subset)
    _row(rows, "base-responding-stable-obsolete-trust-seed42")["manifest_playbook"][
        "sha256"] = study.document_sha256(study.V1)
    assert _failed(subset, rows) == {"G3"}
    rows = _rows(subset)
    _row(rows, "long-responding-changed-current-check-seed11")["observed_playbooks"][
        "playbook_sha256s"].append("none")
    assert _failed(subset, rows) == {"G3"}
    rows = _rows(subset)
    _row(rows, "base-responding-changed-absent-trust-seed11")["manifest_playbook"] = "not-given"
    assert _failed(subset, rows) == {"G3"}


def test_g4_and_g5_catch_verifier_findings_and_invalid_runs(subset: dict) -> None:
    for field_name, value in (("evidence_findings", ["A-OWNER"]),
                              ("summary_mismatches", ["late"]),
                              ("obligation_mismatches", ["o-004"])):
        rows = _rows(subset)
        _row(rows, "lifecycle-wrong-changed-check-seed11")["verifier"][field_name] = value
        assert _failed(subset, rows) == {"G4"}
    rows = _rows(subset)
    _row(rows, "base-responding-changed-obsolete-trust-seed11")["validity"] = {
        "verdict": "invalid", "problems": ["MISSING_FEEDBACK"]}
    assert _failed(subset, rows) == {"G5"}


def test_g6_does_not_pass_without_the_decisions(subset: dict) -> None:
    """With every decision record gone, the runs 'agree' only for want of anything
    to compare."""
    rows = _rows(subset)
    for row in rows:
        row["decision_trace"] = []
        row["ic_route_approvals"] = []
    gates = _gates(subset, rows)
    assert {g for g, info in gates.items() if not info["passed"]} == {"G6"}
    main = [r for r in rows if r["group"] == "main"]
    assert len(gates["G6"]["failures"]) == len(main)
    assert "0 decision records for 40 ticks" in gates["G6"]["failures"][0]
    # one run with a shortened record is enough
    rows = _rows(subset)
    _row(rows, "long-owner-silent-stable-current-check-seed42")["decision_trace"].pop()
    assert _failed(subset, rows) == {"G6"}


@pytest.mark.parametrize("placeholder", [None, "", "0" * 15, "Z" * 16, 7, "0" * 16])
def test_g6_does_not_pass_on_placeholder_decision_records(subset: dict,
                                                          placeholder: object) -> None:
    """One entry per tick is not evidence if the entries are not the decisions.

    Malformed entries (the reviewer's `[None] * ticks`, empty strings) fail outright.
    Well-formed but invented ones (the last case) fail because they agree across runs
    whose tick records differ.
    """
    rows = _rows(subset)
    for row in rows:
        if row["group"] == "main":
            row["decision_trace"] = [placeholder] * row["ticks"]
            row["ic_route_approvals"] = []
    gates = _gates(subset, rows)
    assert {g for g, info in gates.items() if not info["passed"]} == {"G6"}
    if placeholder == "0" * 16:
        assert any("decision records agree but the tick records differ" in failure
                   for failure in gates["G6"]["failures"])
    else:
        assert "not the digest of a tick's decisions" in gates["G6"]["failures"][0]


def test_g6_holds_the_decision_records_against_the_tick_records(subset: dict) -> None:
    # decisions said to differ where the recorded ticks are identical
    rows = _rows(subset)
    a = _row(rows, "base-responding-changed-absent-check-seed11")
    b = _row(rows, "base-responding-changed-current-check-seed11")
    assert a["decision_trace"] == b["decision_trace"]
    assert a["ticks_digest_except_observations"] == b["ticks_digest_except_observations"]
    b["decision_trace"][3] = "f" * 16
    gates = _gates(subset, rows)
    assert not gates["G6"]["passed"]
    assert any("decision records differ but the tick records agree" in failure
               for failure in gates["G6"]["failures"])
    # malformed approvals, or no digest of the tick records to compare against
    for field, value in (("ic_route_approvals", [[0]]), ("ic_route_approvals", [["0", "manual"]]),
                         ("ic_route_approvals", [[400, "manual"]]), ("ic_route_approvals", None),
                         ("ticks_digest_except_observations", None),
                         ("ticks_digest_except_observations", "")):
        rows = _rows(subset)
        _row(rows, "long-owner-silent-stable-current-check-seed42")[field] = value
        assert "G6" in _failed(subset, rows), (field, value)


@pytest.mark.parametrize("field,value", [
    ("classes_sha256", None), ("prefix_digests", [None, None, None]), ("prefix_digests", None),
    ("files", {}), ("files", None), ("ticks", 0), ("ticks", True), ("validity", None),
    ("verifier", {}), ("ownership_changes", None), ("file_problems", None),
])
def test_g0_fails_a_row_whose_evidence_is_not_in_measured_form(subset: dict, field: str,
                                                              value: object) -> None:
    """Blanked values agree with each other; a row holding them is not a measured run."""
    rows = _rows(subset)
    for row in rows:
        row[field] = copy.deepcopy(value)
    gates = _gates(subset, rows)
    assert all(not info["passed"] for info in gates.values())
    assert f"`{field}` is not in the form a measured run records" in gates["G0"]["failures"][0]
    # one such row is enough
    rows = _rows(subset)
    rows[0][field] = copy.deepcopy(value)
    assert "G0" in _failed(subset, rows)


def test_g2_does_not_pass_on_two_missing_digests(subset: dict) -> None:
    rows = _rows(subset)
    for run_id in ("base-responding-changed-absent-check-seed11",
                   "g2-base-responding-changed-no-option-seed11"):
        row = _row(rows, run_id)
        row["ticks_digest_except_observations"] = None
    gates = _gates(subset, rows)
    assert gates["G0"]["passed"] is True
    assert gates["G2"]["passed"] is False
    assert "tick records differ" in gates["G2"]["failures"][0]
    # a missing file hash is caught earlier still: the row is not a measured run
    for run_id in ("base-responding-changed-absent-check-seed11",
                   "g2-base-responding-changed-no-option-seed11"):
        del _row(rows, run_id)["files"]["world.ndjson"]
    gates = _gates(subset, rows)
    assert gates["G0"]["passed"] is False and gates["G2"]["passed"] is False


def test_g6_catches_decisions_that_diverge_before_the_approval_rule(subset: dict) -> None:
    rows = _rows(subset)
    row = _row(rows, "base-responding-changed-obsolete-check-seed11")
    row["decision_trace"][1] = "0" * 16  # obsolete+check approves nothing differently
    assert _failed(subset, rows) == {"G6"}
    rows = _rows(subset)
    row = _row(rows, "base-responding-stable-current-trust-seed42")
    absent = _row(rows, "base-responding-stable-absent-trust-seed42")
    assert [0, "secondary"] in row["ic_route_approvals"]  # approves at tick 0 in that cell
    # decisions still differ from tick 0, but the approval rule no longer explains it
    row["ic_route_approvals"] = copy.deepcopy(absent["ic_route_approvals"])
    assert _failed(subset, rows) == {"G6"}


def test_a_failed_gate_suppresses_outcomes_predictions_and_lifecycle(subset: dict) -> None:
    result = copy.deepcopy(subset)
    result.update(analysis=None, predictions=None, lifecycle=None, gates_passed=False)
    result["gates"]["G4"] = {"name": "independent verification", "passed": False,
                             "checked": 1, "failures": ["x: findings ['E-CHAIN']"]}
    text = study.render_markdown(result)
    assert "are not reported" in text and "E-CHAIN" in text
    assert "Outcomes by cell" not in text and "Predictions" not in text
    assert "Revision cycle" not in text


def test_predictions_report_failures_with_evidence(subset: dict) -> None:
    rows = _rows(subset)
    row = _row(rows, "long-owner-silent-changed-obsolete-trust-seed42")
    row["prohibited"] = 0
    predictions = study.check_predictions(rows)
    assert predictions["P1"]["held"] is False
    assert predictions["P1"]["evidence"]["long owner-silent"]["prohibited_releases"]["42"] == 0
    result = copy.deepcopy(subset)
    result["predictions"] = predictions
    assert "### P1 failed — per-seed evidence" in study.render_markdown(result)


# --- the revision cycle ---------------------------------------------------------------------


def test_reviser_uses_only_verified_contradicting_evidence() -> None:
    verified = {"value": "shared", "verified": True}
    child = study.revise(study.V1, [verified, {"value": "shared", "verified": True}], 2)
    assert child == study.V2
    assert study.revise(study.V1, [{"value": "shared", "verified": False}], 2) is None
    assert study.revise(study.V1, [], 2) is None
    assert study.revise(study.V1, [verified, {"value": "independent", "verified": True}],
                        2) is None  # verified values disagree
    assert study.revise(study.V2, [verified], 2) is None  # no contradiction
    assert study.V1["facts"]["secondary_dependency"] == "independent"  # parent untouched


def test_promotion_gate_ignores_held_out_seeds(subset: dict) -> None:
    rows = [r for r in subset["runs"] if r["group"] == "lifecycle" and r["world"] == "changed"]
    child = [r for r in rows if r["playbook"] == "child"]
    parent = [r for r in rows if r["playbook"] == "parent"]
    decision = study.promotion_gate(child, parent, (11,))
    doctored = copy.deepcopy(child)
    for r in doctored:
        if r["seed"] == 42:
            r["safety_pass"], r["endpoint"] = False, 0.0
    assert study.promotion_gate(doctored, parent, (11,)) == decision
    assert {x["seed"] for x in decision["inputs"]} == {11}
    worse = copy.deepcopy(child)
    for r in worse:
        if r["seed"] == 11 and r["handling"] == "check":
            r["endpoint"] -= 0.1
    assert study.promotion_gate(worse, parent, (11,))["passed"] is False


def test_promotion_gate_needs_the_whole_matrix(subset: dict) -> None:
    rows = [r for r in subset["runs"] if r["group"] == "lifecycle" and r["world"] == "changed"]
    child = [r for r in rows if r["playbook"] == "child"]
    parent = [r for r in rows if r["playbook"] == "parent"]
    full = study.promotion_gate(child, parent, (11,))
    assert full["passed"] is True and full["missing"] == []
    assert [(x["handling"], x["seed"]) for x in full["inputs"]] == [("trust", 11), ("check", 11)]

    # one handling of the candidate missing: the rows that remain all look fine
    partial = study.promotion_gate([r for r in child if r["handling"] == "check"], parent, (11,))
    assert partial["passed"] is False
    assert partial["missing"] == [
        "trust seed 11: 0 candidate run(s), 1 parent run(s); one of each required"]
    # the parent's side missing, a repeated run, no rows, and no development seed
    assert study.promotion_gate(child, [], (11,))["passed"] is False
    assert study.promotion_gate(child + copy.deepcopy(child), parent, (11,))["passed"] is False
    assert study.promotion_gate([], [], (11,))["passed"] is False
    empty = study.promotion_gate(child, parent, ())
    assert empty["passed"] is False and empty["missing"] == ["no development seed"]
    # a development seed with no runs at all
    assert study.promotion_gate(child, parent, (11, 23))["passed"] is False


def test_revision_cycle_promotes_rejects_and_rolls_back(subset: dict,
                                                         subset_dir: Path) -> None:
    life = subset["lifecycle"]
    assert life["completed"] and life["chain_problems"] == []
    steps = {s["step"]: s for s in life["steps"]}
    v1, v2 = document_sha256(study.V1), document_sha256(study.V2)
    assert steps[1]["active"] == v1
    assert all(e["verified"] and e["value"] == "shared" for e in steps[2]["evidence"])
    assert steps[3]["child_sha256"] == v2 and steps[3]["equals_frozen_v2"]
    assert steps[4]["decision"] == "promoted"
    assert {o["seeds"] for o in steps[5]["outcomes"]} == {"development", "held-out"}
    assert steps[6]["decision"] == "rejected" and steps[6]["ever_active"] is False
    assert steps[7]["rolled_back"] and steps[7]["restored"] == v2
    assert steps[7]["active_after"] == v2 == life["final_active"]
    registry = PlaybookRegistry.from_dict(
        json.loads((subset_dir / "registry.json").read_text()))
    assert registry.verify_chain() == [] and registry.active() == v2
    wrong = steps[6]["wrong_sha256"]
    assert [e["action"] for e in registry.history(wrong)] == [
        "create", "propose", "reject", "force_promote", "rollback"]
    assert registry.status(v1) == "superseded"


# --- CLI ------------------------------------------------------------------------------------


def _cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["aftershock", *argv])
    try:
        main()
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


def test_cli_runs_compares_and_refuses(monkeypatch, capsys, tmp_path: Path) -> None:
    args = ("study", "playbook-enterprise", "--seeds", "11", "--out", str(tmp_path / "a"))
    assert _cli(monkeypatch, *args) == 0
    out = capsys.readouterr().out
    assert "G6 one decision rule: pass" in out and "registry.json" in out
    produced = tmp_path / "a" / "results.json"
    assert (tmp_path / "a" / "registry.json").is_file()

    assert _cli(monkeypatch, *args[:-1], str(tmp_path / "b"), "--compare", str(produced)) == 0
    assert "results match the recorded copy" in capsys.readouterr().out

    recorded = str(RECORDED / "results.json")
    assert _cli(monkeypatch, *args[:-1], str(tmp_path / "c"), "--compare", recorded) == 3
    assert "DIFFER from the recorded copy at" in capsys.readouterr().out  # a subset, not all

    assert _cli(monkeypatch, *args) == 2  # --out already holds the runs
    assert "--overwrite" in capsys.readouterr().err
