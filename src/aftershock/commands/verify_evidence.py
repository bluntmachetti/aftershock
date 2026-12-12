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

    expected = args.fixture_sha256
    if expected is not None:
        expected = expected.strip().lower()
        if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
            print("error: --fixture-sha256 must be a 64-character hex SHA-256",
                  file=sys.stderr)
            return 2
    report = verify_run(Path(args.run_dir), expected_fixture_sha256=expected)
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
    p.add_argument("--fixture-sha256", default=None, metavar="HEX",
                   help="SHA-256 fixture.json must have, obtained independently of the run "
                        "directory (regenerate the run, or use a recorded table); without "
                        "it the fixture is taken on trust and the report says so")
    p.add_argument("--json", action="store_true", help="Print the full JSON report")
    p.add_argument("--out", default=None, help="Also write the JSON report to this file")
    return {"verify-evidence": _handle}
