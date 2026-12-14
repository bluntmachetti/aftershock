"""``python -m aftershock.studies.release_order``: stage 1; the lifecycle under the chosen
allowance; stage 2 and what its freeze names; one run of the active policy of a saved log."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from aftershock.studies.release_order import stage2, study
from aftershock.studies.release_order.policy import policy_parts


def _say(line: str) -> None:
    print(line, file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aftershock.studies.release_order")
    commands = parser.add_subparsers(dest="command", required=True)
    stage = commands.add_parser("stage1", help="every run and check on the known seeds")
    stage.add_argument("--out", type=Path, required=True)
    stage.add_argument("--bench", type=Path, default=Path("bench/studies"),
                       help="the recorded studies (default: bench/studies)")
    stage.add_argument("--workers", type=int, default=study.MAX_WORKERS, choices=(1, 2))
    stage.add_argument("--overwrite", action="store_true")
    one = commands.add_parser("run-active", help="load the active policy (rule and waiting limit) "
                              "by hash and run it")
    one.add_argument("--registry", type=Path, required=True)
    one.add_argument("--sha256", required=True)
    one.add_argument("--condition", choices=sorted(study.CONDITIONS), required=True)
    one.add_argument("--seed", type=int, choices=study.SEEDS, required=True)
    one.add_argument("--out", type=Path, required=True)
    cycle = commands.add_parser("lifecycle", help="the lifecycle under the chosen allowance")
    cycle.add_argument("--out", type=Path, required=True)
    commands.add_parser("identity", help="the hashes a stage 2 freeze has to name")
    scored = commands.add_parser("stage2", help="the scored run, or its rehearsal")
    scored.add_argument("--seeds", nargs=2, action="append", required=True,
                        metavar=("FILE", "SHA256"),
                        help="repeat for each file; the controls use the first")
    scored.add_argument("--code-sha256", required=True)
    scored.add_argument("--rule-sha256", required=True)
    scored.add_argument("--allowance", type=int, required=True)
    scored.add_argument("--out", type=Path, required=True)
    scored.add_argument("--workers", type=int, default=study.MAX_WORKERS, choices=(1, 2))
    scored.add_argument("--rehearsal", action="store_true",
                        help="known seeds only; the output is not a result")
    args = parser.parse_args(argv)

    if args.command == "run-active":
        rule, allowance = policy_parts(study.load_active(args.registry, args.sha256))
        row = study.execute(study.job("fresh-process", args.condition, args.seed, rule,
                                      allowance), args.out)
        print(json.dumps({"files": row["files"], "problems": row["problems"],
                          "waiting_allowance": row["allowance"]}, sort_keys=True))
        return 1 if row["problems"] else 0

    if args.command == "identity":
        print(json.dumps(stage2.identity(), indent=1, sort_keys=True))
        return 0
    if args.command == "lifecycle":
        result = study.run_lifecycle_alone(args.out, study.CHOSEN_ALLOWANCE, progress=_say)
        for name, step in result["lifecycle"]["steps"].items():
            print(f"{name}: {'ok' if step['ok'] else 'FAILED'}")
        print("checks passed" if result["checks_passed"] else "checks FAILED")
        return 0 if result["checks_passed"] else 1
    if args.command == "stage2":
        try:
            result = stage2.run_stage2(
                args.out, [(Path(path), digest) for path, digest in args.seeds],
                code=args.code_sha256, rule=args.rule_sha256, allowance=args.allowance,
                rehearsal=args.rehearsal, workers=args.workers, progress=_say)
        except stage2.Unfinished as exc:
            print(f"started but not finished; do not run again: {exc}", file=sys.stderr)
            return 3
        except (ValueError, OSError) as exc:
            print(f"refused, nothing was run: {exc}", file=sys.stderr)
            return 2
        print("\n".join(stage2.report_lines(result)))
        return 1 if result["overall"] == "invalid" else 0

    result = study.run_study(args.out, args.bench, workers=args.workers,
                             overwrite=args.overwrite,
                             progress=_say)
    for failure in result["failures"]:
        print(f"FAILED: {failure}", file=sys.stderr)
    print("checks passed" if result["checks_passed"] else "checks FAILED")
    return 0 if result["checks_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
