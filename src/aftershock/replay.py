"""Three ways to revisit a recorded run, kept distinct on purpose.

``inspect``
    Read the record. Nothing is simulated and nothing is written.
``resimulate``
    Rebuild the same world and rules, then feed every seat the decisions,
    proposals and replies it *recorded*. No controller runs and no model can be
    called. If the record is faithful and the engine deterministic, every tick
    reproduces. This is the check that a run's outcome follows from its record.
``resample``
    Rebuild the same world and rules and let the controllers decide again. For
    deterministic controllers this must reproduce the run; for model-backed
    controllers it draws a new sample, so differences are expected and reported
    rather than treated as failure. The seats rebuilt must be the seats the
    source recorded: a run whose seats were put in place by its caller (not by
    the controller its manifest names) is refused unless the caller rebuilds
    them, and what it rebuilds is checked against the record.

A replay never writes into the source run directory and its manifest says which
mode produced it and from which source files.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aftershock.domains import DomainSetup
from aftershock.fingerprint import describe_agent
from aftershock.kernel.agents import Agent
from aftershock.kernel.protocol import (
    AgentResponse,
    Decision,
    Observation,
    Proposal,
    ProposalResponse,
    Rejection,
)
from aftershock.kernel.recorder import verify_run_files
from aftershock.kernel.versions import PROTOCOL_LEGACY
from aftershock.runner import DomainRun, file_sha256, run_domain

TICKS_FILE = "ticks.ndjson"
WORLD_FILE = "world.ndjson"
TRACE_FILE = "trace.ndjson"

# Files both sides of a comparison must have. Other files are compared when both exist.
REQUIRED_FILES = (TICKS_FILE, WORLD_FILE)
# Manifest blocks a faithful re-simulation must reproduce.
SUMMARY_KEYS = ("final_scores", "outcome_summary", "ticks_completed", "end_reason")

# Fields of a tick record, compared one by one so a divergence names what moved.
TICK_FIELDS = (
    "observation_digests", "responses", "rulings", "accepted", "rejected", "events",
    "scores", "world_digest",
)


class ReplayError(Exception):
    """The source run cannot be replayed as asked."""


class RefusingProvider:
    """A provider that fails loudly if anything tries to call a model."""

    def __init__(self) -> None:
        self.calls = 0

    async def chat(self, **_: Any) -> Any:
        self.calls += 1
        raise ReplayError("a model was called while re-simulating recorded decisions")


class _CallCounter:
    """A provider seen through a counter.

    Every call made through it is counted and passed on unchanged; every other
    attribute is the wrapped provider's own.
    """

    def __init__(self, inner: Any) -> None:
        self._counted = inner
        self.calls_made = 0

    async def chat(self, **kwargs: Any) -> Any:
        self.calls_made += 1
        return await self._counted.chat(**kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._counted, name)


def _counting(provider: Any) -> _CallCounter:
    # Named after the provider it wraps: a run labels its provider by host or, with
    # no host, by class name, and counting calls must not change what a run records.
    return type(type(provider).__name__, (_CallCounter,), {})(provider)


def _answers_with_model_usage(manifest: dict[str, Any]) -> int:
    """How many seat answers of a finished run carry model usage (its cost ledger)."""
    cost = manifest.get("cost")
    by_agent = cost.get("by_agent") if isinstance(cost, dict) else None
    if not isinstance(by_agent, dict):
        return 0
    return sum(int(row.get("calls", 0) or 0) for row in by_agent.values()
               if isinstance(row, dict))


@dataclass(frozen=True)
class RunSpec:
    """What is needed to rebuild a run's world and rules."""

    domain: str
    scenario: str
    controller: str
    seed: int
    ticks: int
    options: dict[str, Any]
    protocol: str
    # Fields the manifest did not state (runs recorded before manifests were
    # self-describing) and that were filled with the historical default.
    inferred: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain, "scenario": self.scenario, "controller": self.controller,
            "seed": self.seed, "ticks": self.ticks, "options": self.options,
            "protocol": self.protocol, "inferred": list(self.inferred),
        }


@dataclass
class SourceRun:
    run_dir: Path
    manifest: dict[str, Any]
    ticks: list[dict[str, Any]]
    trace: list[dict[str, Any]] | None
    spec: RunSpec


def _read_ndjson(path: Path) -> list[dict[str, Any]]:
    rows = []
    with path.open(encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ReplayError(f"{path.name} line {number} is not valid JSON: {exc}") from exc
    return rows


def run_spec(manifest: dict[str, Any], recorded_ticks: int,
             overrides: dict[str, Any] | None = None) -> RunSpec:
    """Read how to rebuild a run from its manifest.

    A manifest written by the domain runner states everything. Older Town runs
    state only the seed, the arm and sometimes a scenario block; the rest is
    filled with the defaults those runs were made under and listed in
    ``inferred`` so a mismatch is never mistaken for an engine fault.
    """
    overrides = dict(overrides or {})
    inferred: list[str] = []
    if "seed" not in manifest:
        raise ReplayError("run.json has no seed; the world cannot be rebuilt")
    if int(manifest.get("manifest_version", 0) or 0) >= 2:
        domain = manifest["domain"]["id"]
        scenario = manifest["scenario_id"]
        controller = manifest["controller"]
        options = dict(manifest.get("options") or {})
        protocol = manifest["protocol_version"]
    else:
        domain = "town"
        inferred.append("domain")
        controller = manifest.get("arm")
        if not controller:
            raise ReplayError("run.json names neither a controller nor an arm")
        block = manifest.get("scenario")
        if isinstance(block, dict) and block.get("id"):
            scenario = str(block["id"])
        else:
            scenario = "synthetic"
            inferred.append("scenario")
        options = {}
        inferred.append("options")
        protocol = manifest.get("protocol_version")
        if not protocol:
            protocol = PROTOCOL_LEGACY
            inferred.append("protocol")
    if "options" in overrides:
        options = dict(overrides["options"])
        inferred = [name for name in inferred if name != "options"]
    return RunSpec(
        domain=domain,
        scenario=scenario,
        controller=controller,
        seed=int(manifest["seed"]),
        ticks=max(int(manifest.get("ticks", 0) or 0), recorded_ticks),
        options=options,
        protocol=str(overrides.get("protocol") or protocol),
        inferred=tuple(inferred),
    )


def load_run(run_dir: Path, overrides: dict[str, Any] | None = None) -> SourceRun:
    run_dir = Path(run_dir)
    try:
        manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReplayError(f"{run_dir} has no readable run.json: {exc}") from exc
    if not (run_dir / TICKS_FILE).is_file():
        raise ReplayError(f"{run_dir} has no {TICKS_FILE}")
    ticks = _read_ndjson(run_dir / TICKS_FILE)
    trace_path = run_dir / TRACE_FILE
    trace = _read_ndjson(trace_path) if trace_path.is_file() else None
    return SourceRun(run_dir, manifest, ticks, trace, run_spec(manifest, len(ticks), overrides))


# --- inspect ------------------------------------------------------------------------------


def inspect_run(run_dir: Path, tick: int | None = None) -> dict[str, Any]:
    """Describe a recorded run without simulating anything."""
    source = load_run(run_dir)
    manifest = source.manifest
    per_tick = []
    for row in source.ticks:
        errors = sorted(r["agent_id"] for r in row.get("responses", []) if r.get("error"))
        per_tick.append({
            "tick": row.get("tick"),
            "decisions": sum(len(r.get("decisions", [])) for r in row.get("responses", [])),
            "proposals": sum(len(r.get("proposals", [])) for r in row.get("responses", [])),
            "replies": sum(len(r.get("responses", [])) for r in row.get("responses", [])),
            "accepted": len(row.get("accepted", [])),
            "rejected": len(row.get("rejected", [])),
            "rulings": len(row.get("rulings", [])),
            "events": len(row.get("events", [])),
            "agents_with_errors": errors,
            "world_digest": row.get("world_digest"),
        })
    out: dict[str, Any] = {
        "mode": "inspect",
        "run_dir": str(source.run_dir),
        "run_id": manifest.get("run_id"),
        "setup": source.spec.to_dict(),
        "manifest_version": manifest.get("manifest_version"),
        "replay_of": manifest.get("replay"),
        "ticks_recorded": len(source.ticks),
        "ticks_completed": manifest.get("ticks_completed"),
        "end_reason": manifest.get("end_reason"),
        "final_scores": manifest.get("final_scores"),
        "metrics": manifest.get("metrics"),
        "has_trace": source.trace is not None,
        "has_observations": (source.run_dir / "observations.ndjson").is_file(),
        "file_problems": verify_run_files(source.run_dir),
        "ticks": per_tick,
    }
    if tick is not None:
        match = [row for row in source.ticks if row.get("tick") == tick]
        if not match:
            raise ReplayError(f"tick {tick} is not in the record (0..{len(source.ticks) - 1})")
        out["tick_detail"] = match[0]
        if source.trace is not None:
            out["tick_trace"] = [e for e in source.trace if e.get("tick") == tick]
    return out


# --- resimulate ---------------------------------------------------------------------------


class ReplayAgent(Agent):
    """A seat that returns exactly what it recorded, tick by tick."""

    def __init__(
        self,
        agent_id: str,
        role: str,
        responses: dict[int, AgentResponse],
        adapter_rejections: dict[int, list[Rejection]],
    ) -> None:
        super().__init__(agent_id, role)
        self._responses = responses
        self._adapter = adapter_rejections
        self._last_tick = -1

    async def act(self, observation: Observation) -> AgentResponse:
        self._last_tick = observation.tick
        recorded = self._responses.get(observation.tick)
        if recorded is None:
            # The replay has run past (or outside) the record. Say so in the tick
            # record instead of inventing behaviour.
            return AgentResponse(agent_id=self.agent_id, error="replay: no recorded response")
        return recorded

    def pop_adapter_rejections(self) -> list[Rejection]:
        return list(self._adapter.get(self._last_tick, ()))


# Trace events that carry an item the kernel refused before it reached the tick
# record, and the response field the item was submitted in.
_REFUSED = {
    "decision.rejected": ("decisions", "agent", Decision),
    "proposal.rejected": ("proposals", "sender", Proposal),
    "reply.rejected": ("responses", "responder", ProposalResponse),
}


def _refused_submissions(
    source: SourceRun,
) -> dict[tuple[str, int], dict[str, list[tuple[int, Any]]]]:
    """Items a seat submitted that the kernel refused on receipt.

    The tick record keeps a seat's response as it stood after those checks, so
    the refused items are restored from the trace, each at its original position.
    """
    out: dict[tuple[str, int], dict[str, list[tuple[int, Any]]]] = {}
    for event in source.trace or []:
        spec = _REFUSED.get(event.get("type", ""))
        if spec is None or "submitted" not in event:
            continue
        field_name, agent_key, model = spec
        key = (event[agent_key], int(event["tick"]))
        out.setdefault(key, {}).setdefault(field_name, []).append(
            (int(event["index"]), model.model_validate(event["submitted"]))
        )
    return out


def _recorded_responses(source: SourceRun) -> dict[str, dict[int, AgentResponse]]:
    refused = _refused_submissions(source)
    by_agent: dict[str, dict[int, AgentResponse]] = {}
    for row in source.ticks:
        tick = int(row["tick"])
        for raw in row.get("responses", []):
            response = AgentResponse.model_validate(raw)
            restore = refused.get((response.agent_id, tick))
            if restore:
                update: dict[str, tuple[Any, ...]] = {}
                for field_name, items in restore.items():
                    merged = list(getattr(response, field_name))
                    for index, item in sorted(items, key=lambda pair: pair[0]):
                        merged.insert(index, item)
                    update[field_name] = tuple(merged)
                response = response.model_copy(update=update)
            by_agent.setdefault(response.agent_id, {})[tick] = response
    return by_agent


def _recorded_adapter_rejections(source: SourceRun) -> dict[str, dict[int, list[Rejection]]]:
    """Items a seat's adapter refused before the kernel saw them. They are not part
    of the seat's response, so they are restored from the trace."""
    by_agent: dict[str, dict[int, list[Rejection]]] = {}
    for event in source.trace or []:
        if event.get("type") == "decision.rejected" and event.get("stage") == "adapter":
            by_agent.setdefault(event["agent"], {}).setdefault(int(event["tick"]), []).append(
                Rejection(
                    decision_id=event["decision_id"], agent_id=event["agent"],
                    decision_type=event["decision_type"], reason=event["reason"],
                )
            )
    return by_agent


@dataclass
class Comparison:
    """Comparison of a replay against its source.

    Two levels, reported separately:

    * **decisions** — the tick records agree field for field and the world digest
      inside them agrees at every tick (``world_match`` and ``record_match``);
    * **evidence** — additionally the source's files are what its manifest says
      they are, every evidence file the replay regenerated is byte-identical to
      the source's copy, the world file exists on both sides, and the final
      scores and outcome summary agree (``evidence_match``).

    Source files a replay cannot regenerate (for example rendered observations or
    reports written after the run) are listed in ``not_regenerated``; they are not
    part of either verdict.
    """

    ticks_source: int
    ticks_replay: int
    world_match: bool
    record_match: bool
    first_world_divergence: int | None = None
    first_record_divergence: dict[str, Any] | None = None
    files_identical: dict[str, bool] = field(default_factory=dict)
    source_problems: list[str] = field(default_factory=list)
    source_hashes_declared: bool = False
    missing_files: list[str] = field(default_factory=list)
    not_regenerated: list[str] = field(default_factory=list)
    summary_match: bool = True
    summary_differences: list[str] = field(default_factory=list)

    @property
    def decisions_match(self) -> bool:
        return self.world_match and self.record_match

    @property
    def evidence_match(self) -> bool:
        return (
            self.decisions_match
            and not self.source_problems
            and not self.missing_files
            and all(self.files_identical.values())
            and self.summary_match
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticks_source": self.ticks_source,
            "ticks_replay": self.ticks_replay,
            "world_match": self.world_match,
            "record_match": self.record_match,
            "decisions_match": self.decisions_match,
            "evidence_match": self.evidence_match,
            "first_world_divergence": self.first_world_divergence,
            "first_record_divergence": self.first_record_divergence,
            "files_identical": self.files_identical,
            "source_problems": self.source_problems,
            "source_hashes_declared": self.source_hashes_declared,
            "missing_files": self.missing_files,
            "not_regenerated": self.not_regenerated,
            "summary_match": self.summary_match,
            "summary_differences": self.summary_differences,
        }


def source_integrity(run_dir: Path) -> tuple[list[str], bool]:
    """Problems with a source run's own files, and whether it declares file hashes.

    A run whose manifest lists file hashes must still match them; a replay of
    files that were changed after the run was written proves nothing about the
    run. Runs recorded before manifests listed hashes cannot be checked this way.
    """
    run_dir = Path(run_dir)
    try:
        manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"run.json unreadable: {exc}"], False
    declared = manifest.get("files")
    if not isinstance(declared, dict):
        return [], False
    problems: list[str] = []
    for name in sorted(declared):
        path = run_dir / name
        if not path.is_file():
            problems.append(f"{name} is listed in the source manifest but missing")
        elif file_sha256(path) != declared[name]:
            problems.append(f"{name} does not match the hash in the source manifest")
    return problems, True


def _summary_differences(source: dict[str, Any], replay: dict[str, Any]) -> list[str]:
    out = []
    for key in SUMMARY_KEYS:
        if key in source and source.get(key) != replay.get(key):
            out.append(key)
    return out


def compare_runs(source_dir: Path, replay_dir: Path) -> Comparison:
    source_dir, replay_dir = Path(source_dir), Path(replay_dir)
    source = _read_ndjson(Path(source_dir) / TICKS_FILE)
    replay = _read_ndjson(Path(replay_dir) / TICKS_FILE)
    first_world: int | None = None
    first_record: dict[str, Any] | None = None
    for index in range(min(len(source), len(replay))):
        old, new = source[index], replay[index]
        if first_world is None and old.get("world_digest") != new.get("world_digest"):
            first_world = index
        if first_record is None and old != new:
            first_record = {
                "tick": index,
                "fields": [name for name in TICK_FIELDS if old.get(name) != new.get(name)],
            }
    same_length = len(source) == len(replay)
    if not same_length:
        shorter = min(len(source), len(replay))
        first_world = shorter if first_world is None else first_world
        first_record = first_record or {"tick": shorter, "fields": ["tick_count"]}
    source_names = {p.name for p in source_dir.iterdir() if p.is_file()} - {"run.json"}
    replay_names = {p.name for p in replay_dir.iterdir() if p.is_file()} - {"run.json"}
    files = {
        name: (source_dir / name).read_bytes() == (replay_dir / name).read_bytes()
        for name in sorted(source_names & replay_names)
    }
    # The world file is evidence in its own right: a tick record only carries its digest.
    missing = sorted(
        f"{name} ({'source' if name not in source_names else 'replay'})"
        for name in REQUIRED_FILES if name not in source_names or name not in replay_names
    )
    problems, declared = source_integrity(source_dir)
    try:
        source_manifest = json.loads((source_dir / "run.json").read_text(encoding="utf-8"))
        replay_manifest = json.loads((replay_dir / "run.json").read_text(encoding="utf-8"))
        differences = _summary_differences(source_manifest, replay_manifest)
    except (OSError, json.JSONDecodeError) as exc:
        differences = [f"manifest unreadable: {exc}"]
    return Comparison(
        ticks_source=len(source),
        ticks_replay=len(replay),
        world_match=first_world is None,
        record_match=first_record is None,
        first_world_divergence=first_world,
        first_record_divergence=first_record,
        files_identical=files,
        source_problems=problems,
        source_hashes_declared=declared,
        missing_files=missing,
        not_regenerated=sorted(source_names - replay_names),
        summary_match=not differences,
        summary_differences=differences,
    )


def _source_block(source: SourceRun, mode: str) -> dict[str, Any]:
    files = {
        name: file_sha256(source.run_dir / name)
        for name in (TICKS_FILE, WORLD_FILE, TRACE_FILE)
        if (source.run_dir / name).is_file()
    }
    return {
        "mode": mode,
        "source_run_id": source.manifest.get("run_id"),
        "source_files": files,
        "source_config_fingerprint": source.manifest.get("config_fingerprint"),
        "inferred_setup": list(source.spec.inferred),
    }


@dataclass
class ReplayResult:
    mode: str
    source: SourceRun
    run: DomainRun
    comparison: Comparison
    # Model calls made by the replay itself: always 0 for a re-simulation (a call
    # raises), and for a resample the calls it made, never the source run's.
    model_calls: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def reproduced(self) -> bool:
        """The recorded evidence was reproduced, not merely the decisions.

        True only if the source's files match its own manifest, the tick records
        and world digests agree, every regenerated evidence file is byte-identical
        and the final summary agrees. ``decisions_reproduced`` is the weaker claim.
        """
        return self.comparison.evidence_match

    @property
    def decisions_reproduced(self) -> bool:
        return self.comparison.decisions_match

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "source_run": str(self.source.run_dir),
            "replay_run": str(self.run.run_dir),
            "setup": self.source.spec.to_dict(),
            "reproduced": self.reproduced,
            "decisions_reproduced": self.decisions_reproduced,
            "comparison": self.comparison.to_dict(),
            "model_calls": self.model_calls,
            "source_final_scores": self.source.manifest.get("final_scores"),
            "replay_final_scores": self.run.manifest.get("final_scores"),
            "replay_file_problems": self.run.problems,
            "notes": self.notes,
        }


def resimulate(
    run_dir: Path,
    out_dir: Path,
    *,
    run_id: str | None = None,
    overrides: dict[str, Any] | None = None,
    overwrite: bool = False,
) -> ReplayResult:
    """Feed the recorded decisions back through a rebuilt world and compare."""
    source = load_run(run_dir, overrides)
    run_id = run_id or f"resim-{source.manifest.get('run_id') or source.run_dir.name}"
    _refuse_destination(source.run_dir, out_dir, run_id)
    responses = _recorded_responses(source)
    adapter = _recorded_adapter_rejections(source)
    provider = RefusingProvider()
    notes: list[str] = []
    if source.trace is None:
        notes.append(
            "the source has no trace, so output that was refused before it reached the "
            "tick record cannot be restored; this only matters for runs under the current "
            "protocol in which a seat submitted something the kernel or its adapter refused"
        )

    def replay_agents(setup: DomainSetup) -> dict[str, Agent]:
        unknown = sorted(set(responses) - set(setup.agents))
        if unknown:
            raise ReplayError(
                f"the record has responses from seats the rebuilt run does not have: {unknown}"
            )
        return {
            agent_id: ReplayAgent(
                agent_id, setup.society.role_of(agent_id),
                responses.get(agent_id, {}), adapter.get(agent_id, {}),
            )
            for agent_id in setup.agents
        }

    spec = source.spec
    run = run_domain(
        domain=spec.domain, scenario=spec.scenario, controller=spec.controller,
        seed=spec.seed, ticks=spec.ticks, options=spec.options, protocol=_protocol_arg(spec),
        out_dir=out_dir, run_id=run_id,
        provider=provider, overwrite=overwrite,
        agent_factory=replay_agents,
        manifest_extra={"replay": _source_block(source, "resimulate")},
    )
    return ReplayResult("resimulate", source, run, compare_runs(source.run_dir, run.run_dir),
                        model_calls=provider.calls, notes=notes)


# Where a model is served from is not part of what a seat is: a resample may reach
# the same model through another host.
_SEAT_KEYS_NOT_COMPARED = frozenset({"provider"})


def _seat_label(description: dict[str, Any]) -> str:
    kind = description.get("controller_kind") or description.get("kind") or "unknown"
    label = f"{kind} on {description['model']}" if description.get("model") else str(kind)
    wrappers = [w.get("class") for w in description.get("wrappers") or []
                if isinstance(w, dict)]
    return f"{label} inside {'/'.join(map(str, wrappers))}" if wrappers else label


def seat_differences(recorded: dict[str, Any], agents: dict[str, Agent]) -> list[str]:
    """Seats that are not, as rebuilt, what the source run recorded for them.

    ``recorded`` is the source's ``effective_config.controllers``: one description
    per seat, written from the seats that actually ran. Everything a description
    states (class, kind, model, prompt and tool hashes, protocol, temperature,
    wrappers and their schedules) must hold for the rebuilt seat, except the
    provider's host label. A description key the rebuilt seat lacks is a difference;
    a key only the rebuilt seat has is not.
    """
    rebuilt = {
        seat: json.loads(json.dumps(describe_agent(agent), sort_keys=True, default=str))
        for seat, agent in agents.items()
    }
    out: list[str] = []
    for seat in sorted(set(recorded) | set(rebuilt)):
        was, now = recorded.get(seat), rebuilt.get(seat)
        if not isinstance(was, dict):
            out.append(f"{seat}: not a seat of the source run")
        elif now is None:
            out.append(f"{seat}: recorded {_seat_label(was)}, not rebuilt")
        else:
            keys = sorted(key for key in was
                          if key not in _SEAT_KEYS_NOT_COMPARED and was[key] != now.get(key))
            if keys:
                out.append(f"{seat}: recorded {_seat_label(was)}, rebuilt {_seat_label(now)} "
                           f"(differs in {', '.join(keys)})")
    return out


def resample(
    run_dir: Path,
    out_dir: Path,
    *,
    provider: Any | None = None,
    run_id: str | None = None,
    replicate: int = 1,
    overrides: dict[str, Any] | None = None,
    overwrite: bool = False,
    tick_listener: Any | None = None,
    rebuild_seats: Callable[[DomainSetup, Any], dict[str, Agent]] | None = None,
) -> ReplayResult:
    """Rebuild the run and let its controllers decide again.

    ``provider`` is only needed for model-backed controllers; without it a domain
    refuses to build them, so a model can never be called by accident.

    The manifest's controller rebuilds the seats the domain builds for it. A run
    whose seats were then replaced by its caller (model-backed seats put in place
    of scripted ones, say) records that in ``effective_config.controllers``, and
    rebuilding it from the controller alone would run other seats in their place.
    So the rebuilt seats are compared with the recorded ones before tick 0, and a
    difference refuses the resample (:class:`ReplayError`, nothing written, no
    model called). ``rebuild_seats(setup, provider)`` lets a caller that knows how
    put the recorded seats back; what it returns is held to the record in the same
    way. A source that records no seats cannot be checked, and a note says so.

    ``model_calls`` of the result is the number of calls this invocation made. They
    are counted where they leave: the domain, and ``rebuild_seats``, are handed the
    provider through a counter. If the run this resample recorded shows more answers
    with model usage than calls were counted, a seat was built around some other
    provider; the larger number is reported and a note says so, so calls are never
    reported as none because they went another way.
    """
    source = load_run(run_dir, overrides)
    run_id = run_id or (
        f"resample-{source.manifest.get('run_id') or source.run_dir.name}-r{replicate}"
    )
    _refuse_destination(source.run_dir, out_dir, run_id)
    spec = source.spec
    config = source.manifest.get("effective_config")
    recorded = config.get("controllers") if isinstance(config, dict) else None
    notes: list[str] = []
    if not isinstance(recorded, dict) or not recorded:
        recorded = None
        notes.append(
            "the source does not record the controllers of its seats, so the seats "
            "rebuilt for this resample could not be checked against it"
        )

    counted = _counting(provider) if provider is not None else None

    def seats(setup: DomainSetup) -> dict[str, Agent]:
        agents = rebuild_seats(setup, counted) if rebuild_seats is not None else setup.agents
        differing = seat_differences(recorded, agents) if recorded is not None else []
        if differing:
            how = (
                "what rebuild_seats returned is not what the source recorded"
                if rebuild_seats is not None else
                f"the source's controller {spec.controller!r} does not build them by "
                "itself: they were put in place when the run was made, and only a "
                "caller that rebuilds them (rebuild_seats, with a provider) can resample "
                "it. Its recorded decisions can still be re-simulated"
            )
            raise ReplayError(
                "the seats rebuilt for this resample are not the seats the source run "
                "recorded, so it would sample other controllers: "
                + "; ".join(differing) + f". {how[0].upper()}{how[1:]}."
            )
        return agents

    run = run_domain(
        domain=spec.domain, scenario=spec.scenario, controller=spec.controller,
        seed=spec.seed, ticks=spec.ticks, options=spec.options, protocol=_protocol_arg(spec),
        out_dir=out_dir, run_id=run_id,
        provider=counted, overwrite=overwrite, replicate=replicate,
        tick_listener=tick_listener, agent_factory=seats,
        manifest_extra={"replay": _source_block(source, "resample")},
    )
    calls = counted.calls_made if counted is not None else 0
    answered = _answers_with_model_usage(run.manifest)
    if answered > calls:
        notes.append(
            f"the resampled run records {answered} answers with model usage, but "
            f"{calls} calls went through the provider this resample was given: a seat "
            "was built around another provider. model_calls reports the larger number"
        )
    return ReplayResult("resample", source, run, compare_runs(source.run_dir, run.run_dir),
                        model_calls=max(calls, answered), notes=notes)


def _protocol_arg(spec: RunSpec) -> str:
    return "legacy" if spec.protocol == PROTOCOL_LEGACY else "current"


def _refuse_destination(source_dir: Path, out_dir: Path, run_id: str) -> None:
    """Refuse a replay whose files would land on, inside or around its source.

    The check is on the directory the replay is actually written to
    (``out_dir / run_id``), with links resolved, whatever ``overwrite`` says: a
    replay that replaced its source would then be compared with itself.
    """
    source = source_dir.resolve()
    destination = (Path(out_dir) / run_id).resolve()
    if destination == source or source in destination.parents:
        raise ReplayError(
            "a replay may not be written onto or inside its source run directory "
            f"({destination})"
        )
    if destination in source.parents:
        raise ReplayError(
            f"a replay may not be written into a directory that contains its source "
            f"({destination})"
        )
