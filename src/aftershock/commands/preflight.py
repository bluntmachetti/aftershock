"""``aftershock preflight`` and ``aftershock validate-run``.

``preflight`` probes a built setup offline for a few ticks (mock provider for
language-model arms; never credentials, never the network) and exits 0 when the
setup is fit to run an experiment, 1 when it is not, 2 when it could not be built.

``validate-run`` prints a recorded run's validity verdict and exits 0 (valid),
1 (invalid) or 2 (unassessable).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from aftershock.commands import Handler

EXIT_VERDICT = {"valid": 0, "invalid": 1, "unassessable": 2}
EXIT_NOT_BUILT = 2


def register(sub: Any) -> dict[str, Handler]:
    p = sub.add_parser(
        "preflight",
        help="Offline probe of a setup before an experiment: controllers, actions, "
             "feedback, resource signals, run validity (exit 0 ok / 1 not ok)",
    )
    p.add_argument("--arm", default="scripted",
                   choices=["scripted", "solo", "swarm", "society"],
                   help="Town arm to probe (ignored with --domain)")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--ticks", type=int, default=4, help="Probe length in ticks (default 4)")
    p.add_argument("--protocol", default="current", choices=["current", "legacy"])
    p.add_argument("--role-model", default=None,
                   help="Per-role model override 'role=model,...' (LLM arms only)")
    p.add_argument("--domain", default=None, help="Probe a registered domain instead of a "
                   "Town arm (needs --scenario and --controller)")
    p.add_argument("--scenario", default=None)
    p.add_argument("--controller", default=None)
    p.add_argument("--json", action="store_true", help="Print the full report as JSON")

    v = sub.add_parser(
        "validate-run",
        help="Classify a recorded run as valid / invalid / unassessable "
             "(exit 0 / 1 / 2)",
    )
    v.add_argument("run_dir", help="Run directory (holds run.json)")
    v.add_argument("--max-failed-fraction", type=float, default=None,
                   help="Share of an agent's ticks that may fail (default 0: none)")
    v.add_argument("--json", action="store_true", help="Print the full verdict as JSON")
    return {"preflight": cmd_preflight, "validate-run": cmd_validate_run}


def _build(args: argparse.Namespace) -> tuple[Any, Any, dict[str, Any] | None]:
    """(setup, provider whose prompts to check, expected controllers)."""
    from aftershock.kernel.routing import policy_for
    from aftershock.preflight import expected_controllers, probe_provider_for_town

    if args.domain is not None:
        from aftershock.domains import get_domain

        dom = get_domain(args.domain)
        scenario = args.scenario or dom.scenarios()[0]
        controller = args.controller or dom.controllers()[0]
        dom.validate(scenario=scenario, controller=controller, options={})
        setup = dom.build(scenario=scenario, controller=controller, seed=args.seed,
                          provider=None, options={})
        return setup, None, None

    from aftershock.cli import _parse_role_models
    from aftershock.town.arms import build_arm

    role_models = _parse_role_models(args.role_model)
    provider = None if args.arm == "scripted" else probe_provider_for_town()
    setup = build_arm(args.arm, args.seed, provider, role_models=role_models,
                      protocol=policy_for(args.protocol).version)
    return setup, provider, expected_controllers(args.arm, role_models)


def cmd_preflight(args: argparse.Namespace) -> int:
    from aftershock.preflight import preflight

    try:
        setup, provider, expected = _build(args)
    except ValueError as exc:
        print(f"preflight: cannot build the setup: {exc}", file=sys.stderr)
        return EXIT_NOT_BUILT
    report = preflight(setup, protocol=args.protocol, ticks=args.ticks, expected=expected,
                       provider_prompts=provider, seed=args.seed)
    data = report.to_dict()
    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
        return 0 if report.ok else 1
    print(f"preflight {'OK' if report.ok else 'NOT OK'}  protocol={data['protocol']}  "
          f"ticks={data['ticks']}  probe run: {data['run_verdict'].get('verdict')}")
    for aid, ctl in data["controllers"].items():
        intended = ctl.get("intended") or {}
        print(f"  {aid:<16} {ctl['kind']:<9} {ctl['class']:<20} model={ctl['model']}"
              f"  intended={intended.get('kind')}/{intended.get('model')}")
    for aid, first in data["first_actions"].items():
        what = first.get("decision_type") or first.get("proposal_kind") or first["kind"]
        print(f"  first {aid:<16} t{first['tick']} {what:<17} "
              f"{first['outcome']['status']:<9} feedback={first['feedback']['status']}")
    for severity, entries in (("PROBLEM", data["problems"]), ("warning", data["warnings"])):
        for e in entries:
            where = " ".join(f"{k}={e[k]}" for k in ("agent", "tick", "event") if k in e)
            print(f"  {severity} {e['code']} [{e['source']}] {e['message']}"
                  f"{'  ' + where if where else ''}{'  ' + e['detail'] if 'detail' in e else ''}")
    return 0 if report.ok else 1


def cmd_validate_run(args: argparse.Namespace) -> int:
    from aftershock.validity import DEFAULT_MAX_FAILED_FRACTION, assess_run

    run_dir = Path(args.run_dir)
    if not run_dir.is_dir():
        print(f"validate-run: not a directory: {run_dir}", file=sys.stderr)
        return EXIT_VERDICT["invalid"]
    fraction = (
        DEFAULT_MAX_FAILED_FRACTION
        if args.max_failed_fraction is None
        else args.max_failed_fraction
    )
    result = assess_run(run_dir, max_failed_fraction=fraction)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return EXIT_VERDICT[result["verdict"]]
    print(f"{run_dir.name}: {result['verdict'].upper()}")
    if "unassessable_reason" in result:
        print(f"  {result['unassessable_reason']}")
    for severity, entries in (("PROBLEM", result["problems"]), ("warning", result["warnings"])):
        for e in entries:
            print(f"  {severity} {e['code']} x{e['count']}: {e['message']}")
            for ptr in e["pointers"][:3]:
                print("    " + " ".join(f"{k}={v}" for k, v in ptr.items()))
    for aid, row in result["by_agent"].items():
        print(f"  {aid:<16} ok={row['ok_ticks']} chose_silence={row['chose_silence_ticks']} "
              f"scheduled_silence={row['scheduled_silent_ticks']} failed={row['failed_ticks']}")
    return EXIT_VERDICT[result["verdict"]]
