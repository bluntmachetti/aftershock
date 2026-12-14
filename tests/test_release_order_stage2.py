"""Stage 2 of the release-order study: what it refuses, every verdict, and whole runs."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from aftershock.studies.release_order import stage2, study
from aftershock.studies.release_order.__main__ import main

GATED = study.GATED
SEEDS = tuple(range(100, 140))


def row(condition: str = GATED[0], seed: int = 100, gain: int = 10, **changes: Any
        ) -> dict[str, Any]:
    """A made-up finished cell: 100 eligible orders, so one order is one point."""
    return {"condition": condition, "seed": seed, "distrust": [], "eligible": 100,
            "original_on_time": 50, "on_time": 50 + gain, "unsafe": False,
            "original_unsafe": False, "eligible_unfinished": 0,
            "original_eligible_unfinished": 0, "missed_limits": [], "slots_fell_at": [],
            "limits": {"met": 60, "missed": 0, "open": 0, "never_set": 0,
                       "tested": 60},
            "candidates_expired": 3, "files_identical": False, "to_late": [],
            "measures": {"lateness": {"total": 7, "worst": 5}},
            "original_measures": {"lateness": {"total": 4, "worst": 3}}, **changes}


def rows(gains: list[int], condition: str = GATED[0]) -> list[dict[str, Any]]:
    return [row(condition, 100 + i, g) for i, g in enumerate(gains)]


# --- verdicts -------------------------------------------------------------------------------


@pytest.mark.parametrize(("gains", "verdict"), [
    ([10] * 40, "pass"),
    ([3] * 40, "pass"),  # exactly on the line
    ([2] * 40, "not worthwhile"),
    ([0] * 40, "not worthwhile"),
    ([-5] * 40, "not worthwhile"),
    ([0, 7] * 20, "inconclusive"),  # mean above the line, bound below
    ([0, 5] * 20, "inconclusive"),  # mean below the line, upper bound above
])
def test_verdict_follows_the_bounds(gains: list[int], verdict: str) -> None:
    judged = stage2.judge(rows(gains), GATED[0], invalid=False)
    assert judged["verdict"] == verdict
    bounds = judged["gain_points"]
    assert bounds["lower"] <= bounds["mean"] <= bounds["upper"]


@pytest.mark.parametrize("gain", [10, 0])
@pytest.mark.parametrize("change", [{"unsafe": True}, {"missed_limits": [{"order_id": "o"}]}])
def test_one_safety_or_guard_failure_fails_the_condition(gain: int, change: dict) -> None:
    cells = rows([gain] * 40)
    cells[7].update(change)
    judged = stage2.judge(cells, GATED[0], invalid=False)
    assert judged["verdict"] == "fail"
    assert judged["seeds_unsafe"] + judged["seeds_with_a_missed_limit"] == [107]


def test_more_unfinished_on_one_seed_prevents_a_pass() -> None:
    cells = rows([10] * 40)
    cells[3]["eligible_unfinished"] = 1
    judged = stage2.judge(cells, GATED[0], invalid=False)
    assert judged["verdict"] == "inconclusive"
    assert judged["seeds_with_more_eligible_unfinished"] == [103]


def test_a_fall_in_slots_is_reported_and_does_not_decide() -> None:
    cells = rows([10] * 40)
    cells[3]["slots_fell_at"] = [9]
    judged = stage2.judge(cells, GATED[0], invalid=False)
    assert judged["verdict"] == "pass" and judged["seeds_where_slots_fell"] == [103]


def test_worse_seeds_and_orders_moved_to_late_are_listed() -> None:
    cells = rows([10] * 39 + [-1])
    cells[39]["to_late"] = [{"order_id": "o-1", "deadline": 4}]
    judged = stage2.judge(cells, GATED[0], invalid=False)
    assert judged["seeds_worse"] == [139]
    assert judged["moved_to_late"] == [{"seed": 139, "order_id": "o-1", "deadline": 4}]


def test_invalid_comes_before_every_other_verdict() -> None:
    cells = rows([10] * 40)
    cells[0]["unsafe"] = True
    assert stage2.judge(cells, GATED[0], invalid=True)["verdict"] == "invalid"
    assert stage2.judge([], GATED[0], invalid=False)["verdict"] == "invalid"


def test_the_bootstrap_is_fixed_by_the_condition() -> None:
    gains = [i ** 1.5 for i in range(40)]
    first = stage2.bootstrap(gains, GATED[0])
    assert first == stage2.bootstrap(gains, GATED[0]) != stage2.bootstrap(gains, GATED[1])


def test_missing_repeated_crashed_and_untrusted_cells_are_invalid() -> None:
    cells = [(GATED[0], s) for s in SEEDS]
    good = rows([10] * 40)
    assert stage2.invalid_reasons(cells, good) == []
    assert "made 0" in stage2.invalid_reasons(cells, good[1:])[0]
    assert "made 2" in stage2.invalid_reasons(cells, [*good, good[0]])[0]
    assert "planned 0" in stage2.invalid_reasons(cells, [*good, row(seed=999)])[0]
    crashed = [{"condition": GATED[0], "seed": 100, "crashed": "Traceback\nMemoryError"}]
    assert stage2.invalid_reasons(cells, crashed + good[1:]) == [
        f"{GATED[0]} seed 100: crashed: MemoryError"]
    for change in ({"distrust": ["verifier"]}, {"original_unsafe": True}):
        assert len(stage2.invalid_reasons(cells, [{**good[0], **change}, *good[1:]])) == 1


def test_controls() -> None:
    name = stage2.CONTROLS[0]
    same = row(name, gain=0, candidates_expired=0, files_identical=True)
    assert stage2.judge_controls([same], False)["verdict"] == "pass"
    assert stage2.judge_controls([row(name, gain=0)], False)["verdict"] == "pass"
    for bad in (row(name, gain=-1), {**same, "files_identical": False},
                {**same, "unsafe": True}):
        assert stage2.judge_controls([same, bad], False)["verdict"] == "fail"
    assert stage2.judge_controls([same], True)["verdict"] == "invalid"
    assert stage2.judge_controls([], False)["verdict"] == "invalid"


def test_the_reported_condition_is_shown_and_decides_nothing() -> None:
    (name,) = stage2.REPORTED
    assert name == "no-takeover"
    bad = [row(name, 100, -2, unsafe=True, missed_limits=[{"order_id": "o"}],
               eligible_unfinished=3, original_eligible_unfinished=1,
               to_late=[{"order_id": "o-1"}]), row(name, 101, 4)]
    shown = stage2.report_only(bad, name)
    assert "verdict" not in shown and shown["label"] == "reported, not gated"
    assert (shown["mean_gain_points"], shown["seeds_better"], shown["seeds_worse"]) == (
        1.0, 1, [100])
    assert shown["moved_to_late"] == [{"seed": 100, "order_id": "o-1"}]
    assert shown["eligible_unfinished"] == {"original": 1, "rule": 3}
    assert shown["lateness_total"] == {"original": 8, "rule": 14}
    assert shown["lateness_worst"] == {"original": 3, "rule": 5}
    assert stage2.safety(bad)[name] == {"unsafe": [100], "missed_limit": [100]}
    good = rows([10] * 40)
    assert stage2.judge(good + bad, GATED[0], False) == stage2.judge(good, GATED[0], False)
    control = [row(stage2.CONTROLS[0], gain=0)]
    assert stage2.judge_controls(control + bad, False) == stage2.judge_controls(control, False)
    assert stage2.report_only([], name)["mean_gain_points"] is None
    # An unsafe reported run is no reason for INVALID; one that cannot be trusted is.
    cells = [(name, 100), (name, 101)]
    assert stage2.invalid_reasons(cells, bad) == []
    assert stage2.invalid_reasons(cells, bad[:1])
    assert stage2.invalid_reasons(cells, [bad[0], {**bad[1], "distrust": ["x"]}])


@pytest.mark.parametrize(("first", "second", "controls", "expected"), [
    ("pass", "pass", "pass", "pass"), ("pass", "inconclusive", "pass", "not passed"),
    ("not worthwhile", "pass", "pass", "not passed"), ("pass", "fail", "pass", "fail"),
    ("pass", "pass", "fail", "fail"), ("invalid", "invalid", "invalid", "invalid"),
])
def test_overall_needs_everything(first: str, second: str, controls: str, expected: str) -> None:
    conditions = {GATED[0]: {"verdict": first}, GATED[1]: {"verdict": second}}
    assert stage2.overall(conditions, {"verdict": controls}) == expected


# --- what is refused ------------------------------------------------------------------------


def seed_file(path: Path, seeds: Any, **extra: Any) -> tuple[Path, str]:
    path.write_text(json.dumps({"seeds": seeds, "set": "made-up", "salt": "00", **extra}))
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def frozen() -> dict[str, Any]:
    now = stage2.identity()
    return {"code": now["code_sha256"], "rule": now["rule_sha256"],
            "allowance": now["waiting_allowance"]}


def test_a_request_that_is_not_the_frozen_one_runs_nothing(tmp_path: Path) -> None:
    good = seed_file(tmp_path / "s.json", [11])
    out = tmp_path / "out"
    for change in ({"code": "0" * 64}, {"rule": "0" * 64}, {"allowance": 2}):
        with pytest.raises(stage2.Refused, match="not the expected"):
            stage2.run_stage2(out, [good], **{**frozen(), **change}, rehearsal=True)
    with pytest.raises(stage2.Refused, match="not the expected"):
        stage2.run_stage2(out, [(good[0], "0" * 64)], **frozen(), rehearsal=True)
    assert not out.exists()
    out.mkdir()
    (out / "left.txt").write_text("x")
    with pytest.raises(stage2.Refused, match="not empty"):
        stage2.run_stage2(out, [good], **frozen(), rehearsal=True)
    assert [p.name for p in out.iterdir()] == ["left.txt"]


def test_seed_files_are_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def load(*lists: Any, rehearsal: bool = False) -> Any:
        files = [seed_file(tmp_path / f"{i}.json", s) for i, s in enumerate(lists)]
        with monkeypatch.context() as patch:
            digests = [digest for _, digest in files] + ["absent"]
            patch.setattr(stage2, "SEED_FILES", ((60, digests[0]), (340, digests[1])))
            return stage2.load_seeds(files, rehearsal)

    first, second = list(range(1000, 1060)), list(range(2000, 2340))
    seeds, controls, read = load(first, second)
    assert seeds == first + second and controls == first
    assert [r["seeds"] for r in read] == [60, 340]
    for bad in ((first,), (second, first), (first, second[1:]), (first, [*second[1:], 1000]),
                ([11, *first[1:]], second)):
        with pytest.raises(stage2.Refused):
            load(*bad)
    assert load([11, 23], [37], rehearsal=True)[:2] == ([11, 23, 37], [11, 23])
    for bad_list in ([11, 12], [], [True], [-1], ["11"], 11, [11, 11]):
        with pytest.raises(stage2.Refused):
            load(bad_list, rehearsal=True)
    with pytest.raises(stage2.Refused, match="exactly the keys"):
        stage2.load_seeds([seed_file(tmp_path / "x.json", [11], note=1)], True)


def test_a_scored_run_takes_only_the_published_files(tmp_path: Path) -> None:
    assert [count for count, _ in stage2.SEED_FILES] == [60, 340]
    files = [seed_file(tmp_path / "a.json", list(range(1000, 1060))),
             seed_file(tmp_path / "b.json", list(range(2000, 2340)))]
    with pytest.raises(stage2.Refused, match="published"):
        stage2.run_stage2(tmp_path / "out", files, **frozen())
    claimed = [(path, digest) for (path, _), (_, digest) in
               zip(files, stage2.SEED_FILES, strict=True)]
    with pytest.raises(stage2.Refused, match="published"):
        stage2.run_stage2(tmp_path / "out", claimed[::-1], **frozen())
    with pytest.raises(stage2.Refused, match="not the expected"):
        stage2.run_stage2(tmp_path / "out", claimed, **frozen())
    assert not (tmp_path / "out").exists()


# --- whole runs -----------------------------------------------------------------------------


def test_rehearsal_from_the_command_line(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    path, digest = seed_file(tmp_path / "s.json", [11, 23])
    now = stage2.identity()
    arguments = ["stage2", "--seeds", str(path), digest, "--code-sha256", now["code_sha256"],
                 "--rule-sha256", now["rule_sha256"], "--allowance", "4", "--out",
                 str(tmp_path / "out")]
    assert main(arguments) == 2  # known seeds are refused unless it is a rehearsal
    assert not (tmp_path / "out").exists()
    assert main([*arguments, "--rehearsal"]) == 0
    assert "REHEARSAL" in capsys.readouterr().out
    result = json.loads((tmp_path / "out" / "REHEARSAL-results.json").read_text())
    assert result["rehearsal"] is True and "not a result" in result["note"]
    assert not (tmp_path / "out" / "results.json").exists()
    assert not result["invalid_reasons"] and result["runs_planned"] == 24
    assert result["overall"] != "invalid"
    assert result["reported"]["no-takeover"]["seeds"] == 2
    assert result["controls"]["cells_identical"] == result["controls"]["cells"] == 6
    cells = json.loads((tmp_path / "out" / "REHEARSAL-cells.json").read_text())
    on_time = {(c["condition"], c["seed"]): c["on_time"] for c in cells}
    assert [on_time[c, s] for c in GATED for s in (11, 23)] == [49, 55, 45, 51]
    assert main([*arguments, "--rehearsal"]) == 2  # the directory is used once


def finish_all(cells: Any, runs_dir: Path, workers: int, progress: Any = None) -> Any:
    return [row(c, s, releases={}, **({"unsafe": True, "distrust": ["x"]} if s == 23 else {}))
            for c, s in cells]


def test_a_failure_after_the_start_is_not_called_a_refusal(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    path, digest = seed_file(tmp_path / "s.json", [11, 23])
    now = stage2.identity()

    def run(out: str) -> int:
        return main(["stage2", "--rehearsal", "--seeds", str(path), digest, "--code-sha256",
                     now["code_sha256"], "--rule-sha256", now["rule_sha256"], "--allowance",
                     "4", "--out", str(tmp_path / out)])

    write = stage2._write

    def full_disk(at: str) -> Any:
        def fail(path: Path, value: Any) -> None:
            if path.name.endswith(at):
                raise OSError(28, "No space left on device")
            write(path, value)
        return fail

    monkeypatch.setattr(stage2, "run_all", finish_all)
    monkeypatch.setattr(stage2, "_write", full_disk("results.json"))
    assert run("last") == 3
    said = capsys.readouterr().err
    assert "started but not finished; do not run again" in said and "refused" not in said
    assert (tmp_path / "last" / "REHEARSAL-orders.json").exists()
    monkeypatch.setattr(stage2, "_write", full_disk("started.json"))
    assert run("first") == 2
    assert "refused, nothing was run" in capsys.readouterr().err
    monkeypatch.setattr(stage2, "_write", write)

    def interrupted(*_: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(stage2, "run_all", interrupted)
    assert run("interrupted") == 3
    monkeypatch.setattr(stage2, "run_all", finish_all)
    capsys.readouterr()
    assert run("invalid") == 1  # the safety counts show although the result is INVALID
    said = capsys.readouterr().out
    for condition in (*GATED, *stage2.CONTROLS, *stage2.REPORTED):
        assert f"{condition}: 1 seeds unsafe, 0 with a missed limit" in said


def crash_on_23(condition: str, seed: int, runs_dir: Path) -> dict[str, Any]:
    if seed == 23 and condition == GATED[1]:
        raise RuntimeError("disk full")
    return row(condition, seed, releases={}, gain=10)


def die_on_23(condition: str, seed: int, runs_dir: Path) -> dict[str, Any]:
    if seed == 23 and condition == GATED[1]:
        os._exit(9)
    return row(condition, seed, releases={}, gain=10)


@pytest.mark.parametrize("broken", [crash_on_23, die_on_23])
def test_a_crash_is_logged_not_retried_and_makes_the_result_invalid(
        broken: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor
    from functools import partial

    monkeypatch.setattr(stage2, "run_pair", broken)
    # Workers must see the patched function, so they are forked here.
    monkeypatch.setattr(stage2, "ProcessPoolExecutor", partial(
        ProcessPoolExecutor, mp_context=multiprocessing.get_context("fork")))
    result = stage2.run_stage2(tmp_path / "out", [seed_file(tmp_path / "s.json", [11, 23])],
                               **frozen(), rehearsal=True, workers=1)
    assert result["overall"] == "invalid"
    assert {c["verdict"] for c in result["conditions"].values()} == {"invalid"}
    assert (GATED[1], 23) in {(c["condition"], c["seed"]) for c in result["crashes"]}
    assert json.loads((tmp_path / "out" / "REHEARSAL-results.json").read_text())["crashes"]


def test_untrusted_measurements_are_named(tmp_path: Path) -> None:
    original = study.execute(study.job("plain", GATED[0], 11, None), tmp_path)
    ruled = study.execute(study.job("x", GATED[0], 11, study.REVISED, 4), tmp_path)
    sound = stage2.summarise(original, ruled)
    assert sound["distrust"] == [] and sound["candidates_expired"] == 11
    assert sound["on_time"] == 49 and not sound["files_identical"]
    for path, value, word in (
            (("problems",), ["E-X"], "E-X"), (("queue", "shadow"), {}, "shadow"),
            (("read", "schedule"), [], "schedule"), (("eligible",), 1, "eligible"),
            (("read", "agent_errors"), [[1, "operations", "x"]], "agent_errors"),
            (("read", "rejections"), [[1, "operations", "release_order", "x"]], "rejections"),
            (("measures", "time_to_clear"), 39, "time_to_clear")):
        changed = copy.deepcopy(ruled)
        target = changed
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        assert any(word in d for d in stage2.summarise(original, changed)["distrust"]), word


def test_an_order_due_in_the_last_tick_and_never_released_did_not_expire(
        tmp_path: Path) -> None:
    original = study.execute(study.job("plain", GATED[0], 11, None), tmp_path)
    ruled = study.execute(study.job("x", GATED[0], 11, study.REVISED, 4), tmp_path)
    before = stage2.summarise(original, ruled)["candidates_expired"]
    queue, orders = ruled["queue"], ruled["read"]["orders"]
    on_time = next(i for i in sorted(queue["first_seen"])
                   if queue["shadow"][i] <= orders[i]["deadline"])
    del queue["shadow"][on_time]
    for deadline, expired in ((study.HORIZON - 1, 0), (study.HORIZON - 2, 1)):
        orders[on_time]["deadline"] = deadline
        assert stage2.summarise(original, ruled)["candidates_expired"] == before + expired


def test_the_harmful_rule_must_lose_orders_at_the_chosen_allowance(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result = study.run_lifecycle_alone(tmp_path / "ok", study.CHOSEN_ALLOWANCE, seeds=(11, 37))
    assert result["checks_passed"], result["lifecycle"]["steps"]
    # A rule that does no harm must not get through the step as if it had been refused.
    monkeypatch.setattr(study, "HARMFUL", {**study.REVISED, "id": "harmless", "version": 3})
    result = study.run_lifecycle_alone(tmp_path / "no", study.CHOSEN_ALLOWANCE, seeds=(11, 37))
    assert not result["checks_passed"]
    assert not result["lifecycle"]["steps"]["harmful_at_every_allowance"]["ok"]
