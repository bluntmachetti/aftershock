"""Canonical JSON, content digests, and NDJSON run records.

The single source of truth for hashing is canonical_json. Every tick writes
one line to ticks.ndjson, flushed immediately for crash safety.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, TextIO

from pydantic import BaseModel

from aftershock.kernel.protocol import TickRecord

TRACE_FILE = "trace.ndjson"
OBSERVATIONS_FILE = "observations.ndjson"


def canonical_json(obj: Any) -> str:
    """Serialize obj to compact, sorted-key JSON.

    Pydantic models are serialized via model_dump(mode="json"). Dicts use
    sorted keys recursively. ensure_ascii=True for byte-stable hashing.
    """
    if isinstance(obj, BaseModel):
        obj = obj.model_dump(mode="json")
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(obj: Any) -> str:
    """SHA-256 hexdigest of canonical_json(obj)."""
    return hashlib.sha256(canonical_json(obj).encode()).hexdigest()


class Recorder:
    """Writes run.json (manifest), ticks.ndjson (one TickRecord per line),
    world.ndjson (one world-state dict per line), trace.ndjson (one lifecycle
    event per line, when ``trace``) and observations.ndjson (one line per
    (tick, agent), when ``record_observations``)."""

    def __init__(
        self,
        out_dir: Path,
        run_id: str,
        manifest: dict[str, Any],
        *,
        trace: bool = True,
        record_observations: bool = False,
        exist_ok: bool = True,
    ) -> None:
        """``exist_ok=False`` refuses (FileExistsError) a run directory that already
        holds a ``run.json`` instead of truncating that run's files."""
        self._run_dir = out_dir / run_id
        if not exist_ok and (self._run_dir / "run.json").exists():
            raise FileExistsError(
                f"{self._run_dir} already holds a run; refusing to overwrite it"
            )
        self._run_dir.mkdir(parents=True, exist_ok=True)
        (self._run_dir / "run.json").write_text(
            canonical_json(manifest), encoding="utf-8"
        )
        self._ticks_file = (self._run_dir / "ticks.ndjson").open("w", encoding="utf-8")
        self._world_file = (self._run_dir / "world.ndjson").open("w", encoding="utf-8")
        self._trace_file: TextIO | None = (
            (self._run_dir / TRACE_FILE).open("w", encoding="utf-8") if trace else None
        )
        self._obs_file: TextIO | None = (
            (self._run_dir / OBSERVATIONS_FILE).open("w", encoding="utf-8")
            if record_observations
            else None
        )
        self._closed = False

    @property
    def records_observations(self) -> bool:
        return self._obs_file is not None

    def write_tick(self, record: TickRecord, world_state: dict[str, Any] | None = None) -> None:
        """Append one canonical-JSON line for record, flushed immediately.

        If world_state is provided, also appends a line to world.ndjson.
        The caller should pass the already-computed world_state dict so we
        never recompute it here.
        """
        self._ticks_file.write(canonical_json(record) + "\n")
        self._ticks_file.flush()
        if world_state is not None:
            line = canonical_json({"tick": record.tick, "state": world_state})
            self._world_file.write(line + "\n")
            self._world_file.flush()

    def write_trace(self, events: list[dict[str, Any]]) -> None:
        """Append trace events (one canonical-JSON line each); no-op when disabled."""
        if self._trace_file is None or not events:
            return
        self._trace_file.write("".join(canonical_json(e) + "\n" for e in events))
        self._trace_file.flush()

    def write_observation(self, record: dict[str, Any]) -> None:
        """Append one observation record; no-op unless ``record_observations``."""
        if self._obs_file is None:
            return
        self._obs_file.write(canonical_json(record) + "\n")
        self._obs_file.flush()

    def write_final_summary(
        self,
        final_scores: dict[str, Any],
        cost: dict[str, Any],
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Rewrite run.json with final_scores, cost and *extra* merged into the manifest."""
        manifest_path = self._run_dir / "run.json"
        try:
            manifest: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            manifest = {}
        manifest["final_scores"] = final_scores
        manifest["cost"] = cost
        if extra:
            manifest.update(extra)
        manifest_path.write_text(canonical_json(manifest), encoding="utf-8")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._ticks_file.close()
        self._world_file.close()
        if self._trace_file is not None:
            self._trace_file.close()
        if self._obs_file is not None:
            self._obs_file.close()

    def __enter__(self) -> Recorder:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    @property
    def run_dir(self) -> Path:
        return self._run_dir


def load_run(
    run_dir: Path,
) -> tuple[dict[str, Any], list[TickRecord], list[dict[str, Any]] | None]:
    """Load manifest, tick records, and optional world states from a run directory.

    Returns:
        (manifest, ticks, worlds) where worlds is a list of world-state dicts
        when world.ndjson is present, or None when absent (old run dirs load fine).
    """
    manifest: dict[str, Any] = json.loads(
        (run_dir / "run.json").read_text(encoding="utf-8")
    )
    ticks: list[TickRecord] = []
    ndjson_path = run_dir / "ticks.ndjson"
    if ndjson_path.exists():
        for line in ndjson_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                ticks.append(TickRecord.model_validate_json(line))

    worlds: list[dict[str, Any]] | None = None
    world_path = run_dir / "world.ndjson"
    if world_path.exists():
        worlds = []
        for line in world_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                worlds.append(json.loads(line))

    return manifest, ticks, worlds


def _load_ndjson(path: Path) -> list[dict[str, Any]] | None:
    if not path.exists():
        return None
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def load_trace(run_dir: Path) -> list[dict[str, Any]] | None:
    """Lifecycle trace events, or None when the run has no trace.ndjson."""
    return _load_ndjson(run_dir / TRACE_FILE)


def load_observations(run_dir: Path) -> list[dict[str, Any]] | None:
    """Observation records, or None when the run did not record them."""
    return _load_ndjson(run_dir / OBSERVATIONS_FILE)


def verify_run_files(run_dir: Path) -> list[str]:
    """Check a finalized run directory is internally consistent.

    Returns a list of problems (empty = consistent): the ``ticks_completed``
    finalized marker is present in run.json, ticks.ndjson and world.ndjson each
    hold exactly that many parseable lines, ticks are 0..n-1 consecutive, and
    every world line's tick matches the tick line at the same position. Runs
    recorded before the marker existed are reported as not finalized.
    """
    problems: list[str] = []
    try:
        manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        return [f"run.json unreadable: {exc}"]
    completed = manifest.get("ticks_completed")
    if not isinstance(completed, int):
        problems.append("run.json has no ticks_completed marker (run not finalized)")

    def _lines(name: str) -> list[dict[str, Any] | None] | None:
        path = run_dir / name
        if not path.exists():
            problems.append(f"{name} missing")
            return None
        out: list[dict[str, Any] | None] = []
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines()):
            if not line.strip():
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                problems.append(f"{name} line {i} does not parse")
                out.append(None)
        return out

    ticks = _lines("ticks.ndjson")
    worlds = _lines("world.ndjson")
    for name, rows in (("ticks.ndjson", ticks), ("world.ndjson", worlds)):
        if rows is not None and isinstance(completed, int) and len(rows) != completed:
            problems.append(f"{name} has {len(rows)} lines, expected {completed}")
    if ticks is not None:
        tick_nos = [row.get("tick") if isinstance(row, dict) else None for row in ticks]
        if tick_nos != list(range(len(tick_nos))):
            problems.append(f"ticks.ndjson ticks are not consecutive from 0: {tick_nos}")
        if worlds is not None:
            for i, (row, tick_no) in enumerate(zip(worlds, tick_nos, strict=False)):
                if isinstance(row, dict) and row.get("tick") != tick_no:
                    problems.append(
                        f"world.ndjson line {i} has tick {row.get('tick')}, expected {tick_no}"
                    )
    return problems
