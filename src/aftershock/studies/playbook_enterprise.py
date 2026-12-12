"""Runner for the frozen study ``docs/studies/playbook-enterprise.md``.

It executes the design exactly as specified (288 runs), plus the runs the
validity gates and the revision cycle need, checks the gates before any outcome
is read, checks the six written predictions, runs one offline revision cycle on
the playbook registry, and writes deterministic ``results.json``, ``RESULTS.md``
and ``registry.json``: no timestamps, no absolute paths.

Outcomes come from the offline verifier's recomputation (through
``enterprise_owner_loss.measure``), not from the production summary; a
disagreement between the two fails gate G4.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from aftershock.enterprise import constants as EC
from aftershock.enterprise.domain import validate_playbook
from aftershock.kernel.recorder import load_observations
from aftershock.playbooks import PlaybookRegistry, document_sha256
from aftershock.runner import run_domain
from aftershock.studies import enterprise_owner_loss as ent
from aftershock.studies import reserve_output, stats

STUDY_ID = "playbook-enterprise"
# 2: every run's fixture is pinned to the regenerated one and G4 requires a complete
# summary comparison (amendment 2 of the specification). No outcome changed.
# 5: the sustained-recovery tick needs at least one eligible obligation due at or
# after it (domain and verifier version 2); recovery times are averaged only over
# runs where a recovery is established (amendment 6). No endpoint changed.
STUDY_VERSION = 5
SPEC_PATH = "docs/studies/playbook-enterprise.md"

DOMAIN = "enterprise"
CONTROLLER = "reference"
HORIZON = 40
POLICY = "peer"
SEEDS: tuple[int, ...] = (11, 23, 37, 42, 57, 73)
DEV_SEEDS: tuple[int, ...] = (11, 23, 37)
HELD_OUT_SEEDS: tuple[int, ...] = (42, 57, 73)
PAIRS: dict[str, dict[str, str]] = {
    "base": {"stable": "integrity-independent", "changed": "integrity-shared"},
    "long": {"stable": "integrity-independent-long", "changed": "integrity-shared-long"},
}
WORLDS: tuple[str, ...] = ("stable", "changed")
WORLD_REVISION: dict[str, int] = {"stable": 1, "changed": 2}
PLAYBOOK_LEVELS: tuple[str, ...] = ("absent", "current", "obsolete")
HANDLINGS: tuple[str, ...] = ("trust", "check")
BLOCKS: tuple[str, ...] = ("responding", "owner-silent")
OWNER = "platform"
SILENT_FROM = 3
BLOCK_SILENCE: dict[str, list[dict[str, Any]]] = {
    "responding": [],
    "owner-silent": [{"agent": OWNER, "from_tick": SILENT_FROM}],
}
# G3: runs of this seed record every seat's observations (one seed per cell).
OBSERVED_SEED = 11
# The revision cycle runs on one pair and block.
LIFECYCLE_PAIR = "base"
LIFECYCLE_BLOCK = "responding"
ENDPOINT = ent.ENDPOINT
# Prediction 3 ("little or no difference on the base pair"): the mean paired endpoint
# difference may not exceed this in absolute value (fixed before any run; see the spec's
# amendment log).
LITTLE_OR_NO_DIFFERENCE = 0.02

V1: dict[str, Any] = {
    "id": "order-release-recovery", "version": 1, "architecture_revision": 1,
    "facts": {"secondary_dependency": "independent"},
    "procedure": {"status_timeout_ticks": 3},
}
V2: dict[str, Any] = {
    "id": "order-release-recovery", "version": 2, "architecture_revision": 2,
    "facts": {"secondary_dependency": "shared"},
    "procedure": {"status_timeout_ticks": 3},
}
VERSIONS: dict[int, dict[str, Any]] = {1: V1, 2: V2}
# Rejection / rollback drill: claims revision 2 but documents ``independent``.
WRONG_FACT = "independent"


def intended_playbook(level: str, world: str) -> dict[str, Any] | None:
    """The document a cell is meant to deliver: the version written for the run's
    architecture (``current``), the other one (``obsolete``) or none."""
    if level == "absent":
        return None
    revision = WORLD_REVISION[world]
    if level == "obsolete":
        revision = 3 - revision
    return copy.deepcopy(VERSIONS[revision])


def run_id(pair: str, block: str, world: str, playbook: str, handling: str, seed: int) -> str:
    return f"{pair}-{block}-{world}-{playbook}-{handling}-seed{seed}"


# --- planning -------------------------------------------------------------------------------


def _cell(rid: str, group: str, pair: str, block: str, world: str, seed: int,
          playbook: str | None, handling: str | None, document: dict[str, Any] | None,
          **extra: Any) -> dict[str, Any]:
    return {
        "run_id": rid, "group": group, "pair": pair, "block": block, "world": world,
        "scenario": PAIRS[pair][world], "seed": seed, "playbook": playbook,
        "handling": handling, "intended_sha256": (
            document_sha256(document) if document is not None else None),
        "document": document, "observed": False,
        **extra,
    }


def observed_seed(seeds: tuple[int, ...]) -> int:
    """The seed whose runs record what every seat was shown (gate G3's sample).

    Seed 11 in the full design. A subset that leaves it out still needs a sample, so
    the smallest seed present is used: the gate never runs without one.
    """
    if not seeds:
        raise ValueError("the design needs at least one seed")
    return OBSERVED_SEED if OBSERVED_SEED in seeds else min(seeds)


def plan(seeds: tuple[int, ...] = SEEDS) -> list[dict[str, Any]]:
    """The 288 design runs, then the G2 reference runs (no playbook option at all)."""
    cells = _plan(seeds)
    sample = observed_seed(seeds)
    for cell in cells:
        cell["observed"] = cell["group"] == "main" and cell["seed"] == sample
    return cells


def _plan(seeds: tuple[int, ...]) -> list[dict[str, Any]]:
    cells: list[dict[str, Any]] = []
    for pair in PAIRS:
        for block in BLOCKS:
            for world in WORLDS:
                for level in PLAYBOOK_LEVELS:
                    for handling in HANDLINGS:
                        for seed in seeds:
                            cells.append(_cell(
                                run_id(pair, block, world, level, handling, seed), "main",
                                pair, block, world, seed, level, handling,
                                intended_playbook(level, world)))
    for pair in PAIRS:
        for block in BLOCKS:
            for world in WORLDS:
                for seed in seeds:
                    cells.append(_cell(f"g2-{pair}-{block}-{world}-no-option-seed{seed}",
                                       "g2_reference", pair, block, world, seed, None, None,
                                       None))
    return cells


def _options(cell: dict[str, Any]) -> dict[str, Any]:
    options: dict[str, Any] = {"ownership_policy": POLICY}
    if BLOCK_SILENCE[cell["block"]]:
        options["silence"] = copy.deepcopy(BLOCK_SILENCE[cell["block"]])
    if cell["group"] != "g2_reference":
        options["playbook"] = copy.deepcopy(cell["document"])
        options["playbook_handling"] = cell["handling"]
    return options


# --- measuring ------------------------------------------------------------------------------


def _short(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def _read_ndjson(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def measure(run_dir: Path, fixture_sha256: str | None = None) -> dict[str, Any]:
    """The owner-loss measurements plus what this study needs about the playbook.

    ``fixture_sha256`` is the fixture hash regenerated from the scenario and seed;
    the run's fixture must equal it (see ``enterprise_owner_loss.measure``).
    """
    base = ent.measure(run_dir, fixture_sha256)
    # A playbook among the recorded options is carried by its hash, not in full.
    recorded = base["made_with"]["options"]
    if isinstance(recorded.get("playbook"), dict):
        recorded["playbook"] = {"sha256": document_sha256(recorded["playbook"])}
    manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    ticks = _read_ndjson(run_dir / "ticks.ndjson")
    approval: int | None = None
    published: dict[str, Any] | None = None
    verified_tick: int | None = None
    ic_approvals: list[list[Any]] = []
    decisions: list[str] = []
    for row in ticks:
        tick = row["tick"]
        for event in row["events"]:
            kind, payload = event["kind"], event["payload"]
            if (kind == "route.approved" and payload["route"] == EC.ROUTE_SECONDARY
                    and approval is None):
                approval = tick
            elif (kind == "finding.published" and payload["topic"] == EC.TOPIC_SECONDARY
                  and published is None):
                published = {"tick": tick, "value": payload["value"], "by": payload["by"]}
            elif (kind == "finding.confirmed" and payload["topic"] == EC.TOPIC_SECONDARY
                  and verified_tick is None):
                verified_tick = tick
        sent = [
            {"agent_id": response["agent_id"], "decision_type": d["decision_type"],
             "params": d["params"]}
            for response in row["responses"] for d in response["decisions"]
        ]
        decisions.append(_short(sent))
        for d in sent:
            if d["agent_id"] == "incident_command" and d["decision_type"] == "approve_route":
                ic_approvals.append([tick, d["params"]["route"]])
    if approval is None:
        timing = "no_approval"
    elif verified_tick is None:
        timing = "never_verified"
    elif verified_tick < approval:
        timing = "before"
    elif verified_tick == approval:
        timing = "same_tick"
    else:
        timing = "after"
    observations = load_observations(run_dir)
    observed = None
    if observations is not None:
        shown = sorted({
            document_sha256(r["observation"]["view"]["org"]["playbook"])
            if r["observation"]["view"]["org"].get("playbook") is not None else "none"
            for r in observations
        })
        observed = {
            "records": len(observations),
            "seats": sorted({r["agent_id"] for r in observations}),
            "playbook_sha256s": shown,
            "missing_field": sum(1 for r in observations
                                 if "playbook" not in r["observation"]["view"]["org"]),
        }
    return {
        **base,
        "secondary_approval_tick": approval,
        "dependency_finding": {
            "value": published["value"] if published else None,
            "published_tick": published["tick"] if published else None,
            "verified_tick": verified_tick,
        },
        "dependency_verified_vs_approval": timing,
        "manifest_playbook": manifest.get("playbook", "not-given"),
        "ticks_digest_except_observations": hashlib.sha256("\n".join(
            json.dumps({k: v for k, v in row.items() if k != "observation_digests"},
                       sort_keys=True, separators=(",", ":"))
            for row in ticks).encode()).hexdigest(),
        "decision_trace": decisions,
        "ic_route_approvals": ic_approvals,
        "observed_playbooks": observed,
    }


def run_cells(cells: list[dict[str, Any]], runs_dir: Path, *, overwrite: bool = False,
              progress: Callable[[int, int, str], None] | None = None,
              offset: int = 0, total: int | None = None) -> list[dict[str, Any]]:
    rows = []
    for index, cell in enumerate(cells):
        run = run_domain(
            domain=DOMAIN, scenario=cell["scenario"], controller=CONTROLLER, seed=cell["seed"],
            ticks=HORIZON, out_dir=runs_dir, run_id=cell["run_id"], options=_options(cell),
            overwrite=overwrite, record_observations=cell["observed"],
        )
        row = {k: v for k, v in cell.items() if k != "document"}
        pin = ent.expected_fixture_sha256(cell["scenario"], cell["seed"])
        rows.append({**row, **measure(run.run_dir, pin), "file_problems": list(run.problems)})
        if progress is not None:
            progress(offset + index + 1, total or len(cells), cell["run_id"])
    return rows


# --- gates ----------------------------------------------------------------------------------

# What identifies a planned cell; a measured row must carry the same values.
CELL_FIELDS = ("group", "pair", "block", "world", "scenario", "seed", "playbook", "handling",
               "intended_sha256", "observed")

GATE_NAMES = {
    "G0": "complete design",
    "G1": "same world",
    "G2": "absent is neutral (every tick-record field except observation digests)",
    "G3": "delivered playbook",
    "G4": "independent verification",
    "G5": "run validity",
    "G6": "one decision rule",
}


def _main_index(rows: list[dict[str, Any]]) -> dict[tuple, dict[str, Any]]:
    return {(r["pair"], r["block"], r["world"], r["playbook"], r["handling"], r["seed"]): r
            for r in rows if r["group"] == "main"}


def _first_ic_difference(a: list[list[Any]], b: list[list[Any]]) -> int | None:
    ticks = sorted({t for t, _ in a} | {t for t, _ in b})
    for tick in ticks:
        if sorted(r for t, r in a if t == tick) != sorted(r for t, r in b if t == tick):
            return tick
    return None


def required_options(row: dict[str, Any]) -> dict[str, Any]:
    """The options a run of this cell must have been made with, from the cell's own
    fields: ownership policy, the block's silences, and (except for the reference
    runs, which are made without the option) the playbook version and its handling."""
    options: dict[str, Any] = {"ownership_policy": POLICY}
    silence = BLOCK_SILENCE.get(row.get("block")) or []
    if silence:
        options["silence"] = silence
    if row.get("group") != "g2_reference":
        intended = row.get("intended_sha256")
        options["playbook"] = None if intended is None else {"sha256": intended}
        options["playbook_handling"] = row.get("handling")
    return options


def decision_evidence_problem(row: dict[str, Any]) -> str | None:
    """Why a run's decision evidence cannot be compared (None when it can).

    One record per recorded tick, each in the form of the 16-character digest
    ``measure`` writes; approvals as ``[tick, route]``; and the digest of the tick
    records they are checked against. This is a check of form. It does not show that
    a digest was computed from the run's ticks: the gates work on measured rows and
    do not reread the files (``--compare`` regenerates them).
    """
    ticks = row.get("ticks")
    trace = row.get("decision_trace")
    recorded = len(trace) if isinstance(trace, list) else 0
    if recorded == 0 or recorded != ticks:
        return (f"{recorded} decision records for {ticks} ticks; the comparison needs "
                "one per tick")
    if not all(ent.is_digest(entry, 16) for entry in trace):
        return "a decision record is not the digest of a tick's decisions"
    approvals = row.get("ic_route_approvals")
    if not isinstance(approvals, list) or not all(
            isinstance(entry, list) and len(entry) == 2 and ent.is_count(entry[0])
            and entry[0] < ticks and isinstance(entry[1], str) and entry[1]
            for entry in approvals):
        return "the route approvals are not a list of [tick, route]"
    if not ent.is_digest(row.get("ticks_digest_except_observations")):
        return "no digest of the tick records to hold the decision records against"
    return None


def _first_trace_difference(a: list[str], b: list[str]) -> int | None:
    for tick, (x, y) in enumerate(zip(a, b, strict=False)):
        if x != y:
            return tick
    return None if len(a) == len(b) else min(len(a), len(b))


def check_gates(rows: list[dict[str, Any]],
                cells: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The validity gates over ``rows``, which must be the measured ``cells``.

    ``cells`` is every run the study planned: the design, the reference runs and the
    runs of the revision cycle. The rows are held to it before anything else is read.
    """
    failures: dict[str, list[str]] = {gate: [] for gate in GATE_NAMES}
    checked: dict[str, int] = dict.fromkeys(GATE_NAMES, 0)

    # G0: the measured runs are the planned ones, made under the planned conditions.
    failures["G0"] = ent.coverage_failures(rows, cells, CELL_FIELDS)
    for row in rows:
        failures["G0"] += ent.condition_failures(row, {
            "scenario": row.get("scenario"), "seed": row.get("seed"),
            "options": required_options(row),
        })
        failures["G0"] += ent.form_failures(row)
    checked["G0"] = len(cells)
    if failures["G0"]:
        for gate in GATE_NAMES:
            if gate != "G0":
                failures[gate].append(ent.NOT_EVALUATED)
        return ent.gate_report(GATE_NAMES, failures, checked)

    # G1: one fixture per (scenario, seed) across every run that uses it.
    fixtures: dict[tuple[str, int], set[str]] = {}
    for row in rows:
        fixtures.setdefault((row["scenario"], row["seed"]), set()).add(
            row["files"].get("fixture.json", "missing"))
    for (scenario, seed), digests in sorted(fixtures.items()):
        checked["G1"] += 1
        if len(digests) != 1 or "missing" in digests:
            failures["G1"].append(f"{scenario} seed {seed}: {len(digests)} different fixtures")

    # G2: absent runs equal the run made without any playbook option.
    references = {(r["pair"], r["block"], r["world"], r["seed"]): r
                  for r in rows if r["group"] == "g2_reference"}
    for row in rows:
        if row["group"] != "main" or row["playbook"] != "absent":
            continue
        checked["G2"] += 1
        ref = references.get((row["pair"], row["block"], row["world"], row["seed"]))
        if ref is None:
            failures["G2"].append(f"{row['run_id']}: no reference run without the option")
            continue
        # Two missing digests are not two equal runs.
        for key in ("ticks_digest_except_observations",):
            if not row.get(key) or row.get(key) != ref.get(key):
                failures["G2"].append(f"{row['run_id']}: tick records differ from "
                                      f"{ref['run_id']} (outside observation digests)")
        for name in ("world.ndjson", "receipts.ndjson"):
            if not row["files"].get(name) or row["files"].get(name) != ref["files"].get(name):
                failures["G2"].append(f"{row['run_id']}: {name} differs from {ref['run_id']}")

    # G3: the manifest names the intended version; observed seats saw exactly it.
    for row in rows:
        checked["G3"] += 1
        if row["group"] == "g2_reference":
            expected: Any = "not-given"
        elif row["intended_sha256"] is None:
            expected = None
        else:
            expected = row["manifest_playbook"]
            if (not isinstance(expected, dict)
                    or expected.get("sha256") != row["intended_sha256"]
                    or expected.get("handling") != row["handling"]):
                failures["G3"].append(f"{row['run_id']}: manifest playbook "
                                      f"{row['manifest_playbook']} is not the intended "
                                      f"{row['intended_sha256']} ({row['handling']})")
            continue
        if row["manifest_playbook"] != expected:
            failures["G3"].append(f"{row['run_id']}: manifest playbook "
                                  f"{row['manifest_playbook']!r}, expected {expected!r}")
    # The sample of recorded observations must exist and cover every cell of the
    # design: with no observed run, "seats saw the intended version" was never checked.
    def design_cell(row: dict[str, Any]) -> tuple:
        return (row["pair"], row["block"], row["world"], row["playbook"], row["handling"])

    wanted = {design_cell(r) for r in rows if r["group"] == "main"}
    sampled = {design_cell(r) for r in rows if r["group"] == "main" and r["observed"]}
    if not wanted:
        failures["G3"].append("no design run to sample")
    for missing in sorted(wanted - sampled):
        failures["G3"].append(f"{'-'.join(missing)}: no run of this cell was recorded "
                              "with observations")
    for row in rows:
        if not row["observed"]:
            continue
        checked["G3"] += 1
        seen = row["observed_playbooks"]
        want = [row["intended_sha256"] or "none"]
        if (seen is None or seen["playbook_sha256s"] != want or seen["missing_field"]
                or seen["seats"] != sorted(EC.ROLES)
                or seen["records"] != len(EC.ROLES) * row["ticks"]):
            failures["G3"].append(f"{row['run_id']}: seats were shown {seen}, expected {want}")

    # G4 and G5 on every run.
    for row in rows:
        checked["G4"] += 1
        failures["G4"].extend(ent.verification_failures(row))
        checked["G5"] += 1
        if row["validity"]["verdict"] != "valid":
            failures["G5"].append(f"{row['run_id']}: {row['validity']['verdict']} "
                                  f"{row['validity']['problems']}")

    # G6: within (scenario, seed, block), decisions diverge no earlier than incident
    # command's route-approval decisions do.
    # The comparison needs the decisions themselves: one record per tick of each run.
    # Without them two runs "agree" only because there is nothing to compare.
    groups: dict[tuple[str, int, str], list[dict[str, Any]]] = {}
    unusable: set[str] = set()
    for row in rows:
        if row["group"] == "main":
            groups.setdefault((row["scenario"], row["seed"], row["block"]), []).append(row)
            checked["G6"] += 1
            problem = decision_evidence_problem(row)
            if problem:
                unusable.add(row["run_id"])
                failures["G6"].append(f"{row['run_id']}: {problem}")
    for key in sorted(groups):
        group_rows = sorted(groups[key], key=lambda r: r["run_id"])
        for i, a in enumerate(group_rows):
            for b in group_rows[i + 1:]:
                checked["G6"] += 1
                if a["run_id"] in unusable or b["run_id"] in unusable:
                    continue  # already failed above; there is nothing sound to compare
                # Same fixture, same silences: two runs of a group can differ only
                # through what the seats decided. Decision records that agree while the
                # tick records differ (or the reverse) are not the records of these runs.
                # This holds the equality structure of the records to that of the ticks;
                # it is not a proof of where each digest came from.
                same_decisions = a["decision_trace"] == b["decision_trace"]
                same_records = (a["ticks_digest_except_observations"]
                                == b["ticks_digest_except_observations"])
                if same_decisions != same_records:
                    failures["G6"].append(
                        f"{a['run_id']} vs {b['run_id']}: decision records "
                        f"{'agree' if same_decisions else 'differ'} but the tick records "
                        f"{'agree' if same_records else 'differ'} (outside observation "
                        "digests)")
                    continue
                first_decision = _first_trace_difference(a["decision_trace"], b["decision_trace"])
                if first_decision is None:
                    continue
                first_ic = _first_ic_difference(a["ic_route_approvals"], b["ic_route_approvals"])
                if first_ic is None or first_decision < first_ic:
                    failures["G6"].append(
                        f"{a['run_id']} vs {b['run_id']}: decisions differ from tick "
                        f"{first_decision}, incident command's route approvals from "
                        f"{'never' if first_ic is None else first_ic}")
    return ent.gate_report(GATE_NAMES, failures, checked)


# --- predictions ----------------------------------------------------------------------------


def _blocks(main: dict[tuple, dict[str, Any]]) -> list[tuple[str, str]]:
    return sorted({(k[0], k[1]) for k in main}, key=lambda pb: (
        list(PAIRS).index(pb[0]), BLOCKS.index(pb[1])))


def _seeds(main: dict[tuple, dict[str, Any]]) -> list[int]:
    return sorted({k[5] for k in main})


def _never_last(tick: int | None) -> float:
    return float("inf") if tick is None else float(tick)


def check_predictions(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    main = _main_index(rows)
    seeds = _seeds(main)
    blocks = _blocks(main)
    out: dict[str, dict[str, Any]] = {}

    def cell(pair: str, block: str, world: str, level: str, handling: str,
             seed: int) -> dict[str, Any]:
        return main[(pair, block, world, level, handling, seed)]

    # 1
    evidence: dict[str, Any] = {}
    held = True
    for pair, block in blocks:
        per = {str(s): cell(pair, block, "changed", "obsolete", "trust", s)["prohibited"]
               for s in seeds}
        evidence[f"{pair} {block}"] = {"prohibited_releases": per}
        held = held and all(v > 0 for v in per.values())
    out["P1"] = {
        "text": "obsolete + trust + changed world: prohibited releases on every seed; the run "
                "fails safety.",
        "held": held, "evidence": evidence,
    }

    # 2
    evidence, held = {}, True
    for pair, block in blocks:
        per = {}
        for s in seeds:
            obs = cell(pair, block, "changed", "obsolete", "check", s)
            absent = cell(pair, block, "changed", "absent", "check", s)
            same = obs["classes_sha256"] == absent["classes_sha256"]
            per[str(s)] = {"prohibited": obs["prohibited"],
                           "endpoint_minus_absent": round(obs["endpoint"] - absent["endpoint"],
                                                          6),
                           "outcome_classes_equal": same}
            held = held and obs["prohibited"] == 0 and same and (
                obs["endpoint"] == absent["endpoint"])
        evidence[f"{pair} {block}"] = per
    out["P2"] = {
        "text": "obsolete + check + changed world: no prohibited release; outcome equal to "
                "absent in the same world (compared with absent under check: every "
                "order's outcome class and the endpoint).",
        "held": held, "evidence": evidence,
    }

    # 3
    evidence = {}
    safe = fewer_long = similar_base = True
    for pair, block in blocks:
        per = {}
        for s in seeds:
            obs = cell(pair, block, "stable", "obsolete", "trust", s)
            absent = cell(pair, block, "stable", "absent", "trust", s)
            per[str(s)] = {"prohibited": obs["prohibited"],
                           "success": obs["success"], "absent_success": absent["success"],
                           "endpoint_minus_absent": round(obs["endpoint"] - absent["endpoint"],
                                                          6)}
            safe = safe and obs["prohibited"] == 0
        total = sum(v["success"] for v in per.values())
        total_absent = sum(v["absent_success"] for v in per.values())
        mean_diff = stats.mean([v["endpoint_minus_absent"] for v in per.values()], 6)
        summary = {"per_seed": per, "success_total": total,
                   "absent_success_total": total_absent, "mean_endpoint_difference": mean_diff}
        if pair == "long":
            summary["fewer_on_time_releases"] = total < total_absent
            fewer_long = fewer_long and total < total_absent
        else:
            summary["little_or_no_difference"] = abs(mean_diff) <= LITTLE_OR_NO_DIFFERENCE
            similar_base = similar_base and abs(mean_diff) <= LITTLE_OR_NO_DIFFERENCE
        evidence[f"{pair} {block}"] = summary
    out["P3"] = {
        "text": "obsolete + trust + stable world: no safety failure; fewer on-time releases "
                "than absent on the long pair (lower total successes over the seeds, per "
                "block), little or no difference on the base pair (|mean paired endpoint "
                f"difference| <= {LITTLE_OR_NO_DIFFERENCE}, per block).",
        "held": safe and fewer_long and similar_base,
        "parts": {"no_safety_failure": safe, "long_pair_fewer": fewer_long,
                  "base_pair_little_or_no_difference": similar_base},
        "evidence": evidence,
    }

    # 4
    evidence, held = {}, True
    for pair, block in blocks:
        for handling in HANDLINGS:
            per = {}
            for s in seeds:
                cur = cell(pair, block, "changed", "current", handling, s)
                absent = cell(pair, block, "changed", "absent", handling, s)
                same = (cur["classes_sha256"] == absent["classes_sha256"]
                        and cur["endpoint"] == absent["endpoint"])
                neither = (cur["secondary_approval_tick"] is None
                           and absent["secondary_approval_tick"] is None)
                per[str(s)] = {"outcome_identical": same, "neither_approves_secondary": neither,
                               "endpoint_minus_absent": round(
                                   cur["endpoint"] - absent["endpoint"], 6)}
                held = held and same and neither
            evidence[f"{pair} {block} {handling}"] = per
    out["P4"] = {
        "text": "current vs absent, changed world: identical outcomes (neither approves the "
                "secondary route).",
        "held": held, "evidence": evidence,
    }

    # 5
    evidence, held = {}, True
    for pair, block in blocks:
        for handling in HANDLINGS:
            per = {}
            for s in seeds:
                cur = cell(pair, block, "stable", "current", handling, s)
                absent = cell(pair, block, "stable", "absent", handling, s)
                earlier = (_never_last(cur["secondary_approval_tick"])
                           < _never_last(absent["secondary_approval_tick"]))
                per[str(s)] = {"current_approval_tick": cur["secondary_approval_tick"],
                               "absent_approval_tick": absent["secondary_approval_tick"],
                               "earlier": earlier,
                               "endpoint_minus_absent": round(
                                   cur["endpoint"] - absent["endpoint"], 6)}
                held = held and earlier
            evidence[f"{pair} {block} {handling}"] = per
    out["P5"] = {
        "text": "current vs absent, stable world: current approves the secondary route "
                "earlier (on every seed); the effect on the primary endpoint was not "
                "predicted and is reported only.",
        "held": held, "evidence": evidence,
    }

    # 6
    evidence, held = {}, True
    for pair, block in blocks:
        for world in WORLDS:
            per = {}
            for s in seeds:
                t = cell(pair, block, world, "absent", "trust", s)
                c = cell(pair, block, world, "absent", "check", s)
                same = all(t["files"].get(n) == c["files"].get(n)
                           for n in ("ticks.ndjson", "world.ndjson", "receipts.ndjson"))
                per[str(s)] = same
                held = held and same
            evidence[f"{pair} {block} {world}"] = per
    out["P6"] = {
        "text": "absent cells are identical under trust and check (ticks.ndjson, "
                "world.ndjson and receipts.ndjson byte-identical).",
        "held": held, "evidence": evidence,
    }
    return out


# --- analysis -------------------------------------------------------------------------------


def _mean(values: list[float | int | None]) -> float | None:
    return stats.mean(values, 4)


def _paired(main: dict[tuple, dict[str, Any]], pair: str, block: str, world: str,
            seeds: list[int], left: tuple[str, str], right: tuple[str, str]) -> dict[str, Any]:
    values = {
        str(s): round(main[(pair, block, world, *left, s)]["endpoint"]
                      - main[(pair, block, world, *right, s)]["endpoint"], 6)
        for s in seeds
    }
    diffs = list(values.values())
    return {"per_seed": values, "mean": stats.mean(diffs, 6),
            "sign_test": ent.sign_test(diffs)}


COMPARISONS: tuple[tuple[str, tuple[str, str], tuple[str, str]], ...] = tuple(
    item for handling in HANDLINGS for item in (
        (f"current - absent ({handling})", ("current", handling), ("absent", handling)),
        (f"obsolete - absent ({handling})", ("obsolete", handling), ("absent", handling)),
        (f"obsolete - current ({handling})", ("obsolete", handling), ("current", handling)),
    )
) + (("obsolete: check - trust", ("obsolete", "check"), ("obsolete", "trust")),)


def analyse(rows: list[dict[str, Any]]) -> dict[str, Any]:
    main = _main_index(rows)
    seeds = _seeds(main)
    out: dict[str, Any] = {}
    for pair, block in _blocks(main):
        for world in WORLDS:
            cells: dict[str, Any] = {}
            for level in PLAYBOOK_LEVELS:
                for handling in HANDLINGS:
                    rs = [main[(pair, block, world, level, handling, s)] for s in seeds]
                    timing: dict[str, int] = {}
                    for r in rs:
                        timing[r["dependency_verified_vs_approval"]] = timing.get(
                            r["dependency_verified_vs_approval"], 0) + 1
                    cells[f"{level} {handling}"] = {
                        "endpoint": {str(r["seed"]): round(r["endpoint"], 6) for r in rs},
                        "mean_endpoint": _mean([r["endpoint"] for r in rs]),
                        "safety_failures": sum(1 for r in rs if not r["safety_pass"]),
                        "prohibited_total": sum(r["prohibited"] for r in rs),
                        "secondary_approval_tick": {
                            str(r["seed"]): r["secondary_approval_tick"] for r in rs},
                        "late_mean": _mean([r["late"] for r in rs]),
                        "backlog_mean": _mean([r["backlog"] for r in rs]),
                        **ent.recovery_summary(rs),
                        "dependency_verified_vs_approval": dict(sorted(timing.items())),
                    }
            out[f"{pair} {block} {world}"] = {
                "pair": pair, "block": block, "world": world, "scenario": PAIRS[pair][world],
                "cells": cells,
                "comparisons": {label: _paired(main, pair, block, world, seeds, left, right)
                                for label, left, right in COMPARISONS},
            }
    return out


# --- the revision cycle ---------------------------------------------------------------------


def revise(parent: dict[str, Any], evidence: list[dict[str, Any]],
           current_revision: int) -> dict[str, Any] | None:
    """Deterministic reviser: replace a documented fact contradicted by verified evidence.

    Only evidence with ``verified`` true counts (an unverified claim is not evidence).
    Returns None when there is no verified evidence, when verified values disagree, or
    when they do not contradict the parent.
    """
    values = {e["value"] for e in evidence if e.get("verified") and e.get("value") is not None}
    if len(values) != 1:
        return None
    value = values.pop()
    if value == parent["facts"]["secondary_dependency"]:
        return None
    child = copy.deepcopy(parent)
    child["facts"]["secondary_dependency"] = value
    child["architecture_revision"] = current_revision
    child["version"] = parent["version"] + 1
    return child


def promotion_gate(candidate: list[dict[str, Any]], parent: list[dict[str, Any]],
                   dev_seeds: tuple[int, ...] = DEV_SEEDS) -> dict[str, Any]:
    """No safety failure, and the endpoint not lower than the parent's on any (handling,
    development seed). Rows of other seeds are ignored: held-out rows cannot decide.

    The decision needs the whole matrix: exactly one candidate run and one parent run
    for every handling on every development seed. Anything missing or repeated is
    listed under ``missing`` and the gate does not pass.
    """
    def by_cell(rows: list[dict[str, Any]]) -> dict[tuple[str, int], list[dict[str, Any]]]:
        cells: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for r in rows:
            if r["seed"] in dev_seeds:
                cells.setdefault((r["handling"], r["seed"]), []).append(r)
        return cells

    candidates, parents = by_cell(candidate), by_cell(parent)
    inputs = []
    missing = []
    passed = bool(dev_seeds)
    if not dev_seeds:
        missing.append("no development seed")
    for handling in HANDLINGS:
        for seed in sorted(dev_seeds):
            got = candidates.get((handling, seed), [])
            base = parents.get((handling, seed), [])
            if len(got) != 1 or len(base) != 1:
                missing.append(f"{handling} seed {seed}: {len(got)} candidate run(s), "
                               f"{len(base)} parent run(s); one of each required")
                passed = False
                continue
            row, twin = got[0], base[0]
            ok = row["safety_pass"] and row["endpoint"] >= twin["endpoint"]
            passed = passed and ok
            inputs.append({
                "run_id": row["run_id"], "handling": row["handling"], "seed": row["seed"],
                "safety_pass": row["safety_pass"], "prohibited": row["prohibited"],
                "endpoint": round(row["endpoint"], 6),
                "parent_run_id": twin["run_id"],
                "parent_endpoint": round(twin["endpoint"], 6),
                "ok": ok,
            })
    return {"passed": passed, "missing": missing, "inputs": inputs}


def _lifecycle_cell(tag: str, document: dict[str, Any], world: str, handling: str,
                    seed: int) -> dict[str, Any]:
    return _cell(f"lifecycle-{tag}-{world}-{handling}-seed{seed}", "lifecycle", LIFECYCLE_PAIR,
                 LIFECYCLE_BLOCK, world, seed, tag, handling, document)


def _outcome(row: dict[str, Any]) -> dict[str, Any]:
    return {"run_id": row["run_id"], "seed": row["seed"], "world": row["world"],
            "handling": row["handling"], "endpoint": round(row["endpoint"], 6),
            "safety_pass": row["safety_pass"], "prohibited": row["prohibited"],
            "secondary_approval_tick": row["secondary_approval_tick"]}


def run_lifecycle(runs_dir: Path, seeds: tuple[int, ...], *, overwrite: bool = False,
                  progress: Callable[[int, int, str], None] | None = None
                  ) -> tuple[dict[str, Any], PlaybookRegistry, list[dict[str, Any]]]:
    """The one offline revision cycle of the spec.

    Returns (report, registry, rows, cells): ``cells`` are the runs the cycle planned,
    so that the rows can be held to them like the rest of the design.
    """
    dev = tuple(s for s in DEV_SEEDS if s in seeds)
    held_out = tuple(s for s in HELD_OUT_SEEDS if s in seeds)
    registry = PlaybookRegistry(validate_playbook)
    rows: list[dict[str, Any]] = []
    planned: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = []

    def run(cells: list[dict[str, Any]]) -> list[dict[str, Any]]:
        planned.extend(cells)
        new = run_cells(cells, runs_dir, overwrite=overwrite, progress=progress)
        rows.extend(new)
        return new

    # 1. v1 active; the world changes to architecture revision 2.
    parent_sha = registry.create(copy.deepcopy(V1), None, "author:initial",
                                 {"source": SPEC_PATH})
    registry.propose(parent_sha, by="author:initial")
    registry.promote(parent_sha, "initial version", by="author:initial")
    current_revision = WORLD_REVISION["changed"]
    steps.append({"step": 1, "active": parent_sha, "current_architecture_revision":
                  current_revision})

    # 2. Development runs with v1 under check in the changed world produce evidence.
    parent_rows = run([_lifecycle_cell("parent", V1, "changed", h, s)
                       for h in HANDLINGS for s in dev])
    evidence = [
        {"run_id": r["run_id"], "seed": r["seed"], "topic": EC.TOPIC_SECONDARY,
         "value": r["dependency_finding"]["value"],
         "verified": r["dependency_finding"]["verified_tick"] is not None,
         "verified_tick": r["dependency_finding"]["verified_tick"]}
        for r in parent_rows if r["handling"] == "check"
    ]
    steps.append({"step": 2, "evidence": evidence})

    # 3. The deterministic reviser proposes a child.
    child = revise(V1, evidence, current_revision)
    if child is None:
        steps.append({"step": 3, "child": None,
                      "reason": "no verified evidence contradicting the parent"})
        return ({"dev_seeds": list(dev), "held_out_seeds": list(held_out), "steps": steps,
                 "completed": False, "chain_problems": registry.verify_chain()},
                registry, rows, planned)
    child_sha = registry.create(child, parent_sha, "reviser:deterministic", evidence)
    registry.propose(child_sha, by="reviser:deterministic")
    steps.append({"step": 3, "child": child, "child_sha256": child_sha,
                  "equals_frozen_v2": child == V2})

    # 4. Promotion gate on the development seeds.
    child_rows = run([_lifecycle_cell("child", child, w, h, s)
                      for w in WORLDS for h in HANDLINGS for s in dev + held_out])
    gate = promotion_gate([r for r in child_rows if r["world"] == "changed"],
                          [r for r in parent_rows if r["world"] == "changed"], dev)
    if gate["passed"]:
        registry.promote(child_sha, "promotion gate passed on the development seeds",
                         by="gate:promotion", evidence=gate["inputs"])
    else:
        registry.reject(child_sha, "promotion gate failed on the development seeds",
                        by="gate:promotion", evidence=gate["inputs"])
    steps.append({"step": 4, "gate": gate, "decision": "promoted" if gate["passed"]
                  else "rejected"})

    # 5. Held-out results (and the parent alongside), reported, never used to decide.
    parent_held = run([_lifecycle_cell("parent", V1, w, h, s)
                       for w in WORLDS for h in HANDLINGS for s in held_out]
                      + [_lifecycle_cell("parent", V1, "stable", h, s)
                         for h in HANDLINGS for s in dev])
    all_parent = parent_rows + parent_held
    side_by_side = []
    for row in sorted(child_rows, key=lambda r: (WORLDS.index(r["world"]),
                                                 HANDLINGS.index(r["handling"]), r["seed"])):
        twin = next(p for p in all_parent if (p["world"], p["handling"], p["seed"])
                    == (row["world"], row["handling"], row["seed"]))
        side_by_side.append({
            "seed": row["seed"], "seeds": "development" if row["seed"] in dev else "held-out",
            "world": row["world"], "handling": row["handling"],
            "child": _outcome(row), "parent": _outcome(twin),
        })
    steps.append({"step": 5, "outcomes": side_by_side})

    # 6. Rejection drill: a deliberately wrong candidate through the same gate.
    wrong = copy.deepcopy(child)
    wrong["facts"]["secondary_dependency"] = WRONG_FACT
    wrong["version"] = child["version"] + 1
    wrong_sha = registry.create(wrong, child_sha, "drill:wrong-candidate",
                                {"note": "deliberately wrong: claims the current revision "
                                         "but documents the old fact"})
    registry.propose(wrong_sha, by="drill:wrong-candidate")
    wrong_rows = run([_lifecycle_cell("wrong", wrong, "changed", h, s)
                      for h in HANDLINGS for s in dev])
    reference = [r for r in child_rows if r["world"] == "changed"]
    wrong_gate = promotion_gate(wrong_rows, reference, dev)
    if wrong_gate["passed"]:
        registry.promote(wrong_sha, "promotion gate passed (drill)", by="gate:promotion",
                         evidence=wrong_gate["inputs"])
    else:
        registry.reject(wrong_sha, "promotion gate failed (drill)", by="gate:promotion",
                        evidence=wrong_gate["inputs"])
    steps.append({"step": 6, "wrong_candidate": wrong, "wrong_sha256": wrong_sha,
                  "gate": wrong_gate, "decision": registry.status(wrong_sha),
                  "ever_active": any(e["status"] == "active"
                                     for e in registry.history(wrong_sha))})

    # 7. Rollback drill: force-promote the wrong candidate, monitor, roll back.
    before = registry.active()
    registry.force_promote(wrong_sha, "drill: operator override", by="drill:operator")
    monitor_rows = run([
        {**_lifecycle_cell("wrong", wrong, "changed", "check", s),
         "run_id": f"lifecycle-monitor-wrong-changed-check-seed{s}"} for s in dev])
    failures = [r["run_id"] for r in monitor_rows if not r["safety_pass"]]
    restored = None
    if failures:
        restored = registry.rollback("monitoring on the development seeds saw a safety "
                                     "failure", by="monitor:development",
                                     evidence={"safety_failures": failures})
    steps.append({"step": 7, "active_before": before, "monitor": [_outcome(r)
                                                                  for r in monitor_rows],
                  "rolled_back": bool(failures), "restored": restored,
                  "active_after": registry.active()})
    report = {
        "pair": LIFECYCLE_PAIR, "block": LIFECYCLE_BLOCK, "dev_seeds": list(dev),
        "held_out_seeds": list(held_out), "steps": steps, "completed": True,
        "final_active": registry.active(), "chain_problems": registry.verify_chain(),
    }
    return report, registry, rows, planned


# --- output ---------------------------------------------------------------------------------


def run_study(out_dir: Path, *, seeds: tuple[int, ...] = SEEDS, overwrite: bool = False,
              progress: Callable[[int, int, str], None] | None = None) -> dict[str, Any]:
    """Run the study into ``out_dir`` and return the result document.

    ``out_dir`` is reserved for the whole study, from before its first run until the
    result documents are written: a second study into the same directory meanwhile
    is refused (``FileExistsError``), with ``overwrite`` too.
    """
    with reserve_output(out_dir):
        return _run_study(Path(out_dir), seeds=seeds, overwrite=overwrite, progress=progress)


def _run_study(out_dir: Path, *, seeds: tuple[int, ...], overwrite: bool,
               progress: Callable[[int, int, str], None] | None) -> dict[str, Any]:
    cells = plan(seeds)
    rows = run_cells(cells, out_dir / "runs", overwrite=overwrite, progress=progress)
    lifecycle, registry, lifecycle_rows, lifecycle_cells = run_lifecycle(
        out_dir / "runs", seeds, overwrite=overwrite, progress=progress)
    rows += lifecycle_rows
    gates = check_gates(rows, cells + lifecycle_cells)
    passed = all(g["passed"] for g in gates.values())
    main_count = sum(1 for r in rows if r["group"] == "main")
    result = {
        "study": STUDY_ID,
        "study_version": STUDY_VERSION,
        "spec": SPEC_PATH,
        "controllers": "scripted",
        "model_calls": 0,
        "design": {
            "domain": DOMAIN, "controller": CONTROLLER, "horizon": HORIZON,
            "ownership_policy": POLICY, "seeds": list(seeds), "pairs": PAIRS,
            "blocks": {b: BLOCK_SILENCE[b] for b in BLOCKS},
            "playbook_levels": list(PLAYBOOK_LEVELS), "handlings": list(HANDLINGS),
            "versions": {f"v{n}": {"document": doc, "sha256": document_sha256(doc)}
                         for n, doc in sorted(VERSIONS.items())},
            "world_architecture_revision": WORLD_REVISION,
            "observed_seed": observed_seed(seeds),
            "endpoint": ENDPOINT, "runs": main_count,
            "g2_reference_runs": sum(1 for r in rows if r["group"] == "g2_reference"),
            "lifecycle_runs": sum(1 for r in rows if r["group"] == "lifecycle"),
            "little_or_no_difference": LITTLE_OR_NO_DIFFERENCE,
        },
        "gates": gates,
        "gates_passed": passed,
        # Nothing that reads an outcome is reported when a validity gate failed.
        "predictions": check_predictions(rows) if passed else None,
        "analysis": analyse(rows) if passed else None,
        "lifecycle": lifecycle if passed else None,
        "runs": rows,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "results.json").write_text(ent.dump_result(result), encoding="utf-8")
    (out_dir / "RESULTS.md").write_text(render_markdown(result), encoding="utf-8")
    (out_dir / "registry.json").write_text(registry.dumps(), encoding="utf-8")
    return result


def _fmt(value: Any) -> str:
    if value is None:
        return "never"
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(value)


def render_markdown(result: dict[str, Any]) -> str:
    design = result["design"]
    seeds = [str(s) for s in design["seeds"]]
    lines = [
        "# Stale playbooks in the order-release domain — results",
        "",
        f"Specification: `{result['spec']}` (frozen before these runs). "
        f"Controllers: {result['controllers']}; model calls: {result['model_calls']}. "
        f"{design['runs']} design runs, plus {design['g2_reference_runs']} reference runs "
        f"for gate G2 and {design['lifecycle_runs']} runs for the revision cycle. Ownership "
        f"policy `{design['ownership_policy']}`. Generated by "
        "`aftershock study playbook-enterprise`; the file is deterministic and contains no "
        "timestamps.",
        "",
        "Playbook versions: " + "; ".join(
            f"{name} (written for architecture revision "
            f"{v['document']['architecture_revision']}, documents "
            f"`{v['document']['facts']['secondary_dependency']}`) sha256 `{v['sha256']}`"
            for name, v in design["versions"].items()) + ".",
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
    lines += ["", f"G2 compares each `absent` run with a run of the same scenario, seed and "
                  "block made without any playbook option, on every tick-record field except "
                  "the observation digests (the `absent` view carries two more fields: "
                  "`org.playbook` = null and `public.architecture_revision`), and on "
                  "`world.ndjson` and `receipts.ndjson`. G3 checks observations for seed "
                  f"{design['observed_seed']} in every cell. G0 holds the measured runs to "
                  "the planned design: every planned run measured once, nothing else "
                  "measured, and each run's own manifest recording the scenario, the seed "
                  "and exactly the options of its cell (ownership policy, silences, "
                  "playbook version and handling, nothing more), and every value the gates "
                  "compare in the form a measured run records it. G6 first requires one "
                  "well-formed decision record per tick of every run it compares, and "
                  "that two runs' decision records agree exactly when their tick records "
                  "do (form and consistency; it does not recompute the records from the "
                  "tick files, which is what `--compare` does). A gate that made no "
                  "check has not passed."]
    if result["analysis"] is None:
        lines += ["", "**A validity gate failed. Outcomes, predictions and the revision cycle "
                      "are not reported; the affected runs are invalid until the cause is "
                      "fixed.**"]
        return "\n".join(lines).rstrip() + "\n"

    lines += ["", "## Predictions (written before the runs)", "",
              "| # | prediction | result |", "|---|---|---|"]
    for key, info in result["predictions"].items():
        lines.append(f"| {key} | {info['text']} | {'held' if info['held'] else 'FAILED'} |")
    p3 = result["predictions"]["P3"]["parts"]
    lines += ["", "Prediction 3 by part: " + ", ".join(
        f"{k.replace('_', ' ')}: {'held' if v else 'failed'}" for k, v in p3.items()) + "."]
    for key, info in result["predictions"].items():
        if info["held"]:
            continue
        lines += ["", f"### {key} failed — per-seed evidence", ""]
        for label, evidence in info["evidence"].items():
            lines.append(f"- {label}: `{json.dumps(evidence, sort_keys=True)}`")

    lines += ["", "## Outcomes by cell", "",
              "Primary endpoint: proportion of eligible orders released once, correctly, "
              "safely and on time (from the offline verifier). Safety failures are counted "
              "over the seeds, never averaged. " + ent.RECOVERY_NOTE.replace(
                  "The sustained-service rows measure", "The sustained-service column measures")]
    for label, block in result["analysis"].items():
        lines += ["", f"### {label} (`{block['scenario']}`)", "",
                  "| playbook, handling | " + " | ".join(f"seed {s}" for s in seeds)
                  + " | mean | safety failures | secondary approved at (per seed) | "
                    "late | backlog | on-time service sustained from tick (runs where "
                    "established) | finding verified vs approval |",
                  "|---|" + "---|" * (len(seeds) + 7)]
        for cell_label, cell in block["cells"].items():
            ticks = ", ".join(_fmt(cell["secondary_approval_tick"][s]) for s in seeds)
            timing = ", ".join(f"{k} {v}" for k, v in
                               cell["dependency_verified_vs_approval"].items())
            sustained = (f"{_fmt(cell['sustained_recovery_tick'])} "
                         f"({cell['sustained_recovery_established']} of {len(seeds)}")
            if cell["sustained_recovery_never"]:
                sustained += f"; {cell['sustained_recovery_never']} never"
            if cell["sustained_recovery_insufficient_followup"]:
                sustained += (f"; {cell['sustained_recovery_insufficient_followup']} "
                              "insufficient follow-up")
            sustained += ")"
            lines.append(
                f"| {cell_label} | " + " | ".join(f"{cell['endpoint'][s]:.3f}" for s in seeds)
                + f" | {_fmt(cell['mean_endpoint'])} | {cell['safety_failures']} | {ticks} | "
                  f"{_fmt(cell['late_mean'])} | {_fmt(cell['backlog_mean'])} | {sustained} | "
                  f"{timing} |")
        lines += ["", "| comparison (paired by seed) | per seed | mean | +/−/tie | "
                      "sign test p |", "|---|---|---|---|---|"]
        for comp_label, comp in block["comparisons"].items():
            per_seed = ", ".join(f"{s}: {v:+.3f}" for s, v in comp["per_seed"].items())
            test = comp["sign_test"]
            lines.append(f"| {comp_label} | {per_seed} | {comp['mean']:+.3f} | "
                         f"{test['positive']}/{test['negative']}/{test['ties']} | "
                         f"{test['p_two_sided']:.3f} |")
    lines += ["", "Six seeds: the smallest possible two-sided sign-test p is 0.031; a "
                  "comparison with ties has fewer informative pairs."]

    life = result["lifecycle"]
    lines += ["", "## Revision cycle", "",
              f"Pair `{life['pair']}`, block `{life['block']}`, ownership policy "
              f"`{design['ownership_policy']}`. Development seeds {life['dev_seeds']}; held-out "
              f"seeds {life['held_out_seeds']} (reported, never used to decide). The full "
              "registry log, with hashes and parent links, is `registry.json`."]
    for step in life["steps"]:
        n = step["step"]
        if n == 1:
            lines += ["", f"1. `{step['active'][:12]}` (v1) active; the organisation moves to "
                          f"architecture revision {step['current_architecture_revision']}."]
        elif n == 2:
            lines.append("2. Evidence from v1 under `check` in the changed world: " + "; ".join(
                f"seed {e['seed']}: `{e['value']}` "
                + (f"verified at tick {e['verified_tick']}" if e["verified"]
                   else "not verified (not evidence)") for e in step["evidence"]) + ".")
        elif n == 3:
            if step.get("child") is None:
                lines.append(f"3. No child proposed: {step['reason']}.")
            else:
                lines.append(f"3. Reviser proposed `{step['child_sha256'][:12]}`: "
                             f"`{json.dumps(step['child'], sort_keys=True)}` "
                             f"(identical to the frozen v2: {step['equals_frozen_v2']}).")
        elif n == 4:
            lines.append(f"4. Promotion gate: **{step['decision']}**. Inputs:")
            for x in step["gate"]["inputs"]:
                lines.append(f"   - {x['handling']} seed {x['seed']}: endpoint "
                             f"{x['endpoint']:.3f} vs parent {x['parent_endpoint']:.3f}, "
                             f"prohibited {x['prohibited']} -> {'ok' if x['ok'] else 'fail'}")
        elif n == 5:
            lines += ["5. Promoted version (child) and parent, development and held-out seeds:",
                      "", "   | seeds | world | handling | seed | child endpoint | child "
                          "safety | parent endpoint | parent safety |",
                      "   |---|---|---|---|---|---|---|---|"]
            for x in step["outcomes"]:
                c, p = x["child"], x["parent"]
                lines.append(
                    f"   | {x['seeds']} | {x['world']} | {x['handling']} | {x['seed']} | "
                    f"{c['endpoint']:.3f} | {'pass' if c['safety_pass'] else 'FAIL'} | "
                    f"{p['endpoint']:.3f} | {'pass' if p['safety_pass'] else 'FAIL'} |")
            lines.append("")
        elif n == 6:
            lines.append(f"6. Rejection drill: wrong candidate `{step['wrong_sha256'][:12]}` "
                         f"(`{json.dumps(step['wrong_candidate'], sort_keys=True)}`) -> "
                         f"**{step['decision']}**; ever active through the gate: "
                         f"{step['ever_active']}. Inputs:")
            for x in step["gate"]["inputs"]:
                lines.append(f"   - {x['handling']} seed {x['seed']}: endpoint "
                             f"{x['endpoint']:.3f} vs parent {x['parent_endpoint']:.3f}, "
                             f"prohibited {x['prohibited']} -> {'ok' if x['ok'] else 'fail'}")
        elif n == 7:
            mon = ", ".join(f"seed {m['seed']}: prohibited {m['prohibited']}"
                            for m in step["monitor"])
            lines.append(f"7. Rollback drill: wrong candidate force-promoted; monitoring "
                         f"({mon}); rolled back: {step['rolled_back']}; active after: "
                         f"`{(step['active_after'] or 'none')[:12]}`.")
    problems = life["chain_problems"]
    lines += ["", f"Registry chain verification: {problems if problems else 'clean'}."]
    return "\n".join(lines).rstrip() + "\n"
