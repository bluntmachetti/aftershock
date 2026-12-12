"""One execution owns an output directory at a time.

Two writers that choose the same destination, in two threads or two processes, are
ordered by a reservation taken before either looks at the directory: one is refused
and the other's evidence is what stays. Nothing here sleeps: the writers are held and
released with events and pipes, so each interleaving is the one the test names.
"""

from __future__ import annotations

import argparse
import errno
import gc
import hashlib
import json
import queue
import signal
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from aftershock.cli import main
from aftershock.commands import live_pilot
from aftershock.enterprise_llm.probe import reference_probe_provider
from aftershock.kernel import recorder as recorder_module
from aftershock.kernel.recorder import Recorder
from aftershock.llm.provider import ChatResult, MockProvider
from aftershock.runner import run_domain
from aftershock.studies import enterprise_owner_loss as ent_study
from aftershock.studies import owner_loss as town_study
from aftershock.studies import playbook_enterprise as playbook_study

WAIT_S = 30


def _tree(folder: Path) -> dict[str, str]:
    return {
        path.relative_to(folder).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(folder.rglob("*")) if path.is_file()
    }


def _reservation(directory: Path, **kwargs: object):
    return recorder_module.Reservation(directory, **kwargs)


def _busy() -> type[Exception]:
    return recorder_module.DestinationBusy


# --- the reservation ------------------------------------------------------------------------


def test_a_directory_is_reserved_by_one_holder_at_a_time(tmp_path: Path) -> None:
    target = tmp_path / "runs" / "one"
    first = _reservation(target)
    assert target.is_dir() and first.held and first.created
    with pytest.raises(_busy()) as refused:
        _reservation(target)
    assert isinstance(refused.value, FileExistsError)
    first.release()
    assert not first.held
    with _reservation(target) as again:
        assert again.held
    first.release()  # releasing twice is harmless


def test_a_reserved_directory_that_was_never_written_to_leaves_nothing(tmp_path: Path) -> None:
    target = tmp_path / "a" / "b" / "c"
    with _reservation(target):
        assert target.is_dir()
    assert not (tmp_path / "a").exists(), "every directory the reservation made is gone"

    kept = tmp_path / "kept"
    kept.mkdir()
    with _reservation(kept) as hold:
        assert not hold.created
    assert kept.is_dir(), "a directory that was already there is never removed"

    used = tmp_path / "x" / "used"
    with _reservation(used):
        (used / "evidence.txt").write_text("kept")
    assert (used / "evidence.txt").read_text() == "kept"


def test_releasing_never_removes_a_directory_someone_else_holds(tmp_path: Path) -> None:
    out = tmp_path / "out"
    inner = _reservation(out / "runs" / "cell")  # makes out, out/runs and out/runs/cell
    outer = _reservation(out)                    # a pilot or a study takes the whole of out
    inner.release()                              # the inner one ends having written nothing
    assert out.is_dir() and outer.held and outer.still_names()
    assert not (out / "runs").exists(), "what nobody holds and nothing is in is still removed"
    with pytest.raises(_busy()):
        _reservation(out)
    outer.release()
    assert out.is_dir(), "the one that did not make the directory does not remove it"


def test_releasing_leaves_a_parent_that_another_process_holds(tmp_path: Path) -> None:
    out = tmp_path / "out"
    inner = _reservation(out / "runs" / "cell")
    other = _Child(HOLD_SCRIPT, out)
    try:
        other.until("held")
        inner.release()
        assert out.is_dir() and not (out / "runs").exists()
        with pytest.raises(_busy()):
            _reservation(out)
    finally:
        assert other.end() == 0


def test_a_reservation_that_is_refused_leaves_no_directory_it_made(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("not a directory")
    with pytest.raises(NotADirectoryError):
        _reservation(tmp_path / "file")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["file"]
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "link").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(ValueError, match="link"):
        _reservation(tmp_path / "link", follow_links=False)
    assert list(elsewhere.iterdir()) == []


def test_one_directory_under_two_names_is_one_reservation(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "real"
    target.mkdir()
    (tmp_path / "alias").symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    with _reservation(target):
        for other in (Path("real"), tmp_path / "alias" / "real", tmp_path / "x" / ".." / "real"):
            with pytest.raises(_busy()):
                _reservation(other)


def test_a_link_is_not_reserved_as_a_run_directory(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    link = tmp_path / "link"
    link.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(ValueError, match="link"):
        _reservation(link, follow_links=False)
    # An output directory named through a link is the directory it names.
    with _reservation(link) as hold, pytest.raises(_busy()):
        assert hold.held
        _reservation(elsewhere)


def test_a_reservation_that_is_dropped_without_release_is_released(tmp_path: Path) -> None:
    target = tmp_path / "dropped"
    target.mkdir()
    hold = _reservation(target)
    assert hold.held
    del hold
    gc.collect()
    with _reservation(target) as again:
        assert again.held


def test_without_os_locks_one_process_still_has_one_holder(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(recorder_module, "fcntl", None)
    target = tmp_path / "plain"
    with _reservation(target) as hold:
        assert hold.held
        with pytest.raises(_busy()):
            _reservation(target)
    with _reservation(target):
        pass
    assert not target.exists()


class _NoLocks:
    """``fcntl`` on a filesystem that keeps no lock on a directory."""

    LOCK_EX, LOCK_NB, LOCK_UN = 2, 4, 8

    def __init__(self, code: int) -> None:
        self._code = code
        self.asked = 0

    def flock(self, _fd: int, _operation: int) -> None:
        self.asked += 1
        raise OSError(self._code, "no locks here")


@pytest.mark.parametrize("code", [errno.ENOLCK, errno.EOPNOTSUPP, errno.EBADF, errno.EINVAL])
def test_a_filesystem_that_keeps_no_lock_does_not_stop_a_run(
        tmp_path: Path, monkeypatch, code: int) -> None:
    locks = _NoLocks(code)
    monkeypatch.setattr(recorder_module, "fcntl", locks)
    run = run_domain(seed=11, ticks=3, out_dir=tmp_path, run_id="same")
    assert run.manifest["ticks_completed"] == 3 and locks.asked == 1
    with _reservation(tmp_path / "same") as hold:
        assert hold.held
        with pytest.raises(_busy()):
            _reservation(tmp_path / "same")


def test_two_threads_racing_for_one_directory_have_one_winner(tmp_path: Path) -> None:
    target = tmp_path / "raced"
    start = threading.Barrier(8)
    release = threading.Event()
    outcomes: queue.Queue[bool] = queue.Queue()

    def take() -> None:
        start.wait(WAIT_S)
        try:
            hold = _reservation(target)
        except _busy():
            outcomes.put(False)
            return
        outcomes.put(True)
        # The winner holds until every thread has reported, so each of the others
        # made its attempt while the directory was held.
        release.wait(WAIT_S)
        hold.release()

    with ThreadPoolExecutor(8) as pool:
        futures = [pool.submit(take) for _ in range(8)]
        try:
            seen = [outcomes.get(timeout=WAIT_S) for _ in range(8)]
        finally:
            release.set()
        for future in futures:
            future.result(timeout=WAIT_S)
    assert seen.count(True) == 1, seen


# --- processes ------------------------------------------------------------------------------

HOLD_SCRIPT = """
import sys
from pathlib import Path
from aftershock.kernel.recorder import Reservation
hold = Reservation(Path(sys.argv[1]))
print("held", flush=True)
sys.stdin.readline()
hold.release()
print("released", flush=True)
sys.stdin.readline()
"""

RUN_SCRIPT = """
import sys
from pathlib import Path
from aftershock.runner import run_domain

def pause(setup):
    print("building", flush=True)
    sys.stdin.readline()
    return setup.agents

run = run_domain(seed=int(sys.argv[2]), ticks=3, out_dir=Path(sys.argv[1]), run_id="same",
                 agent_factory=pause, overwrite=sys.argv[3] == "overwrite")
print("done", run.manifest["seed"], flush=True)
"""

PILOT_SCRIPT = """
import argparse
import sys
from aftershock.commands import live_pilot
from aftershock.enterprise_llm.probe import reference_probe_provider

def factory(_timeout):
    print("provider", flush=True)
    sys.stdin.readline()
    return reference_probe_provider("peer")

live_pilot.PROVIDER_FACTORY = factory
parser = argparse.ArgumentParser()
live_pilot.register(parser.add_subparsers())
args = parser.parse_args(["live-pilot", "--out", sys.argv[1], "--arms", "D",
                          "--max-usd", "1", "--max-calls", "500"])
plan = live_pilot.build_plan(args)
pre = live_pilot.run_preflight(plan)
print("exit", live_pilot.run_live(plan, pre, args), flush=True)
"""


class _Child:
    """Another process, stepped through a pipe."""

    def __init__(self, script: str, *argv: object) -> None:
        self.proc = subprocess.Popen(  # noqa: S603 - this interpreter, a script from this file
            [sys.executable, "-c", script, *map(str, argv)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def until(self, prefix: str) -> str:
        """The next line that starts with ``prefix``; fails if the process ends first."""
        assert self.proc.stdout is not None
        while True:
            line = self.proc.stdout.readline()
            if not line:
                self.proc.wait(WAIT_S)
                raise AssertionError(
                    f"the other process ended before printing {prefix!r}: "
                    f"{self.proc.stderr.read() if self.proc.stderr else ''}")
            if line.startswith(prefix):
                return line.strip()

    def go(self) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write("\n")
        self.proc.stdin.flush()

    def end(self) -> int:
        try:
            self.proc.communicate("\n", timeout=WAIT_S)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.communicate()
            raise
        return self.proc.returncode

    def kill(self) -> None:
        self.proc.send_signal(signal.SIGKILL)
        self.proc.wait(WAIT_S)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None:
                stream.close()


def test_a_directory_another_process_holds_is_refused_until_it_lets_go(tmp_path: Path) -> None:
    target = tmp_path / "shared"
    target.mkdir()
    other = _Child(HOLD_SCRIPT, target)
    try:
        other.until("held")
        with pytest.raises(_busy()):
            _reservation(target)
        other.go()
        other.until("released")
        with _reservation(target) as hold:
            assert hold.held
    finally:
        assert other.end() == 0


def test_a_process_that_is_killed_holds_nothing_afterwards(tmp_path: Path) -> None:
    target = tmp_path / "shared"
    target.mkdir()
    other = _Child(HOLD_SCRIPT, target)
    other.until("held")
    with pytest.raises(_busy()):
        _reservation(target)
    other.kill()
    with _reservation(target) as hold:
        assert hold.held


@pytest.mark.parametrize("second_overwrites", [False, True])
def test_a_run_another_process_is_building_is_not_written_over(
        tmp_path: Path, second_overwrites: bool) -> None:
    other = _Child(RUN_SCRIPT, tmp_path, 11, "no")
    try:
        other.until("building")
        with pytest.raises(FileExistsError, match="another"):
            run_domain(seed=23, ticks=3, out_dir=tmp_path, run_id="same",
                       overwrite=second_overwrites, record_observations=True)
        other.go()
        assert other.until("done") == "done 11"
    finally:
        assert other.end() == 0
    folder = tmp_path / "same"
    manifest = json.loads((folder / "run.json").read_text())
    assert manifest["seed"] == 11 and manifest["ticks_completed"] == 3
    assert not (folder / "observations.ndjson").exists()
    # Afterwards the directory is a finished run like any other.
    with pytest.raises(FileExistsError, match="already holds a run"):
        run_domain(seed=23, ticks=3, out_dir=tmp_path, run_id="same")
    assert run_domain(seed=23, ticks=3, out_dir=tmp_path, run_id="same",
                      overwrite=True).manifest["seed"] == 23


def test_a_pilot_another_process_is_running_is_not_written_over(
        tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "pilot"
    other = _Child(PILOT_SCRIPT, out)
    try:
        other.until("provider")
        monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", _must_not_be_built)
        args, plan, pre = _planned(out)
        before = _tree(out)
        assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_REFUSED
        assert _tree(out) == before
        other.go()
        assert other.until("exit") == "exit 0"
    finally:
        assert other.end() == 0
    pilot = json.loads((out / "pilot.json").read_text())
    assert pilot["accepted_cells"] == 1 and pilot["stopped"] is None
    assert pilot["budget"]["calls"] == pilot["cells"][0]["recorded_model_calls"] > 0


# --- overlapping runs -----------------------------------------------------------------------


class _Paused:
    """An ``agent_factory`` that stops its run after the build until it is released."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.resume = threading.Event()

    def __call__(self, setup):
        self.entered.set()
        if not self.resume.wait(WAIT_S):
            raise TimeoutError("the test did not release the first writer")
        return setup.agents


@pytest.mark.parametrize(("first_overwrites", "second_overwrites"),
                         [(False, False), (False, True), (True, False), (True, True)])
def test_of_two_overlapping_runs_one_is_refused_and_the_other_is_whole(
        tmp_path: Path, first_overwrites: bool, second_overwrites: bool) -> None:
    paused = _Paused()

    def run(seed: int, **kwargs: object) -> int | None:
        try:
            return run_domain(seed=seed, out_dir=tmp_path, run_id="same", ticks=3,
                              **kwargs).manifest["seed"]
        except FileExistsError:
            return None

    with ThreadPoolExecutor(1) as pool:
        slow = pool.submit(run, 11, agent_factory=paused, overwrite=first_overwrites)
        try:
            assert paused.entered.wait(WAIT_S)
            fast = run(23, record_observations=True, overwrite=second_overwrites)
            saved = _tree(tmp_path / "same") if fast is not None else None
        finally:
            paused.resume.set()
        winners = [seed for seed in (fast, slow.result(timeout=WAIT_S)) if seed is not None]
    folder = tmp_path / "same"
    manifest = json.loads((folder / "run.json").read_text())
    assert winners == [manifest["seed"]], (
        f"writers that succeeded: {winners}; the run on disk has seed {manifest['seed']}; "
        f"observations present: {(folder / 'observations.ndjson').exists()}")
    assert manifest["ticks_completed"] == 3
    assert manifest["files"] == {
        name: digest for name, digest in _tree(folder).items() if name != "run.json"}
    if saved is not None:
        assert saved == _tree(folder)


def test_a_finished_run_is_still_replaced_on_request_and_refused_otherwise(tmp_path: Path) -> None:
    first = run_domain(seed=11, ticks=3, out_dir=tmp_path, run_id="same", record_observations=True)
    with pytest.raises(FileExistsError, match="already holds a run"):
        run_domain(seed=23, ticks=3, out_dir=tmp_path, run_id="same")
    assert _tree(first.run_dir)["run.json"] == hashlib.sha256(
        (first.run_dir / "run.json").read_bytes()).hexdigest()
    second = run_domain(seed=23, ticks=3, out_dir=tmp_path, run_id="same", overwrite=True)
    assert second.manifest["seed"] == 23
    assert not (second.run_dir / "observations.ndjson").exists()


class _Stop(BaseException):
    """A stop signal that is not an error, as the budget's ``RunStopped`` is."""


@pytest.mark.parametrize("interruption", [KeyboardInterrupt(), _Stop()])
def test_an_interrupted_run_lets_go_of_its_directory(
        tmp_path: Path, interruption: BaseException) -> None:
    # The engine does not let an ordinary error of a tick listener end a run, so the
    # interruptions are the two kinds that do: Ctrl-C and a stop signal.
    def stop(record, _world) -> None:
        if record.tick == 1:
            raise interruption

    with pytest.raises(type(interruption)):
        run_domain(seed=11, ticks=3, out_dir=tmp_path, run_id="same", tick_listener=stop)
    folder = tmp_path / "same"
    manifest = json.loads((folder / "run.json").read_text())
    assert "ticks_completed" not in manifest, "the interrupted run is there, unfinished"
    with _reservation(folder) as hold:
        assert hold.held and not hold.created
    # A retry is treated as any second run into that directory: refused, or told to replace.
    with pytest.raises(FileExistsError, match="already holds a run"):
        run_domain(seed=11, ticks=3, out_dir=tmp_path, run_id="same")
    again = run_domain(seed=11, ticks=3, out_dir=tmp_path, run_id="same", overwrite=True)
    assert again.manifest["ticks_completed"] == 3 and again.problems == []


def test_a_run_refused_before_its_first_tick_leaves_no_directory(tmp_path: Path) -> None:
    def wrong_seats(setup):
        return {}

    with pytest.raises(ValueError, match="agent_factory"):
        run_domain(seed=11, ticks=3, out_dir=tmp_path / "out", run_id="same",
                   agent_factory=wrong_seats)
    assert not (tmp_path / "out").exists()
    assert run_domain(seed=11, ticks=3, out_dir=tmp_path / "out",
                      run_id="same").manifest["ticks_completed"] == 3


def test_a_run_directory_replaced_while_the_run_is_built_is_not_written_to(tmp_path: Path) -> None:
    run_domain(seed=11, ticks=3, out_dir=tmp_path, run_id="same")
    folder = tmp_path / "same"

    def swap(setup):
        folder.rename(tmp_path / "moved")
        folder.mkdir()
        (folder / "theirs.txt").write_text("not this run's")
        return setup.agents

    with pytest.raises(ValueError, match="no longer the directory"):
        run_domain(seed=23, ticks=3, out_dir=tmp_path, run_id="same", overwrite=True,
                   agent_factory=swap)
    assert [p.name for p in folder.iterdir()] == ["theirs.txt"]
    assert json.loads((tmp_path / "moved" / "run.json").read_text())["seed"] == 11


def test_a_run_uses_the_reservation_it_is_lent_and_does_not_end_it(tmp_path: Path) -> None:
    with _reservation(tmp_path / "same", follow_links=False) as hold:
        run = run_domain(seed=11, ticks=3, out_dir=tmp_path, run_id="same", reservation=hold)
        assert run.manifest["ticks_completed"] == 3
        assert hold.held, "the run does not release a hold that is its caller's"
        with pytest.raises(FileExistsError, match="another"):
            run_domain(seed=23, ticks=3, out_dir=tmp_path, run_id="same", overwrite=True)
        with pytest.raises(ValueError, match="reservation"):
            run_domain(seed=23, ticks=3, out_dir=tmp_path, run_id="other", reservation=hold)
        assert not (tmp_path / "other").exists()
    assert json.loads((tmp_path / "same" / "run.json").read_text())["seed"] == 11
    with pytest.raises(ValueError, match="reservation"):
        run_domain(seed=23, ticks=3, out_dir=tmp_path, run_id="same", overwrite=True,
                   reservation=hold)
    assert json.loads((tmp_path / "same" / "run.json").read_text())["seed"] == 11


# --- recorders ------------------------------------------------------------------------------


def test_two_recorders_never_write_one_run_directory_at_once(tmp_path: Path) -> None:
    first = Recorder(tmp_path, "run", {"run_id": "run", "writer": 1})
    with pytest.raises(FileExistsError, match="another"):
        Recorder(tmp_path, "run", {"run_id": "run", "writer": 2})
    assert json.loads((tmp_path / "run" / "run.json").read_text())["writer"] == 1
    first.close()
    with pytest.raises(FileExistsError, match="already holds a run"):
        Recorder(tmp_path, "run", {"run_id": "run", "writer": 3}, exist_ok=False)
    Recorder(tmp_path, "run", {"run_id": "run", "writer": 4}).close()
    assert json.loads((tmp_path / "run" / "run.json").read_text())["writer"] == 4


def test_a_recorder_writes_under_the_reservation_it_is_given(tmp_path: Path) -> None:
    with _reservation(tmp_path / "run") as hold:
        recorder = Recorder(tmp_path, "run", {"run_id": "run"}, reservation=hold)
        recorder.close()
        assert hold.held, "closing the recorder does not end a reservation it was lent"
        with pytest.raises(ValueError, match="reservation"):
            Recorder(tmp_path, "other", {"run_id": "other"}, reservation=hold)
    assert not (tmp_path / "other").exists()
    released = _reservation(tmp_path / "late")
    released.release()
    with pytest.raises(ValueError, match="reservation"):
        Recorder(tmp_path, "late", {"run_id": "late"}, reservation=released)


# --- the Town study's runs ------------------------------------------------------------------


def test_of_two_overlapping_study_cells_one_is_refused_and_the_other_is_whole(
        tmp_path: Path) -> None:
    spec = town_study.main_spec("A", "present", 37, 4, None)
    entered, resume = threading.Event(), threading.Event()

    def pause(_spec, agents):
        entered.set()
        if not resume.wait(WAIT_S):
            raise TimeoutError("the test did not release the first writer")
        return agents

    def execute(**kwargs: object) -> bool:
        try:
            town_study.execute(spec, tmp_path, **kwargs)
        except FileExistsError:
            return False
        return True

    with ThreadPoolExecutor(1) as pool:
        slow = pool.submit(execute, wrapper=pause)
        try:
            assert entered.wait(WAIT_S)
            fast = execute()
            saved = _tree(tmp_path) if fast else None
        finally:
            resume.set()
        outcomes = [fast, slow.result(timeout=WAIT_S)]
    assert outcomes.count(True) == 1, outcomes
    run_dir = tmp_path / spec.group / spec.name
    manifest = json.loads((run_dir / "run.json").read_text())
    assert manifest["files"] == {
        name: digest for name, digest in _tree(run_dir).items() if name != "run.json"}
    if saved is not None:
        assert saved == _tree(tmp_path)
    with pytest.raises(FileExistsError):
        town_study.execute(spec, tmp_path)


def test_a_study_cell_under_a_file_is_reported_as_what_it_is(tmp_path: Path) -> None:
    spec = town_study.main_spec("A", "present", 37, 4, None)
    (tmp_path / spec.group).write_text("a file where the runs should go")
    with pytest.raises(NotADirectoryError):
        town_study.execute(spec, tmp_path)


def test_a_study_that_overwrites_does_not_delete_a_run_that_is_being_written(
        tmp_path: Path) -> None:
    out = tmp_path / "study"
    (out / "runs" / "finished").mkdir(parents=True)
    (out / "runs" / "finished" / "run.json").write_text("{}")
    (out / "gates.json").write_text("{}")  # an earlier study's output
    writer = Recorder(out / "runs", "being-written", {"run_id": "being-written"})
    try:
        before = _tree(out)
        with pytest.raises(FileExistsError, match="another"):
            town_study.run_study(town_study.StudyConfig(
                out=out, seeds=(37,), ticks=4, only="gates", overwrite=True,
                log=lambda _s: None))
        assert _tree(out) == before, "refused before anything of the earlier output is cleared"
    finally:
        writer.close()
    # With nothing being written there, the same request clears the output and runs.
    town_study.run_study(town_study.StudyConfig(
        out=out, seeds=(37,), ticks=10, only="gates", overwrite=True, log=lambda _s: None))
    assert not (out / "runs" / "being-written").exists()
    assert not (out / "runs" / "finished").exists()


def test_a_study_that_overwrites_does_not_delete_a_run_that_starts_while_it_clears(
        tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "study"
    (out / "runs" / "finished").mkdir(parents=True)
    (out / "runs" / "finished" / "run.json").write_text("{}")
    (out / "gates.json").write_text("{}")
    started: list[Recorder] = []
    rmtree = town_study.shutil.rmtree

    def starts_a_run_first(path, *a: object, **k: object) -> None:
        if not started:  # the study has looked; another execution begins a run now
            started.append(Recorder(out / "runs", "new-run", {"run_id": "new-run"}))
        rmtree(path, *a, **k)

    monkeypatch.setattr(town_study.shutil, "rmtree", starts_a_run_first)
    try:
        with pytest.raises(FileExistsError, match="while"):
            town_study.run_study(town_study.StudyConfig(
                out=out, seeds=(37,), ticks=4, only="gates", overwrite=True,
                log=lambda _s: None))
        assert (out / "runs" / "new-run" / "run.json").is_file()
    finally:
        for recorder in started:
            recorder.close()


def test_a_study_that_overwrites_does_not_take_away_a_group_someone_holds(
        tmp_path: Path, monkeypatch) -> None:
    group = tmp_path / "study" / "runs"
    (group / "finished").mkdir(parents=True)
    (group / "finished" / "run.json").write_text("{}")
    taken: list[object] = []
    refused: list[Exception] = []
    rmtree = town_study.shutil.rmtree

    def someone_asks_first(path, *a: object, **k: object) -> None:
        try:
            taken.append(_reservation(group))
        except _busy() as busy:
            refused.append(busy)
        rmtree(path, *a, **k)

    monkeypatch.setattr(town_study.shutil, "rmtree", someone_asks_first)
    town_study._prepare_out(town_study.StudyConfig(
        out=tmp_path / "study", seeds=(37,), ticks=4, overwrite=True))
    assert refused and not taken, "the group is held while it is cleared"
    assert not group.exists()


def test_a_study_whose_group_is_a_link_is_refused_at_the_command_line(
        tmp_path: Path, monkeypatch, capsys) -> None:
    out, elsewhere = tmp_path / "study", tmp_path / "elsewhere"
    out.mkdir()
    elsewhere.mkdir()
    (elsewhere / "kept").write_text("kept")
    (out / "runs").symlink_to(elsewhere, target_is_directory=True)
    code = _cli(monkeypatch, "study", "owner-loss", "--out", str(out), "--seeds", "37",
                "--ticks", "4", "--overwrite")
    assert code == 2 and "link" in capsys.readouterr().err
    assert (elsewhere / "kept").is_file() and (out / "runs").is_symlink()


@pytest.mark.parametrize("occupant", ["directory", "file", "link"])
def test_a_study_cell_is_never_run_into_something_that_is_already_there(
        tmp_path: Path, occupant: str) -> None:
    spec = town_study.main_spec("A", "present", 37, 4, None)
    place = tmp_path / spec.group / spec.name
    place.parent.mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    if occupant == "directory":
        place.mkdir()
        (place / "run.json").write_text("{}")
    elif occupant == "file":
        place.write_text("not a run")
    else:
        place.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    before = _tree(tmp_path)
    with pytest.raises(FileExistsError):
        town_study.execute(spec, tmp_path)
    assert _tree(tmp_path) == before and list((tmp_path / "elsewhere").iterdir()) == []


def test_an_empty_directory_is_not_a_run_in_the_way(tmp_path: Path, monkeypatch) -> None:
    """What a writer that lost the race for a new directory leaves: the directory it
    made, empty, now another's. The one that holds it goes on; nobody is locked out."""
    spec = town_study.main_spec("A", "present", 37, 4, None)
    (tmp_path / spec.group / spec.name).mkdir(parents=True)
    run_dir = town_study.execute(spec, tmp_path)
    assert json.loads((run_dir / "run.json").read_text())["ticks_completed"] == 4

    out = tmp_path / "pilot"
    args, plan, pre = _planned(out)
    (out / "runs" / plan["cells"][0]["run_id"]).mkdir(parents=True)
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY",
                        lambda _timeout: reference_probe_provider("peer"))
    assert live_pilot.live_refusals(plan, pre, out) == []
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_OK
    assert json.loads((out / "pilot.json").read_text())["accepted_cells"] == 1


def _cli(monkeypatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["aftershock", *argv])
    try:
        return int(main() or 0)
    except SystemExit as exc:
        return int(exc.code or 0)


def test_a_town_run_into_a_directory_that_is_being_written_is_an_error_not_a_crash(
        tmp_path: Path, monkeypatch, capsys) -> None:
    writer = Recorder(tmp_path, "seed7-scripted", {"run_id": "seed7-scripted", "writer": 1})
    try:
        assert _cli(monkeypatch, "run", "--seed", "7", "--ticks", "2", "--arm", "scripted",
                    "--out", str(tmp_path), "--quiet") == 1
    finally:
        writer.close()
    assert "another run" in capsys.readouterr().err
    assert json.loads((tmp_path / "seed7-scripted" / "run.json").read_text())["writer"] == 1
    assert _cli(monkeypatch, "run", "--seed", "7", "--ticks", "2", "--arm", "scripted",
                "--out", str(tmp_path), "--quiet") == 0


@pytest.mark.parametrize("study", ["owner-loss", "owner-loss-enterprise", "playbook-enterprise"])
def test_the_study_command_says_that_the_directory_is_in_use(
        tmp_path: Path, monkeypatch, capsys, study: str) -> None:
    out = tmp_path / "study"
    with _reservation(out):
        assert _cli(monkeypatch, "study", study, "--out", str(out), "--overwrite") == 2
    message = capsys.readouterr().err
    assert "another study" in message and "--overwrite" not in message
    assert not out.exists()


# --- whole studies --------------------------------------------------------------------------


def _town(out: Path) -> object:
    return town_study.run_study(town_study.StudyConfig(
        out=out, seeds=(37,), ticks=10, only="gates", overwrite=True, log=lambda _s: None))


def _enterprise(out: Path) -> object:
    return ent_study.run_study(out, seeds=(11,), scenarios=("integrity-shared",), overwrite=True)


def _playbook(out: Path) -> object:
    return playbook_study.run_study(out, seeds=(11,), overwrite=True)


@pytest.mark.parametrize("study", [_town, _enterprise, _playbook])
def test_a_study_does_not_replace_the_output_of_one_that_is_still_running(
        tmp_path: Path, study) -> None:
    out = tmp_path / "study"
    (out / "runs" / "earlier").mkdir(parents=True)
    (out / "runs" / "earlier" / "run.json").write_text("{}")
    (out / "results.json").write_text("{}")
    before = _tree(out)
    with _reservation(out):  # the study that is still running
        with pytest.raises(FileExistsError, match="another"):
            study(out)
        assert _tree(out) == before


# --- overlapping pilots ---------------------------------------------------------------------


def _must_not_be_built(_timeout: float) -> None:
    raise AssertionError("a refused pilot builds no provider")


def _args(out: Path, **overrides: object) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    live_pilot.register(parser.add_subparsers())
    args = parser.parse_args(["live-pilot", "--out", str(out), "--arms", "D",
                              "--max-usd", "1", "--max-calls", "500"])
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def _planned(out: Path, **overrides: object):
    args = _args(out, **overrides)
    plan = live_pilot.build_plan(args)
    pre = live_pilot.run_preflight(plan)
    assert pre["ok"]
    return args, plan, pre


def test_of_two_overlapping_pilots_one_is_refused_and_the_summary_is_the_others(
        tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "pilot"
    entered, resume = threading.Event(), threading.Event()

    def factory(_timeout: float):
        if threading.current_thread().name.startswith("paused"):
            entered.set()
            if not resume.wait(WAIT_S):
                raise TimeoutError("the test did not release the first pilot")
        return reference_probe_provider("peer")

    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", factory)
    args, plan, pre = _planned(out)

    with ThreadPoolExecutor(1, thread_name_prefix="paused") as pool:
        slow = pool.submit(live_pilot.run_live, plan, pre, args)
        try:
            assert entered.wait(WAIT_S)
            fast = live_pilot.run_live(plan, pre, args)
            saved = (out / "pilot.json").read_bytes() if fast == 0 else None
        finally:
            resume.set()
        statuses = (fast, slow.result(timeout=WAIT_S))
    assert sorted(statuses) == [live_pilot.EXIT_OK, live_pilot.EXIT_REFUSED], statuses
    final = (out / "pilot.json").read_bytes()
    summary = json.loads(final)
    assert summary["accepted_cells"] == 1 and summary["stopped"] is None, (
        f"exit codes {statuses}; stored calls {summary['budget']['calls']}; "
        f"stored stop reason {summary['stopped']}")
    assert summary["budget"]["calls"] == summary["cells"][0]["recorded_model_calls"] > 0
    if saved is not None:
        assert final == saved
    # The pilot that was refused is refused again: the record there is the other's.
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", _must_not_be_built)
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_REFUSED
    assert (out / "pilot.json").read_bytes() == final


def test_a_pilot_refused_for_a_busy_destination_writes_and_calls_nothing(
        tmp_path: Path, monkeypatch, capsys) -> None:
    out = tmp_path / "pilot"
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", _must_not_be_built)
    args, plan, pre = _planned(out)
    with _reservation(out):
        assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_REFUSED
        assert list(out.iterdir()) == []
    assert "another" in capsys.readouterr().err
    assert not out.exists()


def test_a_pilot_that_cannot_build_its_provider_leaves_no_directory(
        tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "pilot"

    def unavailable(_timeout: float) -> None:
        raise RuntimeError("no provider")

    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", unavailable)
    args, plan, pre = _planned(out)
    with pytest.raises(RuntimeError, match="no provider"):
        live_pilot.run_live(plan, pre, args)
    assert not out.exists()


class _InterruptedAt:
    """The pilot's provider, interrupted (as by Ctrl-C) on one of its calls."""

    def __init__(self, at_call: int) -> None:
        self._inner = reference_probe_provider("peer")
        self._at_call = at_call
        self.calls = 0

    async def chat(self, **kwargs: object):
        self.calls += 1
        if self.calls == self._at_call:
            raise KeyboardInterrupt
        return await self._inner.chat(**kwargs)

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


def test_an_interrupted_pilot_records_what_it_spent_and_is_not_retried_in_place(
        tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "pilot"
    provider = _InterruptedAt(at_call=7)
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", lambda _timeout: provider)
    args, plan, pre = _planned(out)
    with pytest.raises(KeyboardInterrupt):
        live_pilot.run_live(plan, pre, args)
    summary = json.loads((out / "pilot.json").read_text())
    cell = summary["cells"][0]
    assert summary["accepted_cells"] == 0 and summary["completed_cells"] == 0
    assert "interrupted" in summary["stopped"] and "KeyboardInterrupt" in summary["stopped"]
    assert cell["status"] == "interrupted" and cell["accepted"] is False
    # Every call that left for the provider is in the account, the interrupted one too.
    assert summary["budget"]["calls"] == cell["provider_calls"] == provider.calls == 7
    assert summary["budget"]["usd"] > 0
    with _reservation(out) as hold:
        assert hold.held, "an interrupted pilot holds nothing"
    # A retry into the same directory is refused, and the account stays as it was.
    before = _tree(out)
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", _must_not_be_built)
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_REFUSED
    assert _tree(out) == before


class _PerCell:
    """Answers as the scripted reference seat would, one policy per cell in plan order.

    A new cell starts when a seat is shown tick 0 again; ``on_cell`` is then told its
    index, before the first answer of that cell.
    """

    def __init__(self, policies: list[str], on_cell=None) -> None:
        self._policies = list(policies)
        self._index = -1
        self._probe: MockProvider | None = None
        self._tick0_roles: set[str] = set()
        self._on_cell = on_cell
        self.calls = 0

    async def chat(self, **kwargs: object) -> ChatResult:
        user = str(kwargs["user"])
        role = user.split("  ROLE ")[1].split(" ")[0]
        if user.startswith("TICK 0 "):
            if self._probe is None or role in self._tick0_roles:
                self._index += 1
                self._tick0_roles = set()
                self._probe = reference_probe_provider(self._policies[self._index])
                if self._on_cell is not None:
                    self._on_cell(self._index)
            self._tick0_roles.add(role)
        assert self._probe is not None
        self.calls += 1
        return await self._probe.chat(**kwargs)  # type: ignore[arg-type]


def _foreign_run(cell: dict, out: Path, *, overwrite: bool) -> str:
    """Another writer aiming a run at one of the pilot's cells; what became of it."""
    outcome: list[str] = []

    def attempt() -> None:
        try:
            run_domain(domain=live_pilot.DOMAIN, scenario=cell["scenario"],
                       controller=live_pilot.CONTROLLER, seed=cell["seed"], ticks=3,
                       out_dir=out / "runs", run_id=cell["run_id"], options=cell["options"],
                       overwrite=overwrite)
        except FileExistsError as refused:
            outcome.append(f"refused: {refused}")
        else:
            outcome.append("written")

    thread = threading.Thread(target=attempt)
    thread.start()
    thread.join(WAIT_S)
    return outcome[0] if outcome else "did not finish"


def test_a_pilot_holds_every_planned_cell_until_its_summary_is_written(
        tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "pilot"
    args, plan, pre = _planned(out, arms="C,D")
    first, second = plan["cells"]
    seen: dict[str, object] = {}

    def as_the_second_cell_starts(index: int) -> None:
        if index != 1:
            return
        # The first cell is finished and accepted; the second is being written.
        seen["finished"] = _tree(out / "runs" / first["run_id"])
        seen["during"] = [_foreign_run(cell, out, overwrite=True) for cell in (first, second)]

    provider = _PerCell(["commander", "peer"], on_cell=as_the_second_cell_starts)

    def factory(_timeout: float) -> _PerCell:
        # Built only after every destination is reserved: the pilot's directory and
        # the run directory of each planned cell, started or not.
        seen["before"] = [_foreign_run(cell, out, overwrite=flag)
                          for cell in (first, second) for flag in (False, True)]
        return provider

    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", factory)
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_OK
    for when in ("before", "during"):
        assert all(o.startswith("refused") and "another" in o for o in seen[when]), seen
    summary = json.loads((out / "pilot.json").read_text())
    assert summary["accepted_cells"] == 2 and summary["stopped"] is None
    assert _tree(out / "runs" / first["run_id"]) == seen["finished"]
    # When the pilot has ended its cells are finished runs like any other.
    for cell in (first, second):
        with _reservation(out / "runs" / cell["run_id"]) as hold:
            assert hold.held and not hold.created


def test_a_cell_the_pilot_never_started_leaves_no_directory(tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "pilot"
    args, plan, pre = _planned(out, arms="C,D", max_calls=30)
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY",
                        lambda _timeout: _PerCell(["commander", "peer"]))
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_STOPPED
    summary = json.loads((out / "pilot.json").read_text())
    assert [c["status"] for c in summary["cells"]] == ["aborted"]
    assert summary["budget"]["calls"] == 30
    started, never = (out / "runs" / cell["run_id"] for cell in plan["cells"])
    assert (started / "aborted.json").is_file() and not never.exists()



def test_an_interruption_is_not_lost_when_the_summary_cannot_be_written(
        tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "pilot"
    provider = _InterruptedAt(at_call=5)
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", lambda _timeout: provider)
    args, plan, pre = _planned(out)
    write_text = Path.write_text

    def disk_full(self: Path, *a: object, **k: object) -> int:
        if self.name.startswith("pilot.json"):
            write_text(self, "{", encoding="utf-8")
            raise OSError(errno.ENOSPC, "No space left on device")
        return write_text(self, *a, **k)

    monkeypatch.setattr(Path, "write_text", disk_full)
    with pytest.raises(KeyboardInterrupt) as raised:
        live_pilot.run_live(plan, pre, args)
    assert isinstance(raised.value.__cause__, OSError), "what went wrong with the summary is kept"
    assert sorted(p.name for p in out.iterdir()) == ["runs"], "no half-written summary is left"


def test_a_summary_that_cannot_be_written_leaves_no_partial_file(
        tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "pilot"
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY",
                        lambda _timeout: reference_probe_provider("peer"))
    args, plan, pre = _planned(out)
    write_text = Path.write_text

    def disk_full(self: Path, *a: object, **k: object) -> int:
        if self.name.startswith("pilot.json"):
            write_text(self, "{", encoding="utf-8")
            raise OSError(errno.ENOSPC, "No space left on device")
        return write_text(self, *a, **k)

    monkeypatch.setattr(Path, "write_text", disk_full)
    with pytest.raises(OSError, match="No space"):
        live_pilot.run_live(plan, pre, args)
    assert sorted(p.name for p in out.iterdir()) == ["runs"]


def test_a_run_that_fails_inside_a_pilots_directory_does_not_take_it_away(
        tmp_path: Path, monkeypatch) -> None:
    """A run aimed inside ``out`` makes ``out`` and fails before it writes; meanwhile a
    pilot has reserved ``out``. The failed run tidies away what it made, but not the
    directory the pilot holds, so a second pilot still finds it held."""
    out = tmp_path / "pilot"
    args, plan, pre = _planned(out)
    cell = plan["cells"][0]
    building, fail = threading.Event(), threading.Event()
    looking, look = threading.Event(), threading.Event()
    providing, provide = threading.Event(), threading.Event()

    def fails_before_writing(_setup):
        building.set()
        fail.wait(WAIT_S)
        raise RuntimeError("the foreign run fails before it writes")

    def foreign() -> str:
        try:
            run_domain(domain=live_pilot.DOMAIN, scenario=cell["scenario"],
                       controller=live_pilot.CONTROLLER, seed=99, ticks=3,
                       out_dir=out / "runs", run_id="foreign", options=cell["options"],
                       agent_factory=fails_before_writing)
        except RuntimeError as failure:
            return str(failure)
        return "ran"

    conflicts = live_pilot.destination_conflicts

    def paused_look(*a: object) -> list[str]:
        if threading.current_thread().name.startswith("first"):
            looking.set()
            look.wait(WAIT_S)
        return conflicts(*a)

    def factory(_timeout: float):
        if threading.current_thread().name.startswith("first"):
            providing.set()
            provide.wait(WAIT_S)
        return reference_probe_provider("peer")

    monkeypatch.setattr(live_pilot, "destination_conflicts", paused_look)
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", factory)
    with ThreadPoolExecutor(1, thread_name_prefix="foreign") as runs, \
            ThreadPoolExecutor(1, thread_name_prefix="first") as pilots:
        try:
            failing = runs.submit(foreign)
            assert building.wait(WAIT_S)       # the foreign run made out/ and holds its run
            first = pilots.submit(live_pilot.run_live, plan, pre, args)
            assert looking.wait(WAIT_S)        # the first pilot holds out/
            fail.set()
            assert "fails before it writes" in failing.result(timeout=WAIT_S)
            assert out.is_dir() and not (out / "runs").exists()
            look.set()
            assert providing.wait(WAIT_S)      # the first pilot is about to run its cell
            second = live_pilot.run_live(plan, pre, args)
        finally:
            for event in (fail, look, provide):
                event.set()
        assert second == live_pilot.EXIT_REFUSED
        assert first.result(timeout=WAIT_S) == live_pilot.EXIT_OK
    summary = json.loads((out / "pilot.json").read_text())
    assert summary["accepted_cells"] == 1 and summary["stopped"] is None
