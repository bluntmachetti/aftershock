"""Tests for the escalation funnel and ``aftershock reanalyze``."""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

import pytest

from aftershock.commands import COMMAND_MODULES, register_commands
from aftershock.commands import reanalyze as rz
from aftershock.town.funnel import escalation_funnel, sum_funnels

REPO = Path(__file__).parent.parent
ARCHIVE = REPO / "bench" / "results"
STUDIES = (
    "2026-06-22-doctrine-6seed",
    "2026-06-30-mtier-flash",
    "2026-06-30-mtier-plus",
    "2026-06-30-mtier-max",
)


def _society_runs() -> list[Path]:
    return [d for s in STUDIES for d in sorted((ARCHIVE / s).glob("society-*"))]


def test_funnel_totals_on_archived_studies():
    runs = _society_runs()
    names = {r.name for r in runs if r.parent.name == STUDIES[0]}
    assert sum(n.startswith("society-nodoctrine-seed") for n in names) == 6
    assert sum(n.startswith("society-seed") for n in names) == 6
    assert len(runs) == 42
    total = sum_funnels([escalation_funnel(r) for r in runs])
    assert total["ticks"] == 1192
    assert total["escalations"] == 207
    assert total["escalations_unrouted"] == 194
    assert total["escalations_unrouted_by"] == {"kernel:default": 194}
    assert total["escalations_delivered"] == 13
    assert total["escalations_accepted"] == 10
    assert total["escalations_timed_out"] == 3
    assert total["escalations_declined"] == 0
    assert total["escalations_other"] == 0
    assert total["task_handoff"] == 0


def _small_study(tmp_path: Path) -> Path:
    """A copy of two archived runs plus the study-level ablation file."""
    src = ARCHIVE / STUDIES[0]
    study = tmp_path / "study"
    study.mkdir()
    shutil.copyfile(src / "ablation.json", study / "ablation.json")
    for name in ("society-seed11", "society-nodoctrine-seed11"):
        shutil.copytree(src / name, study / name)
    return study


def test_reanalyze_leaves_sources_byte_identical(tmp_path: Path):
    source = ARCHIVE / STUDIES[0]  # the real archive: must not move by one byte
    before = rz.hash_tree(source)
    result = rz.reanalyze([source], tmp_path / "out")
    assert rz.hash_tree(source) == before
    assert result["v1_recomputed_all_match"] is True
    assert result["n_runs"] == 12
    assert result["studies"][0]["source_digest"] == rz.tree_digest(before)
    data = json.loads((tmp_path / "out" / "reanalysis.json").read_text(encoding="utf-8"))
    assert data["scorer_v1"] == "conformance/1" and data["scorer_v2"] == "conformance/2"
    conds = data["studies"][0]["conditions"]
    assert conds["society"]["v1_team_alignment_published"] == pytest.approx(0.8884080170904052)
    assert conds["society-nodoctrine"]["v1_team_alignment_published"] == pytest.approx(
        0.7632810143107421)
    md = (tmp_path / "out" / "REANALYSIS.md").read_text(encoding="utf-8")
    assert "published v1 numbers stand" in md
    assert not any(p.name == "conformance.json" for p in (tmp_path / "out").rglob("*"))


def test_reanalyze_refuses_out_inside_source(tmp_path: Path):
    study = _small_study(tmp_path)
    before = rz.hash_tree(study)
    for out in (study, study / "reanalysis", study / "society-seed11" / "x"):
        with pytest.raises(ValueError, match="inside source"):
            rz.reanalyze([study], out)
    assert rz.hash_tree(study) == before


def test_reanalyze_refuses_source_inside_out(tmp_path: Path):
    study = _small_study(tmp_path)
    with pytest.raises(ValueError, match="inside --out"):
        rz.reanalyze([study], tmp_path)


def test_reanalyze_fails_loudly_if_a_source_changes(tmp_path: Path, monkeypatch):
    study = _small_study(tmp_path)
    real = rz.analyze_run

    def tampering(run_dir: Path):
        (run_dir / "stray.txt").write_text("x", encoding="utf-8")
        return real(run_dir)

    monkeypatch.setattr(rz, "analyze_run", tampering)
    with pytest.raises(rz.SourceChangedError, match="stray.txt"):
        rz.reanalyze([study], tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_reanalyze_reports_v1_mismatch(tmp_path: Path):
    study = _small_study(tmp_path)
    archived = study / "society-seed11" / "conformance.json"
    archived.write_text(archived.read_text(encoding="utf-8").replace("0.", "0.0", 1),
                        encoding="utf-8")
    result = rz.reanalyze([study], tmp_path / "out")
    assert result["v1_recomputed_all_match"] is False
    run = next(r for r in result["studies"][0]["runs"] if r["run"] == "society-seed11")
    assert run["v1_mismatches"]
    assert "differs from the archived file" in (tmp_path / "out" / "REANALYSIS.md").read_text(
        encoding="utf-8")


def test_reanalyze_command_registered_and_exit_codes(tmp_path: Path):
    assert "reanalyze" in COMMAND_MODULES
    parser = argparse.ArgumentParser()
    handlers = register_commands(parser.add_subparsers(dest="command"))
    study = _small_study(tmp_path)
    args = parser.parse_args(["reanalyze", "--source", str(study), "--out", str(tmp_path / "o")])
    assert handlers["reanalyze"](args) == 0
    bad = parser.parse_args(["reanalyze", "--source", str(study), "--out", str(study / "o")])
    assert handlers["reanalyze"](bad) == 1
