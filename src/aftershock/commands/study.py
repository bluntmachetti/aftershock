"""``aftershock study`` — run a pre-registered study end to end (offline, scripted)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from aftershock.commands import Handler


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

    p = sub.add_parser("study", help="Run a pre-registered study (deterministic, offline)")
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
    return {"study": cmd_study}


def cmd_study(args: argparse.Namespace) -> int:
    from aftershock.studies.owner_loss import StudyConfig, run_study

    if args.study_name != "owner-loss":
        print(f"error: unknown study {args.study_name!r}", file=sys.stderr)
        return 2
    try:
        return run_study(StudyConfig(
            out=Path(args.out), seeds=args.seeds, ticks=args.ticks, fixture=args.fixture,
            only=args.only, overwrite=args.overwrite,
        ))
    except FileExistsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
