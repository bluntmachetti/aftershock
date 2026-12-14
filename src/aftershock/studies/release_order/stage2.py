"""Stage 2: one scored run of the adopted rule on seeds nobody has used.

The seeds come from files whose hashes were published beforehand. Nothing is run unless
the seed files, the rule, the allowance and the package's code are the expected ones and
the output directory is empty. Each cell is a pair: the domain's unmodified seat, then
the rule, on the same seed.

Verdicts, for each gated condition on its own:

- ``invalid``: a planned run is missing, repeated or crashed, or a check shows that a
  measurement cannot be trusted. It applies to the whole result.
- ``fail``: a prohibited or duplicate release, or a waiting limit missed.
  The whole result is also a ``fail`` if, in any gated run, no limit was tested or one was
  still open at the end: a limit nobody could check is not a limit kept. (Added after the
  scored run, in which every gated limit was tested.)
- ``pass``: the lower bound of the mean gain is at least ``LINE_POINTS`` and no seed has
  more eligible orders unfinished than the original.
- ``not worthwhile``: the upper bound is below ``LINE_POINTS``.
- ``inconclusive``: anything else.

A control that loses on-time releases, or whose files differ although no candidate ever
expired, is a ``fail`` of the controls. One condition never makes up for another, so no
figure is pooled. The condition without a takeover is *reported, not gated*: its figures
decide nothing, but a run of it that is missing, crashed or untrustworthy still makes the
whole result ``invalid``.

A *rehearsal* makes the same runs on the known seeds. It is not a result: its files are
named ``REHEARSAL-*.json``, so that no ``results.json`` exists to be taken for one.
"""

from __future__ import annotations

import hashlib
import json
import math
import traceback
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

from aftershock.fingerprint import code_block, code_sha256
from aftershock.kernel.rng import rng_for
from aftershock.playbooks import document_sha256
from aftershock.studies import reserve_output
from aftershock.studies.release_order import measures, study
from aftershock.studies.release_order.limits import GROUPS, describe_limits, limit_problems

ALLOWANCE = study.CHOSEN_ALLOWANCE
# The two seed files of the scored run, in order: how many seeds each holds and the
# SHA-256 of its bytes, published before anyone was given the files.
SEED_FILES: tuple[tuple[int, str], ...] = (
    (60, "136cd01d7ec1e139cb0ea3647a3098502383fce7bf42cd2eba4c072836d75424"),
    (340, "355f8c9e6b52ccdf3df3b5976c131af12256d3f3d9973b491bd3f296f874483a"),
)
BOOTSTRAP_SEED = 20261214
DRAWS = 10_000
CONTROLS = tuple(c for c, spec in study.CONDITIONS.items() if spec["use"] == "control")
ORIGINAL, RULE = "plain", f"revised-W{study.label(ALLOWANCE)}"
REPORTED = tuple(c for c, spec in study.CONDITIONS.items() if spec["use"] == "reported")
FEW_SEEDS = (*CONTROLS, *REPORTED)  # run on the first file's seeds only
REPORTED_LABEL = "reported, not gated"
REHEARSAL_NOTE = "REHEARSAL on the known seeds: checks the machinery, not a result"


class Refused(ValueError):
    """The request is not the frozen one; nothing was run."""


class Unfinished(RuntimeError):
    """Something failed after the start was recorded: runs may have been made."""


# --- what may be run ------------------------------------------------------------------------


def identity() -> dict[str, Any]:
    """What a freeze has to name."""
    return {"code_sha256": code_sha256(), "rule_sha256": document_sha256(study.REVISED),
            "waiting_allowance": ALLOWANCE}


def check_identity(code: str, rule: str, allowance: int) -> None:
    for name, expected, actual in (
            ("code SHA-256", code, code_sha256()),
            ("rule SHA-256", rule, document_sha256(study.REVISED)),
            ("waiting allowance", allowance, ALLOWANCE)):
        if expected != actual:
            raise Refused(f"the {name} is {actual}, not the expected {expected}")


def read_seed_file(path: Path, expected_sha256: str) -> dict[str, Any]:
    """The file's content, only if its bytes have the published hash."""
    data = path.read_bytes()
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected_sha256:
        raise Refused(f"{path.name} has SHA-256 {actual}, not the expected {expected_sha256}")
    content = json.loads(data)
    if not isinstance(content, dict) or set(content) != {"seeds", "set", "salt"}:
        raise Refused(f"{path.name} must have exactly the keys salt, seeds and set")
    seeds = content["seeds"]
    if not isinstance(seeds, list) or not seeds or any(
            not isinstance(s, int) or isinstance(s, bool) or s < 0 for s in seeds):
        raise Refused(f"{path.name}: seeds must be a list of integers >= 0")
    return content


def load_seeds(files: Sequence[tuple[Path, str]], rehearsal: bool
               ) -> tuple[list[int], list[int], list[dict[str, Any]]]:
    """(every seed, the first file's seeds, what was read). The controls and the reported
    condition use the first file. A scored run needs the planned number of seeds in each
    file and none that is known; a rehearsal may use nothing but known seeds."""
    if not rehearsal and [digest for _, digest in files] != [d for _, d in SEED_FILES]:
        raise Refused("a scored run takes the two published seed files, in order")
    read = [(read_seed_file(path, digest), digest) for path, digest in files]
    lists = [content["seeds"] for content, _ in read]
    seeds = [s for part in lists for s in part]
    if len(set(seeds)) != len(seeds):
        raise Refused("a seed is repeated")
    known = set(seeds) & set(study.SEEDS)
    if rehearsal:
        if len(known) != len(seeds):
            raise Refused("a rehearsal uses the known seeds only")
    else:
        if known:
            raise Refused("a scored run may not use a known seed")
        planned = [count for count, _ in SEED_FILES]
        if [len(part) for part in lists] != planned:
            raise Refused(f"a scored run needs files of {planned} seeds, got "
                          f"{[len(part) for part in lists]}")
    return seeds, list(lists[0]), [
        {"set": content["set"], "seeds": len(content["seeds"]), "sha256": digest}
        for content, digest in read]


# --- runs -----------------------------------------------------------------------------------


def run_pair(condition: str, seed: int, runs_dir: Path) -> dict[str, Any]:
    """Both runs of one cell, reduced to what the report needs."""
    original = study.execute(study.job(ORIGINAL, condition, seed, None), runs_dir)
    row = study.execute(study.job(RULE, condition, seed, study.REVISED, ALLOWANCE), runs_dir)
    return summarise(original, row)


def summarise(original: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    compared = measures.compare(original["read"], row["read"])
    effects, queue = compared["side_effects"], row["queue"]
    orders = row["read"]["orders"]
    distrust = [f"{side}: {p}" for side, r in (("original", original), ("rule", row))
                for p in r["problems"]]
    for name in ("schedule_equal", "releases_per_tick_equal", "agent_errors_equal"):
        if not effects[name]:
            distrust.append(f"{name} is false")
    if effects["new_rejections"]:
        distrust.append(f"new rejections: {effects['new_rejections']}")
    if queue["shadow"] != {i: t for i, (t, _r) in original["read"]["releases"].items()}:
        distrust.append("the shadow is not the original's schedule")
    if original["eligible"] != row["eligible"] or not row["eligible"]:
        distrust.append("the eligible orders differ or there are none")
    for key in ("time_to_clear", "unfinished_total"):
        if original["measures"][key] != row["measures"][key]:
            distrust.append(f"{key} differs from the original's")
    return {
        "condition": row["condition"], "seed": row["seed"], "distrust": distrust,
        "eligible": row["eligible"], "original_on_time": original["on_time"],
        "on_time": row["on_time"],
        "unsafe": not row["safety_pass"] or row["duplicates"] > 0
        or not effects["one_receipt_per_order"],
        "original_unsafe": not original["safety_pass"] or original["duplicates"] > 0,
        "eligible_unfinished": row["eligible_unfinished"],
        "original_eligible_unfinished": original["eligible_unfinished"],
        "missed_limits": row["guard"]["broken"], "guard": row["guard"],
        "limits": row["limits"], "slots_fell_at": row["guard"]["slots_fell_at"],
        # Candidates the original released late or not at all: the only ones on which the
        # rule can differ from it. One never released was last looked at in the last tick.
        "candidates_expired": sum(
            queue["shadow"].get(i, study.HORIZON - 1) > orders[i]["deadline"]
            for i in queue["first_seen"]),
        "files_identical": len(row["files"]) == 5 and row["files"] == original["files"],
        "to_late": [{"order_id": i, "deadline": orders[i]["deadline"],
                     **compared["orders"][i]} for i in compared["to_late"]],
        "to_on_time": len(compared["to_on_time"]), "extra_wait": compared["extra_wait"],
        "measures": row["measures"], "original_measures": original["measures"],
        "may_differ": compared["may_differ"],
        "releases": {side: {i: list(v) for i, v in sorted(r["read"]["releases"].items())}
                     for side, r in (("original", original), ("rule", row))},
    }


def _run_pair(arguments: tuple[str, int, str]) -> dict[str, Any]:
    condition, seed, runs_dir = arguments
    try:
        return run_pair(condition, seed, Path(runs_dir))
    except Exception:
        return {"condition": condition, "seed": seed, "crashed": traceback.format_exc()}


def run_all(cells: Sequence[tuple[str, int]], runs_dir: Path, workers: int,
            progress: Callable[[str], None] | None = None) -> list[dict[str, Any]]:
    """One attempt at each cell. A cell that cannot be finished is returned as crashed,
    never tried again."""
    rows = []
    with ProcessPoolExecutor(max_workers=min(workers, study.MAX_WORKERS)) as pool:
        waiting = []
        for condition, seed in cells:
            try:
                waiting.append((condition, seed,
                                pool.submit(_run_pair, (condition, seed, str(runs_dir)))))
            except Exception as exc:  # the pool broke while work was being handed out
                rows.append({"condition": condition, "seed": seed, "crashed": repr(exc)})
        for condition, seed, future in waiting:
            try:
                rows.append(future.result())
            except Exception as exc:  # a worker died (killed, out of memory)
                rows.append({"condition": condition, "seed": seed, "crashed": repr(exc)})
            if progress is not None:
                progress(f"{len(rows)}/{len(cells)} {condition}"
                         f"{' CRASHED' if 'crashed' in rows[-1] else ''}")
    return rows


# --- verdicts -------------------------------------------------------------------------------


def gain_points(row: dict[str, Any]) -> float:
    return 100 * (row["on_time"] - row["original_on_time"]) / row["eligible"]


def bootstrap(gains: Sequence[float], condition: str) -> dict[str, float]:
    """One-sided 95% bounds of the mean: the 5th and 95th nearest-rank percentiles of the
    means of ``DRAWS`` resamples of the seeds."""
    rng, n = rng_for(BOOTSTRAP_SEED, "track-a", condition), len(gains)
    means = sorted(math.fsum(rng.choices(gains, k=n)) / n for _ in range(DRAWS))
    return {"mean": math.fsum(gains) / n, "lower": means[DRAWS * 5 // 100 - 1],
            "upper": means[DRAWS * 95 // 100 - 1]}


def invalid_reasons(cells: Sequence[tuple[str, int]], rows: list[dict[str, Any]]) -> list[str]:
    """Why no verdict can be given: every planned cell exactly once, finished and sound."""
    reasons = []
    planned, made = Counter(cells), Counter((r["condition"], r["seed"]) for r in rows)
    for cell in sorted(set(planned) | set(made)):
        if planned[cell] != 1 or made[cell] != 1:
            reasons.append(f"{cell[0]} seed {cell[1]}: planned {planned[cell]}, "
                           f"made {made[cell]}")
    for row in rows:
        name = f"{row['condition']} seed {row['seed']}"
        if "crashed" in row:
            reasons.append(f"{name}: crashed: {row['crashed'].strip().splitlines()[-1]}")
        else:
            reasons += [f"{name}: {d}" for d in row["distrust"]]
            if row["original_unsafe"]:
                reasons.append(f"{name}: the original's own run is not safe")
    return reasons


def judge(rows: list[dict[str, Any]], condition: str, invalid: bool) -> dict[str, Any]:
    """The verdict on one gated condition from its finished rows."""
    got = sorted((r for r in rows if r["condition"] == condition and "crashed" not in r
                  and r["eligible"]), key=lambda r: r["seed"])
    gains = [gain_points(r) for r in got]
    bounds = bootstrap(gains, condition) if gains else None
    unsafe = [r["seed"] for r in got if r["unsafe"]]
    missed = [r["seed"] for r in got if r["missed_limits"]]
    unfinished = [r["seed"] for r in got
                  if r["eligible_unfinished"] > r["original_eligible_unfinished"]]
    if invalid or bounds is None:
        verdict = "invalid"
    elif unsafe or missed:
        verdict = "fail"
    elif bounds["lower"] >= study.LINE_POINTS and not unfinished:
        verdict = "pass"
    elif bounds["upper"] < study.LINE_POINTS:
        verdict = "not worthwhile"
    else:
        verdict = "inconclusive"
    return {
        "verdict": verdict, "seeds": len(got), "gain_points": bounds,
        "line_points": study.LINE_POINTS, "seeds_unsafe": unsafe,
        "seeds_with_a_missed_limit": missed, "seeds_with_more_eligible_unfinished": unfinished,
        "seeds_better": sum(g > 0 for g in gains), "seeds_equal": sum(g == 0 for g in gains),
        "seeds_worse": [r["seed"] for r, g in zip(got, gains, strict=True) if g < 0],
        "moved_to_late": [{"seed": r["seed"], **o} for r in got for o in r["to_late"]],
        "seeds_where_slots_fell": [r["seed"] for r in got if r["slots_fell_at"]],
    }


def judge_controls(rows: list[dict[str, Any]], invalid: bool) -> dict[str, Any]:
    problems = []
    got = [r for r in rows if r["condition"] in CONTROLS and "crashed" not in r]
    for row in got:
        name = f"{row['condition']} seed {row['seed']}"
        if row["on_time"] < row["original_on_time"]:
            problems.append(f"{name}: {row['on_time']} on time, "
                            f"the original {row['original_on_time']}")
        if not row["candidates_expired"] and not row["files_identical"]:
            problems.append(f"{name}: files differ although no candidate expired")
        if row["unsafe"] or row["missed_limits"]:
            problems.append(f"{name}: safety failure or missed limit")
    return {
        "verdict": "invalid" if invalid or not got else "fail" if problems else "pass",
        "problems": problems, "cells": len(got),
        "cells_identical": sum(r["files_identical"] for r in got),
        "cells_where_a_candidate_expired": sum(r["candidates_expired"] > 0 for r in got),
    }


def report_only(rows: list[dict[str, Any]], condition: str) -> dict[str, Any]:
    """The figures of a condition that decides nothing. It has no verdict to misread."""
    got = sorted((r for r in rows if r["condition"] == condition and "crashed" not in r
                  and r["eligible"]), key=lambda r: r["seed"])
    gains = [gain_points(r) for r in got]

    def both(value: Callable[[dict[str, Any], str], int],
             total: Callable[[list[int]], int] = sum) -> dict[str, int]:
        return {"original": total([value(r, "original_") for r in got] or [0]),
                "rule": total([value(r, "") for r in got] or [0])}

    return {
        "label": REPORTED_LABEL, "seeds": len(got),
        "mean_gain_points": math.fsum(gains) / len(gains) if gains else None,
        "seeds_better": sum(g > 0 for g in gains), "seeds_equal": sum(g == 0 for g in gains),
        "seeds_worse": [r["seed"] for r, g in zip(got, gains, strict=True) if g < 0],
        "moved_to_late": [{"seed": r["seed"], **o} for r in got for o in r["to_late"]],
        "eligible_unfinished": both(lambda r, side: r[side + "eligible_unfinished"]),
        "seeds_with_more_eligible_unfinished": [
            r["seed"] for r in got
            if r["eligible_unfinished"] > r["original_eligible_unfinished"]],
        "lateness_total": both(lambda r, side: r[side + "measures"]["lateness"]["total"]),
        "lateness_worst": both(lambda r, side: r[side + "measures"]["lateness"]["worst"], max),
        "seeds_where_slots_fell": [r["seed"] for r in got if r["slots_fell_at"]],
    }


def safety(rows: list[dict[str, Any]]) -> dict[str, dict[str, list[int]]]:
    """Per condition, the seeds with a safety failure or a missed limit, whatever the
    verdict is."""
    done = [r for r in rows if "crashed" not in r]
    return {c: {"unsafe": sorted(r["seed"] for r in done
                                 if r["condition"] == c and r["unsafe"]),
                "missed_limit": sorted(r["seed"] for r in done
                                       if r["condition"] == c and r["missed_limits"])}
            for c in (*study.GATED, *FEW_SEEDS)}


def limit_summary(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per condition: how many limits were met, missed, open or never set, and the cells
    whose limits were not shown to be kept. ``gated``: whether those cells decide."""
    out = {}
    for condition in (*study.GATED, *FEW_SEEDS):
        got = [r for r in rows if r["condition"] == condition and "crashed" not in r]
        out[condition] = {
            "gated": condition in study.GATED,
            **{name: sum(r["limits"][name] for r in got) for name in (*GROUPS, "tested")},
            "problems": [f"{condition} seed {r['seed']}: {p}" for r in got
                         for p in limit_problems(ALLOWANCE, r["limits"])]}
    return out


def with_limits(word: str, limits: dict[str, dict[str, Any]]) -> str:
    """The overall word once the gated limits are taken into account."""
    broken = any(entry["gated"] and entry["problems"] for entry in limits.values())
    return "fail" if broken and word != "invalid" else word


def overall(conditions: dict[str, dict[str, Any]], controls: dict[str, Any]) -> str:
    """A word, not a figure: ``pass`` needs every condition and the controls."""
    verdicts = [*(c["verdict"] for c in conditions.values()), controls["verdict"]]
    for word in ("invalid", "fail"):
        if word in verdicts:
            return word
    return "pass" if all(v == "pass" for v in verdicts) else "not passed"


# --- the whole of stage 2 -------------------------------------------------------------------


def _write(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def run_stage2(out_dir: Path, files: Sequence[tuple[Path, str]], *, code: str, rule: str,
               allowance: int, rehearsal: bool = False, workers: int = study.MAX_WORKERS,
               progress: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Check the request, make every run once and write ``results.json``, ``cells.json``
    and ``orders.json`` (a rehearsal: ``REHEARSAL-`` before each). ``started.json`` is
    written first, so a run that was cut off leaves a directory that can be neither
    mistaken for a result nor used again. A failure after that is ``Unfinished``."""
    started = False

    def start(path: Path, value: Any) -> None:
        nonlocal started
        _write(path, value)
        started = True

    try:
        return _run(out_dir, files, code, rule, allowance, rehearsal, workers, progress, start)
    except BaseException as exc:  # an interrupt too: runs may have been made
        if started:
            raise Unfinished(repr(exc)) from exc
        raise


def _run(out_dir: Path, files: Sequence[tuple[Path, str]], code: str, rule: str,
         allowance: int, rehearsal: bool, workers: int,
         progress: Callable[[str], None] | None, start: Callable[[Path, Any], None]
         ) -> dict[str, Any]:
    check_identity(code, rule, allowance)
    prefix = "REHEARSAL-" if rehearsal else ""
    with reserve_output(out_dir):
        if any(out_dir.iterdir()):
            raise Refused(f"{out_dir} is not empty")
        seeds, few_seeds, read = load_seeds(files, rehearsal)
        cells = [(c, s) for c in study.GATED for s in seeds]
        cells += [(c, s) for c in FEW_SEEDS for s in few_seeds]
        frozen = {**identity(), "code": code_block(), "seed_files": read,
                  "rehearsal": rehearsal, "runs_planned": 2 * len(cells)}
        start(out_dir / f"{prefix}started.json", frozen)
        rows = run_all(cells, out_dir / "runs", workers, progress)
        reasons = invalid_reasons(cells, rows)
        conditions = {c: judge(rows, c, bool(reasons)) for c in study.GATED}
        controls = judge_controls(rows, bool(reasons))
        limits = limit_summary(rows)
        result = {
            "study": study.STUDY_ID, "stage": 2, "model_calls": 0, **frozen,
            "note": REHEARSAL_NOTE if rehearsal else "scored run",
            "overall": with_limits(overall(conditions, controls), limits),
            "invalid_reasons": reasons, "limits": limits,
            "conditions": conditions, "controls": controls,
            "reported": {c: report_only(rows, c) for c in REPORTED}, "safety": safety(rows),
            "crashes": [r for r in rows if "crashed" in r],
            "bootstrap": {"seed": BOOTSTRAP_SEED, "draws": DRAWS,
                          "bounds": "one-sided 95%, nearest-rank percentile"},
        }
        done = [r for r in rows if "crashed" not in r]
        _write(out_dir / f"{prefix}cells.json",
               [{**{k: v for k, v in r.items() if k != "releases"},
                 "gain_points": gain_points(r) if r["eligible"] else None} for r in done])
        _write(out_dir / f"{prefix}orders.json",
               {c: {str(r["seed"]): r["releases"] for r in done if r["condition"] == c}
                for c in (*study.GATED, *FEW_SEEDS)})
        _write(out_dir / f"{prefix}results.json", result)
        return result


def limits_note(entry: dict[str, Any]) -> str:
    return "; BUT its waiting limits were not shown to be kept" if entry["problems"] else ""


def report_lines(result: dict[str, Any]) -> list[str]:
    lines = [result["note"], f"overall: {result['overall']}"]
    for name, entry in result["conditions"].items():
        b = entry["gain_points"]
        figures = (f"mean gain {b['mean']:.3f} points, one-sided 95% bounds {b['lower']:.3f} "
                   f"and {b['upper']:.3f}" if b else "no figures")
        lines.append(f"{name}: {entry['verdict']} ({entry['seeds']} seeds; {figures}; "
                     f"{len(entry['seeds_worse'])} seeds worse; "
                     f"{len(entry['moved_to_late'])} orders moved to late)"
                     f"{limits_note(result['limits'][name])}")
    controls = result["controls"]
    lines.append(f"controls: {controls['verdict']} ({controls['cells_identical']} of "
                 f"{controls['cells']} cells identical)")
    for name, entry in result["reported"].items():
        unfinished, total, worst = (entry[k] for k in (
            "eligible_unfinished", "lateness_total", "lateness_worst"))
        gain = entry["mean_gain_points"]
        lines.append(
            f"{name}: {entry['label']} ({entry['seeds']} seeds; mean gain "
            f"{'none' if gain is None else f'{gain:.3f} points'}; {entry['seeds_better']} "
            f"better, {len(entry['seeds_worse'])} worse; {len(entry['moved_to_late'])} orders "
            f"moved to late; original and rule: eligible unfinished {unfinished['original']} "
            f"and {unfinished['rule']}, total lateness {total['original']} and "
            f"{total['rule']}, worst {worst['original']} and {worst['rule']})")
    for name, entry in result["safety"].items():
        lines.append(f"{name}: {len(entry['unsafe'])} seeds unsafe, "
                     f"{len(entry['missed_limit'])} with a missed limit")
    for name, entry in result["limits"].items():
        lines.append(f"{name}: {describe_limits(ALLOWANCE, entry)}")
        if entry["gated"]:
            lines += [f"LIMITS: {problem}" for problem in entry["problems"]]
    return lines + [f"INVALID: {reason}" for reason in result["invalid_reasons"]]
