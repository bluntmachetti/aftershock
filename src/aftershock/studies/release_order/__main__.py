"""``python -m aftershock.studies.release_order``: run stage 1, or one run of the
active rule of a saved registry log."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from aftershock.studies.release_order import study


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aftershock.studies.release_order")
    commands = parser.add_subparsers(dest="command", required=True)
    stage = commands.add_parser("stage1", help="every run and check on the known seeds")
    stage.add_argument("--out", type=Path, required=True)
    stage.add_argument("--bench", type=Path, default=Path("bench/studies"),
                       help="the recorded studies (default: bench/studies)")
    stage.add_argument("--workers", type=int, default=study.MAX_WORKERS, choices=(1, 2))
    stage.add_argument("--overwrite", action="store_true")
    one = commands.add_parser("run-active", help="load the active rule by hash and run it")
    one.add_argument("--registry", type=Path, required=True)
    one.add_argument("--sha256", required=True)
    one.add_argument("--condition", choices=sorted(study.CONDITIONS), required=True)
    one.add_argument("--seed", type=int, choices=study.SEEDS, required=True)
    one.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    if args.command == "run-active":
        rule = study.load_active(args.registry, args.sha256)
        row = study.execute(study.job("fresh-process", args.condition, args.seed, rule),
                            args.out)
        print(json.dumps({"files": row["files"], "problems": row["problems"]}, sort_keys=True))
        return 1 if row["problems"] else 0

    result = study.run_study(args.out, args.bench, workers=args.workers,
                             overwrite=args.overwrite,
                             progress=lambda line: print(line, file=sys.stderr))
    for failure in result["failures"]:
        print(f"FAILED: {failure}", file=sys.stderr)
    print("checks passed" if result["checks_passed"] else "checks FAILED")
    return 0 if result["checks_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
