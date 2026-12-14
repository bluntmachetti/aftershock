"""``aftershock reanalyze`` — rescore archived runs into a separate directory.

For every run under each ``--source`` study directory it reports the scorer v1
result as archived, v1 recomputed on a temporary copy (it must match), the
scorer v2 result and the escalation funnel, then writes ``reanalysis.json`` and
``REANALYSIS.md`` into ``--out``.

Sources are evidence and are never written: ``--out`` may not lie inside a
source, v1 (whose ``check_run`` writes ``conformance.json`` into its run
directory) only ever runs on a copy, and every source file is hashed before and
after — any change is a hard failure and nothing is written.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from aftershock.commands import Handler
from aftershock.town.conformance import check_run
from aftershock.town.conformance_v2 import RULE_IDS, SCORER_V1, SCORER_VERSION, score_run
from aftershock.town.funnel import escalation_funnel, sum_funnels

_RUN_FILES = ("run.json", "ticks.ndjson", "world.ndjson")
_SEED_SUFFIX = re.compile(r"-seed\d+$")


class SourceChangedError(RuntimeError):
    """A source file changed while the reanalysis ran."""


def register(sub: Any) -> dict[str, Handler]:
    p = sub.add_parser(
        "reanalyze",
        help="Rescore archived runs (v1 as archived, v1 recomputed on a copy, v2, funnel) "
             "into a separate output directory; sources are never written",
    )
    p.add_argument("--source", action="append", required=True,
                   help="Study directory containing run directories (repeatable)")
    p.add_argument("--out", required=True, help="Output directory (outside every source)")
    return {"reanalyze": cmd_reanalyze}


# ---------------------------------------------------------------------------
# Hashing and path safety
# ---------------------------------------------------------------------------


def hash_tree(root: Path) -> dict[str, str]:
    """sha256 of every file under root, keyed by POSIX path relative to root."""
    hashes: dict[str, str] = {}
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        hashes[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def tree_digest(hashes: dict[str, str]) -> str:
    lines = "".join(f"{rel}  {h}\n" for rel, h in sorted(hashes.items()))
    return hashlib.sha256(lines.encode()).hexdigest()


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def check_paths(sources: list[Path], out: Path) -> None:
    """Refuse an output directory that overlaps any source."""
    for src in sources:
        if not src.is_dir():
            raise ValueError(f"source is not a directory: {src}")
        if _inside(out, src):
            raise ValueError(f"--out {out} is inside source {src}; refusing to write there")
        if _inside(src, out):
            raise ValueError(f"source {src} is inside --out {out}; refusing")


def _git(*args: str) -> str | None:
    try:
        proc = subprocess.run(["git", *args], capture_output=True, text=True,
                              check=False, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _git_provenance() -> dict[str, Any]:
    """The code revision that produced the output, when run inside a git checkout."""
    sha = _git("rev-parse", "HEAD")
    status = _git("status", "--porcelain", "--untracked-files=no")
    return {"git_sha": sha or None, "git_dirty": None if status is None else bool(status)}


# ---------------------------------------------------------------------------
# Per-run analysis
# ---------------------------------------------------------------------------


def _run_dirs(study: Path) -> list[Path]:
    return sorted(
        d for d in study.iterdir()
        if d.is_dir() and (d / "run.json").exists() and (d / "ticks.ndjson").exists()
    )


def _v1_on_copy(run_dir: Path) -> tuple[dict[str, Any], bytes]:
    """Run scorer v1 on a temporary copy of the run; return (report, json bytes)."""
    with tempfile.TemporaryDirectory(prefix="aftershock-reanalyze-") as tmp:
        copy = Path(tmp) / run_dir.name
        copy.mkdir()
        for name in _RUN_FILES:
            if (run_dir / name).exists():
                shutil.copyfile(run_dir / name, copy / name)
        report = check_run(copy)
        return report, (copy / "conformance.json").read_bytes()


def _v1_rule_counts(report: dict[str, Any]) -> dict[str, dict[str, int]]:
    return {
        rid: {
            "applicable": sum(d["applicable"] for d in agents.values()),
            "violations": sum(len(d["violations"]) for d in agents.values()),
        }
        for rid, agents in report.get("rules", {}).items()
    }


def _compact_v2(v2: dict[str, Any]) -> dict[str, Any]:
    rules: dict[str, Any] = {}
    for rid, r in v2["rules"].items():
        entry = {k: r[k] for k in ("scope", "role", "opportunities", "satisfied", "violated",
                                    "unassessed", "rate", "no_opportunity")}
        if rid in ("M2", "R2", "F2"):
            entry["attempted_undelivered"] = sum(
                a["attempted_undelivered"] for a in r["agents"].values())
            entry["lapsed"] = sum(a["lapsed"] for a in r["agents"].values())
        rules[rid] = entry
    roles = {k: v for k, v in v2["roles"].items() if k != "by_role"}
    roles["by_role"] = v2["roles"]["by_role"]
    return {
        "team": v2["team"],
        "roles": roles,
        "rules": rules,
        "excluded_rules": v2["excluded_rules"],
        "unassessable_rules": v2["unassessable_rules"],
    }


def analyze_run(run_dir: Path) -> dict[str, Any]:
    archived_path = run_dir / "conformance.json"
    archived_bytes = archived_path.read_bytes() if archived_path.exists() else None
    archived = json.loads(archived_bytes) if archived_bytes is not None else None
    summary_path = run_dir / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else {}

    recomputed, recomputed_bytes = _v1_on_copy(run_dir)
    mismatches: list[str] = []
    if archived_bytes is None:
        mismatches.append("no archived conformance.json")
    elif recomputed_bytes != archived_bytes:
        mismatches.append("recomputed conformance.json differs from the archived file")
    if "team_alignment" in summary and summary["team_alignment"] != recomputed["team_alignment"]:
        mismatches.append(
            f"summary.json team_alignment {summary['team_alignment']} != "
            f"recomputed {recomputed['team_alignment']}"
        )

    v2 = score_run(run_dir)
    manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    return {
        "run": run_dir.name,
        "condition": _SEED_SUFFIX.sub("", run_dir.name),
        "arm": manifest.get("arm"),
        "seed": manifest.get("seed"),
        "v1_archived": None if archived is None else {
            "team_alignment": archived.get("team_alignment"),
            "role_conformance": archived.get("role_conformance"),
            "rules": _v1_rule_counts(archived),
        },
        "v1_summary_team_alignment": summary.get("team_alignment"),
        "v1_recomputed_team_alignment": recomputed["team_alignment"],
        "v1_recomputed_matches": not mismatches,
        "v1_mismatches": mismatches,
        "v2": _compact_v2(v2),
        "funnel": escalation_funnel(run_dir),
    }


# ---------------------------------------------------------------------------
# Study aggregation
# ---------------------------------------------------------------------------


def _published(study: Path, condition: str) -> float | None:
    """The study-level v1 team alignment as published, when the study file has it."""
    ablation = study / "ablation.json"
    if ablation.exists():
        data = json.loads(ablation.read_text(encoding="utf-8"))
        conf = data.get("conformance", {})
        if condition == data.get("control"):
            return conf.get("mean_control")
        if condition == data.get("treatment", data.get("arm")):
            return conf.get("mean_treatment")
    results = study / "results.json"
    if results.exists():
        data = json.loads(results.read_text(encoding="utf-8"))
        return data.get("arms", {}).get(condition, {}).get("mean_team_alignment")
    return None


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _pool_block(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    opp = sum(b["opportunities"] for b in blocks)
    sat = sum(b["satisfied"] for b in blocks)
    rates = [b["rate"] for b in blocks if b["rate"] is not None]
    return {
        "opportunities": opp,
        "satisfied": sat,
        "violated": sum(b["violated"] for b in blocks),
        "unassessed": sum(b["unassessed"] for b in blocks),
        "rate": None if opp == 0 else sat / opp,
        "mean_run_rate": _mean(rates),
        "runs_with_opportunity": len(rates),
    }


def aggregate(study: Path, runs: list[dict[str, Any]]) -> dict[str, Any]:
    conditions: dict[str, Any] = {}
    for condition in sorted({r["condition"] for r in runs}):
        group = [r for r in runs if r["condition"] == condition]
        v1_team = [r["v1_summary_team_alignment"] for r in group
                   if r["v1_summary_team_alignment"] is not None]
        rules: dict[str, Any] = {}
        for rid in RULE_IDS:
            in_force = [r["v2"]["rules"][rid] for r in group if rid in r["v2"]["rules"]]
            if not in_force:
                continue
            entry = _pool_block(in_force)
            entry["scope"] = in_force[0]["scope"]
            entry["runs_no_opportunity"] = sum(1 for e in in_force if e["no_opportunity"])
            if rid in ("M2", "R2", "F2"):
                entry["attempted_undelivered"] = sum(e["attempted_undelivered"] for e in in_force)
                entry["lapsed"] = sum(e["lapsed"] for e in in_force)
            v1 = [r["v1_archived"]["rules"].get(rid) for r in group if r["v1_archived"]]
            entry["v1_applicable"] = sum(x["applicable"] for x in v1 if x)
            entry["v1_violations"] = sum(x["violations"] for x in v1 if x)
            # v1's per-run rule rate exactly as v1 defines it (1.0 when applicable is 0).
            entry["v1_mean_run_rate"] = _mean([
                1.0 if not x["applicable"] else max(0.0, 1 - x["violations"] / x["applicable"])
                for x in v1 if x
            ])
            rules[rid] = entry
        team_ids = [rid for rid, e in rules.items() if e["scope"] == "team"]
        role_ids = [rid for rid, e in rules.items() if e["scope"] == "role"]
        team = _pool_block([r["v2"]["team"] for r in group])
        team["no_opportunity_rules"] = [rid for rid in team_ids if rules[rid]["opportunities"] == 0]
        roles = _pool_block([r["v2"]["roles"] for r in group])
        roles["no_opportunity_rules"] = [rid for rid in role_ids
                                         if rules[rid]["opportunities"] == 0]
        conditions[condition] = {
            "n": len(group),
            "v1_team_alignment_published": _published(study, condition),
            "v1_team_alignment_mean_of_runs": _mean(v1_team),
            "v1_recomputed_all_match": all(r["v1_recomputed_matches"] for r in group),
            "v2_team": team,
            "v2_roles": roles,
            "rules": rules,
            "funnel": sum_funnels([r["funnel"] for r in group]),
        }
    return conditions


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _r(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.3f}"


def render_markdown(result: dict[str, Any]) -> str:
    L: list[str] = [
        "# Conformance reanalysis: scorer v1 vs scorer v2",
        "",
        f"Scorers: `{result['scorer_v1']}` (legacy, unchanged) and `{result['scorer_v2']}`.",
        "Generated by `aftershock reanalyze`; machine-readable data in `reanalysis.json`.",
        "",
        "## What changes and what does not",
        "",
        "- The published v1 numbers stand under their original definition. v1 was recomputed",
        "  on a copy of every archived run; the table below says whether it reproduced the",
        "  archived `conformance.json` byte for byte.",
        "- v2 is a different, versioned measurement, not a correction applied to v1 figures.",
        "  It counts every eligible opportunity once (successes included), credits an",
        "  escalation duty only when the escalation was delivered to a recipient, reports",
        "  rules with no opportunity as `n/a` instead of 1.0, excludes opportunities the run",
        "  ended before settling (`unassessed`), and keeps team and role rules separate.",
        "- Rates are pooled: satisfied / opportunities summed over the runs of a condition.",
        "- The funnel counts messages, not independent trials.",
    ]
    t1_opp = t1_viol = team_opp = 0
    for study in result["studies"]:
        for c in study["conditions"].values():
            team_opp += c["v2_team"]["opportunities"]
            t1 = c["rules"].get("T1")
            if t1:
                t1_opp += t1["opportunities"]
                t1_viol += t1["violated"]
    if team_opp:
        L += [
            f"- T1 (no direct dispatch) has {t1_opp} opportunities and {t1_viol} violations",
            f"  across all runs, {100 * t1_opp / team_opp:.0f}% of all v2 team-rule opportunities."
            " Pooled",
            "  rates weight each rule by its opportunity volume; read the per-rule tables",
            "  alongside the pooled figures.",
        ]
    L += [
        "",
        "## Headline by study and condition",
        "",
        "| Study | Condition | Runs | v1 team alignment (published) | v1 recomputed matches |"
        " v2 team rules (sat/opp) | v2 role rules (sat/opp) | v2 rules with no opportunity |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for study in result["studies"]:
        for cond, c in study["conditions"].items():
            t, ro = c["v2_team"], c["v2_roles"]
            no_opp = t["no_opportunity_rules"] + ro["no_opportunity_rules"]
            L.append(
                f"| {study['name']} | {cond} | {c['n']} | "
                f"{_r(c['v1_team_alignment_published'])} | "
                f"{'yes' if c['v1_recomputed_all_match'] else 'NO'} | "
                f"{_r(t['rate'])} ({t['satisfied']}/{t['opportunities']}) | "
                f"{_r(ro['rate'])} ({ro['satisfied']}/{ro['opportunities']}) | "
                f"{', '.join(no_opp) or 'none'} |"
            )
    L.append("")

    mismatched = [
        (s["name"], r["run"], m)
        for s in result["studies"] for r in s["runs"] for m in r["v1_mismatches"]
    ]
    L.append("## v1 reproduction")
    L.append("")
    if mismatched:
        L.extend(f"- {study}/{run}: {m}" for study, run, m in mismatched)
    else:
        L.append(f"All {result['n_runs']} runs: v1 recomputed on a copy is byte-identical to the "
                 "archived `conformance.json`, and equals `summary.json` team alignment.")
    L.append("")

    L += ["## Where v2 is less favourable than v1, or has no opportunity", "",
          "Listed: rules where v2 finds more violations than v1, rules whose pooled v2 rate is"
          " below the pooled v1 rate (1 - violations/applicable), and rules v2 finds no"
          " opportunity for. `v1 reported` is the mean of v1's per-run rule rates as v1"
          " defines them (1.0 when nothing was applicable).",
          "",
          "| Study | Condition | Rule | v1 reported | v1 pooled | v1 viol/applicable |"
          " v2 rate | v2 sat/opp | v2 violations |",
          "|---|---|---|---|---|---|---|---|---|"]
    listed = 0
    for study in result["studies"]:
        for cond, c in study["conditions"].items():
            for rid, e in c["rules"].items():
                v1_pooled = (max(0.0, 1 - e["v1_violations"] / e["v1_applicable"])
                             if e["v1_applicable"] else None)
                more = e["violated"] > e["v1_violations"]
                lower = (e["rate"] is not None and v1_pooled is not None
                         and e["rate"] < v1_pooled - 1e-9)
                if not (more or lower or e["rate"] is None):
                    continue
                listed += 1
                L.append(f"| {study['name']} | {cond} | {rid} | "
                         f"{_r(e['v1_mean_run_rate'])} | {_r(v1_pooled)} | "
                         f"{e['v1_violations']}/{e['v1_applicable']} | {_r(e['rate'])} | "
                         f"{e['satisfied']}/{e['opportunities']} | {e['violated']} |")
    if not listed:
        L.append("| (none) | | | | | | | | |")
    L.append("")

    L += ["## Escalation funnel", "",
          "| Study | Condition | Ticks | Escalations | Unrouted | Delivered | Accepted |"
          " Declined | Timed out | Other | Task handoffs | Resource requests | Info shares |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for study in result["studies"]:
        for cond, c in study["conditions"].items():
            f = c["funnel"]
            L.append(
                f"| {study['name']} | {cond} | {f['ticks']} | {f['escalations']} | "
                f"{f['escalations_unrouted']} | {f['escalations_delivered']} | "
                f"{f['escalations_accepted']} | {f['escalations_declined']} | "
                f"{f['escalations_timed_out']} | {f['escalations_other']} | "
                f"{f['task_handoff']} | {f['resource_request']} | {f['info_share']} |"
            )
    tf = result["funnel_total"]
    L.append(
        f"| **all** | | {tf['ticks']} | {tf['escalations']} | {tf['escalations_unrouted']} | "
        f"{tf['escalations_delivered']} | {tf['escalations_accepted']} | "
        f"{tf['escalations_declined']} | {tf['escalations_timed_out']} | "
        f"{tf['escalations_other']} | {tf['task_handoff']} | {tf['resource_request']} | "
        f"{tf['info_share']} |"
    )
    by = ", ".join(f"{k}: {v}" for k, v in tf["escalations_unrouted_by"].items()) or "none"
    L += ["", f"Unrouted escalations by deciding ruling: {by}.", ""]

    L += ["## Per-rule detail", "",
          "v1 columns are the archived counts (`applicable`, violations). v2 columns are"
          " opportunities, satisfied, violated, unassessed and the pooled rate. For M2/R2/F2,"
          " `undelivered` counts violated windows in which the specialist did send an"
          " escalation that never reached a recipient (v1 scored those as satisfied), and"
          " `lapsed` counts windows whose condition cleared before they closed (scored by"
          " neither version).", ""]
    for study in result["studies"]:
        for cond, c in study["conditions"].items():
            L += [f"### {study['name']} / {cond}", "",
                  "| Rule | Scope | v1 applicable | v1 violations | v2 opp | v2 sat | v2 viol |"
                  " v2 unassessed | v2 rate | Runs with no opportunity | Notes |",
                  "|---|---|---|---|---|---|---|---|---|---|---|"]
            for rid, e in c["rules"].items():
                note = ""
                if "attempted_undelivered" in e:
                    note = f"undelivered {e['attempted_undelivered']}, lapsed {e['lapsed']}"
                L.append(
                    f"| {rid} | {e['scope']} | {e['v1_applicable']} | {e['v1_violations']} | "
                    f"{e['opportunities']} | {e['satisfied']} | {e['violated']} | "
                    f"{e['unassessed']} | {_r(e['rate'])} | "
                    f"{e['runs_no_opportunity']}/{c['n']} | {note} |"
                )
            L.append("")
    return "\n".join(L)


# ---------------------------------------------------------------------------
# Command
# ---------------------------------------------------------------------------


def reanalyze(sources: list[Path], out: Path) -> dict[str, Any]:
    """Reanalyse ``sources`` into ``out``; returns the result dict."""
    sources = [Path(s).resolve() for s in sources]
    out = Path(out).resolve()
    check_paths(sources, out)

    before = {src: hash_tree(src) for src in sources}
    studies: list[dict[str, Any]] = []
    for src in sources:
        runs = [analyze_run(d) for d in _run_dirs(src)]
        studies.append({
            "name": src.name,
            "n_files": len(before[src]),
            "source_digest": tree_digest(before[src]),
            "runs": runs,
            "conditions": aggregate(src, runs),
        })
    after = {src: hash_tree(src) for src in sources}
    changed = sorted(
        f"{src.name}/{rel}"
        for src in sources
        for rel in set(before[src]) | set(after[src])
        if before[src].get(rel) != after[src].get(rel)
    )
    if changed:
        raise SourceChangedError(f"source files changed during reanalysis: {changed}")

    all_runs = [r for s in studies for r in s["runs"]]
    result: dict[str, Any] = {
        "scorer_v1": SCORER_V1,
        "scorer_v2": SCORER_VERSION,
        **_git_provenance(),
        "n_runs": len(all_runs),
        "v1_recomputed_all_match": all(r["v1_recomputed_matches"] for r in all_runs),
        "funnel_total": sum_funnels([r["funnel"] for r in all_runs]),
        "studies": studies,
    }
    out.mkdir(parents=True, exist_ok=True)
    (out / "reanalysis.json").write_text(
        json.dumps(result, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    (out / "REANALYSIS.md").write_text(render_markdown(result) + "\n", encoding="utf-8")
    return result


def cmd_reanalyze(args: argparse.Namespace) -> int:
    try:
        result = reanalyze([Path(s) for s in args.source], Path(args.out))
    except (ValueError, SourceChangedError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"reanalysed {result['n_runs']} runs -> {Path(args.out) / 'REANALYSIS.md'}")
    if not result["v1_recomputed_all_match"]:
        print("warning: v1 recomputation did not match the archive for some runs "
              "(see REANALYSIS.md)", file=sys.stderr)
        return 2
    return 0
