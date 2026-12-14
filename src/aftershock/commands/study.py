"""``aftershock study`` — run a study from its frozen specification (offline, scripted)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from aftershock.commands import Handler
from aftershock.kernel.recorder import DestinationBusy


def _seeds(text: str) -> tuple[int, ...]:
    try:
        seeds = tuple(int(s) for s in text.split(",") if s.strip())
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"--seeds must be comma-separated ints: {exc}") from exc
    if not seeds:
        raise argparse.ArgumentTypeError("--seeds needs at least one seed")
    return seeds


def register(sub: Any) -> dict[str, Handler]:
    from aftershock.studies.owner_loss import FIXTURES, ONLY_CHOICES, SEEDS, TICKS

    p = sub.add_parser(
        "study", help="Run a study from its frozen specification (deterministic, offline)"
    )
    studies = p.add_subparsers(dest="study_name", required=True)
    o = studies.add_parser(
        "owner-loss",
        help="Town owner-loss study (docs/studies/owner-loss-town.md): gates, eligibility, "
             "5 arms x owner present/silent, diagnostics, results.json + REPORT.md",
    )
    o.add_argument("--out", required=True, help="Output directory for the study")
    o.add_argument("--seeds", type=_seeds, default=SEEDS,
                   help="Comma-separated seeds (default: the frozen six)")
    o.add_argument("--ticks", type=int, default=TICKS, help=f"Tick cap (default {TICKS})")
    o.add_argument("--fixture", choices=sorted(FIXTURES), default="tick5",
                   help="tick5 (owner silent from tick 5) or midwork (per-seed tick)")
    o.add_argument("--only", choices=list(ONLY_CHOICES), default="all",
                   help="Stop after the gates, the main comparison, or the diagnostics")
    o.add_argument("--overwrite", action="store_true",
                   help="Replace study output already in --out")
    o.add_argument("--compare", default=None, metavar="RESULTS_JSON",
                   help="After the run, compare results.json with a recorded copy; exit 3 "
                        "if they differ")

    from aftershock.studies import enterprise_owner_loss as ent

    e = studies.add_parser(
        "owner-loss-enterprise",
        help=f"Order-release owner-loss study ({ent.SPEC_PATH}): 4 arms x owner "
             "present/silent x 4 scenarios, gates, diagnostics, results.json + RESULTS.md",
    )
    e.add_argument("--out", required=True, help="Output directory for the study")
    e.add_argument("--seeds", type=_seeds, default=ent.SEEDS,
                   help="Comma-separated seeds (default: the frozen six)")
    e.add_argument("--scenarios", default=",".join(ent.SCENARIOS),
                   help="Comma-separated scenarios (default: the frozen four)")
    e.add_argument("--overwrite", action="store_true",
                   help="Replace runs already in --out")
    e.add_argument("--compare", default=None, metavar="RESULTS_JSON",
                   help="After the run, compare results.json with a recorded copy; exit 3 "
                        "if they differ")

    from aftershock.studies import playbook_enterprise as pbe

    b = studies.add_parser(
        "playbook-enterprise",
        help=f"Stale-playbook study ({pbe.SPEC_PATH}): playbook absent/current/obsolete x "
             "world stable/changed x handling trust/check, 2 blocks x 2 pairs, gates, "
             "predictions, one revision cycle; results.json + RESULTS.md + registry.json",
    )
    b.add_argument("--out", required=True, help="Output directory for the study")
    b.add_argument("--seeds", type=_seeds, default=pbe.SEEDS,
                   help="Comma-separated seeds (default: the frozen six)")
    b.add_argument("--overwrite", action="store_true", help="Replace runs already in --out")
    b.add_argument("--compare", default=None, metavar="RESULTS_JSON",
                   help="After the run, compare results.json with a recorded copy; exit 3 "
                        "if they differ")
    return {"study": cmd_study}


def first_difference(recorded: Any, regenerated: Any, path: str = "") -> str | None:
    """Path of the first value that differs between two JSON documents, or None."""
    if type(recorded) is not type(regenerated):
        return path or "<root>"
    if isinstance(recorded, dict):
        for key in sorted(set(recorded) | set(regenerated)):
            if key not in recorded or key not in regenerated:
                return f"{path}.{key}" if path else key
            found = first_difference(recorded[key], regenerated[key],
                                     f"{path}.{key}" if path else key)
            if found:
                return found
        return None
    if isinstance(recorded, list):
        if len(recorded) != len(regenerated):
            return f"{path}[length {len(recorded)} vs {len(regenerated)}]"
        for index, (a, b) in enumerate(zip(recorded, regenerated, strict=True)):
            found = first_difference(a, b, f"{path}[{index}]")
            if found:
                return found
        return None
    return None if recorded == regenerated else (path or "<root>")


def _compare(recorded_path: str | None, regenerated_path: Path) -> int:
    if not recorded_path:
        return 0
    try:
        recorded = json.loads(Path(recorded_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: cannot read {recorded_path}: {exc}", file=sys.stderr)
        return 2
    regenerated = json.loads(regenerated_path.read_text(encoding="utf-8"))
    difference = first_difference(recorded, regenerated)
    if difference is None:
        print(f"compare: results match the recorded copy ({recorded_path})")
        return 0
    print(f"compare: results DIFFER from the recorded copy at {difference}")
    return 3


def cmd_study(args: argparse.Namespace) -> int:
    if args.study_name == "owner-loss":
        return _town(args)
    if args.study_name == "owner-loss-enterprise":
        return _enterprise(args)
    if args.study_name == "playbook-enterprise":
        return _playbook(args)
    print(f"error: unknown study {args.study_name!r}", file=sys.stderr)
    return 2


def _in_use(exc: Exception) -> int:
    """The output directory, or a run in it, is held by something that is still writing."""
    print(f"error: {exc} (wait for it to end, or use a fresh --out)", file=sys.stderr)
    return 2


def _town(args: argparse.Namespace) -> int:
    from aftershock.studies.owner_loss import StudyConfig, run_study

    try:
        code = run_study(StudyConfig(
            out=Path(args.out), seeds=args.seeds, ticks=args.ticks, fixture=args.fixture,
            only=args.only, overwrite=args.overwrite,
        ))
    except DestinationBusy as exc:
        return _in_use(exc)
    except FileExistsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    results = Path(args.out) / "results.json"
    if code == 0 and results.is_file():
        return _compare(args.compare, results)
    return code


def _enterprise(args: argparse.Namespace) -> int:
    from aftershock.studies import enterprise_owner_loss as ent

    scenarios = tuple(s for s in args.scenarios.split(",") if s.strip())
    unknown = sorted(set(scenarios) - set(ent.SCENARIOS))
    if unknown or not scenarios:
        print(f"error: unknown scenarios {unknown}; the study covers {list(ent.SCENARIOS)}",
              file=sys.stderr)
        return 2
    out = Path(args.out)
    try:
        result = ent.run_study(out, seeds=tuple(args.seeds), scenarios=scenarios,
                               overwrite=args.overwrite)
    except DestinationBusy as exc:
        return _in_use(exc)
    except FileExistsError as exc:
        print(f"error: {exc} (use --overwrite or a fresh --out)", file=sys.stderr)
        return 2
    for gate, info in result["gates"].items():
        print(f"{gate} {info['name']}: {'pass' if info['passed'] else 'FAIL'}")
        for failure in info["failures"][:5]:
            print(f"   {failure}")
    print(f"wrote {out / 'results.json'} and {out / 'RESULTS.md'} "
          f"({result['design']['runs']} runs)")
    if not result["gates_passed"]:
        print("VALIDITY GATE FAILURE: the outcome tables are not to be read.")
        return 1
    return _compare(args.compare, out / "results.json")


def _playbook(args: argparse.Namespace) -> int:
    from aftershock.studies import playbook_enterprise as pbe

    out = Path(args.out)
    try:
        result = pbe.run_study(out, seeds=tuple(args.seeds), overwrite=args.overwrite)
    except DestinationBusy as exc:
        return _in_use(exc)
    except FileExistsError as exc:
        print(f"error: {exc} (use --overwrite or a fresh --out)", file=sys.stderr)
        return 2
    for gate, info in result["gates"].items():
        print(f"{gate} {info['name']}: {'pass' if info['passed'] else 'FAIL'}")
        for failure in info["failures"][:5]:
            print(f"   {failure}")
    design = result["design"]
    print(f"wrote {out / 'results.json'}, {out / 'RESULTS.md'} and {out / 'registry.json'} "
          f"({design['runs']} design runs, {design['g2_reference_runs']} G2 reference runs, "
          f"{design['lifecycle_runs']} revision-cycle runs)")
    if not result["gates_passed"]:
        print("VALIDITY GATE FAILURE: outcomes, predictions and the revision cycle are not "
              "to be read.")
        return 1
    for key, info in result["predictions"].items():
        print(f"{key}: {'held' if info['held'] else 'FAILED'}")
    return _compare(args.compare, out / "results.json")
