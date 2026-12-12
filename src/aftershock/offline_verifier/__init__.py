"""Independent offline verifier for run evidence.

Derives every outcome of an enterprise order-release run from its evidence files
alone (``fixture.json``, ``receipts.ndjson``, ``ticks.ndjson``, ``run.json``).
It uses only the Python standard library and never imports the simulation, the
kernel, the production scorer or pydantic, so it can check a run without
trusting the code that produced it. See ``docs/enterprise-evidence.md``.
"""

from __future__ import annotations

from .order_release import FINDING_CODES, VERIFIER_VERSION, verify_run
from .report import exit_code, render_text

__all__ = ["FINDING_CODES", "VERIFIER_VERSION", "exit_code", "render_text", "verify_run"]
