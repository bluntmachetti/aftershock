"""``aftershock verify-evidence``: independent offline check of a run's evidence."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from aftershock.commands import Handler


def _handle(args: argparse.Namespace) -> int:
    from aftershock.offline_verifier import exit_code, render_text, verify_run

    report = verify_run(Path(args.run_dir))
    text = json.dumps(report, sort_keys=True, indent=2, ensure_ascii=True) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    sys.stdout.write(text if args.json else render_text(report))
    return exit_code(report)


def register(sub: Any) -> dict[str, Handler]:
    p = sub.add_parser(
        "verify-evidence",
        help="Verify an enterprise run directory from its evidence files alone",
    )
    p.add_argument("run_dir", help="Run directory containing fixture.json, receipts.ndjson, "
                   "ticks.ndjson and run.json")
    p.add_argument("--json", action="store_true", help="Print the full JSON report")
    p.add_argument("--out", default=None, help="Also write the JSON report to this file")
    return {"verify-evidence": _handle}
