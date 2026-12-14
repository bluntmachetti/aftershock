"""Verified resume: a cached bench cell is reused only when it is complete, verified
and was produced by exactly the configuration being requested.

The canonical reproduction: seed 42, 24 ticks, scripted arm. The default world saves
83 lives; a clean ``--pools scarce`` run saves 75. Before the fingerprint, re-running
into the SAME output directory with ``--pools scarce`` silently returned the cached
83 because resume only compared the tick budget.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

import aftershock.bench as bench_mod
import aftershock.fingerprint as fp_mod
from aftershock.bench import run_ablation, run_bench, run_repeat_seeds
from aftershock.cli import _parse_pools
from aftershock.fingerprint import CellConflictError, CellState, cell_state

_REPO = Path(__file__).resolve().parent.parent
_SEED = 42
_TICKS = 24
_MANIFEST: dict[str, Any] = {"ticks": _TICKS, "seeds": [_SEED], "arms": ["scripted"]}
_CELL = f"scripted-seed{_SEED}"


def _scarce() -> dict[str, int]:
    pools = _parse_pools("scarce")
    assert pools is not None
    return pools


def _lives(cells: list[dict[str, Any]]) -> int:
    assert len(cells) == 1
    return int(cells[0]["scores"]["lives_saved"])


def _count_engine_runs(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Count Engine.run() invocations made through the bench module."""
    calls = {"n": 0}
    real_engine = bench_mod.Engine

    class _CountingEngine(real_engine):  # type: ignore[misc, valid-type]
        async def run(self, *args: Any, **kwargs: Any) -> Any:
            calls["n"] += 1
            return await super().run(*args, **kwargs)

    monkeypatch.setattr(bench_mod, "Engine", _CountingEngine)
    return calls


def _expected_fingerprint(out: Path) -> str:
    return json.loads((out / _CELL / "run.json").read_text(encoding="utf-8"))[
        "config_fingerprint"
    ]


# ---------------------------------------------------------------------------
# The canonical 83 / 83 / 75 reproduction
# ---------------------------------------------------------------------------


def test_clean_runs_differ_default_vs_scarce(tmp_path: Path) -> None:
    """Ground truth for the reproduction: the two worlds really do differ."""
    default = _lives(run_bench(_MANIFEST, None, tmp_path / "default"))
    scarce = _lives(run_bench(_MANIFEST, None, tmp_path / "scarce", pool_sizes=_scarce()))
    assert (default, scarce) == (83, 75)


def test_changed_pools_in_same_out_dir_raises_instead_of_reusing(tmp_path: Path) -> None:
    assert _lives(run_bench(_MANIFEST, None, tmp_path)) == 83
    with pytest.raises(CellConflictError) as exc:
        run_bench(_MANIFEST, None, tmp_path, pool_sizes=_scarce())
    assert exc.value.state is CellState.MISMATCH
    assert "resources" in exc.value.differing_keys
    assert str(tmp_path / _CELL) in str(exc.value)
    # The archived default cell is untouched.
    summary = json.loads((tmp_path / _CELL / "summary.json").read_text(encoding="utf-8"))
    assert summary["scores"]["lives_saved"] == 83


def test_overwrite_mismatched_reruns_with_the_new_config(tmp_path: Path) -> None:
    assert _lives(run_bench(_MANIFEST, None, tmp_path)) == 83
    cells = run_bench(_MANIFEST, None, tmp_path, pool_sizes=_scarce(), on_conflict="rerun")
    assert _lives(cells) == 75
    on_disk = json.loads((tmp_path / _CELL / "summary.json").read_text(encoding="utf-8"))
    assert on_disk["scores"]["lives_saved"] == 75
    assert on_disk["config_fingerprint"] == _expected_fingerprint(tmp_path)


def test_cli_bench_overwrite_mismatched_flag(tmp_path: Path, capsys: Any) -> None:
    import argparse

    from aftershock.cli import cmd_bench

    def _args(**kw: Any) -> argparse.Namespace:
        base = dict(
            scenario=None, manifest=str(tmp_path / "missing.yaml"), arms="scripted",
            seeds=str(_SEED), ticks=_TICKS, out=str(tmp_path / "out"), fresh=False,
            seed_sampler=False, society_tools=False, pools=None, role_model=None,
            repeat_seeds=1, timeout=None, protocol="current", overwrite_mismatched=False,
        )
        base.update(kw)
        return argparse.Namespace(**base)

    assert cmd_bench(_args()) == 0
    assert cmd_bench(_args(pools="scarce")) == 1
    assert "--overwrite-mismatched" in capsys.readouterr().err
    assert cmd_bench(_args(pools="scarce", overwrite_mismatched=True)) == 0
    res = json.loads((tmp_path / "out" / "results.json").read_text(encoding="utf-8"))
    assert res["arms"]["scripted"]["mean_lives_saved"] == 75


# ---------------------------------------------------------------------------
# Reuse of a complete matching cell
# ---------------------------------------------------------------------------


def test_complete_matching_cell_is_reused_without_running_the_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = run_bench(_MANIFEST, None, tmp_path)
    calls = _count_engine_runs(monkeypatch)
    second = run_bench(_MANIFEST, None, tmp_path)
    assert calls["n"] == 0
    assert second == first
    assert cell_state(tmp_path / _CELL, _expected_fingerprint(tmp_path)) is CellState.COMPLETE


def test_manifest_and_summary_carry_fingerprint_and_protocol(tmp_path: Path) -> None:
    run_bench(_MANIFEST, None, tmp_path)
    manifest = json.loads((tmp_path / _CELL / "run.json").read_text(encoding="utf-8"))
    summary = json.loads((tmp_path / _CELL / "summary.json").read_text(encoding="utf-8"))
    assert manifest["config_fingerprint"] == summary["config_fingerprint"]
    assert manifest["config_fingerprint"] == fp_mod.fingerprint(manifest["effective_config"])
    assert manifest["protocol_version"] == "society-protocol/2"
    assert manifest["effective_config"]["protocol"] == "society-protocol/2"
    assert summary["protocol_version"] == "society-protocol/2"


def test_protocol_flag_changes_fingerprint_and_reaches_engine(tmp_path: Path) -> None:
    run_bench(_MANIFEST, None, tmp_path / "cur")
    run_bench(_MANIFEST, None, tmp_path / "leg", protocol="legacy")
    cur = json.loads((tmp_path / "cur" / _CELL / "run.json").read_text(encoding="utf-8"))
    leg = json.loads((tmp_path / "leg" / _CELL / "run.json").read_text(encoding="utf-8"))
    assert leg["protocol_version"] == "society-protocol/1"
    assert leg["effective_config"]["protocol"] == "society-protocol/1"
    assert cur["config_fingerprint"] != leg["config_fingerprint"]
    with pytest.raises(CellConflictError) as exc:
        run_bench(_MANIFEST, None, tmp_path / "cur", protocol="legacy")
    assert "protocol" in exc.value.differing_keys


# ---------------------------------------------------------------------------
# Classification + handling of every non-reusable state
# ---------------------------------------------------------------------------


def test_stale_code_hash_is_a_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_bench(_MANIFEST, None, tmp_path)
    monkeypatch.setattr(fp_mod, "code_sha256", lambda: "0" * 64)
    with pytest.raises(CellConflictError) as exc:
        run_bench(_MANIFEST, None, tmp_path)
    assert exc.value.state is CellState.MISMATCH
    assert exc.value.differing_keys == ["code"]


def test_tick_budget_mismatch_is_a_conflict(tmp_path: Path) -> None:
    run_bench(_MANIFEST, None, tmp_path)
    with pytest.raises(CellConflictError) as exc:
        run_bench({**_MANIFEST, "ticks": 12}, None, tmp_path)
    assert exc.value.differing_keys == ["budget"]


def test_partial_cell_is_rerun(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_bench(_MANIFEST, None, tmp_path)
    expected = _expected_fingerprint(tmp_path)
    ticks = tmp_path / _CELL / "ticks.ndjson"
    lines = ticks.read_text(encoding="utf-8").splitlines(keepends=True)
    ticks.write_text("".join(lines[: len(lines) // 2]), encoding="utf-8")
    assert cell_state(tmp_path / _CELL, expected) is CellState.PARTIAL
    calls = _count_engine_runs(monkeypatch)
    assert _lives(run_bench(_MANIFEST, None, tmp_path)) == 83
    assert calls["n"] == 1
    assert cell_state(tmp_path / _CELL, expected) is CellState.COMPLETE


def test_unfinalized_cell_is_partial_and_rerun(tmp_path: Path) -> None:
    run_bench(_MANIFEST, None, tmp_path)
    expected = _expected_fingerprint(tmp_path)
    run_json = tmp_path / _CELL / "run.json"
    manifest = json.loads(run_json.read_text(encoding="utf-8"))
    del manifest["ticks_completed"]
    run_json.write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / _CELL / "summary.json").unlink()
    assert cell_state(tmp_path / _CELL, expected) is CellState.PARTIAL
    assert _lives(run_bench(_MANIFEST, None, tmp_path)) == 83


def test_summary_digest_disagreeing_with_ticks_is_partial(tmp_path: Path) -> None:
    run_bench(_MANIFEST, None, tmp_path)
    expected = _expected_fingerprint(tmp_path)
    summary_path = tmp_path / _CELL / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    summary["world_digest"] = "f" * 64
    summary_path.write_text(json.dumps(summary), encoding="utf-8")
    assert cell_state(tmp_path / _CELL, expected) is CellState.PARTIAL


def test_garbage_summary_is_corrupt_and_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_bench(_MANIFEST, None, tmp_path)
    expected = _expected_fingerprint(tmp_path)
    (tmp_path / _CELL / "summary.json").write_text('{"arm": "scripted", TRUNC', "utf-8")
    assert cell_state(tmp_path / _CELL, expected) is CellState.CORRUPT
    calls = _count_engine_runs(monkeypatch)
    assert _lives(run_bench(_MANIFEST, None, tmp_path)) == 83
    assert calls["n"] == 1


def test_truncated_run_json_with_recoverable_fingerprint_is_corrupt(tmp_path: Path) -> None:
    run_bench(_MANIFEST, None, tmp_path)
    expected = _expected_fingerprint(tmp_path)
    run_json = tmp_path / _CELL / "run.json"
    text = run_json.read_text(encoding="utf-8")
    cut = text.index('"config_fingerprint"') + len('"config_fingerprint":"') + 64 + 1
    run_json.write_text(text[:cut] + ",GARBAGE", encoding="utf-8")
    assert cell_state(tmp_path / _CELL, expected) is CellState.CORRUPT
    assert _lives(run_bench(_MANIFEST, None, tmp_path)) == 83


def test_garbage_run_json_with_no_provenance_is_refused(tmp_path: Path) -> None:
    run_bench(_MANIFEST, None, tmp_path)
    expected = _expected_fingerprint(tmp_path)
    (tmp_path / _CELL / "run.json").write_text("not json at all", encoding="utf-8")
    (tmp_path / _CELL / "summary.json").write_text("garbage", encoding="utf-8")
    assert cell_state(tmp_path / _CELL, expected) is CellState.LEGACY
    with pytest.raises(CellConflictError):
        run_bench(_MANIFEST, None, tmp_path)


def test_archived_legacy_cell_is_protected(tmp_path: Path) -> None:
    archived = sorted((_REPO / "bench" / "results").glob(f"*/scripted-seed{_SEED}"))
    assert archived, "expected an archived scripted cell under bench/results"
    src = archived[0]
    shutil.copytree(src, tmp_path / _CELL)
    before = {p.name: p.read_bytes() for p in (tmp_path / _CELL).iterdir() if p.is_file()}
    ticks = json.loads((src / "summary.json").read_text(encoding="utf-8"))["ticks_requested"]
    manifest = {**_MANIFEST, "ticks": ticks}

    assert cell_state(tmp_path / _CELL, "0" * 64) is CellState.LEGACY
    with pytest.raises(CellConflictError) as exc:
        run_bench(manifest, None, tmp_path)
    assert exc.value.state is CellState.LEGACY
    after = {p.name: p.read_bytes() for p in (tmp_path / _CELL).iterdir() if p.is_file()}
    assert after == before, "a legacy cell must never be modified implicitly"


def test_absent_cell(tmp_path: Path) -> None:
    assert cell_state(tmp_path / "nope", "0" * 64) is CellState.ABSENT
    (tmp_path / "empty").mkdir()
    assert cell_state(tmp_path / "empty", "0" * 64) is CellState.ABSENT


def test_unknown_on_conflict_value_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="on_conflict"):
        run_bench(_MANIFEST, None, tmp_path, on_conflict="ignore")


# ---------------------------------------------------------------------------
# Repeat-seeds and ablation share the same kernel
# ---------------------------------------------------------------------------


def test_repeat_seeds_replicates_have_distinct_fingerprints(tmp_path: Path) -> None:
    run_repeat_seeds(["scripted"], [_SEED], 2, 8, None, tmp_path)
    fps = [
        json.loads((tmp_path / f"scripted-seed{_SEED}-r{k}" / "run.json").read_text("utf-8"))[
            "config_fingerprint"
        ]
        for k in range(2)
    ]
    assert fps[0] != fps[1]


def test_repeat_seeds_pool_change_raises(tmp_path: Path) -> None:
    run_repeat_seeds(["scripted"], [_SEED], 1, 8, None, tmp_path)
    with pytest.raises(CellConflictError):
        run_repeat_seeds(["scripted"], [_SEED], 1, 8, None, tmp_path, pool_sizes=_scarce())


def test_repeat_seeds_reuses_complete_cells(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_repeat_seeds(["scripted"], [_SEED], 2, 8, None, tmp_path)
    calls = _count_engine_runs(monkeypatch)
    cells = run_repeat_seeds(["scripted"], [_SEED], 2, 8, None, tmp_path)
    assert calls["n"] == 0
    assert [c["repeat"] for c in cells] == [0, 1]


def test_ablation_pool_change_raises(tmp_path: Path) -> None:
    run_ablation("scripted", "scripted", [_SEED], 8, None, tmp_path)
    with pytest.raises(CellConflictError):
        run_ablation("scripted", "scripted", [_SEED], 8, None, tmp_path, pool_sizes=_scarce())
    res = run_ablation(
        "scripted", "scripted", [_SEED], 8, None, tmp_path, pool_sizes=_scarce(),
        on_conflict="rerun",
    )
    assert res["n"] == 1


def test_knob_ablation_doctrine_change_detected(tmp_path: Path) -> None:
    """The doctrine-off side's prompts differ, so each side has its own fingerprint. The
    contract ablation's ON side is the same configuration as the doctrine ablation's ON
    side, so it is legitimately reused; changing a real setting (tools) is refused."""
    from aftershock.llm.provider import MockProvider

    prov = MockProvider(script=lambda m, s, u: '{"decisions": []}')
    run_ablation("society", "society", [_SEED], 2, prov, tmp_path, ablate="doctrine")
    on = json.loads((tmp_path / f"society-seed{_SEED}" / "run.json").read_text("utf-8"))
    off = json.loads(
        (tmp_path / f"society-nodoctrine-seed{_SEED}" / "run.json").read_text("utf-8")
    )
    assert on["config_fingerprint"] != off["config_fingerprint"]
    assert on["effective_config"]["prompts"] != off["effective_config"]["prompts"]
    assert off["effective_config"]["flags"]["doctrine"] is False
    run_ablation("society", "society", [_SEED], 2, prov, tmp_path, ablate="contract")
    assert json.loads(
        (tmp_path / f"society-seed{_SEED}" / "run.json").read_text("utf-8")
    )["config_fingerprint"] == on["config_fingerprint"]
    with pytest.raises(CellConflictError) as exc:
        run_ablation(
            "society", "society", [_SEED], 2, prov, tmp_path, ablate="doctrine",
            society_tools=True,
        )
    assert "flags" in exc.value.differing_keys


# ---------------------------------------------------------------------------
# Endpoint inference from recorded usage, not from cost
# ---------------------------------------------------------------------------


def test_infer_endpoint_unpriced_llm_usage_is_not_scripted() -> None:
    cells = [{
        "arm": "society", "seed": 1,
        "cost": {
            "cost_usd": 0.0, "prompt_tokens": 1200, "completion_tokens": 300,
            "by_model": {"some-unpriced-model": {
                "prompt_tokens": 1200, "completion_tokens": 300, "cost_usd": 0.0, "calls": 4,
            }},
        },
    }]
    assert bench_mod._infer_endpoint_from_cells(cells) != "scripted"


def test_infer_endpoint_no_usage_is_scripted() -> None:
    cells = [{"arm": "scripted", "seed": 1, "cost": {
        "cost_usd": 0.0, "prompt_tokens": 0, "completion_tokens": 0, "by_model": {},
    }}]
    assert bench_mod._infer_endpoint_from_cells(cells) == "scripted"


def test_infer_endpoint_priced_usage_keeps_cloud_label() -> None:
    cells = [{"arm": "society", "seed": 1, "cost": {
        "cost_usd": 0.01, "prompt_tokens": 100, "completion_tokens": 10,
        "by_model": {"qwen3.5-flash": {
            "prompt_tokens": 100, "completion_tokens": 10, "cost_usd": 0.01, "calls": 1,
        }},
    }}]
    assert bench_mod._infer_endpoint_from_cells(cells) == "dashscope-intl"
