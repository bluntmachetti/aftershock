"""``aftershock inspect-run``, ``aftershock resimulate`` and ``aftershock resample``.

Three different things, named apart so one is never reported as another:
reading a record, re-running recorded decisions through a rebuilt world, and
letting the controllers decide again. (The older ``aftershock replay`` scoreboard
is unchanged.)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from aftershock.commands import Handler


def _overrides(args: argparse.Namespace) -> dict[str, Any] | None:
    raw = getattr(args, "options_json", None)
    if not raw:
        return None
    options = json.loads(raw)
    if not isinstance(options, dict):
        raise ValueError("--options-json must be a JSON object")
    return {"options": options}


def _print_setup(setup: dict[str, Any]) -> None:
    print(f"setup:    domain={setup['domain']} scenario={setup['scenario']} "
          f"controller={setup['controller']} seed={setup['seed']} protocol={setup['protocol']}")
    if setup["inferred"]:
        print(f"          not stated by the run, historical default assumed: "
              f"{', '.join(setup['inferred'])}")


def _cmd_inspect(args: argparse.Namespace) -> int:
    from aftershock.replay import ReplayError, inspect_run

    try:
        report = inspect_run(Path(args.run_dir), tick=args.tick)
    except ReplayError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    print(f"run:      {report['run_dir']}  (read only; nothing simulated)")
    _print_setup(report["setup"])
    if report["replay_of"]:
        print(f"note:     this run is itself a replay ({report['replay_of']['mode']}) of "
              f"{report['replay_of']['source_run_id']}")
    print(f"ticks:    {report['ticks_recorded']} recorded; end: {report['end_reason'] or 'n/a'}")
    print(f"scores:   {json.dumps(report['final_scores'], sort_keys=True)}")
    for problem in report["file_problems"]:
        print(f"file problem: {problem}")
    if args.tick is None:
        print("tick  decisions proposals replies accepted rejected rulings events  errors")
        for row in report["ticks"]:
            print(f"{row['tick']:>4}  {row['decisions']:>9} {row['proposals']:>9} "
                  f"{row['replies']:>7} {row['accepted']:>8} {row['rejected']:>8} "
                  f"{row['rulings']:>7} {row['events']:>6}  "
                  f"{','.join(row['agents_with_errors'])}")
    else:
        print(json.dumps(report["tick_detail"], indent=2, sort_keys=True))
    return 0


def _report(result: Any, as_json: bool, expect_identical: bool) -> int:
    data = result.to_dict()
    comparison = data["comparison"]
    if as_json:
        print(json.dumps(data, indent=2, sort_keys=True))
    else:
        print(f"mode:     {data['mode']}")
        print(f"source:   {data['source_run']}")
        print(f"replay:   {data['replay_run']}")
        _print_setup(data["setup"])
        print(f"ticks:    source {comparison['ticks_source']}, replay {comparison['ticks_replay']}")
        print(f"world:    {'identical at every tick' if comparison['world_match'] else 'DIVERGES'}"
              + ("" if comparison["world_match"]
                 else f" first at tick {comparison['first_world_divergence']}"))
        if comparison["record_match"]:
            print("record:   identical at every tick")
        else:
            first = comparison["first_record_divergence"]
            print(f"record:   differs first at tick {first['tick']} in "
                  f"{', '.join(first['fields'])}")
        print(f"models:   {data['model_calls']} model calls")
        for note in data["notes"]:
            print(f"note:     {note}")
        for problem in data["replay_file_problems"]:
            print(f"file problem: {problem}")
        if data["reproduced"]:
            print("RESULT:   reproduced")
        elif expect_identical:
            print("RESULT:   NOT reproduced")
        else:
            print("RESULT:   a different sample (expected for model-backed controllers)")
    if data["replay_file_problems"]:
        return 1
    return 0 if data["reproduced"] or not expect_identical else 1


def _cmd_resimulate(args: argparse.Namespace) -> int:
    from aftershock.replay import ReplayError, resimulate

    try:
        result = resimulate(Path(args.run_dir), Path(args.out), run_id=args.run_id,
                            overrides=_overrides(args), overwrite=args.overwrite)
    except (ReplayError, ValueError, FileExistsError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return _report(result, args.json, expect_identical=True)


def _cmd_resample(args: argparse.Namespace) -> int:
    from aftershock.replay import ReplayError, resample

    try:
        result = resample(Path(args.run_dir), Path(args.out), run_id=args.run_id,
                          replicate=args.replicate, overrides=_overrides(args),
                          overwrite=args.overwrite)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print("This command never calls a model. Resampling model-backed controllers is a "
              "separate, opt-in live experiment.", file=sys.stderr)
        return 2
    except (ReplayError, FileExistsError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    # Without a provider only deterministic controllers can be built, so the
    # resample must reproduce the source exactly.
    return _report(result, args.json, expect_identical=True)


def register(sub: Any) -> dict[str, Handler]:
    p_inspect = sub.add_parser(
        "inspect-run", help="Read a recorded run's record; simulate nothing"
    )
    p_inspect.add_argument("run_dir")
    p_inspect.add_argument("--tick", type=int, default=None, help="Show one tick in full")
    p_inspect.add_argument("--json", action="store_true")

    for name, text in (
        ("resimulate", "Feed a run's recorded decisions through a rebuilt world; no "
                       "controller or model runs. Exit 0 only if every tick reproduces."),
        ("resample", "Rebuild a run and let its (deterministic) controllers decide again. "
                     "Never calls a model."),
    ):
        p = sub.add_parser(name, help=text)
        p.add_argument("run_dir")
        p.add_argument("--out", required=True,
                       help="Directory for the replay run (never the source run)")
        p.add_argument("--run-id", default=None)
        p.add_argument("--options-json", default=None,
                       help="Domain options as JSON, for an older run whose manifest does not "
                            "record them (for example '{\"pools\": \"scarce\"}')")
        p.add_argument("--overwrite", action="store_true")
        p.add_argument("--json", action="store_true")
        if name == "resample":
            p.add_argument("--replicate", type=int, default=1)
    return {"inspect-run": _cmd_inspect, "resimulate": _cmd_resimulate,
            "resample": _cmd_resample}
