"""A benchmark cell has one writer, from the resume check to its summary.

``run_bench``, the ablations and ``run_repeat_seeds`` share one resumable path. While
one of them is running, another that plans any of the same cells is refused before it
clears a file or asks a provider anything; what the first one records stays its own,
and a later resume reads records that agree with each other.

The overlap is forced with events (a provider that stops inside a call), never timed.
"""

from __future__ import annotations

import errno
import hashlib
import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from aftershock import bench, cli, fingerprint
from aftershock.bench import run_ablation, run_bench, run_repeat_seeds
from aftershock.fingerprint import CellConflictError
from aftershock.kernel.recorder import DestinationBusy, Recorder, Reservation
from aftershock.llm.provider import MockProvider

WAIT_S = 30
TICKS = 3
EMPTY: dict[str, Any] = {"decisions": [], "proposals": [], "responses": []}

Shared = Callable[[Any, Path], Any]


def _bench(provider: Any, out: Path, **kw: Any) -> list[dict[str, Any]]:
    return run_bench({"arms": ["solo"], "seeds": [11], "ticks": TICKS}, provider, out, **kw)


def _arm_ablation(provider: Any, out: Path, **kw: Any) -> Any:
    return run_ablation("scripted", "solo", [11], TICKS, provider, out, **kw)


def _doctrine_ablation(provider: Any, out: Path, **kw: Any) -> Any:
    return run_ablation("solo", "solo", [11], TICKS, provider, out, ablate="doctrine", **kw)


def _contract_ablation(provider: Any, out: Path, **kw: Any) -> Any:
    return run_ablation("solo", "solo", [11], TICKS, provider, out, ablate="contract", **kw)


def _repeats(provider: Any, out: Path, **kw: Any) -> list[dict[str, Any]]:
    return run_repeat_seeds(["solo"], [11], 2, TICKS, provider, out, **kw)


PATHS = {
    "bench": _bench, "arm-ablation": _arm_ablation, "doctrine-ablation": _doctrine_ablation,
    "contract-ablation": _contract_ablation, "repeats": _repeats,
}


class _Paused:
    """A provider that stops inside call number ``at`` until it is let go."""

    def __init__(self, at: int = 1) -> None:
        self.entered, self.resume = Event(), Event()
        self._at, self._n = at, 0
        self.provider = MockProvider(self._answer)

    def _answer(self, *_args: Any) -> dict[str, Any]:
        self._n += 1
        if self._n == self._at:
            self.entered.set()
            assert self.resume.wait(WAIT_S), "the paused writer was never let go"
        return EMPTY


def _idle() -> MockProvider:
    return MockProvider(lambda *_: {"decisions": []})


def _tree(folder: Path) -> dict[str, str]:
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file()}


def _assert_consistent(cell: Path) -> None:
    """The summary, the ticks and the manifest of a cell tell of one and the same run."""
    summary = json.loads((cell / "summary.json").read_text())
    manifest = json.loads((cell / "run.json").read_text())
    ticks = [json.loads(line) for line in (cell / "ticks.ndjson").read_text().splitlines()]
    usage = [r["usage"] for t in ticks for r in t["responses"] if r.get("usage")]
    for key in ("prompt_tokens", "completion_tokens"):
        assert sum(u[key] for u in usage) == summary["cost"][key]
    assert summary["world_digest"] == ticks[-1]["world_digest"]
    assert summary["config_fingerprint"] == manifest["config_fingerprint"]
    assert fingerprint.cell_state(cell, summary["config_fingerprint"]) == "complete"


@pytest.mark.parametrize("path", PATHS)
def test_an_overlapping_writer_is_refused_before_it_asks_a_provider(
        tmp_path: Path, path: str) -> None:
    run: Shared = PATHS[path]
    first, second, third = _Paused(), _idle(), _idle()
    with ThreadPoolExecutor(1) as pool:
        ongoing = pool.submit(run, first.provider, tmp_path)
        try:
            assert first.entered.wait(WAIT_S)
            before = _tree(tmp_path)
            with pytest.raises(DestinationBusy):
                run(second, tmp_path)
            assert _tree(tmp_path) == before
        finally:
            first.resume.set()
        original = ongoing.result(timeout=WAIT_S)
    cells = sorted(p for p in tmp_path.iterdir() if p.is_dir())
    assert cells
    for cell in cells:
        _assert_consistent(cell)
    finished = _tree(tmp_path)
    assert run(third, tmp_path) == original, "a later call reuses what the first recorded"
    assert (len(second.calls), len(third.calls)) == (0, 0)
    assert _tree(tmp_path) == finished


@pytest.mark.parametrize("how", ["resume", "rerun", "fresh"])
def test_no_option_takes_a_cell_from_the_one_writing_it(tmp_path: Path, how: str) -> None:
    options = {"resume": {}, "rerun": {"on_conflict": "rerun"}, "fresh": {"fresh": True}}[how]
    first, second = _Paused(at=2), _idle()
    with ThreadPoolExecutor(1) as pool:
        ongoing = pool.submit(_bench, first.provider, tmp_path)
        try:
            assert first.entered.wait(WAIT_S)
            with pytest.raises(DestinationBusy):
                _bench(second, tmp_path, **options)
        finally:
            first.resume.set()
        ongoing.result(timeout=WAIT_S)
    assert second.calls == []
    _assert_consistent(tmp_path / "solo-seed11")


def test_a_plan_is_refused_whole_when_only_its_last_cell_is_held(tmp_path: Path) -> None:
    provider = _idle()
    with Reservation(tmp_path / "solo-seed23"), pytest.raises(DestinationBusy):
        run_bench({"arms": ["solo"], "seeds": [11, 23], "ticks": TICKS}, provider, tmp_path)
    assert provider.calls == []
    assert list(tmp_path.iterdir()) == [], "no directory is left for the cells never run"


def test_a_finished_cell_stays_held_until_the_whole_plan_is_done(tmp_path: Path) -> None:
    first = _Paused(at=TICKS + 1)  # inside the second cell
    plan = {"arms": ["solo"], "seeds": [11, 23], "ticks": TICKS}
    with ThreadPoolExecutor(1) as pool:
        ongoing = pool.submit(run_bench, plan, first.provider, tmp_path)
        try:
            assert first.entered.wait(WAIT_S)
            assert (tmp_path / "solo-seed11" / "summary.json").is_file()
            with pytest.raises(DestinationBusy):
                _bench(_idle(), tmp_path, fresh=True)
        finally:
            first.resume.set()
        ongoing.result(timeout=WAIT_S)
    with Reservation(tmp_path / "solo-seed11"), Reservation(tmp_path / "solo-seed23"):
        pass  # free again


def test_the_cell_is_held_through_conformance_and_the_summary(
        tmp_path: Path, monkeypatch) -> None:
    from aftershock.town import conformance

    cell, seen = tmp_path / "scripted-seed11", []
    check, write = conformance.check_run, Path.write_text

    def held(what: str) -> None:
        with pytest.raises(DestinationBusy):
            Reservation(cell)
        seen.append(what)

    def checked(*a: Any, **k: Any) -> Any:
        held("conformance")
        return check(*a, **k)

    def written(self: Path, *a: Any, **k: Any) -> int:
        if self.name.startswith("summary.json"):
            held("summary")
        return write(self, *a, **k)

    monkeypatch.setattr(conformance, "check_run", checked)
    monkeypatch.setattr(Path, "write_text", written)
    run_bench({"arms": ["scripted"], "seeds": [11], "ticks": TICKS}, None, tmp_path)
    assert seen == ["conformance", "summary"]


@pytest.mark.parametrize("how", ["partial", "legacy", "fresh"])
def test_stale_contents_are_cleared_without_replacing_the_directory(
        tmp_path: Path, how: str) -> None:
    _bench(_idle(), tmp_path)
    cell = tmp_path / "solo-seed11"
    (cell / "left-over").mkdir()
    (cell / "left-over" / "note.txt").write_text("from the earlier run")
    (cell / "aborted.json").write_text("{}")
    if how == "partial":
        (cell / "summary.json").unlink()
    elif how == "legacy":
        (cell / "run.json").write_text("{}")
        (cell / "summary.json").write_text("{}")
        with pytest.raises(CellConflictError):
            _bench(_idle(), tmp_path)
    same = cell.stat().st_ino
    again = _idle()
    _bench(again, tmp_path, fresh=how == "fresh",
           on_conflict="rerun" if how == "legacy" else "error")
    assert len(again.calls) == TICKS
    assert cell.stat().st_ino == same, "the directory that is held is the one written to"
    assert not (cell / "left-over").exists() and not (cell / "aborted.json").exists()
    _assert_consistent(cell)


def test_nothing_is_cleared_through_a_link(tmp_path: Path) -> None:
    elsewhere, out = tmp_path / "elsewhere", tmp_path / "out"
    elsewhere.mkdir()
    out.mkdir()
    (elsewhere / "kept").write_text("kept")
    (out / "solo-seed11").symlink_to(elsewhere, target_is_directory=True)
    provider = _idle()
    with pytest.raises(ValueError, match="link"):
        _bench(provider, out, fresh=True)
    assert (elsewhere / "kept").read_text() == "kept" and provider.calls == []


def test_an_interrupted_clearing_is_still_known_as_our_unfinished_cell(
        tmp_path: Path, monkeypatch) -> None:
    _bench(_idle(), tmp_path)
    unlink, removed = Path.unlink, []

    def stops(self: Path, *a: Any, **k: Any) -> None:
        if len(removed) == 3:
            raise KeyboardInterrupt
        removed.append(self.name)
        unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", stops)
    with pytest.raises(KeyboardInterrupt):
        _bench(_idle(), tmp_path, fresh=True)
    monkeypatch.undo()
    again = _idle()
    _bench(again, tmp_path)  # resumes without a conflict
    assert len(again.calls) == TICKS
    _assert_consistent(tmp_path / "solo-seed11")


def test_an_interrupted_cell_is_let_go_and_run_again(tmp_path: Path, monkeypatch) -> None:
    class _Stops(bench.Engine):
        async def run(self, *a: Any, **k: Any) -> Any:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(bench, "Engine", _Stops)
        with pytest.raises(KeyboardInterrupt):
            _bench(_idle(), tmp_path)
    again = _idle()
    _bench(again, tmp_path)
    assert len(again.calls) == TICKS
    _assert_consistent(tmp_path / "solo-seed11")


BENCH_SCRIPT = """
import sys
from pathlib import Path
from aftershock.bench import run_bench
from aftershock.llm.provider import MockProvider
def answer(*_):
    print("calling", flush=True)
    sys.stdin.readline()
    return {"decisions": [], "proposals": [], "responses": []}
run_bench({"arms": ["solo"], "seeds": [11], "ticks": 1}, MockProvider(answer), Path(sys.argv[1]))
"""


@pytest.mark.parametrize("killed", [False, True])
def test_a_benchmark_in_another_process_is_not_overwritten(tmp_path: Path, killed: bool) -> None:
    plan = {"arms": ["solo"], "seeds": [11], "ticks": 1}
    child = subprocess.Popen([sys.executable, "-c", BENCH_SCRIPT, str(tmp_path)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    second = _idle()
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "calling"
        with pytest.raises(DestinationBusy):
            run_bench(plan, second, tmp_path, fresh=True)
        assert second.calls == []
        if killed:
            child.kill()
    finally:
        child.communicate("\n", timeout=WAIT_S)
    assert (child.returncode == 0) is not killed
    run_bench(plan, second, tmp_path)
    assert len(second.calls) == (1 if killed else 0), "a killed writer's cell is run again"
    _assert_consistent(tmp_path / "solo-seed11")


@pytest.mark.parametrize("command", ["bench", "bench-fresh", "repeats-fresh", "ablation"])
def test_the_command_line_refuses_a_held_cell(
        tmp_path: Path, monkeypatch, capsys, command: str) -> None:
    run_id = "scripted-seed11-r1" if command == "repeats-fresh" else "scripted-seed11"
    common = ["--seeds", "11", "--ticks", "3", "--out", str(tmp_path)]
    argv = {
        "bench": ["bench", "--arms", "scripted", *common],
        "bench-fresh": ["bench", "--arms", "scripted", "--fresh", *common],
        "repeats-fresh": ["bench", "--arms", "scripted", "--repeat-seeds", "2", "--fresh",
                          *common],
        "ablation": ["ablation", "--control", "scripted", "--treatment", "scripted", *common],
    }[command]
    monkeypatch.setattr(sys, "argv", ["aftershock", *argv])
    writer = Recorder(tmp_path, run_id, {"run_id": run_id})
    try:
        before = _tree(tmp_path)
        with pytest.raises(SystemExit) as ended:
            raise SystemExit(cli.main())
        assert ended.value.code == 1
        assert run_id in capsys.readouterr().err
        assert _tree(tmp_path) == before
    finally:
        writer.close()


def test_fresh_clears_nothing_until_every_cell_is_held(tmp_path: Path) -> None:
    _bench(_idle(), tmp_path)
    before = _tree(tmp_path)
    provider = _idle()
    with Reservation(tmp_path / "solo-seed23"), pytest.raises(DestinationBusy):
        run_bench({"arms": ["solo"], "seeds": [11, 23], "ticks": TICKS}, provider, tmp_path,
                  fresh=True)
    assert provider.calls == [] and _tree(tmp_path) == before


@pytest.mark.parametrize("repeats", [False, True])
def test_fresh_at_the_command_line_runs_every_cell_again(
        tmp_path: Path, monkeypatch, repeats: bool) -> None:
    argv = ["aftershock", "bench", "--arms", "scripted", "--seeds", "11,23", "--ticks", "3",
            "--out", str(tmp_path), *(["--repeat-seeds", "2"] if repeats else [])]
    runs: list[int] = []

    class _Counted(bench.Engine):
        async def run(self, *a: Any, **k: Any) -> Any:
            runs.append(1)
            return await super().run(*a, **k)

    monkeypatch.setattr(bench, "Engine", _Counted)
    cells = 4 if repeats else 2
    for extra, expected in (([], cells), ([], cells), (["--fresh"], 2 * cells)):
        monkeypatch.setattr(sys, "argv", [*argv, *extra])
        with pytest.raises(SystemExit) as ended:
            cli.main()
        assert not ended.value.code
        assert len(runs) == expected


def test_a_writer_whose_directory_was_replaced_does_not_write_into_the_new_one(
        tmp_path: Path) -> None:
    """Someone deletes a live cell by hand and runs it again: the first writer fails
    instead of putting its summary beside the second one's ticks."""
    first, cell = _Paused(at=2), tmp_path / "solo-seed11"
    with ThreadPoolExecutor(1) as pool:
        ongoing = pool.submit(_bench, first.provider, tmp_path)
        try:
            assert first.entered.wait(WAIT_S)
            shutil.rmtree(cell)
            second = _bench(_idle(), tmp_path)
            summary = (cell / "summary.json").read_bytes()
        finally:
            first.resume.set()
        with pytest.raises(RuntimeError, match="moved or replaced"):
            ongoing.result(timeout=WAIT_S)
    assert (cell / "summary.json").read_bytes() == summary
    assert _bench(_idle(), tmp_path) == second
    _assert_consistent(cell)


def test_a_link_that_leads_nowhere_is_not_reported_as_a_writer(tmp_path: Path) -> None:
    (tmp_path / "solo-seed11").symlink_to(tmp_path / "gone", target_is_directory=True)
    with pytest.raises(ValueError, match="leads nowhere"):
        _bench(_idle(), tmp_path)


def test_a_plan_too_large_for_the_open_file_limit_says_so(tmp_path: Path, monkeypatch) -> None:
    def full(*_a: Any, **_k: Any) -> Any:
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(bench, "Reservation", full)
    with pytest.raises(OSError, match="one open file per cell"):
        _bench(_idle(), tmp_path)
