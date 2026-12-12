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
    assert len(cells) == 252
    assert len({c["run_id"] for c in cells}) == 252
    main_cells = [c for c in cells if c["group"] == "main"]
    assert len(main_cells) == 4 * 2 * 6 * 4
    assert {c["seed"] for c in cells} == {11, 23, 37, 42, 57, 73}
    assert dict(study.ARMS) == {"A": "fixed", "B": "auto_timeout", "C": "commander",
                                "D": "peer"}
    silent = [c for c in main_cells if c["condition"] == "silent"]
    assert all(c["silence"] == [{"agent": "platform", "from_tick": 3}] for c in silent)
    assert all(c["silence"] == [] for c in main_cells if c["condition"] == "present")
    groups = {c["group"] for c in cells}
    assert groups == {"main", "stale_return", "commander_loss", "commander_only",
                      "backup_loss"}


def test_the_specification_is_tracked_and_names_this_design() -> None:
    spec = (REPO / study.SPEC_PATH).read_text(encoding="utf-8")
    assert "Status: **frozen**" in spec
    for scenario in study.SCENARIOS:
        assert f"`{scenario}`" in spec
    for seed in study.SEEDS:
        assert str(seed) in spec


def test_subset_passes_every_gate(subset: dict) -> None:
    assert subset["gates_passed"], subset["gates"]
    assert set(subset["gates"]) == {"G1", "G2", "G3", "G4", "G5", "G6"}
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
    assert recorded["gates_passed"] is True and recorded["design"]["runs"] == 252
    by_id = {row["run_id"]: row for row in recorded["runs"]}
    assert len(subset["runs"]) == 2 * 4 * 2 + 2 * (3 * 3 + 1)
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


def _failed(rows: list[dict]) -> set[str]:
    return {gate for gate, info in study.check_gates(rows).items() if not info["passed"]}


def test_gates_pass_on_untouched_rows(subset: dict) -> None:
    assert _failed(_rows(subset)) == set()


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


def test_g5_catches_an_invalid_run(subset: dict) -> None:
    rows = _rows(subset)
    _row(rows, "integrity-shared-D-silent-seed23")["validity"] = {
        "verdict": "invalid", "problems": ["MISSING_FEEDBACK"]}
    assert _failed(rows) == {"G5"}


def test_g6_catches_unequal_first_opportunity(subset: dict) -> None:
    rows = _rows(subset)
    _row(rows, "integrity-shared-D-silent-seed11")["replacement_first_work_tick"] += 1
    assert _failed(rows) == {"G6"}


def test_a_failed_gate_suppresses_the_outcome_tables(subset: dict) -> None:
    result = copy.deepcopy(subset)
    result["analysis"] = None
    result["gates_passed"] = False
    result["gates"]["G4"] = {"name": "independent verification", "passed": False,
                             "failures": ["x: findings ['E-CHAIN']"]}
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
