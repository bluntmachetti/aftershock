"""Independent offline verifier for run evidence.

Derives every outcome of an enterprise order-release run from its evidence files
alone (``fixture.json``, ``receipts.ndjson``, ``ticks.ndjson``, ``run.json``).
It uses only the Python standard library and never imports the simulation, the
kernel, the production scorer or pydantic, so the outcome is recomputed by code
that shares nothing with the code that produced the run.

What that does and does not establish: the *computation* is independent, the
*evidence* is not. The fixture, events and receipts are written by the producing
process, and a hash stored next to them only shows they agree with each other.
Pass ``expected_fixture_sha256`` (obtained by regenerating the fixture, or from a
recorded table) to tie the obligations to something the producer of the run
directory did not control. See ``docs/enterprise-evidence.md``.
"""

from __future__ import annotations

from .order_release import FINDING_CODES, VERIFIER_VERSION, verify_run
from .report import exit_code, render_text

__all__ = ["FINDING_CODES", "VERIFIER_VERSION", "exit_code", "render_text", "verify_run"]
