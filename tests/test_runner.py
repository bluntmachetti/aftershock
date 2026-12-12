"""The domain runner, exercised with a tiny domain that has nothing to do with Town."""

from __future__ import annotations

import hashlib
import json
import random
import subprocess
import sys
from pathlib import Path
from typing import Any, ClassVar

import pytest
from pydantic import BaseModel

from aftershock.domains import DomainSetup, MetricSpec, domain_ids, get_domain, register_domain
from aftershock.kernel.agents import ScriptedAgent
from aftershock.kernel.negotiation import DefaultResolver
from aftershock.kernel.protocol import AgentResponse, Decision, Observation, WorldEvent
from aftershock.kernel.registry import DecisionHandler, DecisionRegistry
from aftershock.kernel.roles import RoleSpec
from aftershock.runner import MANIFEST_VERSION, ControllerMismatch, default_run_id, run_domain
from aftershock.validity import assess_run


class _World:
    def __init__(self, target: int) -> None:
        self.count = 0
        self.target = target
        self.events = 0


class _IncrementParams(BaseModel):
    by: int = 1


class _Increment(DecisionHandler):
    decision_type: ClassVar[str] = "increment"
    Params: ClassVar[type[BaseModel]] = _IncrementParams

    def validate(self, world: Any, params: BaseModel) -> str | None:
        return None if params.by > 0 else "by must be positive"

    def authorize(self, world: Any, params: BaseModel, actor: str) -> str | None:
        return None if actor == "counter" else f"{actor} may not increment"

    def apply(
        self, world: Any, params: BaseModel, tick: int, rng: random.Random
    ) -> list[WorldEvent]:
        world.count += params.by
        world.events += 1
        return [
            WorldEvent(
                event_id=f"e{world.events}", tick=tick, kind="count.incremented",
                payload={"count": world.count},
            )
        ]


class _Counter(ScriptedAgent):
    def act_sync(self, observation: Observation) -> AgentResponse:
        return AgentResponse(
            agent_id=self.agent_id,
            decisions=(
                Decision(
                    decision_id=f"{self.agent_id}-t{observation.tick}-0",
                    agent_id=self.agent_id,
                    decision_type="increment",
                    params={"by": 1},
                ),
            ),
        )


class _Society:
    def agent_ids(self) -> tuple[str, ...]:
        return ("counter", "watcher")

    def role_of(self, agent_id: str) -> str:
        return agent_id

    def build_view(self, world: _World, agent_id: str, tick: int) -> dict[str, Any]:
        return {"tick": tick, "count": world.count}

    def scheduled_events(self, world: _World, tick: int, rng: Any) -> list[WorldEvent]:
        return []

    def score(self, world: _World, tick: int) -> dict[str, float]:
        return {"count": float(world.count)}

    def is_over(self, world: _World, tick: int) -> bool:
        return world.count >= world.target

    def world_state(self, world: _World) -> dict[str, Any]:
        return {"count": world.count}


class _CounterDomain:
    id = "counter-test"
    version = "1"

    def scenarios(self) -> tuple[str, ...]:
        return ("short", "long")

    def controllers(self) -> tuple[str, ...]:
        return ("scripted",)

    def validate(self, *, scenario: str, controller: str, options: dict[str, Any]) -> None:
        if scenario not in self.scenarios():
            raise ValueError(f"unknown scenario {scenario!r}; valid: {list(self.scenarios())}")
        if controller not in self.controllers():
            raise ValueError(f"unknown controller {controller!r}")
        unknown = set(options) - {"label"}
        if unknown:
            raise ValueError(f"unknown options: {sorted(unknown)}")

    def build(
        self, *, scenario, controller, seed, provider=None, options=None, protocol=""
    ) -> DomainSetup:
        self.built_for_protocol = protocol
        world = _World(target=3 if scenario == "short" else 1000)
        registry = DecisionRegistry()
        registry.register(_Increment())
        roles = {
            "counter": RoleSpec(
                name="counter", model="none", system_prompt="", allowed_decisions=("increment",)
            ),
            "watcher": RoleSpec(
                name="watcher", model="none", system_prompt="", allowed_decisions=()
            ),
        }

        def prepare(run_dir: Path) -> dict[str, Any]:
            path = run_dir / "fixture.json"
            path.write_text(json.dumps({"target": world.target}), encoding="utf-8")
            return {"evidence": {"fixture_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}}

        def finalize(run_dir: Path) -> dict[str, Any]:
            lines = (run_dir / "ticks.ndjson").read_text(encoding="utf-8").splitlines()
            (run_dir / "receipts.ndjson").write_text(f"{len(lines)}\n", encoding="utf-8")
            return {"evidence": {"receipts_count": len(lines)}}

        class _Watcher(ScriptedAgent):
            def act_sync(self, observation: Observation) -> AgentResponse:
                return AgentResponse(agent_id=self.agent_id)

        return DomainSetup(
            world=world,
            society=_Society(),
            agents={
                "counter": _Counter("counter", "counter"),
                "watcher": _Watcher("watcher", "watcher"),
            },
            registry=registry,
            roles=roles,
            resolver=DefaultResolver(),
            manifest={"fixture_version": 7},
            prepare=prepare,
            finalize=finalize,
        )

    def metrics(self) -> tuple[MetricSpec, ...]:
        return (MetricSpec("count", "increments", "higher", "times incremented", primary=True),)

    def render_observation(self, observation: Observation) -> str:
        return f"count={observation.view['count']}"

    def presentation(self) -> dict[str, Any]:
        return {"title": "Counter", "primary_metric": "count"}


@pytest.fixture(autouse=True)
def _registered() -> None:
    register_domain(_CounterDomain())


def test_domain_is_told_which_protocol_the_run_uses(tmp_path: Path) -> None:
    run_domain(domain="counter-test", seed=5, ticks=2, out_dir=tmp_path, protocol="legacy")
    assert get_domain("counter-test").built_for_protocol == "society-protocol/1"


def test_registry_lists_and_resolves_domains() -> None:
    assert "counter-test" in domain_ids()
    assert get_domain("counter-test").id == "counter-test"
    with pytest.raises(ValueError, match="unknown domain"):
        get_domain("atlantis")


def test_metric_direction_is_validated() -> None:
    with pytest.raises(ValueError, match="direction"):
        MetricSpec("x", "u", "sideways")


def test_run_writes_a_self_describing_manifest(tmp_path: Path) -> None:
    result = run_domain(domain="counter-test", seed=5, ticks=10, out_dir=tmp_path,
                        options={"label": "a"})
    assert result.run_dir == tmp_path / default_run_id("counter-test", "short", "scripted", 5)
    manifest = json.loads((result.run_dir / "run.json").read_text())
    assert manifest == result.manifest
    assert manifest["manifest_version"] == MANIFEST_VERSION
    assert manifest["domain"] == {"id": "counter-test", "version": "1"}
    assert (manifest["scenario_id"], manifest["controller"]) == ("short", "scripted")
    assert manifest["options"] == {"label": "a"}
    assert manifest["protocol_version"] == "society-protocol/2"
    assert manifest["roster"] == {"counter": "counter", "watcher": "watcher"}
    assert manifest["metrics"] == [{
        "name": "count", "unit": "increments", "direction": "higher",
        "description": "times incremented", "primary": True,
    }]
    assert manifest["presentation"]["title"] == "Counter"
    assert manifest["fixture_version"] == 7
    assert manifest["final_scores"] == {"count": 3.0}
    # The society ended the run after 3 of 10 ticks; accounting says so.
    assert (manifest["ticks"], manifest["ticks_completed"], manifest["end_reason"]) == (
        10, 3, "terminated",
    )
    assert result.summary.ticks_run == 3
    assert result.problems == []


def test_prepare_evidence_is_frozen_before_tick_zero_and_finalize_is_merged(
    tmp_path: Path,
) -> None:
    result = run_domain(domain="counter-test", seed=5, ticks=10, out_dir=tmp_path)
    evidence = result.manifest["evidence"]
    fixture = result.run_dir / "fixture.json"
    assert evidence["fixture_sha256"] == hashlib.sha256(fixture.read_bytes()).hexdigest()
    assert evidence["receipts_count"] == 3  # both hooks contributed to one block
    files = result.manifest["files"]
    assert set(files) == {
        "fixture.json", "receipts.ndjson", "ticks.ndjson", "trace.ndjson", "world.ndjson",
    }
    for name, sha in files.items():
        assert sha == hashlib.sha256((result.run_dir / name).read_bytes()).hexdigest()


def test_existing_run_is_not_overwritten_unless_asked(tmp_path: Path) -> None:
    first = run_domain(domain="counter-test", seed=5, ticks=10, out_dir=tmp_path)
    before = (first.run_dir / "ticks.ndjson").read_bytes()
    with pytest.raises(FileExistsError, match="already holds a run"):
        run_domain(domain="counter-test", seed=5, ticks=2, out_dir=tmp_path)
    assert (first.run_dir / "ticks.ndjson").read_bytes() == before
    again = run_domain(domain="counter-test", seed=5, ticks=2, out_dir=tmp_path, overwrite=True)
    assert again.summary.ticks_run == 2 and again.manifest["end_reason"] == "cap"


def _files(run_dir: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(run_dir.iterdir()) if p.is_file()}


def test_an_overwritten_run_keeps_no_file_of_the_run_it_replaced(tmp_path: Path) -> None:
    """Observations of the replaced run must not be hashed into, or served for, the new one."""
    from aftershock.kernel.recorder import load_observations
    from aftershock.web import _read_views

    first = run_domain(domain="counter-test", seed=5, ticks=6, out_dir=tmp_path / "a",
                       run_id="cell", record_observations=True)
    run_dir = first.run_dir
    assert "observations.ndjson" in first.manifest["files"]
    assert _read_views(run_dir, None)["available"] is True
    # What a stopped run, or an analysis of the earlier run, leaves beside it.
    (run_dir / "aborted.json").write_text('{"reason": "stopped"}', encoding="utf-8")
    (run_dir / "summary.json").write_text('{"of": "the earlier run"}', encoding="utf-8")

    again = run_domain(domain="counter-test", seed=5, ticks=6, out_dir=tmp_path / "a",
                       run_id="cell", overwrite=True)
    assert not (run_dir / "observations.ndjson").exists()
    assert set(again.manifest["files"]) == {
        "fixture.json", "receipts.ndjson", "ticks.ndjson", "trace.ndjson", "world.ndjson",
    }
    assert load_observations(run_dir) is None
    assert _read_views(run_dir, None)["available"] is False
    assert again.problems == []
    # The directory is, byte for byte, what the same run leaves in an empty one.
    fresh = run_domain(domain="counter-test", seed=5, ticks=6, out_dir=tmp_path / "b",
                       run_id="cell")
    assert _files(run_dir) == _files(fresh.run_dir)


def test_an_overwrite_that_is_refused_leaves_the_earlier_run_alone(tmp_path: Path) -> None:
    first = run_domain(domain="counter-test", seed=5, ticks=6, out_dir=tmp_path,
                       run_id="cell", record_observations=True)
    before = _files(first.run_dir)
    with pytest.raises(ValueError, match="unknown options"):
        run_domain(domain="counter-test", seed=5, ticks=6, out_dir=tmp_path, run_id="cell",
                   overwrite=True, options={"x": 1})
    with pytest.raises(ControllerMismatch):
        run_domain(domain="counter-test", seed=5, ticks=6, out_dir=tmp_path, run_id="cell",
                   overwrite=True, manifest_extra={
                       "intended_controllers": {"counter": {"kind": "llm", "model": "m"}}})
    assert _files(first.run_dir) == before


def test_leftover_files_without_a_manifest_are_not_adopted_by_a_new_run(tmp_path: Path) -> None:
    """A directory holding files but no run.json: not a run, and not an empty place either."""
    run_dir = tmp_path / "cell"
    run_dir.mkdir()
    (run_dir / "observations.ndjson").write_text('{"tick": 0, "agent_id": "x"}\n',
                                                 encoding="utf-8")
    with pytest.raises(FileExistsError, match="observations.ndjson"):
        run_domain(domain="counter-test", seed=5, ticks=3, out_dir=tmp_path, run_id="cell")
    assert [p.name for p in run_dir.iterdir()] == ["observations.ndjson"]
    result = run_domain(domain="counter-test", seed=5, ticks=3, out_dir=tmp_path,
                        run_id="cell", overwrite=True)
    assert "observations.ndjson" not in result.manifest["files"]
    assert not (run_dir / "observations.ndjson").exists()


def test_an_overwrite_removes_only_the_files_of_the_run_directory(tmp_path: Path) -> None:
    """Sibling runs and anything kept in a subdirectory are not the replaced run's files."""
    run_domain(domain="counter-test", seed=5, ticks=3, out_dir=tmp_path, run_id="cell")
    other = run_domain(domain="counter-test", seed=6, ticks=3, out_dir=tmp_path, run_id="other")
    kept = tmp_path / "cell" / "notes"
    kept.mkdir()
    (kept / "note.txt").write_text("kept", encoding="utf-8")
    before = _files(other.run_dir)
    run_domain(domain="counter-test", seed=5, ticks=3, out_dir=tmp_path, run_id="cell",
               overwrite=True)
    assert _files(other.run_dir) == before
    assert (kept / "note.txt").read_text(encoding="utf-8") == "kept"


@pytest.mark.parametrize("run_id", ["..", ".", "a/b", "../elsewhere", "a\\b"])
def test_a_run_id_that_is_not_one_directory_name_is_refused(tmp_path: Path, run_id: str) -> None:
    """An overwrite removes the files of the run directory, so the run id must name a
    directory inside the output directory and nothing else."""
    out = tmp_path / "runs"
    out.mkdir()
    (tmp_path / "elsewhere").mkdir()
    kept = [tmp_path / "keep.txt", out / "keep.txt", tmp_path / "elsewhere" / "keep.txt"]
    for path in kept:
        path.write_text("not a run file", encoding="utf-8")
    for overwrite in (True, False):
        with pytest.raises(ValueError, match="run id"):
            run_domain(domain="counter-test", seed=5, ticks=2, out_dir=out,
                       run_id=run_id, overwrite=overwrite)
    assert [path.read_text(encoding="utf-8") for path in kept] == ["not a run file"] * 3
    assert sorted(p.name for p in tmp_path.iterdir()) == ["elsewhere", "keep.txt", "runs"]
    assert sorted(p.name for p in out.iterdir()) == ["keep.txt"]


def test_an_absolute_run_id_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep.txt").write_text("not a run file", encoding="utf-8")
    with pytest.raises(ValueError, match="run id"):
        run_domain(domain="counter-test", seed=5, ticks=2, out_dir=tmp_path / "runs",
                   run_id=str(target), overwrite=True)
    assert sorted(p.name for p in target.iterdir()) == ["keep.txt"]


@pytest.mark.parametrize("overwrite", [True, False])
def test_a_run_directory_that_is_a_link_is_refused(tmp_path: Path, overwrite: bool) -> None:
    """The name is one directory name, but what it names is a link to somewhere else."""
    out = tmp_path / "runs"
    out.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "keep.txt").write_text("not a run file", encoding="utf-8")
    (elsewhere / "run.json").write_text("{}", encoding="utf-8")
    (out / "cell").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(ValueError, match="link"):
        run_domain(domain="counter-test", seed=5, ticks=2, out_dir=out, run_id="cell",
                   overwrite=overwrite)
    assert _files(elsewhere) == {"keep.txt": b"not a run file", "run.json": b"{}"}
    assert (out / "cell").is_symlink()


def test_a_run_directory_swapped_for_a_link_while_the_run_is_built_is_not_cleared(
    tmp_path: Path,
) -> None:
    """The directory is a plain one when the request is checked and a link by the time
    it would be cleared: building the seats is the caller's code, and runs in between."""
    out = tmp_path / "runs"
    first = run_domain(domain="counter-test", seed=5, ticks=3, out_dir=out, run_id="cell")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "keep.txt").write_text("not a run file", encoding="utf-8")

    def swap(setup: DomainSetup) -> dict[str, Any]:
        first.run_dir.rename(tmp_path / "moved")
        (out / "cell").symlink_to(elsewhere, target_is_directory=True)
        return dict(setup.agents)

    with pytest.raises(ValueError, match="link"):
        run_domain(domain="counter-test", seed=5, ticks=3, out_dir=out, run_id="cell",
                   overwrite=True, agent_factory=swap)
    assert _files(elsewhere) == {"keep.txt": b"not a run file"}


def test_a_manifest_that_cannot_be_written_is_refused_before_the_overwrite(
    tmp_path: Path,
) -> None:
    """An overwrite that cannot produce a manifest must not have cleared the earlier run."""
    first = run_domain(domain="counter-test", seed=5, ticks=6, out_dir=tmp_path,
                       run_id="cell", record_observations=True)
    (first.run_dir / "notes.txt").write_text("kept beside the run", encoding="utf-8")
    before = _files(first.run_dir)
    with pytest.raises(ValueError, match="manifest"):
        run_domain(domain="counter-test", seed=5, ticks=6, out_dir=tmp_path, run_id="cell",
                   overwrite=True, manifest_extra={"bad": {1, 2}})
    assert _files(first.run_dir) == before


def test_invalid_requests_fail_before_anything_is_written(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown scenario"):
        run_domain(domain="counter-test", scenario="nope", seed=1, ticks=3, out_dir=tmp_path)
    with pytest.raises(ValueError, match="unknown options"):
        run_domain(domain="counter-test", seed=1, ticks=3, out_dir=tmp_path, options={"x": 1})
    with pytest.raises(ValueError, match="JSON-serialisable"):
        run_domain(domain="counter-test", seed=1, ticks=3, out_dir=tmp_path,
                   options={"label": object()})
    with pytest.raises(ValueError, match="unknown protocol"):
        run_domain(domain="counter-test", seed=1, ticks=3, out_dir=tmp_path, protocol="v9")
    assert list(tmp_path.iterdir()) == []


def test_a_declared_model_seat_that_was_built_scripted_is_refused_before_the_run(
    tmp_path: Path,
) -> None:
    """Declared intent is compared with the seats the run was built with, before tick 0."""
    intent = {"counter": {"kind": "llm", "model": "some-model"},
              "watcher": {"kind": "scripted", "model": None}}
    with pytest.raises(ControllerMismatch, match="counter") as refused:
        run_domain(domain="counter-test", seed=1, ticks=3, out_dir=tmp_path,
                   manifest_extra={"intended_controllers": intent})
    assert "watcher" not in str(refused.value)
    assert isinstance(refused.value, ValueError)
    assert list(tmp_path.iterdir()) == []


def test_a_declared_intent_that_matches_the_built_seats_runs(tmp_path: Path) -> None:
    intent = {"counter": {"kind": "scripted", "model": None},
              "watcher": {"kind": "scripted", "model": None}}
    run = run_domain(domain="counter-test", seed=1, ticks=3, out_dir=tmp_path,
                     manifest_extra={"intended_controllers": intent})
    assert run.manifest["intended_controllers"] == intent
    assert assess_run(run.run_dir)["verdict"] == "valid"


def test_runs_are_byte_reproducible(tmp_path: Path) -> None:
    a = run_domain(domain="counter-test", scenario="long", seed=9, ticks=6, out_dir=tmp_path / "a")
    b = run_domain(domain="counter-test", scenario="long", seed=9, ticks=6, out_dir=tmp_path / "b")
    assert a.manifest == b.manifest
    for name in a.manifest["files"]:
        assert (a.run_dir / name).read_bytes() == (b.run_dir / name).read_bytes()
    assert (a.run_dir / "run.json").read_bytes() == (b.run_dir / "run.json").read_bytes()


def test_world_advances_once_per_tick_in_a_non_town_domain(tmp_path: Path) -> None:
    result = run_domain(domain="counter-test", seed=5, ticks=10, out_dir=tmp_path)
    lines = (result.run_dir / "world.ndjson").read_text().splitlines()
    assert [json.loads(line)["state"]["count"] for line in lines] == [1, 2, 3]


def test_runner_and_domain_boundary_do_not_import_town() -> None:
    """The shared path must stay free of the disaster domain (checked in a clean process)."""
    code = (
        "import sys, aftershock.runner, aftershock.domains, aftershock.ownership, "
        "aftershock.interventions; "
        "bad = sorted(m for m in sys.modules if m.startswith('aftershock.town')); "
        "print(','.join(bad))"
    )
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == ""


def test_run_domain_writes_fingerprint_and_effective_config(tmp_path: Path) -> None:
    from aftershock.fingerprint import fingerprint

    run = run_domain(seed=3, ticks=4, out_dir=tmp_path, domain="counter-test")
    manifest = json.loads((run.run_dir / "run.json").read_text(encoding="utf-8"))
    config = manifest["effective_config"]
    assert manifest["config_fingerprint"] == fingerprint(config)
    assert config["domain"]["id"] == "counter-test"
    assert config["seed"] == 3 and config["budget"]["ticks"] == 4
    assert config["replicate"] == 0
    assert config["protocol"] == manifest["protocol_version"]
    assert set(config["controllers"]) == set(manifest["roster"])
    assert len(config["code"]["sha256"]) == 64

    other = run_domain(seed=3, ticks=4, out_dir=tmp_path, domain="counter-test",
                       run_id="rep1", replicate=1)
    assert other.manifest["config_fingerprint"] != manifest["config_fingerprint"]
