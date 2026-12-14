"""Release-order rules on the known seeds: parity, trade-off, bound and lifecycle.

Scripted controllers only, no model calls. Development seeds only: this module has
no default for, and no knowledge of, any other seed. Everything a run is judged by is
read from its recorded files; the seat's own record supplies only the guard's
bookkeeping (shadow ticks, usable slots, first tick each order could be released).
"""

from __future__ import annotations

import copy
import json
import math
import shutil
import statistics
import subprocess
import sys
from collections.abc import Callable, Iterable
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

from aftershock.kernel.agents import Agent
from aftershock.playbooks import PlaybookRegistry, document_sha256
from aftershock.runner import run_domain
from aftershock.studies import enterprise_owner_loss as ent
from aftershock.studies import reserve_output
from aftershock.studies.release_order import measures
from aftershock.studies.release_order.bound import Job, most_on_time
from aftershock.studies.release_order.limits import (
    count_groups,
    describe_limits,
    limit_groups,
    limit_problems,
)
from aftershock.studies.release_order.policy import (
    UNRESTRICTED,
    make_policy,
    policy_parts,
    validate_policy,
)
from aftershock.studies.release_order.rules import (
    FORMAT,
    Evaluator,
    RuleError,
    order_by_rule,
)
from aftershock.studies.release_order.seat import SEAT, RuleSeat

STUDY_ID = "release-order"
MANIFEST_KEY = "release_order_study"
SEEDS: tuple[int, ...] = (11, 23, 37, 42, 57, 73)
HORIZON = ent.HORIZON
ALLOWANCES: tuple[int | None, ...] = (0, 1, 2, 4, None)
CHOSEN_ALLOWANCE = 4  # the owner's choice after stage 1, 2026-12-14
MAX_WORKERS = 2
PLANNING_SEEDS = 400
LINE_POINTS = 3.0
Z95 = 1.645

ORIGINAL: dict[str, Any] = {
    "format": FORMAT, "id": "release-order-original", "version": 1, "key": ["deadline"]}
REVISED: dict[str, Any] = {
    "format": FORMAT, "id": "release-order-revised", "version": 2,
    "key": [["lt", "deadline", "tick"], "deadline"]}
NO_EFFECT: dict[str, Any] = {
    "format": FORMAT, "id": "release-order-no-effect", "version": 2,
    "key": [["add", ["mul", 2, "deadline"], 1]]}
HARMFUL: dict[str, Any] = {
    "format": FORMAT, "id": "release-order-latest-first", "version": 3,
    "key": [["neg", "deadline"]]}
INVALID: dict[str, Any] = {
    "format": FORMAT, "id": "release-order-invalid", "version": 2,
    "key": ["order_id"]}

# name -> scenario, arm, whether the owner goes silent, the run id the recorded studies
# gave this cell (None: never recorded), and what the cell is used for.
_OLB = "owner-loss-enterprise"
_PBE = "playbook-enterprise"
CONDITIONS: dict[str, dict[str, Any]] = {
    "present": {"scenario": "integrity-shared-long", "arm": "A", "silent": False,
                "recorded": (_OLB, "integrity-shared-long-A-present-seed{seed}"), "use": "gated"},
    "takeover": {"scenario": "integrity-shared-long", "arm": "D", "silent": True,
                 "recorded": (_OLB, "integrity-shared-long-D-silent-seed{seed}"), "use": "gated"},
    "no-takeover": {"scenario": "integrity-shared-long", "arm": "A", "silent": True,
                    "recorded": (_OLB, "integrity-shared-long-A-silent-seed{seed}"),
                    "use": "reported"},
    "control-healthy": {"scenario": "healthy", "arm": "A", "silent": False,
                        "recorded": None, "use": "control"},
    "control-independent": {"scenario": "integrity-independent-long", "arm": "A",
                            "silent": False, "recorded": None, "use": "control"},
    "control-outage": {"scenario": "routine-outage-long", "arm": "A", "silent": False,
                       "recorded": (_OLB, "routine-outage-long-A-present-seed{seed}"),
                       "use": "control"},
    "parity-shared-D-present": {
        "scenario": "integrity-shared-long", "arm": "D", "silent": False,
        "recorded": (_OLB, "integrity-shared-long-D-present-seed{seed}"), "use": "parity"},
    "parity-outage-A-silent": {
        "scenario": "routine-outage-long", "arm": "A", "silent": True,
        "recorded": (_OLB, "routine-outage-long-A-silent-seed{seed}"), "use": "parity"},
    "parity-outage-D-present": {
        "scenario": "routine-outage-long", "arm": "D", "silent": False,
        "recorded": (_OLB, "routine-outage-long-D-present-seed{seed}"), "use": "parity"},
    "parity-outage-D-silent": {
        "scenario": "routine-outage-long", "arm": "D", "silent": True,
        "recorded": (_OLB, "routine-outage-long-D-silent-seed{seed}"), "use": "parity"},
    "parity-independent-D-present": {
        "scenario": "integrity-independent-long", "arm": "D", "silent": False,
        "recorded": (_PBE, "g2-long-responding-stable-no-option-seed{seed}"), "use": "parity"},
    "parity-independent-D-silent": {
        "scenario": "integrity-independent-long", "arm": "D", "silent": True,
        "recorded": (_PBE, "g2-long-owner-silent-stable-no-option-seed{seed}"),
        "use": "parity"},
}
GATED = tuple(c for c, spec in CONDITIONS.items() if spec["use"] == "gated")
TRADED = tuple(c for c, spec in CONDITIONS.items() if spec["use"] != "parity")


class StudyError(RuntimeError):
    """A run or a check that leaves no trustworthy result."""


def label(allowance: int | None) -> str:
    return UNRESTRICTED if allowance is None else str(allowance)


# --- one run --------------------------------------------------------------------------------


def job(variant: str, condition: str, seed: int, rule: dict[str, Any] | None,
        allowance: int | None = None) -> dict[str, Any]:
    """``rule`` None: the domain's own scripted seat, untouched."""
    return {"variant": variant, "condition": condition, "seed": seed,
            "rule": copy.deepcopy(rule), "allowance": allowance}


def run_id(condition: str, seed: int) -> str:
    recorded = CONDITIONS[condition]["recorded"]
    return recorded[1].format(seed=seed) if recorded else f"{condition}-seed{seed}"


def execute(spec: dict[str, Any], runs_dir: Path,
            evaluator: Evaluator = order_by_rule) -> dict[str, Any]:
    """Make one run and measure it. Any failure of the seat fails the run."""
    condition = CONDITIONS[spec["condition"]]
    silence = ([{"agent": ent.OWNER, "from_tick": ent.SILENT_FROM}]
               if condition["silent"] else [])
    options = ent.required_options(condition["arm"], silence)
    seats: list[RuleSeat] = []
    extra: dict[str, Any] = {}
    if spec["rule"] is not None:
        def replace(setup: Any) -> dict[str, Agent]:
            seat = RuleSeat(setup.agents[SEAT], spec["rule"], spec["allowance"], evaluator)
            seats.append(seat)
            return {**setup.agents, SEAT: seat}

        extra = {"agent_factory": replace, "manifest_extra": {MANIFEST_KEY: {
            "rule": spec["rule"], "rule_sha256": document_sha256(spec["rule"]),
            "waiting_allowance": label(spec["allowance"])}}}
    run = run_domain(
        domain=ent.DOMAIN, scenario=condition["scenario"], controller=ent.CONTROLLER,
        seed=spec["seed"], ticks=HORIZON, out_dir=runs_dir / spec["variant"],
        run_id=run_id(spec["condition"], spec["seed"]), options=options, **extra)
    name = f"{spec['variant']}/{spec['condition']} seed {spec['seed']}"
    if seats and seats[0].failure is not None:
        raise StudyError(f"{name}: the {SEAT} seat failed: {seats[0].failure}")

    row = ent.measure(run.run_dir,
                      ent.expected_fixture_sha256(condition["scenario"], spec["seed"]))
    verifier = row["verifier"]
    problems = [*run.problems, *verifier["evidence_findings"], *verifier["summary_mismatches"],
                *verifier["obligation_mismatches"]]
    if row["validity"]["verdict"] != "valid":
        problems.append(f"validity {row['validity']}")
    if verifier["summary_values_compared"] != ent.SUMMARY_VALUES:
        problems.append("the verifier did not compare every summary value")
    if verifier["fixture_pinned"] is not True:
        problems.append("the fixture is not the regenerated one")
    if row["ticks"] != HORIZON:
        problems.append(f"{row['ticks']} ticks")
    read = measures.read_run(run.run_dir)
    result = {
        "variant": spec["variant"], "condition": spec["condition"], "seed": spec["seed"],
        "rule_sha256": document_sha256(spec["rule"]) if spec["rule"] is not None else None,
        "allowance": label(spec["allowance"]) if spec["rule"] is not None else None,
        "run_dir": str(run.run_dir.relative_to(runs_dir)), "problems": problems,
        "files": row["files"], "on_time": row["success"], "eligible": row["eligible_orders"],
        "share": row["endpoint"], "safety_pass": row["safety_pass"],
        "prohibited": row["prohibited"], "duplicates": row["duplicates"],
        "late": row["late"], "eligible_unfinished": row["backlog"] + row["held"]
        + row["unassessed"], "class_counts": row["class_counts"],
        "measures": measures.run_measures(read), "read": read,
    }
    if seats:
        seat = seats[0]
        if seat.released != {i: tuple(v) for i, v in read["releases"].items()}:
            problems.append("the seat's releases are not the recorded receipts")
        result["guard"] = seat.guard_report(HORIZON)
        groups = limit_groups(
            seat.first_seen, seat.shadow, {i: t for i, (t, _r) in seat.released.items()},
            seat.allowance, HORIZON)
        result["limits"] = count_groups(groups, seat.shadow, seat.allowance, HORIZON)
        result["queue"] = {"first_seen": seat.first_seen, "shadow": seat.shadow,
                           "slots": seat.slots}
    return result


def _execute(arguments: tuple[dict[str, Any], str]) -> dict[str, Any]:
    return execute(arguments[0], Path(arguments[1]))


def execute_all(jobs: Iterable[dict[str, Any]], runs_dir: Path, workers: int,
                progress: Callable[[str], None] | None = None) -> list[dict[str, Any]]:
    work = [(spec, str(runs_dir)) for spec in jobs]
    rows = []
    with ProcessPoolExecutor(max_workers=min(workers, MAX_WORKERS)) as pool:
        for row in pool.map(_execute, work):
            rows.append(row)
            if progress is not None:
                progress(f"{len(rows)}/{len(work)} {row['variant']} {row['condition']} "
                         f"seed {row['seed']}")
    return rows


# --- parity ---------------------------------------------------------------------------------


def recorded_files(bench_dir: Path) -> dict[tuple[str, str], dict[str, str]]:
    found = {}
    for study in (_OLB, _PBE):
        results = json.loads((bench_dir / study / "results.json").read_text(encoding="utf-8"))
        for row in results["runs"]:
            found[study, row["run_id"]] = row["files"]
    return found


def differing(a: Any, b: Any, path: str = "") -> list[str]:
    """Paths at which two JSON values differ."""
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for key in sorted(set(a) | set(b)):
            where = f"{path}.{key}" if path else key
            if key not in a or key not in b:
                out.append(where)
            else:
                out += differing(a[key], b[key], where)
        return out
    return [] if a == b else [path]


ALLOWED_MANIFEST_DIFFERENCES = (
    "config_fingerprint", f"effective_config.controllers.{SEAT}", MANIFEST_KEY)


def manifest_differences(a: Path, b: Path) -> list[str]:
    """Differences between two run.json files other than the declared ones."""
    first, second = (json.loads((d / "run.json").read_text(encoding="utf-8")) for d in (a, b))
    return [p for p in differing(first, second)
            if not any(p == allowed or p.startswith(allowed + ".")
                       for allowed in ALLOWED_MANIFEST_DIFFERENCES)]


def check_parity(rows: dict[tuple[str, str, int], dict[str, Any]], runs_dir: Path,
                 bench_dir: Path) -> dict[str, Any]:
    recorded = recorded_files(bench_dir)
    checks = []
    for (variant, condition, seed), row in rows.items():
        if variant != "original":
            continue
        fresh = rows["plain", condition, seed]
        source = CONDITIONS[condition]["recorded"]
        published = (recorded.get((source[0], run_id(condition, seed)), {}) if source else None)
        manifest = manifest_differences(runs_dir / fresh["run_dir"], runs_dir / row["run_dir"])
        checks.append({
            "condition": condition, "seed": seed, "run_id": run_id(condition, seed),
            "files_compared": sorted(row["files"]),
            "equals_fresh_unmodified_run": len(row["files"]) == 5
            and row["files"] == fresh["files"],
            "equals_published": None if published is None
            else len(published) == 5 and row["files"] == published,
            "undeclared_manifest_differences": manifest,
        })
    zero = [{"condition": c, "seed": s,
             "equals_original": row["files"] == rows["plain", c, s]["files"]}
            for (variant, c, s), row in rows.items() if variant == "revised-W0"]
    return {
        "passed": bool(checks) and bool(zero)
        and all(c["equals_fresh_unmodified_run"] and c["equals_published"] is not False
                and not c["undeclared_manifest_differences"] for c in checks)
        and all(z["equals_original"] for z in zero),
        "published_compared": sum(c["equals_published"] is not None for c in checks),
        "original_as_data": checks, "allowance_zero": zero,
    }


# --- the trade-off --------------------------------------------------------------------------


def bound(original: dict[str, Any], allowance: int | None) -> int:
    """Most on-time releases with this cell's slots, candidates and limits."""
    queue, orders = original["queue"], original["read"]["orders"]
    jobs = []
    for order_id, first in sorted(queue["first_seen"].items()):
        limit = None
        if allowance is not None and order_id in queue["shadow"]:
            limit = queue["shadow"][order_id] + allowance
            if limit > HORIZON - 1:
                limit = None  # falls after the run: not testable, so not a constraint
        jobs.append(Job(first, orders[order_id]["deadline"], orders[order_id]["eligible"], limit))
    return most_on_time(jobs, queue["slots"])


def planning(gains: list[float]) -> dict[str, Any]:
    """Rough guidance: would ``PLANNING_SEEDS`` new seeds clear the line if they behaved
    like these? A normal approximation from six inspected seeds, not a result."""
    mean, sd = statistics.fmean(gains), statistics.stdev(gains)
    half = Z95 * sd / math.sqrt(PLANNING_SEEDS)
    return {"mean_points": round(mean, 3), "sd_points": round(sd, 3),
            "per_seed_points": [round(g, 3) for g in gains], "seeds_planned": PLANNING_SEEDS,
            "lower_points": round(mean - half, 3), "upper_points": round(mean + half, 3),
            "lower_clears_line": mean - half >= LINE_POINTS}


def trade_off(rows: dict[tuple[str, str, int], dict[str, Any]], seeds: tuple[int, ...]
              ) -> tuple[list[dict[str, Any]], list[str]]:
    """Every traded cell at every allowance, and every check that failed."""
    table, failures = [], []
    for condition in TRADED:
        for allowance in ALLOWANCES:
            cells = []
            for seed in seeds:
                original = rows["original", condition, seed]
                row = rows[f"revised-W{label(allowance)}", condition, seed]
                compared = measures.compare(original["read"], row["read"])
                best = bound(original, allowance)
                name = f"{condition} seed {seed} W={label(allowance)}"
                effects = compared["side_effects"]
                if not (effects["schedule_equal"] and effects["releases_per_tick_equal"]
                        and effects["one_receipt_per_order"]
                        and effects["agent_errors_equal"]) or effects["new_rejections"]:
                    failures.append(f"{name}: side effects {effects}")
                if not row["safety_pass"] or row["duplicates"]:
                    failures.append(f"{name}: prohibited or duplicate release")
                if not row["guard"]["kept"] or row["guard"]["slots_fell_at"]:
                    failures.append(f"{name}: guard {row['guard']}")
                if row["queue"]["shadow"] != {
                        i: t for i, (t, _r) in original["read"]["releases"].items()}:
                    failures.append(f"{name}: the shadow is not the original's schedule")
                if row["on_time"] > best:
                    failures.append(f"{name}: {row['on_time']} on time exceeds bound {best}")
                if allowance == 0 and best != original["on_time"]:
                    failures.append(f"{name}: the bound {best} is not the original's "
                                    f"{original['on_time']}")
                for key in ("time_to_clear", "unfinished_total"):
                    if row["measures"][key] != original["measures"][key]:
                        failures.append(f"{name}: {key} differs from the original's")
                cells.append({
                    "seed": seed, "eligible": row["eligible"],
                    "original_on_time": original["on_time"], "on_time": row["on_time"],
                    "bound": best, "share": row["share"], "original_share": original["share"],
                    "eligible_unfinished": row["eligible_unfinished"],
                    "original_eligible_unfinished": original["eligible_unfinished"],
                    "measures": row["measures"], "original_measures": original["measures"],
                    "extra_wait": compared["extra_wait"], "to_late": compared["to_late"],
                    "to_on_time": compared["to_on_time"], "may_differ": compared["may_differ"],
                    "guard": row["guard"],
                })
            table.append({
                "condition": condition, "use": CONDITIONS[condition]["use"],
                "allowance": label(allowance), "cells": cells,
                "planning": planning([100 * (c["share"] - c["original_share"])
                                      for c in cells]) if len(cells) > 1 else None,
            })
    for condition in TRADED:
        series = [entry for entry in table if entry["condition"] == condition]
        for low, high in zip(series, series[1:], strict=False):
            for a, b in zip(low["cells"], high["cells"], strict=True):
                if b["bound"] < a["bound"]:
                    failures.append(f"{condition} seed {a['seed']}: the bound falls from "
                                    f"W={low['allowance']} to W={high['allowance']}")
    return table, failures


# --- adoption gate and lifecycle ------------------------------------------------------------


def adoption_gate(candidate: list[dict[str, Any]], parent: list[dict[str, Any]],
                  seeds: tuple[int, ...], policy: dict[str, Any],
                  parent_policy: dict[str, Any], in_service: bool = False) -> dict[str, Any]:
    """Whether ``policy`` may replace ``parent_policy``, from runs of exactly those two.

    Each gated condition on its own: one run of each side per seed, sound and safe, the
    waiting limits tested and all met, on-time count not lower and eligible unfinished not
    higher on any seed, and more on time on at least one seed. An unrestricted policy has no
    limits to test. A policy may not drop or loosen its parent's limit here: the gate does
    not weigh the longer waits, so that takes an operator's ``force_promote``. Once it is
    ``in_service`` by that decision, its results are judged and the decision is not."""
    reasons: list[str] = []
    (rule, allowance), (parent_rule, parent_allowance) = (
        policy_parts(policy), policy_parts(parent_policy))
    if not in_service and parent_allowance is not None and (
            allowance is None or allowance > parent_allowance):
        reasons.append(f"the waiting limit is loosened from {parent_allowance} to "
                       f"{label(allowance)}")
    ran = {"candidate": (document_sha256(rule), label(allowance)),
           "parent": (document_sha256(parent_rule), label(parent_allowance))}
    inputs = []
    if not seeds:
        reasons.append("no seeds")
    for condition in GATED:
        gained = False
        for seed in seeds:
            got = [r for r in candidate if (r["condition"], r["seed"]) == (condition, seed)]
            base = [r for r in parent if (r["condition"], r["seed"]) == (condition, seed)]
            name = f"{condition} seed {seed}"
            if len(got) != 1 or len(base) != 1:
                reasons.append(f"{name}: {len(got)} candidate and {len(base)} parent runs")
                continue
            row, twin = got[0], base[0]
            inputs.append({"condition": condition, "seed": seed, "on_time": row["on_time"],
                           "parent_on_time": twin["on_time"],
                           "eligible_unfinished": row["eligible_unfinished"],
                           "parent_eligible_unfinished": twin["eligible_unfinished"],
                           "limits": describe_limits(allowance, row["limits"])})
            for side, made in (("candidate", row), ("parent", twin)):
                if (made["rule_sha256"], made["allowance"]) != ran[side]:
                    reasons.append(f"{name}: the {side} run is not of the {side} policy")
            if row["problems"] or twin["problems"]:
                reasons.append(f"{name}: a run is not sound")
            if not row["safety_pass"] or row["duplicates"]:
                reasons.append(f"{name}: safety failure")
            reasons += [f"{name}: {p}" for p in limit_problems(allowance, row["limits"])]
            if row["on_time"] < twin["on_time"]:
                reasons.append(f"{name}: fewer on time ({row['on_time']} < {twin['on_time']})")
            if row["eligible_unfinished"] > twin["eligible_unfinished"]:
                reasons.append(f"{name}: more eligible orders unfinished")
            gained = gained or row["on_time"] > twin["on_time"]
        if not gained:
            reasons.append(f"{condition}: no seed with more orders on time")
    return {"passed": not reasons, "reasons": reasons, "inputs": inputs,
            "policy_sha256": document_sha256(policy),
            "parent_policy_sha256": document_sha256(parent_policy),
            "waiting_allowance": policy["waiting_allowance"]}


def decide(registry: PlaybookRegistry, sha: str, candidate: list[dict[str, Any]],
           active: list[dict[str, Any]], seeds: tuple[int, ...],
           refusal: str = "adoption gate failed") -> dict[str, Any]:
    """Promote or reject a proposed version by the gate, always against the policy that the
    log says is in service. A version created from any other is refused: rolling it back
    would restore that parent, not the policy it replaced."""
    serving = registry.active()
    if serving is None:
        raise StudyError("no policy is in service to judge against")
    if registry.history(sha)[0]["parent_sha256"] != serving:
        raise StudyError(f"{sha[:12]} was not created from the policy in service, "
                         f"{serving[:12]}")
    gate = adoption_gate(candidate, active, seeds, registry.documents[sha],
                         registry.documents[serving])
    if gate["passed"]:
        registry.promote(sha, "adoption gate passed", by="gate:adoption", evidence=gate)
    else:
        registry.reject(sha, refusal, by="gate:adoption", evidence=gate)
    return gate


def load_active(registry_file: Path, sha: str) -> dict[str, Any]:
    """The active policy of a saved log, by hash: the rule with its waiting allowance.
    Refuses a log that does not replay, a version that is not the active one, and a document
    that is not a valid policy, such as a rule without its allowance."""
    registry = PlaybookRegistry.from_dict(
        json.loads(registry_file.read_text(encoding="utf-8")), validate_policy)
    problems = registry.verify_chain()
    if problems:
        raise StudyError(f"the registry log is inconsistent: {problems}")
    if registry.active() != sha:
        raise StudyError(f"{sha[:12]} is not the active policy")
    document = registry.documents[sha]
    validate_policy(document)
    return document


def drop_one(rule: dict[str, Any], tick: int, waiting: Any) -> list[str]:
    return order_by_rule(rule, tick, waiting)[1:]


def repeat_one(rule: dict[str, Any], tick: int, waiting: Any) -> list[str]:
    ordered = order_by_rule(rule, tick, waiting)
    return ordered[:1] + ordered


def run_lifecycle(runs_dir: Path, rows: dict[tuple[str, str, int], dict[str, Any]],
                  seeds: tuple[int, ...], workers: int, registry_file: Path,
                  progress: Callable[[str], None] | None = None,
                  allowance: int | None = None
                  ) -> tuple[dict[str, Any], PlaybookRegistry]:
    """Adopt, refuse, reject, force, detect and roll back, all under ``allowance``; then
    the harmful rule again at every allowance, where it must lose orders at the chosen
    one."""
    at = label(allowance)

    def made(variant: str) -> list[dict[str, Any]]:
        return [rows[variant, c, s] for c in GATED for s in seeds]

    def new(variant: str, rule: dict[str, Any], allowance: int | None = allowance
            ) -> list[dict[str, Any]]:
        return execute_all([job(variant, c, s, rule, allowance) for c in GATED for s in seeds],
                           runs_dir, workers, progress)

    def same_files(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> bool:
        return len(a) == len(b) > 0 and all(
            x["files"] == y["files"] for x, y in zip(a, b, strict=True))

    steps: dict[str, Any] = {}
    registry = PlaybookRegistry(validate_policy)
    original = registry.create(make_policy(ORIGINAL, None), None, "author:initial")
    registry.propose(original)
    registry.promote(original, "the scripted seat's order", by="author:initial")

    before = len(registry.entries)
    for step, document in (
            ("invalid_refused", {**make_policy(REVISED, allowance), "rule": INVALID}),
            ("bare_rule_refused", REVISED)):
        try:
            registry.create(document, original, "author:drill")
        except RuleError as exc:
            refusal: str | None = str(exc)
        else:
            refusal = None
        steps[step] = {
            "ok": refusal is not None and len(registry.entries) == before,
            "document": document, "reason": refusal,
            "log_unchanged": len(registry.entries) == before}

    neutral_rows = new("no-effect", NO_EFFECT)
    neutral = registry.create(make_policy(NO_EFFECT, allowance), original, "author:drill")
    registry.propose(neutral)
    gate = decide(registry, neutral, neutral_rows, made("original"), seeds,
                  "valid, but no gain")
    identical = same_files(neutral_rows, made("original"))
    steps["no_effect"] = {
        "ok": identical and registry.status(neutral) == "rejected"
        and all("no seed with more" in r for r in gate["reasons"]),
        "identical_to_original": identical, "gate": gate}

    revised = registry.create(make_policy(REVISED, allowance), original, "author:scripted")
    registry.propose(revised)
    gate = decide(registry, revised, made(f"revised-W{at}"), made("original"), seeds)
    steps["adopted"] = {"ok": registry.active() == revised, "sha256": revised, "gate": gate}
    if registry.active() != revised:
        return {"passed": False, "steps": steps}, registry

    registry_file.write_text(registry.dumps(), encoding="utf-8")
    loaded = subprocess.run(
        [sys.executable, "-m", "aftershock.studies.release_order", "run-active",
         "--registry", str(registry_file), "--sha256", revised, "--condition", GATED[0],
         "--seed", str(seeds[0]), "--out", str(runs_dir)],
        capture_output=True, text=True, check=False)
    expected = rows[f"revised-W{at}", GATED[0], seeds[0]]["files"]
    steps["fresh_process"] = {
        "ok": loaded.returncode == 0 and json.loads(loaded.stdout)["files"] == expected,
        "error": loaded.stderr[-2000:] if loaded.returncode else None}

    harmful_rows = new("harmful-W" + at, HARMFUL)
    harmful = registry.create(make_policy(HARMFUL, allowance), revised, "author:drill")
    registry.propose(harmful)
    gate = decide(registry, harmful, harmful_rows, made(f"revised-W{at}"), seeds)
    steps["harmful_rejected"] = {
        "ok": registry.status(harmful) == "rejected"
        and any("fewer on time" in reason for reason in gate["reasons"])
        and not any("run is not of" in reason for reason in gate["reasons"]),
        "gate": gate, "gate_against_original":
            adoption_gate(harmful_rows, made("original"), seeds, registry.documents[harmful],
                          registry.documents[original])}

    registry.force_promote(harmful, "drill: put in service against its gate",
                           by="drill:operator")
    in_service = registry.active() == harmful
    watched = adoption_gate(
        new("harmful-in-service", HARMFUL), made(f"revised-W{at}"), seeds,
        registry.documents[harmful], registry.documents[revised], in_service=True)
    restored = None
    if not watched["passed"]:
        restored = registry.rollback("the same test failed in service", by="monitor",
                                     evidence=watched)
    again = new("after-rollback", *policy_parts(
        registry.documents[registry.active() or revised]))
    reproduced = same_files(again, made(f"revised-W{at}"))
    steps["forced_detected_rolled_back"] = {
        "ok": in_service and restored == revised and registry.active() == revised
        and reproduced, "detected": watched["reasons"], "parent_reproduced": reproduced}

    by_allowance = []
    for tried in ALLOWANCES:
        name = label(tried)
        got = harmful_rows if name == at else new(f"harmful-W{name}", HARMFUL, tried)
        by_allowance.append({
            "allowance": name,
            "on_time": {f"{r['condition']}/{r['seed']}": r["on_time"] for r in got},
            "against_revised": adoption_gate(
                got, made(f"revised-W{name}"), seeds, make_policy(HARMFUL, tried),
                make_policy(REVISED, tried)),
            "against_original": adoption_gate(
                got, made("original"), seeds, make_policy(HARMFUL, tried),
                make_policy(ORIGINAL, None))})
    # A refusal for want of a gain is not enough at the chosen allowance: the rule must be
    # seen to lose orders, against either parent.
    chosen = [r for r in by_allowance if r["allowance"] == label(CHOSEN_ALLOWANCE)]
    steps["harmful_at_every_allowance"] = {
        "ok": len(chosen) == 1 and all(
            not chosen[0][side]["passed"]
            and any("fewer on time" in reason for reason in chosen[0][side]["reasons"])
            for side in ("against_revised", "against_original")),
        "results": by_allowance}

    caught = {}
    for name, faulty in (("drops one", drop_one), ("repeats one", repeat_one)):
        directory = runs_dir / f"faulty-{name.split()[0]}"
        try:
            execute(job(directory.name, GATED[0], seeds[0], REVISED, allowance), runs_dir,
                    faulty)
        except StudyError as exc:
            caught[name] = str(exc)
    steps["faulty_evaluator_caught"] = {
        "ok": len(caught) == 2 and all("permutation" in m for m in caught.values()),
        "errors": caught}

    chain = registry.verify_chain()
    return {"passed": not chain and all(s["ok"] for s in steps.values()),
            "chain_problems": chain, "active": registry.active(), "steps": steps}, registry


# --- the whole of stage 1 -------------------------------------------------------------------


def plan(seeds: tuple[int, ...]) -> list[dict[str, Any]]:
    jobs = []
    for condition in CONDITIONS:
        for seed in seeds:
            jobs.append(job("plain", condition, seed, None))
            jobs.append(job("original", condition, seed, ORIGINAL))
            if condition in TRADED:
                jobs += [job(f"revised-W{label(w)}", condition, seed, REVISED, w)
                         for w in ALLOWANCES]
    return jobs


def run_study(out_dir: Path, bench_dir: Path, *, seeds: tuple[int, ...] = SEEDS,
              workers: int = MAX_WORKERS, overwrite: bool = False,
              progress: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Make every run, check it and write ``results.json``, ``orders.json``,
    ``registry.json`` and the runs under ``out_dir``."""
    if not set(seeds) <= set(SEEDS) or len(set(seeds)) != len(seeds) or not seeds:
        raise ValueError(f"stage 1 uses the known seeds only: {list(SEEDS)}")
    with reserve_output(out_dir):
        runs_dir = out_dir / "runs"
        if any(out_dir.iterdir()):
            if not overwrite:
                raise FileExistsError(f"{out_dir} is not empty")
            if runs_dir.is_symlink():
                raise FileExistsError(f"{runs_dir} is a link")
            if runs_dir.exists():
                shutil.rmtree(runs_dir)
            for name in ("results.json", "orders.json", "registry.json",
                         "registry-adopted.json"):
                (out_dir / name).unlink(missing_ok=True)
        planned = plan(seeds)
        done = execute_all(planned, runs_dir, workers, progress)
        rows = {(r["variant"], r["condition"], r["seed"]): r for r in done}
        failures = [f"{r['run_dir']}: {r['problems']}" for r in done if r["problems"]]
        if len(rows) != len(planned):
            failures.append("a planned run is missing or repeated")
        parity = check_parity(rows, runs_dir, bench_dir)
        if not parity["passed"]:
            failures.append("parity failed")
        table, problems = trade_off(rows, seeds)
        failures += problems
        lifecycle, registry = run_lifecycle(runs_dir, rows, seeds, workers,
                                            out_dir / "registry-adopted.json", progress)
        if not lifecycle["passed"]:
            failures.append("lifecycle failed")
        result = {
            "study": STUDY_ID, "stage": 1, "model_calls": 0, "seeds": list(seeds),
            "runs_planned": len(planned), "checks_passed": not failures,
            "failures": failures,
            "rules": {name: {"document": rule, "sha256": document_sha256(rule)}
                      for name, rule in (("original", ORIGINAL), ("revised", REVISED),
                                         ("no_effect", NO_EFFECT), ("harmful", HARMFUL))},
            "parity": parity, "trade_off": table, "lifecycle": lifecycle,
        }
        orders = {
            condition: {str(seed): {
                variant: {i: list(v) for i, v in sorted(
                    rows[variant, condition, seed]["read"]["releases"].items())}
                for variant in ("original", *(f"revised-W{label(w)}" for w in ALLOWANCES))}
                for seed in seeds}
            for condition in TRADED}
        for name, value in (("orders.json", orders), ("results.json", result)):
            (out_dir / name).write_text(
                json.dumps(value, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        (out_dir / "registry.json").write_text(registry.dumps(), encoding="utf-8")
        return result


def run_lifecycle_alone(out_dir: Path, allowance: int | None, *,
                        seeds: tuple[int, ...] = SEEDS, workers: int = MAX_WORKERS,
                        progress: Callable[[str], None] | None = None) -> dict[str, Any]:
    """The lifecycle under one allowance on the known seeds, in a new directory."""
    if not seeds or not set(seeds) <= set(SEEDS):
        raise ValueError(f"the lifecycle uses the known seeds only: {list(SEEDS)}")
    with reserve_output(out_dir):
        if any(out_dir.iterdir()):
            raise FileExistsError(f"{out_dir} is not empty")
        runs_dir = out_dir / "runs"
        jobs = [spec for spec in plan(seeds)
                if spec["condition"] in GATED and spec["variant"] != "plain"]
        rows = {(r["variant"], r["condition"], r["seed"]): r
                for r in execute_all(jobs, runs_dir, workers, progress)}
        unsound = [f"{r['run_dir']}: {r['problems']}" for r in rows.values() if r["problems"]]
        lifecycle, registry = run_lifecycle(runs_dir, rows, seeds, workers,
                                            out_dir / "registry-adopted.json", progress,
                                            allowance)
        result = {"study": STUDY_ID, "seeds": list(seeds),
                  "waiting_allowance": label(allowance), "unsound_runs": unsound,
                  "checks_passed": lifecycle["passed"] and not unsound, "lifecycle": lifecycle}
        (out_dir / "lifecycle.json").write_text(
            json.dumps(result, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        (out_dir / "registry.json").write_text(registry.dumps(), encoding="utf-8")
        return result
