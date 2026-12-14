"""The recorded stage 2 result of the release-order study follows from its recorded cells."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from aftershock.playbooks import document_sha256
from aftershock.studies.release_order import stage2, study

RECORDED = Path(__file__).resolve().parents[1] / "bench" / "studies" / "order-release-rule"
SEED_FILES = ("track-a-qualification.json", "track-a-qualification-extension.json")


def load(name: str) -> Any:
    return json.loads((RECORDED / name).read_text(encoding="utf-8"))


def test_the_recorded_verdicts_are_recomputed_from_the_cells() -> None:
    files = [(RECORDED / "seeds" / name, digest) for name, (_, digest) in
             zip(SEED_FILES, stage2.SEED_FILES, strict=True)]
    seeds, few, read = stage2.load_seeds(files, rehearsal=False)
    planned = [(c, s) for c in study.GATED for s in seeds]
    planned += [(c, s) for c in stage2.FEW_SEEDS for s in few]
    cells, result = load("cells.json"), load("results.json")
    assert stage2.invalid_reasons(planned, cells) == result["invalid_reasons"] == []
    conditions = {c: stage2.judge(cells, c, False) for c in study.GATED}
    controls = stage2.judge_controls(cells, False)
    assert conditions == result["conditions"]
    assert controls == result["controls"]
    assert {c: stage2.report_only(cells, c) for c in stage2.REPORTED} == result["reported"]
    assert stage2.safety(cells) == result["safety"]
    assert stage2.overall(conditions, controls) == result["overall"] == "pass"
    assert result["seed_files"] == read
    assert result["rule_sha256"] == document_sha256(study.REVISED)
    assert result["waiting_allowance"] == study.CHOSEN_ALLOWANCE
    assert result["rehearsal"] is False


def test_the_report_states_the_recorded_costs() -> None:
    report = (RECORDED / "RESULTS.md").read_text(encoding="utf-8")
    cells = load("cells.json")
    for condition in study.GATED:
        rows = [r for r in cells if r["condition"] == condition]
        for key in ("total", "late_orders"):
            before, after = (sum(r[side]["lateness"][key] for r in rows)
                             for side in ("original_measures", "measures"))
            assert f"{before:,} → " in report and f"{after:,}" in report
        before, after = (max(r[side]["lateness"]["worst"] for r in rows)
                         for side in ("original_measures", "measures"))
        assert f"{before} → **{after}**" in report
        assert max(r["extra_wait"]["all"]["max"] for r in rows) <= study.CHOSEN_ALLOWANCE
