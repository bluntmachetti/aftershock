"""``aftershock export-evidence`` — machine-readable evidence for one recorded run."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from aftershock.commands import Handler


def _cmd_export(args: argparse.Namespace) -> int:
    from aftershock.evidence import ReplayError, export_run, unresolved_pointers

    run_dir = Path(args.run_dir)
    try:
        export = export_run(run_dir, include_index=not args.no_index)
    except ReplayError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    dangling = unresolved_pointers(run_dir, export)
    text = json.dumps(export, indent=None if args.compact else 1, sort_keys=True) + "\n"
    if args.out:
        out = Path(args.out)
        if out.resolve() == run_dir.resolve() or run_dir.resolve() in out.resolve().parents:
            print("error: write the export outside the run directory; a run's files are "
                  "evidence and are never added to", file=sys.stderr)
            return 2
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        verdict = export["validity"]["verdict"]
        print(f"wrote {out}: validity {verdict}, {len(export['anomalies'])} anomaly entries, "
              f"{len(export['ownership'])} ownership events, "
              f"{export['rejections']['count']} rejections")
    else:
        sys.stdout.write(text)
    for problem in dangling:
        print(f"UNRESOLVED POINTER: {problem}", file=sys.stderr)
    return 1 if dangling else 0


def register(sub: Any) -> dict[str, Handler]:
    p = sub.add_parser(
        "export-evidence",
        help="Export a run's evidence as JSON: setup, controllers, validity, ownership "
             "history, rejections, verified outcome, and anomalies linked to their records",
    )
    p.add_argument("run_dir")
    p.add_argument("--out", default=None, help="Write to this file instead of stdout")
    p.add_argument("--no-index", action="store_true",
                   help="Leave out the event-id and trace-id line index")
    p.add_argument("--compact", action="store_true", help="No indentation")
    return {"export-evidence": _cmd_export}
