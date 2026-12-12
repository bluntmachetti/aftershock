"""Town through the domain boundary is the same simulation as the historical path."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from aftershock.cli import main
from aftershock.domains import get_domain
from aftershock.kernel.engine import Engine
from aftershock.kernel.recorder import Recorder
from aftershock.kernel.routing import policy_for
from aftershock.runner import run_domain
from aftershock.town.arms import build_arm

REPO = Path(__file__).resolve().parents[1]


def _historical(tmp_path: Path, seed: int, ticks: int, protocol: str) -> Path:
    policy = policy_for(protocol)
    setup = build_arm("scripted", seed, None, protocol=policy.version)
    recorder = Recorder(tmp_path, "historical", {"seed": seed})
    engine = Engine(
        world=setup.world, society=setup.society, agents=setup.agents,
        registry=setup.registry, roles=setup.roles, resolver=setup.resolver,
        recorder=recorder, seed=seed, max_ticks=ticks, protocol=policy,
    )
    asyncio.run(engine.run())
    return tmp_path / "historical"


@pytest.mark.parametrize("seed", [11, 42, 73])
def test_domain_run_matches_the_historical_scripted_run(tmp_path: Path, seed: int) -> None:
    old = _historical(tmp_path, seed, 60, "current")
    new = run_domain(domain="town", controller="scripted", seed=seed, ticks=60, out_dir=tmp_path)
    assert new.problems == []
    for name in ("ticks.ndjson", "world.ndjson", "trace.ndjson"):
        assert (new.run_dir / name).read_bytes() == (old / name).read_bytes(), name


def test_domain_run_under_legacy_protocol_matches_the_published_demo_run(tmp_path: Path) -> None:
    new = run_domain(domain="town", controller="scripted", seed=42, ticks=10,
                     out_dir=tmp_path, protocol="legacy")
    published = REPO / "demo_runs" / "seed42-scripted"
    assert (new.run_dir / "ticks.ndjson").read_bytes() == (
        published / "ticks.ndjson"
    ).read_bytes()


def test_manifest_describes_town_without_the_reader_assuming_it(tmp_path: Path) -> None:
    manifest = run_domain(domain="town", seed=42, ticks=5, out_dir=tmp_path).manifest
    assert manifest["domain"] == {"id": "town", "version": "1"}
    assert (manifest["scenario_id"], manifest["controller"], manifest["arm"]) == (
        "synthetic", "scripted", "scripted",
    )
    primary = [m for m in manifest["metrics"] if m["primary"]]
    assert [(m["name"], m["unit"], m["direction"]) for m in primary] == [
        ("lives_saved", "simulated lives", "higher")
    ]
    assert set(manifest["final_scores"]) == {m["name"] for m in manifest["metrics"]}
    assert set(manifest["roster"]) == {
        "commander", "comms", "fire", "infrastructure", "medical", "rescue",
    }
    assert len(manifest["config_fingerprint"]) == 64


def test_pools_option_changes_the_world_and_the_fingerprint(tmp_path: Path) -> None:
    default = run_domain(domain="town", seed=42, ticks=24, out_dir=tmp_path / "a")
    scarce = run_domain(domain="town", seed=42, ticks=24, out_dir=tmp_path / "b",
                        options={"pools": "scarce"})
    assert default.manifest["final_scores"]["lives_saved"] == 83.0
    assert scarce.manifest["final_scores"]["lives_saved"] == 75.0
    assert default.manifest["config_fingerprint"] != scarce.manifest["config_fingerprint"]


def test_invalid_town_requests_are_refused_with_the_valid_choices() -> None:
    town = get_domain("town")
    with pytest.raises(ValueError, match="unknown controller 'hive'"):
        town.validate(scenario="synthetic", controller="hive", options={})
    with pytest.raises(ValueError, match="unknown scenario"):
        town.validate(scenario="../../etc", controller="scripted", options={})
    with pytest.raises(ValueError, match="unknown options"):
        town.validate(scenario="synthetic", controller="scripted", options={"cheat": 1})
    with pytest.raises(ValueError, match="unknown pools preset"):
        town.validate(scenario="synthetic", controller="scripted", options={"pools": "vast"})
    with pytest.raises(ValueError, match="positive integer"):
        town.validate(scenario="synthetic", controller="scripted",
                      options={"pools": {"ambulance": 0}})


def test_model_backed_controller_without_a_provider_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="requires a Provider"):
        run_domain(domain="town", controller="society", seed=1, ticks=2, out_dir=tmp_path)


def _cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["aftershock", *argv])
    try:
        main()
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


def test_domains_command_lists_town(monkeypatch, capsys) -> None:
    assert _cli(monkeypatch, "domains", "--json") == 0
    listed = {d["id"]: d for d in json.loads(capsys.readouterr().out)}
    assert listed["town"]["available"] is True
    assert "scripted" in listed["town"]["controllers"]
    assert listed["town"]["scenarios"][0] == "synthetic"


def test_sim_command_runs_refuses_overwrite_and_reports_errors(
    monkeypatch, capsys, tmp_path: Path
) -> None:
    args = ("sim", "--domain", "town", "--seed", "42", "--ticks", "6", "--out", str(tmp_path),
            "--option", "pools=scarce", "--json")
    assert _cli(monkeypatch, *args) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["ticks_completed"] == 6 and summary["end_reason"] == "cap"
    assert summary["problems"] == []
    assert (Path(summary["run_dir"]) / "run.json").is_file()

    assert _cli(monkeypatch, *args) == 1
    assert "already holds a run" in capsys.readouterr().err
    assert _cli(monkeypatch, *args, "--overwrite") == 0
    capsys.readouterr()

    assert _cli(monkeypatch, "sim", "--domain", "atlantis", "--seed", "1", "--ticks", "1",
                "--out", str(tmp_path)) == 1
    assert "unknown domain" in capsys.readouterr().err
