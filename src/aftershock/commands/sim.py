"""``aftershock domains`` and ``aftershock sim`` — run any registered domain.

These commands contain no domain vocabulary: scenario ids, controller sets,
options and metric names all come from the domain itself.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from aftershock.commands import Handler
from aftershock.domains import domain_ids, get_domain


def _describe(domain_id: str) -> dict[str, Any]:
    try:
        dom = get_domain(domain_id)
    except ValueError as exc:
        return {"id": domain_id, "available": False, "reason": str(exc)}
    return {
        "id": dom.id,
        "available": True,
        "version": dom.version,
        "scenarios": list(dom.scenarios()),
        "controllers": list(dom.controllers()),
        "metrics": [m.to_dict() for m in dom.metrics()],
        "presentation": dom.presentation(),
    }


def _cmd_domains(args: argparse.Namespace) -> int:
    described = [_describe(d) for d in domain_ids()]
    if args.json:
        print(json.dumps(described, indent=2, sort_keys=True))
        return 0
    for d in described:
        if not d["available"]:
            print(f"{d['id']}: not available ({d['reason']})")
            continue
        print(f"{d['id']} (version {d['version']}) — {d['presentation'].get('title', '')}")
        print(f"  scenarios:   {', '.join(d['scenarios'])}")
        print(f"  controllers: {', '.join(d['controllers'])}")
        for m in d["metrics"]:
            mark = " [primary]" if m["primary"] else ""
            print(f"  metric: {m['name']} ({m['unit']}, {m['direction']} is better){mark}"
                  if m["direction"] != "neutral"
                  else f"  metric: {m['name']} ({m['unit']}, descriptive){mark}")
    return 0


def _parse_options(args: argparse.Namespace) -> dict[str, Any]:
    options: dict[str, Any] = {}
    if args.options_file:
        loaded = json.loads(Path(args.options_file).read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("--options-file must contain a JSON object")
        options.update(loaded)
    for item in args.option or []:
        if "=" not in item:
            raise ValueError(f"--option {item!r} must be key=value (value is JSON or a string)")
        key, raw = item.split("=", 1)
        try:
            options[key.strip()] = json.loads(raw)
        except json.JSONDecodeError:
            options[key.strip()] = raw
    return options


def _cmd_sim(args: argparse.Namespace) -> int:
    from aftershock.runner import run_domain

    try:
        options = _parse_options(args)
        result = run_domain(
            domain=args.domain,
            scenario=args.scenario,
            controller=args.controller,
            seed=args.seed,
            ticks=args.ticks,
            out_dir=Path(args.out),
            run_id=args.run_id,
            options=options,
            protocol=args.protocol,
            record_observations=args.record_observations,
            overwrite=args.overwrite,
            replicate=args.replicate,
        )
    except (ValueError, FileExistsError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    manifest = result.manifest
    if args.json:
        print(json.dumps({
            "run_dir": str(result.run_dir),
            "run_id": manifest["run_id"],
            "ticks_completed": manifest.get("ticks_completed"),
            "end_reason": manifest.get("end_reason"),
            "final_scores": manifest.get("final_scores"),
            "config_fingerprint": manifest.get("config_fingerprint"),
            "problems": result.problems,
        }, indent=2, sort_keys=True))
    else:
        print(f"run:      {result.run_dir}")
        print(f"domain:   {manifest['domain']['id']}  scenario: {manifest['scenario_id']}  "
              f"controller: {manifest['controller']}  seed: {manifest['seed']}")
        print(f"ticks:    {manifest.get('ticks_completed')} completed of {manifest['ticks']} "
              f"({manifest.get('end_reason')})")
        scores = manifest.get("final_scores") or {}
        for metric in sorted(manifest["metrics"], key=lambda m: (not m["primary"], m["name"])):
            if metric["name"] in scores:
                better = (
                    "descriptive" if metric["direction"] == "neutral"
                    else f"{metric['direction']} is better"
                )
                mark = "*" if metric["primary"] else " "
                print(f"  {mark} {metric['name']} = {scores[metric['name']]:g} "
                      f"{metric['unit']} ({better})")
        for problem in result.problems:
            print(f"PROBLEM: {problem}")
    return 1 if result.problems else 0


def register(sub: Any) -> dict[str, Handler]:
    p_domains = sub.add_parser("domains", help="List simulation domains and what they offer")
    p_domains.add_argument("--json", action="store_true", help="Machine-readable output")

    p_sim = sub.add_parser(
        "sim",
        help="Run one simulation of any domain (offline; scripted controllers)",
    )
    p_sim.add_argument("--domain", required=True, help="Domain id (see `aftershock domains`)")
    p_sim.add_argument("--scenario", default=None, help="Scenario id (default: the domain's first)")
    p_sim.add_argument("--controller", default=None,
                       help="Controller set (default: the domain's first)")
    p_sim.add_argument("--seed", type=int, required=True)
    p_sim.add_argument("--ticks", type=int, required=True, help="Tick cap")
    p_sim.add_argument("--out", required=True, help="Output directory (the run gets a subfolder)")
    p_sim.add_argument("--run-id", default=None, help="Run folder name (default: derived)")
    p_sim.add_argument("--option", action="append", metavar="KEY=VALUE",
                       help="Domain option; VALUE is JSON or a plain string. Repeatable.")
    p_sim.add_argument("--options-file", default=None, help="JSON file with domain options")
    p_sim.add_argument("--protocol", default="current", choices=["current", "legacy"])
    p_sim.add_argument("--replicate", type=int, default=0, help="Replicate index (default 0)")
    p_sim.add_argument("--record-observations", action="store_true",
                       help="Also write observations.ndjson (what each agent was shown)")
    p_sim.add_argument("--overwrite", action="store_true",
                       help="Replace an existing run with the same id")
    p_sim.add_argument("--json", action="store_true", help="Machine-readable summary")
    return {"domains": _cmd_domains, "sim": _cmd_sim}
