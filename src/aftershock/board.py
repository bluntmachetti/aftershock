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
TOO_LARGE = "the run is larger than an incident board draws"

# A board is a picture of one small incident (the recorded studies draw 40 frames of
# about a dozen nodes, some 200 kB in all). A frame repeats every node, so the document
# grows with entities x ticks: without these limits a few kilobytes of fixture could
# ask for megabytes of board. Past any of them the board is unavailable, not truncated.
MAX_FRAMES = 400
MAX_NODES_PER_FRAME = 64
MAX_LINKS_PER_FRAME = 128
MAX_BOARD_BYTES = 4 * 1024 * 1024
# Largest file a board reader should take its entities from.
MAX_SOURCE_BYTES = 1024 * 1024


class BoardTooLarge(ValueError):
    """The run asks for more board than the limits allow."""


class FrameBudget:
    """Counts what a board has drawn so far; ``admit`` raises past a limit.

    A domain's reader passes every frame through it before keeping the frame, so the
    document is never built beyond the limits.
    """

    def __init__(self) -> None:
        self.frames = 0
        self.bytes = 0

    def admit(self, frame: dict[str, Any]) -> None:
        self.frames += 1
        if (self.frames > MAX_FRAMES
                or len(frame.get("nodes", ())) > MAX_NODES_PER_FRAME
                or len(frame.get("links", ())) > MAX_LINKS_PER_FRAME):
            raise BoardTooLarge(TOO_LARGE)
        self.bytes += len(json.dumps(frame, separators=(",", ":")))
        if self.bytes > MAX_BOARD_BYTES:
            raise BoardTooLarge(TOO_LARGE)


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
    a run missing the files the board needs, or a run larger than a board draws
    (see ``FrameBudget``) gives ``available: false``.
    """
    run_dir = Path(run_dir)
    manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("run.json is not an object")
    target = BOARDS.get(run_domain_id(manifest))
    if target is None:
        return unavailable(NO_BOARD)
    module_name, function_name = target.split(":")
    try:
        return getattr(importlib.import_module(module_name), function_name)(run_dir)
    except BoardTooLarge:
        return unavailable(TOO_LARGE)


__all__ = [
    "BOARDS", "BOARD_VERSION", "MAX_BOARD_BYTES", "MAX_FRAMES", "MAX_LINKS_PER_FRAME",
    "MAX_NODES_PER_FRAME", "MAX_SOURCE_BYTES", "MISSING_FILES", "NODE_KINDS", "NO_BOARD",
    "SCOPE", "TONES", "TOO_LARGE", "BoardTooLarge", "FrameBudget", "board_for_run",
    "run_domain_id", "unavailable",
]
