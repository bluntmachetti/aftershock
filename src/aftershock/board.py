"""Incident board: a domain-supplied picture of a recorded run, one frame per tick.

The board is simulator truth: the recorded world state after each tick, which no
seat saw in full. A domain that can draw one registers a ``"module:function"``
path in ``BOARDS``; the function takes the run directory and returns a board
document. The document is domain-neutral (columns, nodes, links, a small tone
vocabulary) so a viewer needs no domain knowledge to render it.

Boards are readers of recorded files only: they never build or step a world,
never call a model, and contain no absolute paths.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any

BOARD_VERSION = 1
SCOPE = "simulator truth"

# Rendering hints and the only colour vocabulary the document speaks.
NODE_KINDS: tuple[str, ...] = ("counter", "gate", "dependency", "work", "sink", "fact")
TONES: tuple[str, ...] = ("ok", "warn", "bad", "neutral", "info")

# Domains that draw a board, as "module:function". Looked up lazily so this module
# depends on no domain.
BOARDS: dict[str, str] = {"enterprise": "aftershock.enterprise.board:board_frames"}

NO_BOARD = "this domain does not supply an incident board"
MISSING_FILES = "the run does not have the recorded files the incident board needs"


def unavailable(reason: str) -> dict[str, Any]:
    return {"board_version": BOARD_VERSION, "available": False, "reason": reason}


def run_domain_id(manifest: dict[str, Any]) -> str:
    """The domain id a manifest names; runs written before domains existed are Town."""
    domain = manifest.get("domain")
    if isinstance(domain, dict) and isinstance(domain.get("id"), str):
        return domain["id"]
    if isinstance(domain, str):
        return domain
    return "town"


def board_for_run(run_dir: Path | str) -> dict[str, Any]:
    """The incident board document for ``run_dir``. Reads only; writes nothing.

    Raises only if ``run.json`` itself cannot be read. A domain without a board,
    or a run missing the files the board needs, gives ``available: false``.
    """
    run_dir = Path(run_dir)
    manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("run.json is not an object")
    target = BOARDS.get(run_domain_id(manifest))
    if target is None:
        return unavailable(NO_BOARD)
    module_name, function_name = target.split(":")
    return getattr(importlib.import_module(module_name), function_name)(run_dir)


__all__ = [
    "BOARDS", "BOARD_VERSION", "MISSING_FILES", "NODE_KINDS", "NO_BOARD", "SCOPE", "TONES",
    "board_for_run", "run_domain_id", "unavailable",
]
