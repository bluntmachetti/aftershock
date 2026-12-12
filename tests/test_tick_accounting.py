"""Tick accounting: RunSummary.ticks_run counts completed steps; run files agree."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from aftershock.kernel.engine import Engine, RunSummary
from aftershock.kernel.negotiation import DefaultResolver
from aftershock.kernel.recorder import Recorder, load_run, load_trace, verify_run_files
from aftershock.kernel.registry import DecisionRegistry
from aftershock.kernel.roles import RoleSpec
from aftershock.kernel.versions import (
    PROTOCOL_CURRENT,
    RUN_FORMAT_VERSION,
    TICK_ACCOUNTING_VERSION,
)
from test_protocol_v2 import IDS, FnAgent, NoteHandler, TriSociety

ROOT = Path(__file__).resolve().parent.parent


class EndsAt(TriSociety):
    def __init__(self, last_tick: int | None) -> None:
        self.last_tick = last_tick

    def is_over(self, world: Any, tick: int) -> bool:
        return self.last_tick is not None and tick >= self.last_tick


def _run(tmp_path: Path, max_ticks: int, last_tick: int | None) -> RunSummary:
    reg = DecisionRegistry()
    reg.register(NoteHandler())
    engine = Engine(
        world={"notes": 0}, society=EndsAt(last_tick), agents={a: FnAgent(a) for a in IDS},
        registry=reg, roles={"worker": RoleSpec(name="worker", allowed_decisions=("note",))},
        resolver=DefaultResolver(), recorder=Recorder(tmp_path, "r", {"seed": 1}), seed=1,
        max_ticks=max_ticks,
    )
    return asyncio.run(engine.run())


@pytest.mark.parametrize(
    ("max_ticks", "last_tick", "expected", "reason"),
    [
        (0, None, 0, "empty"),
        (-3, None, 0, "empty"),
        (1, None, 1, "cap"),
        (24, None, 24, "cap"),
        (10, 3, 4, "terminated"),
        (10, 0, 1, "terminated"),
    ],
)
def test_tick_accounting_matrix(
    tmp_path: Path, max_ticks: int, last_tick: int | None, expected: int, reason: str
) -> None:
    summary = _run(tmp_path, max_ticks, last_tick)
    assert summary.ticks_run == expected
    assert summary.end_reason == reason
    rd = tmp_path / "r"
    manifest = json.loads((rd / "run.json").read_text())
    assert manifest["ticks_completed"] == expected
    assert manifest["end_reason"] == reason
    assert manifest["tick_accounting_version"] == TICK_ACCOUNTING_VERSION
    assert manifest["protocol_version"] == PROTOCOL_CURRENT
    assert manifest["run_format_version"] == RUN_FORMAT_VERSION
    assert manifest["seed"] == 1  # creation manifest preserved
    _m, ticks, worlds = load_run(rd)
    assert len(ticks) == expected and worlds is not None and len(worlds) == expected
    assert verify_run_files(rd) == []


def test_run_summary_default_end_reason() -> None:
    s = RunSummary(run_id="x", seed=1, ticks_run=2, final_scores={}, cost={}, run_dir="d")
    assert s.end_reason in {"empty", "cap", "terminated"}


def test_verify_run_files_detects_problems(tmp_path: Path) -> None:
    _run(tmp_path, 3, None)
    rd = tmp_path / "r"
    assert verify_run_files(rd) == []

    # unfinalized
    manifest = json.loads((rd / "run.json").read_text())
    legacy = {k: v for k, v in manifest.items() if k != "ticks_completed"}
    (rd / "run.json").write_text(json.dumps(legacy))
    assert any("ticks_completed" in p for p in verify_run_files(rd))
    (rd / "run.json").write_text(json.dumps(manifest))

    # truncated world file
    world_lines = (rd / "world.ndjson").read_text().splitlines()
    (rd / "world.ndjson").write_text("\n".join(world_lines[:2]) + "\n")
    assert any("world.ndjson" in p for p in verify_run_files(rd))
    (rd / "world.ndjson").write_text("\n".join(world_lines) + "\n")

    # non-consecutive ticks / tick mismatch
    tick_lines = (rd / "ticks.ndjson").read_text().splitlines()
    swapped = [tick_lines[0], tick_lines[2], tick_lines[1]]
    (rd / "ticks.ndjson").write_text("\n".join(swapped) + "\n")
    assert any("consecutive" in p for p in verify_run_files(rd))

    # unparseable line
    (rd / "ticks.ndjson").write_text("\n".join([*tick_lines[:2], "{not json"]) + "\n")
    assert any("parse" in p for p in verify_run_files(rd))

    # world tick mismatch
    (rd / "ticks.ndjson").write_text("\n".join(tick_lines) + "\n")
    bad = json.loads(world_lines[1])
    bad["tick"] = 7
    (rd / "world.ndjson").write_text(
        "\n".join([world_lines[0], json.dumps(bad), world_lines[2]]) + "\n")
    assert any("world.ndjson line 1" in p for p in verify_run_files(rd))


@pytest.mark.parametrize(
    "rel",
    ["demo_runs/seed42-scripted", "demo_runs/seed11-society",
     "bench/results/2026-06-16-cost-contract-trim/society-seed11"],
)
def test_old_run_dirs_still_load(rel: str) -> None:
    rd = ROOT / rel
    manifest, ticks, _worlds = load_run(rd)
    assert ticks
    assert "ticks_completed" not in manifest
    assert load_trace(rd) is None
    # legacy runs are reported as unfinalized, never crash the checker
    assert any("ticks_completed" in p for p in verify_run_files(rd))
