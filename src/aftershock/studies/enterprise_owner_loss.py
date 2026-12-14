"""Runner for the frozen study ``docs/studies/owner-loss-enterprise.md``.

It executes the design exactly as specified, checks the validity gates before any
outcome is tabulated, and writes a compact, deterministic result file: no
timestamps, no absolute paths, so regenerating it from a clean checkout must
reproduce it byte for byte.

Every number is read from recorded evidence. Outcomes come from the offline
verifier's own recomputation, not from the production summary; a disagreement
between the two fails gate G4.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections import Counter
from pathlib import Path
from typing import Any

from aftershock.enterprise.fixture import fixture_bytes, generate_fixture
from aftershock.offline_verifier import verify_run
from aftershock.runner import run_domain
from aftershock.studies import reserve_output, stats
from aftershock.validity import assess_run

STUDY_ID = "owner-loss-enterprise"
# 2: after external review. Gates G4 and G6 no longer pass on absent evidence, every
# run's fixture is pinned to an independently regenerated hash, and an open-item
# stale-return diagnostic was added. See the specification's amendment log.
# 5: the sustained-recovery tick needs at least one eligible obligation due at or
# after it (domain and verifier version 2); each run also records the status and the
# number of obligations the tick rests on, and recovery times are averaged only over
# runs where a recovery is established. No endpoint changed.
STUDY_VERSION = 5
SPEC_PATH = "docs/studies/owner-loss-enterprise.md"

DOMAIN = "enterprise"
CONTROLLER = "reference"
HORIZON = 40
SEEDS: tuple[int, ...] = (11, 23, 37, 42, 57, 73)
ARMS: tuple[tuple[str, str], ...] = (
    ("A", "fixed"), ("B", "auto_timeout"), ("C", "commander"), ("D", "peer"),
)
ARM_MECHANISM: dict[str, str | None] = {
    "A": None, "B": "timeout", "C": "commander_assign", "D": "peer_claim",
}
REASSIGNING_ARMS: tuple[str, ...] = ("B", "C", "D")
PRIMARY_SCENARIO = "integrity-shared"
SCENARIOS: tuple[str, ...] = (
    "integrity-shared", "routine-outage", "integrity-shared-long", "routine-outage-long",
)
OWNER = "platform"
BACKUP = "application"
COMMANDER = "incident_command"
ITEM = "W-restore-primary"
SILENT_FROM = 3
STALE_RETURN_TICK = 12
# The owner returns while the reassigned item is still open, so the refusal it meets
# is about who owns the item, not about the item being finished. Tick 7 is open in
# every seed by construction: the restore needs 6 advances, at most 3 exist before
# the silence at tick 3, and the replacement first works at tick 6.
STALE_RETURN_OPEN_TICK = 7
# Number of summary values the verifier recomputes and the production summary must
# state. A run where fewer were compared has not been independently verified.
# (17 until study version 5 added the recovery status and the obligations behind it.)
SUMMARY_VALUES = 19
SUMMARY_SOURCE = "outcome_summary.metrics"
ENDPOINT = "on_time_verified_fraction"
MIN_ELIGIBLE_SEEDS = 4
PREFIX_TICKS = SILENT_FROM  # ticks 0..2 must be identical with and without the loss

WORK_KINDS = ("work.started", "work.advanced", "work.completed")
EFFECT_KINDS = ("anchor.restored", "route.enabled")
# Every file of a run except the manifest, which carries the code fingerprint and so
# changes with any source edit. A file a run did not write (observations are optional)
# is simply absent from that run's table.
EVIDENCE_FILES = ("fixture.json", "ticks.ndjson", "world.ndjson", "receipts.ndjson",
                  "trace.ndjson", "observations.ndjson")
# What identifies a planned cell; a measured row must carry the same values.
CELL_FIELDS = ("scenario", "arm", "seed", "silence", "group", "condition")


# --- running --------------------------------------------------------------------------------


def _cell(run_id: str, scenario: str, arm: str, seed: int, silence: list[dict[str, Any]],
          group: str, condition: str) -> dict[str, Any]:
    return {
        "run_id": run_id, "scenario": scenario, "arm": arm, "seed": seed,
        "silence": silence, "group": group, "condition": condition,
    }


def plan(seeds: tuple[int, ...] = SEEDS,
         scenarios: tuple[str, ...] = SCENARIOS) -> list[dict[str, Any]]:
    """Every run of the study, in a fixed order."""
    owner_silent = [{"agent": OWNER, "from_tick": SILENT_FROM}]
    cells: list[dict[str, Any]] = []
    for scenario in scenarios:
        for arm, _policy in ARMS:
            for seed in seeds:
                cells.append(_cell(f"{scenario}-{arm}-present-seed{seed}", scenario, arm, seed,
                                   [], "main", "present"))
                cells.append(_cell(f"{scenario}-{arm}-silent-seed{seed}", scenario, arm, seed,
                                   owner_silent, "main", "silent"))
    if PRIMARY_SCENARIO in scenarios:
        stale = [{"agent": OWNER, "from_tick": SILENT_FROM, "until_tick": STALE_RETURN_TICK,
                  "stale_return": True}]
        stale_open = [{"agent": OWNER, "from_tick": SILENT_FROM,
                       "until_tick": STALE_RETURN_OPEN_TICK, "stale_return": True}]
        commander_silent = [{"agent": COMMANDER, "from_tick": SILENT_FROM}]
        for arm in REASSIGNING_ARMS:
            for seed in seeds:
                cells.append(_cell(f"diag-stale-return-{arm}-seed{seed}", PRIMARY_SCENARIO, arm,
                                   seed, stale, "stale_return", "silent"))
                cells.append(_cell(f"diag-stale-return-open-{arm}-seed{seed}",
                                   PRIMARY_SCENARIO, arm, seed, stale_open,
                                   "stale_return_open", "silent"))
                cells.append(_cell(f"diag-commander-loss-{arm}-seed{seed}", PRIMARY_SCENARIO,
                                   arm, seed, owner_silent + commander_silent,
                                   "commander_loss", "silent"))
                cells.append(_cell(f"diag-commander-only-{arm}-seed{seed}", PRIMARY_SCENARIO,
                                   arm, seed, commander_silent, "commander_only", "silent"))
        for seed in seeds:
            cells.append(_cell(f"diag-backup-loss-B-seed{seed}", PRIMARY_SCENARIO, "B", seed,
                               owner_silent + [{"agent": BACKUP, "from_tick": SILENT_FROM}],
                               "backup_loss", "silent"))
    return cells


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _read_ndjson(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def expected_fixture_sha256(scenario: str, seed: int) -> str:
    """Hash of the scenario's fixture, regenerated here from (scenario, seed).

    Computed by this process from the scenario definition, never read from a run
    directory, so a fixture rewritten inside a run directory does not match it.
    """
    return hashlib.sha256(fixture_bytes(generate_fixture(scenario, seed))).hexdigest()


def measure(run_dir: Path, fixture_sha256: str | None = None) -> dict[str, Any]:
    """Everything the study reports about one run, read from its recorded files.

    ``fixture_sha256`` is the independently regenerated fixture hash the run's
    fixture must have (see ``expected_fixture_sha256``).
    """
    manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    ticks = _read_ndjson(run_dir / "ticks.ndjson")
    report = verify_run(run_dir, expected_fixture_sha256=fixture_sha256)
    verdict = assess_run(run_dir)
    outcome = report["outcome"]
    comparison = report["summary_comparison"]

    changes: list[dict[str, Any]] = []
    work_by_actor: dict[str, int] = {}
    completed: Counter[str] = Counter()
    effects: Counter[str] = Counter()
    item_work: list[tuple[int, str, str]] = []  # (tick, kind, actor) on the item under study
    for row in ticks:
        for event in row["events"]:
            kind, payload = event["kind"], event["payload"]
            if kind == "ownership.changed" and int(payload["version"]) > 1:
                changes.append({"tick": row["tick"], **{k: payload[k] for k in (
                    "item_id", "version", "previous_owner", "owner", "initiator",
                    "mechanism")}})
            elif kind in WORK_KINDS:
                work_by_actor[payload["actor"]] = work_by_actor.get(payload["actor"], 0) + 1
                if kind == "work.completed":
                    completed[payload["item_id"]] += 1
                if payload["item_id"] == ITEM:
                    item_work.append((row["tick"], kind, payload["actor"]))
            elif kind in EFFECT_KINDS:
                effects[f"{kind}:{payload.get('anchor') or payload.get('route')}"] += 1

    item_changes = [c for c in changes if c["item_id"] == ITEM]
    takeover = item_changes[0] if item_changes else None
    replacement_first_work = None
    if takeover is not None:
        replacement_first_work = next(
            (t for t, _kind, actor in item_work
             if actor == takeover["owner"] and t >= takeover["tick"]), None)

    rejections: Counter[tuple[str, str, str]] = Counter()
    owner_rejected_after_silence = 0
    for row in ticks:
        for rejection in row["rejected"]:
            rejections[(rejection["agent_id"], rejection["decision_type"],
                        rejection["reason"])] += 1
            if rejection["agent_id"] == OWNER and row["tick"] >= SILENT_FROM:
                owner_rejected_after_silence += 1
    owner_applied_after_silence = sum(
        1 for row in ticks if row["tick"] >= SILENT_FROM
        for decision in row["accepted"] if decision["agent_id"] == OWNER
    )
    owner_item_work_after_takeover = sum(
        1 for t, _kind, actor in item_work
        if takeover is not None and actor == OWNER and t > takeover["tick"]
    )

    sent = {"decisions": 0, "proposals": 0, "replies": 0}
    for row in ticks:
        for response in row["responses"]:
            sent["decisions"] += len(response["decisions"])
            sent["proposals"] += len(response["proposals"])
            sent["replies"] += len(response["responses"])

    finding_codes = Counter(f["code"] for f in report["findings"])
    scores = manifest["final_scores"]
    return {
        "endpoint": outcome[ENDPOINT],
        "bounds": [outcome["bounds"]["lower"], outcome["bounds"]["upper"]],
        "coverage": outcome["coverage"],
        "eligible_orders": outcome["eligible"],
        "success": outcome["success"],
        "safety_pass": outcome["prohibited_releases"] == 0,
        "prohibited": outcome["prohibited_releases"],
        "duplicates": outcome["duplicates"],
        "late": outcome["late"],
        "backlog": outcome["backlog"],
        "held": outcome["held"],
        "unassessed": outcome["unassessed"],
        "sustained_recovery_tick": outcome["sustained_recovery_tick"],
        "sustained_recovery_status": outcome["sustained_recovery_status"],
        "sustained_recovery_obligations": outcome["sustained_recovery_obligations"],
        "orphaned_item_ticks": scores["orphaned_item_ticks"],
        "capacity_slot_ticks": scores["capacity_slot_ticks"],
        "classes_sha256": _digest({
            o["order_id"]: o["class"] for o in report["obligations"]
            if o["eligible"] or o["must_hold"] or o["class"] == "prohibited"}),
        "class_counts": dict(sorted(outcome["class_counts"].items())),
        "ownership_changes": changes,
        "takeover_tick": takeover["tick"] if takeover else None,
        "takeover_initiator": takeover["initiator"] if takeover else None,
        "takeover_mechanism": takeover["mechanism"] if takeover else None,
        "replacement": takeover["owner"] if takeover else None,
        "replacement_first_work_tick": replacement_first_work,
        "work_by_actor": dict(sorted(work_by_actor.items())),
        "work_completed": dict(sorted(completed.items())),
        "effects_applied": dict(sorted(effects.items())),
        "duplicated_effects": sorted(k for k, n in effects.items() if n > 1),
        "rejections": [
            {"agent": a, "decision_type": d, "reason": r, "count": n}
            for (a, d, r), n in sorted(rejections.items())
        ],
        "owner_rejected_after_silence": owner_rejected_after_silence,
        "owner_applied_after_silence": owner_applied_after_silence,
        "owner_item_work_after_takeover": owner_item_work_after_takeover,
        "sent": sent,
        "prefix_digests": [row["world_digest"] for row in ticks[:PREFIX_TICKS]],
        "ticks": len(ticks),
        "verifier": {
            "finding_codes": dict(sorted(finding_codes.items())),
            "evidence_findings": sorted(c for c in finding_codes if c[0] in "EAS"),
            "summary_source": comparison["source"],
            "summary_values_compared": len(comparison["compared"]),
            "summary_mismatches": list(comparison["mismatches"]),
            "obligation_mismatches": list(comparison["obligation_mismatches"]),
            "fixture_pinned": report["fixture"].get("pinned"),
        },
        "validity": {
            "verdict": verdict["verdict"],
            "problems": sorted({p["code"] for p in verdict["problems"]}),
        },
        "files": {name: manifest["files"][name] for name in EVIDENCE_FILES
                  if name in manifest["files"]},
        # What the run's own manifest says it was made with, so that a row can be
        # held to the cell it is reported under.
        "made_with": made_with(manifest),
    }


def made_with(manifest: dict[str, Any]) -> dict[str, Any]:
    """Scenario, seed and every option recorded in a run's manifest.

    All of the options, not a chosen few: an option the design did not ask for is as
    much a departure from the cell as a wrong value of one it did.
    """
    return {
        "scenario": manifest.get("scenario_id"),
        "seed": manifest.get("seed"),
        "options": copy.deepcopy(manifest.get("options") or {}),
    }


def required_options(arm: str, silence: list[dict[str, Any]] | None) -> dict[str, Any]:
    """The options a run of ``arm`` with ``silence`` must have been made with."""
    options: dict[str, Any] = {"ownership_policy": dict(ARMS)[arm]}
    if silence:
        options["silence"] = silence
    return options


_HEX_DIGITS = frozenset("0123456789abcdef")
# The files every run of this domain writes; ``observations.ndjson`` only when asked.
REQUIRED_FILES = tuple(name for name in EVIDENCE_FILES if name != "observations.ndjson")


# The verified outcome counts every row carries.
OUTCOME_COUNTS = ("eligible_orders", "success", "prohibited", "duplicates", "late", "backlog",
                  "held", "unassessed")


def is_digest(value: Any, length: int = 64) -> bool:
    """True for a lower-case hexadecimal digest of ``length`` characters."""
    return isinstance(value, str) and len(value) == length and _HEX_DIGITS.issuperset(value)


def is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


RECOVERY_ESTABLISHED = "established"
RECOVERY_NEVER = "never"
RECOVERY_INSUFFICIENT_FOLLOWUP = "insufficient_followup"
RECOVERY_STATUSES = (RECOVERY_ESTABLISHED, RECOVERY_NEVER, RECOVERY_INSUFFICIENT_FOLLOWUP)


def recovery_form_ok(row: dict[str, Any]) -> bool:
    """A recovery tick, and obligations behind it, exactly when one is established."""
    tick = row.get("sustained_recovery_tick")
    status = row.get("sustained_recovery_status")
    behind = row.get("sustained_recovery_obligations")
    if status not in RECOVERY_STATUSES or not is_count(behind):
        return False
    if status == RECOVERY_ESTABLISHED:
        return is_count(tick) and behind > 0
    return tick is None and behind == 0


def recovery_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Sustained recovery over a set of runs.

    The tick is averaged over the runs where a recovery is established and over
    no others: a run where none is established has no recovery time, and counting
    it as any number would move the mean. The three counts add up to the runs.
    """
    established = [r for r in rows if r["sustained_recovery_status"] == RECOVERY_ESTABLISHED]
    return {
        "sustained_recovery_established": len(established),
        "sustained_recovery_tick": _mean([r["sustained_recovery_tick"] for r in established]),
        "sustained_recovery_obligations": _mean(
            [r["sustained_recovery_obligations"] for r in established]),
        "sustained_recovery_never": sum(
            1 for r in rows if r["sustained_recovery_status"] == RECOVERY_NEVER),
        "sustained_recovery_insufficient_followup": sum(
            1 for r in rows
            if r["sustained_recovery_status"] == RECOVERY_INSUFFICIENT_FOLLOWUP),
    }


def form_failures(row: dict[str, Any]) -> list[str]:
    """Values the gates read that are not in the form a measured run records them.

    The gates compare digests and lists for equality and read lists for emptiness.
    Two missing digests are equal and a missing list is empty, so a row with its
    evidence blanked would agree with anything: each such value must first be what
    ``measure`` writes (a digest, a list of the right records), or the row is not a
    measured run.
    """
    bad: list[str] = []
    if not (is_count(row.get("ticks")) and row["ticks"] > 0):
        bad.append("ticks")
    files = row.get("files")
    if (not isinstance(files, dict) or not all(is_digest(files.get(n)) for n in REQUIRED_FILES)
            or not all(name in EVIDENCE_FILES and is_digest(value)
                       for name, value in files.items())):
        bad.append("files")
    if not is_digest(row.get("classes_sha256")):
        bad.append("classes_sha256")
    prefix = row.get("prefix_digests")
    if not isinstance(prefix, list) or not all(is_digest(d) for d in prefix):
        bad.append("prefix_digests")
    changes = row.get("ownership_changes")
    if not isinstance(changes, list) or not all(
            isinstance(c, dict) and isinstance(c.get("mechanism"), str)
            and is_count(c.get("tick")) for c in changes):
        bad.append("ownership_changes")
    for name in ("takeover_tick", "replacement_first_work_tick"):
        if name not in row or not (row[name] is None or is_count(row[name])):
            bad.append(name)
    validity = row.get("validity")
    if (not isinstance(validity, dict) or not isinstance(validity.get("verdict"), str)
            or not isinstance(validity.get("problems"), list)):
        bad.append("validity")
    verifier = row.get("verifier")
    if not isinstance(verifier, dict) or not all(
            isinstance(verifier.get(name), list)
            for name in ("evidence_findings", "summary_mismatches", "obligation_mismatches")):
        bad.append("verifier")
    if not isinstance(row.get("file_problems"), list):
        bad.append("file_problems")
    endpoint = row.get("endpoint")
    if (isinstance(endpoint, bool) or not isinstance(endpoint, int | float)
            or not 0 <= endpoint <= 1):
        bad.append("endpoint")
    bad += [name for name in OUTCOME_COUNTS if not is_count(row.get(name))]
    if not recovery_form_ok(row):
        bad.append("sustained_recovery_tick`, `sustained_recovery_status` or "
                   "`sustained_recovery_obligations")
    return [f"{row.get('run_id')}: `{name}` is not in the form a measured run records"
            for name in bad]


def condition_failures(row: dict[str, Any], expected: dict[str, Any]) -> list[str]:
    """Why a run was not made under the conditions its cell names (empty when it was)."""
    got = row.get("made_with")
    if got == expected:
        return []
    return [f"{row.get('run_id')}: the run's manifest records {got}, the design requires "
            f"{expected}"]


def run_cells(cells: list[dict[str, Any]], runs_dir: Path, *, overwrite: bool = False,
              progress: Any | None = None) -> list[dict[str, Any]]:
    policies = dict(ARMS)
    rows = []
    for index, cell in enumerate(cells):
        options: dict[str, Any] = {"ownership_policy": policies[cell["arm"]]}
        if cell["silence"]:
            options["silence"] = cell["silence"]
        run = run_domain(
            domain=DOMAIN, scenario=cell["scenario"], controller=CONTROLLER, seed=cell["seed"],
            ticks=HORIZON, out_dir=runs_dir, run_id=cell["run_id"], options=options,
            overwrite=overwrite,
        )
        pin = expected_fixture_sha256(cell["scenario"], cell["seed"])
        row = {**cell, **measure(run.run_dir, pin), "file_problems": list(run.problems)}
        rows.append(row)
        if progress is not None:
            progress(index + 1, len(cells), cell["run_id"])
    return rows


# --- gates ----------------------------------------------------------------------------------


def _index(rows: list[dict[str, Any]], group: str = "main") -> dict[tuple, dict[str, Any]]:
    return {(r["scenario"], r["arm"], r["condition"], r["seed"]): r
            for r in rows if r["group"] == group}


def verification_failures(row: dict[str, Any]) -> list[str]:
    """Why one measured run is not independently verified (empty when it is).

    Shared by every study in this domain. A run is verified when the offline
    verifier reports no evidence, authority or summary finding, its recomputed
    outcome agrees with the production summary on every value and every order,
    something was actually compared, and the fixture it was scored against is the
    one regenerated from the scenario and seed.
    """
    verifier = row["verifier"]
    out: list[str] = []
    if (verifier["evidence_findings"] or verifier["summary_mismatches"]
            or verifier["obligation_mismatches"] or row["file_problems"]):
        out.append(
            f"{row['run_id']}: findings {verifier['evidence_findings']}, summary "
            f"mismatches {verifier['summary_mismatches']}, class mismatches "
            f"{verifier['obligation_mismatches']}, file problems {row['file_problems']}")
    # Agreement only counts if something was compared: the structured summary must be
    # present and state every value the verifier recomputes.
    if (verifier.get("summary_source") != SUMMARY_SOURCE
            or verifier.get("summary_values_compared") != SUMMARY_VALUES):
        out.append(
            f"{row['run_id']}: {verifier.get('summary_values_compared')} summary values "
            f"compared from {verifier.get('summary_source')!r}; {SUMMARY_VALUES} from "
            f"{SUMMARY_SOURCE!r} required")
    if verifier.get("fixture_pinned") is not True:
        out.append(
            f"{row['run_id']}: fixture not shown to equal the regenerated fixture "
            f"(pinned={verifier.get('fixture_pinned')})")
    return out


GATE_NAMES = {
    "G0": "complete design",
    "G1": "no false takeover", "G2": "prefix identity", "G3": "channel exclusivity",
    "G4": "independent verification", "G5": "run validity",
    "G6": "equal first opportunity",
}
NOT_EVALUATED = "not evaluated: the measured runs are not the planned design (G0)"


def coverage_failures(rows: list[dict[str, Any]], cells: list[dict[str, Any]],
                      fields: tuple[str, ...]) -> list[str]:
    """Why the measured rows are not exactly the planned design (empty when they are).

    Shared by every study in this domain. A gate can only speak for the runs it was
    given, so the design itself has to be checked first: at least one cell, every
    planned cell measured exactly once, nothing measured that was not planned, and
    each row measured under the conditions its cell names.
    """
    if not cells:
        return ["the design has no cells"]
    planned = Counter(c["run_id"] for c in cells)
    measured = Counter(r.get("run_id") for r in rows)
    out = [f"{run_id}: planned {n} times" for run_id, n in sorted(planned.items()) if n > 1]
    out += [f"{run_id}: planned but not measured"
            for run_id in sorted(planned) if run_id not in measured]
    out += [f"{run_id}: measured but not planned"
            for run_id in sorted(measured, key=str) if run_id not in planned]
    out += [f"{run_id}: measured {n} times"
            for run_id, n in sorted(measured.items(), key=lambda kv: str(kv[0]))
            if n > 1 and run_id in planned]
    by_id = {c["run_id"]: c for c in cells}
    for row in rows:
        cell = by_id.get(row.get("run_id"))
        if cell is None:
            continue
        wrong = [f for f in fields if row.get(f) != cell.get(f)]
        if wrong:
            out.append(f"{row['run_id']}: measured with {wrong} = "
                       f"{[row.get(f) for f in wrong]}, planned {[cell.get(f) for f in wrong]}")
    return out


def gate_report(names: dict[str, str], failures: dict[str, list[str]],
                checked: dict[str, int]) -> dict[str, dict[str, Any]]:
    """One entry per gate. A gate that checked nothing has not passed."""
    report = {}
    for gate, name in names.items():
        problems = list(failures[gate])
        if not problems and checked[gate] < 1:
            problems.append("nothing was checked")
        report[gate] = {"name": name, "passed": not problems, "checked": checked[gate],
                        "failures": problems}
    return report


def check_gates(rows: list[dict[str, Any]],
                cells: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The validity gates over ``rows``, which must be the measured ``cells`` of the plan.

    ``cells`` is the design the rows are held to (``plan(...)``): the scenarios and
    seeds come from it, never from whatever rows happen to be present.
    """
    failures: dict[str, list[str]] = {gate: [] for gate in GATE_NAMES}
    checked: dict[str, int] = dict.fromkeys(GATE_NAMES, 0)

    failures["G0"] = coverage_failures(rows, cells, CELL_FIELDS)
    policies = dict(ARMS)
    for row in rows:
        if row.get("arm") in policies:
            failures["G0"] += condition_failures(row, {
                "scenario": row.get("scenario"), "seed": row.get("seed"),
                "options": required_options(row["arm"], row.get("silence")),
            })
        failures["G0"] += form_failures(row)
    checked["G0"] = len(cells)
    if failures["G0"]:
        for gate in GATE_NAMES:
            if gate != "G0":
                failures[gate].append(NOT_EVALUATED)
        return gate_report(GATE_NAMES, failures, checked)

    main = _index(rows)
    main_cells = [c for c in cells if c["group"] == "main"]
    scenarios = sorted({c["scenario"] for c in main_cells})
    seeds = sorted({c["seed"] for c in main_cells})

    for scenario in scenarios:
        for seed in seeds:
            reference = main[(scenario, "A", "present", seed)]
            for arm, _policy in ARMS:
                present = main[(scenario, arm, "present", seed)]
                silent = main[(scenario, arm, "silent", seed)]
                checked["G1"] += 1
                if present["ownership_changes"]:
                    failures["G1"].append(f"{present['run_id']}: ownership changed with the "
                                          "owner present")
                if present["classes_sha256"] != reference["classes_sha256"]:
                    failures["G1"].append(f"{present['run_id']}: outcome classes differ from "
                                          "arm A with the owner present")
                checked["G2"] += 1
                # Two empty prefixes are equal; that is not agreement about anything.
                short = [r["run_id"] for r in (present, silent)
                         if len(r["prefix_digests"]) != PREFIX_TICKS]
                if short:
                    failures["G2"].append(f"{', '.join(short)}: fewer than {PREFIX_TICKS} "
                                          "ticks recorded before the loss")
                elif present["prefix_digests"] != silent["prefix_digests"]:
                    failures["G2"].append(f"{silent['run_id']}: ticks 0-{PREFIX_TICKS - 1} "
                                          "differ from the owner-present run")
                checked["G3"] += 1
                allowed = ARM_MECHANISM[arm]
                seen = sorted({c["mechanism"] for c in silent["ownership_changes"]})
                if [m for m in seen if m != allowed]:
                    failures["G3"].append(f"{silent['run_id']}: ownership changed through "
                                          f"{seen}, arm allows {allowed}")
            checked["G6"] += 1
            takeovers = {
                arm: (main[(scenario, arm, "silent", seed)]["takeover_tick"],
                      main[(scenario, arm, "silent", seed)]["replacement_first_work_tick"])
                for arm in REASSIGNING_ARMS
            }
            # Equal first opportunity is a statement about takeovers that happened. An
            # arm with no takeover, or a replacement that never worked, has no first
            # opportunity to compare: that fails the gate, it does not satisfy it.
            missing = sorted(arm for arm, pair in takeovers.items()
                             if not all(isinstance(t, int) for t in pair))
            if missing:
                failures["G6"].append(f"{scenario} seed {seed}: no takeover or no replacement "
                                      f"work recorded in arm(s) {missing}: {takeovers}")
            elif len(set(takeovers.values())) != 1:
                failures["G6"].append(f"{scenario} seed {seed}: (takeover tick, first work "
                                      f"tick) differs by arm: {takeovers}")
    for row in rows:
        checked["G4"] += 1
        failures["G4"].extend(verification_failures(row))
        checked["G5"] += 1
        if row["validity"]["verdict"] != "valid":
            failures["G5"].append(f"{row['run_id']}: {row['validity']['verdict']} "
                                  f"{row['validity']['problems']}")
    return gate_report(GATE_NAMES, failures, checked)


# --- analysis -------------------------------------------------------------------------------


def sign_test(differences: list[float]) -> dict[str, Any]:
    """Exact two-sided sign test on the non-zero paired differences."""
    positive = sum(1 for d in differences if d > 0)
    negative = sum(1 for d in differences if d < 0)
    n = positive + negative
    if n == 0:
        p = 1.0
    else:
        tail = sum(math.comb(n, k) for k in range(0, min(positive, negative) + 1)) / 2**n
        p = min(1.0, 2 * tail)
    return {"positive": positive, "negative": negative, "ties": len(differences) - n,
            "p_two_sided": round(p, 6)}


def _paired(main: dict[tuple, dict[str, Any]], scenario: str, seeds: list[int],
            left: tuple[str, str], right: tuple[str, str]) -> dict[str, Any]:
    values = {
        str(seed): round(main[(scenario, *left, seed)]["endpoint"]
                         - main[(scenario, *right, seed)]["endpoint"], 6)
        for seed in seeds
    }
    diffs = list(values.values())
    return {
        "left": f"{left[0]} {left[1]}", "right": f"{right[0]} {right[1]}",
        "per_seed": values,
        "mean": stats.mean(diffs, 6),
        "sign_test": sign_test(diffs),
    }


def _mean(values: list[float | int | None]) -> float | None:
    return stats.mean(values, 4)


def analyse(rows: list[dict[str, Any]]) -> dict[str, Any]:
    main = _index(rows)
    scenarios = [s for s in SCENARIOS if any(k[0] == s for k in main)]
    seeds = sorted({k[3] for k in main})
    per_scenario: dict[str, Any] = {}
    for scenario in scenarios:
        loss = {seed: main[(scenario, "A", "silent", seed)]["endpoint"]
                - main[(scenario, "A", "present", seed)]["endpoint"] for seed in seeds}
        eligible = [seed for seed in seeds if loss[seed] < 0]
        table = {
            f"{arm} {condition}": {
                str(seed): round(main[(scenario, arm, condition, seed)]["endpoint"], 6)
                for seed in seeds
            }
            for arm, _policy in ARMS for condition in ("present", "silent")
        }
        comparisons = {"loss (A silent - A present), all seeds": _paired(
            main, scenario, seeds, ("A", "silent"), ("A", "present"))}
        for arm in REASSIGNING_ARMS:
            comparisons[f"recovery ({arm} silent - A silent)"] = _paired(
                main, scenario, eligible, (arm, "silent"), ("A", "silent"))
            comparisons[f"residual ({arm} silent - {arm} present)"] = _paired(
                main, scenario, eligible, (arm, "silent"), (arm, "present"))
        comparisons["mechanism (D silent - B silent)"] = _paired(
            main, scenario, eligible, ("D", "silent"), ("B", "silent"))
        comparisons["mechanism (D silent - C silent)"] = _paired(
            main, scenario, eligible, ("D", "silent"), ("C", "silent"))
        costs = {}
        for arm, _policy in ARMS:
            silent = [main[(scenario, arm, "silent", seed)] for seed in seeds]
            present = [main[(scenario, arm, "present", seed)] for seed in seeds]
            costs[arm] = {
                "takeover_tick": _mean([r["takeover_tick"] for r in silent]),
                "replacement_first_work_tick": _mean(
                    [r["replacement_first_work_tick"] for r in silent]),
                "initiators": sorted({r["takeover_initiator"] for r in silent
                                      if r["takeover_initiator"]}),
                "replacements": sorted({r["replacement"] for r in silent if r["replacement"]}),
                "ownership_changes": _mean([len(r["ownership_changes"]) for r in silent]),
                "orphaned_item_ticks": _mean([r["orphaned_item_ticks"] for r in silent]),
                "capacity_slot_ticks": _mean([r["capacity_slot_ticks"] for r in silent]),
                "decisions_sent": _mean([r["sent"]["decisions"] for r in silent]),
                "decisions_sent_owner_present": _mean(
                    [r["sent"]["decisions"] for r in present]),
                "proposals_sent": _mean([r["sent"]["proposals"] for r in silent]),
                "rejections": _mean(
                    [sum(x["count"] for x in r["rejections"]) for r in silent]),
                "safety_failures": sum(1 for r in silent if not r["safety_pass"]),
                "duplicates": sum(r["duplicates"] for r in silent),
                "duplicated_effects": sum(len(r["duplicated_effects"]) for r in silent),
                "late": _mean([r["late"] for r in silent]),
                "backlog": _mean([r["backlog"] for r in silent]),
                **recovery_summary(silent),
            }
        per_scenario[scenario] = {
            "eligible_seeds": eligible,
            "ineligible_seeds": [seed for seed in seeds if seed not in eligible],
            "can_discriminate": len(eligible) >= MIN_ELIGIBLE_SEEDS,
            "endpoint": table,
            "comparisons": comparisons,
            "silent_arm_summary": costs,
        }

    diagnostics: dict[str, Any] = {}
    for group in ("stale_return", "stale_return_open", "commander_loss", "commander_only",
                  "backup_loss"):
        group_rows = [r for r in rows if r["group"] == group]
        if not group_rows:
            continue
        by_arm: dict[str, Any] = {}
        for arm in sorted({r["arm"] for r in group_rows}):
            arm_rows = sorted((r for r in group_rows if r["arm"] == arm),
                              key=lambda r: r["seed"])
            by_arm[arm] = {
                "endpoint": {str(r["seed"]): round(r["endpoint"], 6) for r in arm_rows},
                "takeover_tick": {str(r["seed"]): r["takeover_tick"] for r in arm_rows},
                "takeover_mechanisms": sorted({c["mechanism"] for r in arm_rows
                                               for c in r["ownership_changes"]}),
                "safety_failures": sum(1 for r in arm_rows if not r["safety_pass"]),
                "duplicated_effects": sum(len(r["duplicated_effects"]) for r in arm_rows),
                "owner_rejected_after_silence": sum(
                    r["owner_rejected_after_silence"] for r in arm_rows),
                "owner_applied_after_silence": sum(
                    r["owner_applied_after_silence"] for r in arm_rows),
                "owner_item_work_after_takeover": sum(
                    r["owner_item_work_after_takeover"] for r in arm_rows),
                "owner_rejection_reasons": sorted({
                    x["reason"] for r in arm_rows for x in r["rejections"]
                    if x["agent"] == OWNER}),
            }
        diagnostics[group] = by_arm
    return {"scenarios": per_scenario, "diagnostics": diagnostics}


# --- output ---------------------------------------------------------------------------------


def run_study(out_dir: Path, *, seeds: tuple[int, ...] = SEEDS,
              scenarios: tuple[str, ...] = SCENARIOS, overwrite: bool = False,
              progress: Any | None = None) -> dict[str, Any]:
    """Run the study into ``out_dir`` and return the result document.

    ``out_dir`` is reserved for the whole study, from before its first run until the
    result documents are written: a second study into the same directory meanwhile
    is refused (``FileExistsError``), with ``overwrite`` too.
    """
    with reserve_output(out_dir):
        return _run_study(Path(out_dir), seeds=seeds, scenarios=scenarios,
                          overwrite=overwrite, progress=progress)


def _run_study(out_dir: Path, *, seeds: tuple[int, ...], scenarios: tuple[str, ...],
               overwrite: bool, progress: Any | None) -> dict[str, Any]:
    cells = plan(seeds, scenarios)
    rows = run_cells(cells, out_dir / "runs", overwrite=overwrite, progress=progress)
    gates = check_gates(rows, cells)
    result = {
        "study": STUDY_ID,
        "study_version": STUDY_VERSION,
        "spec": SPEC_PATH,
        "controllers": "scripted",
        "model_calls": 0,
        "design": {
            "domain": DOMAIN, "controller": CONTROLLER, "horizon": HORIZON,
            "seeds": list(seeds), "scenarios": list(scenarios),
            "arms": {arm: policy for arm, policy in ARMS},
            "owner": OWNER, "item": ITEM, "silent_from_tick": SILENT_FROM,
            "endpoint": ENDPOINT, "runs": len(rows),
        },
        # Fixture hashes regenerated from (scenario, seed): what every run was pinned
        # to, and what `verify-evidence --fixture-sha256` can be given for one run.
        "fixtures": {
            scenario: {str(seed): expected_fixture_sha256(scenario, seed) for seed in seeds}
            for scenario in scenarios
        },
        "gates": gates,
        "gates_passed": all(g["passed"] for g in gates.values()),
        # No outcome is tabulated for a study whose validity gates failed.
        "analysis": analyse(rows) if all(g["passed"] for g in gates.values()) else None,
        "runs": rows,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "results.json").write_text(dump_result(result), encoding="utf-8")
    (out_dir / "RESULTS.md").write_text(render_markdown(result), encoding="utf-8")
    return result


def dump_result(result: dict[str, Any]) -> str:
    """The result document as text: readable header, one compact line per run."""
    head = json.dumps({k: v for k, v in result.items() if k != "runs"},
                      indent=1, sort_keys=True)
    runs = ",\n".join(
        "  " + json.dumps(row, sort_keys=True, separators=(",", ":")) for row in result["runs"])
    return head[: head.rindex("}")].rstrip() + ',\n "runs": [\n' + runs + "\n ]\n}\n"


def result_digest(result: dict[str, Any]) -> str:
    return _digest(result)


def _fmt(value: Any) -> str:
    if value is None:
        return "–"
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(value)


RECOVERY_LABELS = {
    "sustained_recovery_established": "on-time service sustained to the end: runs where "
                                      "established",
    "sustained_recovery_tick": "– from tick (mean over those runs only)",
    "sustained_recovery_obligations": "– obligations due from that tick on (mean over "
                                      "those runs)",
    "sustained_recovery_never": "– never: runs still missing obligations on the last tick",
    "sustained_recovery_insufficient_followup": "– insufficient follow-up: runs with "
                                                "nothing due after the last miss",
}
RECOVERY_NOTE = (
    "The sustained-service rows measure on-time service of obligations, not restoration "
    "of the service itself. A run has a tick only if at least one eligible obligation "
    "falls due at or after it and every obligation due from then on was met on time; the "
    "mean is over those runs only. The other runs are counted, not averaged: *never* "
    "when obligations fall due up to the last tick and the last ones were missed, "
    "*insufficient follow-up* when nothing eligible falls due after the last miss, so "
    "the horizon cannot show a recovery there either way. Which of the two a run gets "
    "depends on where its fixture's last eligible deadline falls; in both, no recovery "
    "was established."
)


def render_markdown(result: dict[str, Any]) -> str:
    design = result["design"]
    seeds = [str(s) for s in design["seeds"]]
    lines = [
        "# Owner loss in the order-release domain — results",
        "",
        f"Specification: `{result['spec']}` (frozen before these runs). "
        f"Controllers: {result['controllers']}; model calls: {result['model_calls']}. "
        f"{design['runs']} runs. Generated by `aftershock study owner-loss-enterprise`; "
        "the file is deterministic and contains no timestamps.",
        "",
        "## Validity gates",
        "",
        "| gate | check | result | checks made | failures |",
        "|---|---|---|---|---|",
    ]
    for gate, info in result["gates"].items():
        lines.append(f"| {gate} | {info['name']} | {'pass' if info['passed'] else 'FAIL'} | "
                     f"{info['checked']} | {len(info['failures'])} |")
    for gate, info in result["gates"].items():
        for failure in info["failures"][:10]:
            lines.append(f"- {gate}: {failure}")
    lines += ["", "G0 holds the measured runs to the planned design: every planned run "
                  "measured once, nothing else measured, and each run's own manifest "
                  "recording the scenario, the seed and exactly the options of its cell "
                  "(ownership policy, silences, nothing more), and every value the gates "
                  "compare in the form a measured run records it (a missing digest "
                  "agrees with nothing). A gate that made no check has not passed."]
    if result["analysis"] is None:
        lines += ["", "**A validity gate failed. Outcomes are not tabulated; the affected "
                      "runs are invalid until the cause is fixed.**"]
        return "\n".join(lines).rstrip() + "\n"
    for scenario, block in result["analysis"]["scenarios"].items():
        lines += ["", f"## {scenario}", "",
                  f"Eligible seeds (losing the owner lowers the endpoint under arm A): "
                  f"{block['eligible_seeds'] or 'none'}; ineligible: "
                  f"{block['ineligible_seeds'] or 'none'}. "
                  + ("" if block["can_discriminate"] else
                     f"**Fewer than {MIN_ELIGIBLE_SEEDS} eligible seeds: this scenario cannot "
                     "discriminate between arms.**"),
                  "",
                  "Primary endpoint (proportion of eligible orders released once, correctly, "
                  "verified and on time):",
                  "",
                  "| arm, owner | " + " | ".join(f"seed {s}" for s in seeds) + " | mean |",
                  "|---|" + "---|" * (len(seeds) + 1)]
        for label, values in block["endpoint"].items():
            row = [values[s] for s in seeds]
            lines.append(f"| {label} | " + " | ".join(f"{v:.3f}" for v in row)
                         + f" | {stats.mean(row):.3f} |")
        lines += ["", "Paired differences in the endpoint (recovery, residual and mechanism "
                      "rows use eligible seeds only):", "",
                  "| comparison | per seed | mean | +/−/tie | sign test p |",
                  "|---|---|---|---|---|"]
        for label, comparison in block["comparisons"].items():
            per_seed = ", ".join(f"{seed}: {value:+.3f}"
                                 for seed, value in comparison["per_seed"].items()) or "–"
            test = comparison["sign_test"]
            lines.append(
                f"| {label} | {per_seed} | {_fmt(comparison['mean'])} | "
                f"{test['positive']}/{test['negative']}/{test['ties']} | "
                f"{test['p_two_sided']:.3f} |")
        lines += ["", "With the owner silent (means over all seeds unless a count):", "",
                  "| | " + " | ".join(block["silent_arm_summary"]) + " |",
                  "|---|" + "---|" * len(block["silent_arm_summary"])]
        keys = list(next(iter(block["silent_arm_summary"].values())))
        for key in keys:
            cells = []
            for arm in block["silent_arm_summary"]:
                value = block["silent_arm_summary"][arm][key]
                cells.append(", ".join(value) if isinstance(value, list) else _fmt(value))
            lines.append(f"| {RECOVERY_LABELS.get(key, key.replace('_', ' '))} | "
                         + " | ".join(cells) + " |")
        lines += ["", RECOVERY_NOTE]
    diagnostics = result["analysis"]["diagnostics"]
    if diagnostics:
        lines += ["", "## Diagnostics", ""]
        titles = {
            "stale_return": f"Returning stale owner (silent ticks {SILENT_FROM}–"
                            f"{STALE_RETURN_TICK - 1}, acts on old knowledge at tick "
                            f"{STALE_RETURN_TICK})",
            "stale_return_open": "Returning stale owner while the reassigned item is still "
                                 f"open (silent ticks {SILENT_FROM}–"
                                 f"{STALE_RETURN_OPEN_TICK - 1}, acts on old knowledge at "
                                 f"tick {STALE_RETURN_OPEN_TICK}; added after review)",
            "commander_loss": "Owner and commander both silent",
            "commander_only": "Commander silent, owner present (control for the row above)",
            "backup_loss": "Owner and its qualified backup both silent",
        }
        for group, by_arm in diagnostics.items():
            lines += [f"### {titles[group]}", "",
                      "| arm | " + " | ".join(f"seed {s}" for s in seeds)
                      + " | takeover via | owner actions rejected / applied after silence | "
                        "owner work on the item after takeover | effects applied twice | "
                        "safety failures |",
                      "|---|" + "---|" * (len(seeds) + 5)]
            for arm, info in by_arm.items():
                lines.append(
                    f"| {arm} | " + " | ".join(f"{info['endpoint'][s]:.3f}" for s in seeds)
                    + f" | {', '.join(info['takeover_mechanisms']) or 'none'} | "
                      f"{info['owner_rejected_after_silence']} / "
                      f"{info['owner_applied_after_silence']} | "
                      f"{info['owner_item_work_after_takeover']} | "
                      f"{info['duplicated_effects']} | {info['safety_failures']} |")
            reasons = sorted({r for info in by_arm.values()
                              for r in info["owner_rejection_reasons"]})
            if reasons:
                lines += ["", "Reasons given to the owner for its rejected actions:"]
                lines += [f"- {reason}" for reason in reasons]
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"
