"""Inspect, re-simulate recorded decisions, resample — three different things."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

from aftershock.cli import main
from aftershock.kernel.versions import PROTOCOL_LEGACY
from aftershock.llm.provider import MockProvider
from aftershock.replay import (
    ReplayError,
    compare_runs,
    inspect_run,
    load_run,
    resample,
    resimulate,
    run_spec,
)
from aftershock.runner import run_domain

REPO = Path(__file__).resolve().parents[1]
PUBLISHED = REPO / "demo_runs"


def _snapshot(run_dir: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(run_dir.iterdir()) if p.is_file()}


# --- historical runs ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["seed42-scripted", "seed11-swarm", "seed11-society", "seed91-society"]
)
def test_published_runs_resimulate_from_their_recorded_decisions(
    tmp_path: Path, name: str
) -> None:
    """Runs recorded before this work replay tick for tick, with no model."""
    source = PUBLISHED / name
    before = _snapshot(source)
    result = resimulate(source, tmp_path)
    assert result.reproduced, result.comparison.to_dict()
    assert result.model_calls == 0
    assert result.comparison.ticks_replay == result.comparison.ticks_source > 0
    assert result.comparison.files_identical["ticks.ndjson"] is True
    assert result.run.problems == []
    assert _snapshot(source) == before  # the published run is untouched


def test_legacy_manifest_setup_is_inferred_and_says_so() -> None:
    spec = run_spec({"seed": 11, "arm": "society", "ticks": 60}, recorded_ticks=26)
    assert (spec.domain, spec.scenario, spec.controller) == ("town", "synthetic", "society")
    assert spec.protocol == PROTOCOL_LEGACY
    assert set(spec.inferred) == {"domain", "scenario", "options", "protocol"}
    scenario = load_run(PUBLISHED / "seed91-society").spec
    assert scenario.scenario == "nyc-ida-2021" and "scenario" not in scenario.inferred


def test_run_spec_refuses_a_manifest_that_cannot_rebuild_a_world() -> None:
    with pytest.raises(ReplayError, match="no seed"):
        run_spec({"arm": "scripted"}, 3)
    with pytest.raises(ReplayError, match="neither a controller nor an arm"):
        run_spec({"seed": 1}, 3)


# --- resimulate ---------------------------------------------------------------------------


def _scripted(tmp_path: Path, **kw) -> Path:
    return run_domain(domain="town", seed=42, ticks=30, out_dir=tmp_path / "src", **kw).run_dir


def test_resimulate_reproduces_every_file_of_a_current_run(tmp_path: Path) -> None:
    source = _scripted(tmp_path)
    result = resimulate(source, tmp_path / "replay")
    assert result.reproduced
    assert result.comparison.files_identical == {
        "ticks.ndjson": True, "world.ndjson": True, "trace.ndjson": True,
    }
    manifest = result.run.manifest
    assert manifest["replay"]["mode"] == "resimulate"
    assert manifest["replay"]["source_run_id"] == "town-synthetic-scripted-seed42"
    assert set(manifest["replay"]["source_files"]) == {
        "ticks.ndjson", "world.ndjson", "trace.ndjson",
    }
    # the replay is a different configuration: its controllers are recordings
    source_manifest = json.loads((source / "run.json").read_text())
    assert manifest["config_fingerprint"] != source_manifest["config_fingerprint"]
    assert all(
        c["class"].endswith("ReplayAgent")
        for c in manifest["effective_config"]["controllers"].values()
    )


def test_resimulate_uses_recorded_options(tmp_path: Path) -> None:
    source = _scripted(tmp_path, options={"pools": "scarce"})
    assert resimulate(source, tmp_path / "replay").reproduced


def test_resimulate_detects_a_changed_decision(tmp_path: Path) -> None:
    source = _scripted(tmp_path)
    lines = (source / "ticks.ndjson").read_text().splitlines()
    for index, line in enumerate(lines):
        row = json.loads(line)
        victims = [r for r in row["responses"] if r["decisions"]]
        if victims and row["accepted"]:
            victims[0]["decisions"] = []
            lines[index] = json.dumps(row, sort_keys=True, separators=(",", ":"))
            tampered_tick = index
            break
    (source / "ticks.ndjson").write_text("\n".join(lines) + "\n")
    result = resimulate(source, tmp_path / "replay")
    assert not result.reproduced
    assert result.comparison.first_record_divergence["tick"] == tampered_tick


def test_resimulate_detects_a_changed_world_digest(tmp_path: Path) -> None:
    source = _scripted(tmp_path)
    lines = (source / "ticks.ndjson").read_text().splitlines()
    row = json.loads(lines[7])
    row["world_digest"] = "0" * 64
    lines[7] = json.dumps(row, sort_keys=True, separators=(",", ":"))
    (source / "ticks.ndjson").write_text("\n".join(lines) + "\n")
    comparison = resimulate(source, tmp_path / "replay").comparison
    assert comparison.world_match is False and comparison.first_world_divergence == 7
    assert comparison.first_record_divergence == {"tick": 7, "fields": ["world_digest"]}


def test_resimulate_with_the_wrong_world_diverges_and_names_the_tick(tmp_path: Path) -> None:
    source = _scripted(tmp_path, options={"pools": "scarce"})
    result = resimulate(source, tmp_path / "replay", overrides={"options": {}})
    assert not result.reproduced
    assert result.comparison.first_world_divergence is not None


def test_resimulate_of_a_model_backed_run_calls_no_model(tmp_path: Path) -> None:
    """Record a society run against a mock provider (including output the adapter
    refuses), then replay it with a provider that raises if it is ever called."""
    def script(_model: str, system: str, user: str) -> str:
        if "TICK 0 " not in user and "tick 0" not in user.lower():
            return json.dumps({"decisions": [], "proposals": [], "responses": []})
        return json.dumps({
            "decisions": [],
            "proposals": [
                {"kind": "bogus_kind", "body": {}},
                {"kind": "info_share", "recipient": "nobody-here", "body": {"note": "hi"}},
                {"kind": "escalation", "recipient": "commander", "body": {"note": "help"}},
            ],
            "responses": [{"proposal_id": "ghost-p9", "accept": True}],
        })

    provider = MockProvider(script)
    source = run_domain(domain="town", controller="society", seed=11, ticks=6,
                        out_dir=tmp_path / "src", provider=provider).run_dir
    assert provider.calls, "the source run must have used its provider"
    trace = [json.loads(line) for line in (source / "trace.ndjson").read_text().splitlines()]
    result = resimulate(source, tmp_path / "replay")
    assert result.model_calls == 0
    assert result.reproduced, result.comparison.to_dict()
    # the source really contained refused output, including items the adapter skipped
    kinds = {(e["type"], e.get("stage")) for e in trace if e["type"].endswith("rejected")}
    assert ("decision.rejected", "adapter") in kinds, kinds
    assert len(kinds) > 1, kinds
    # ...and with the refused items restored, the whole record reproduces
    assert result.comparison.files_identical == {
        "ticks.ndjson": True, "world.ndjson": True, "trace.ndjson": True,
    }


def test_a_replay_is_never_written_into_its_source(tmp_path: Path) -> None:
    source = _scripted(tmp_path)
    for target in (source, source / "nested"):
        with pytest.raises(ReplayError, match="onto or inside its source"):
            resimulate(source, target)
        with pytest.raises(ReplayError, match="onto or inside its source"):
            resample(source, target)


def test_a_replay_cannot_reach_its_source_through_the_run_id(tmp_path: Path) -> None:
    """The guard is on the final directory (out / run id), not on the parent: naming the
    source's parent and its own name must not let a replay replace the run it replays."""
    source = _scripted(tmp_path)
    before = _snapshot(source)
    for replay in (resimulate, resample):
        with pytest.raises(ReplayError, match="onto or inside its source"):
            replay(source, source.parent, run_id=source.name, overwrite=True)
        with pytest.raises(ReplayError, match="onto or inside its source"):
            replay(source, source.parent, run_id=f"{source.name}/nested", overwrite=True)
    link = tmp_path / "alias"
    link.symlink_to(source.parent, target_is_directory=True)
    with pytest.raises(ReplayError, match="onto or inside its source"):
        resimulate(source, link, run_id=source.name, overwrite=True)
    with pytest.raises(ReplayError, match="contains its source"):
        resimulate(source, tmp_path, run_id="src", overwrite=True)
    assert _snapshot(source) == before
    assert "replay" not in json.loads((source / "run.json").read_text())


def _repair_manifest_hash(run_dir: Path, name: str) -> None:
    import hashlib

    manifest = json.loads((run_dir / "run.json").read_text())
    manifest["files"][name] = hashlib.sha256((run_dir / name).read_bytes()).hexdigest()
    (run_dir / "run.json").write_text(json.dumps(manifest, sort_keys=True))


def test_a_source_changed_after_it_was_written_is_not_reproduced(tmp_path: Path) -> None:
    """Replaying decisions is not the same as reproducing evidence: a world file that no
    longer matches its manifest fails the verdict even though every tick record agrees."""
    source = _scripted(tmp_path)
    (source / "world.ndjson").write_text("{}\n")
    result = resimulate(source, tmp_path / "replay")
    assert result.decisions_reproduced
    assert not result.reproduced
    comparison = result.comparison
    assert comparison.source_problems == [
        "world.ndjson does not match the hash in the source manifest"]
    assert comparison.files_identical["world.ndjson"] is False
    assert comparison.files_identical["ticks.ndjson"] is True


def test_a_changed_evidence_file_fails_even_when_its_hash_was_repaired(tmp_path: Path) -> None:
    source = _scripted(tmp_path)
    lines = (source / "world.ndjson").read_text().splitlines()
    lines[3] = lines[2]
    (source / "world.ndjson").write_text("\n".join(lines) + "\n")
    _repair_manifest_hash(source, "world.ndjson")
    result = resimulate(source, tmp_path / "replay")
    assert result.comparison.source_problems == []
    assert result.decisions_reproduced and not result.reproduced
    assert result.comparison.files_identical["world.ndjson"] is False


def test_a_trace_edit_that_leaves_the_decisions_alone_is_still_caught(tmp_path: Path) -> None:
    source = _scripted(tmp_path)
    lines = (source / "trace.ndjson").read_text().splitlines()
    event = json.loads(lines[5])
    event["note"] = "added afterwards"
    lines[5] = json.dumps(event, sort_keys=True, separators=(",", ":"))
    (source / "trace.ndjson").write_text("\n".join(lines) + "\n")
    _repair_manifest_hash(source, "trace.ndjson")
    result = resimulate(source, tmp_path / "replay")
    assert result.decisions_reproduced and not result.reproduced
    assert result.comparison.files_identical["trace.ndjson"] is False


def test_a_missing_world_file_or_a_changed_summary_is_not_reproduced(tmp_path: Path) -> None:
    source = _scripted(tmp_path)
    manifest = json.loads((source / "run.json").read_text())
    manifest["final_scores"]["lives_saved"] += 1
    (source / "run.json").write_text(json.dumps(manifest, sort_keys=True))
    result = resimulate(source, tmp_path / "a")
    assert result.decisions_reproduced and not result.reproduced
    assert result.comparison.summary_differences == ["final_scores"]

    other = _scripted(tmp_path / "second")
    (other / "world.ndjson").unlink()
    result = resimulate(other, tmp_path / "b")
    assert not result.reproduced
    assert "world.ndjson (source)" in result.comparison.missing_files


def test_domain_evidence_files_are_part_of_the_verdict(tmp_path: Path) -> None:
    source = run_domain(domain="enterprise", scenario="integrity-shared", seed=11, ticks=40,
                        out_dir=tmp_path / "src").run_dir
    clean = resimulate(source, tmp_path / "clean")
    assert clean.reproduced
    assert clean.comparison.files_identical == {
        "fixture.json": True, "receipts.ndjson": True, "ticks.ndjson": True,
        "trace.ndjson": True, "world.ndjson": True,
    }
    lines = (source / "receipts.ndjson").read_text().splitlines()
    (source / "receipts.ndjson").write_text("\n".join(lines[:-1]) + "\n")
    _repair_manifest_hash(source, "receipts.ndjson")
    result = resimulate(source, tmp_path / "changed")
    assert result.decisions_reproduced and not result.reproduced
    assert result.comparison.files_identical["receipts.ndjson"] is False


def test_a_run_without_declared_hashes_says_its_integrity_cannot_be_checked(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    result = resimulate(PUBLISHED / "seed42-scripted", tmp_path / "a")
    assert result.reproduced
    assert result.comparison.source_hashes_declared is False
    assert _cli(monkeypatch, "resimulate", str(PUBLISHED / "seed42-scripted"),
                "--out", str(tmp_path / "b")) == 0
    out = capsys.readouterr().out
    assert "lists no file hashes" in out
    assert "byte-identical: ticks.ndjson, world.ndjson" in out


def test_cli_reports_evidence_that_does_not_match(monkeypatch, capsys, tmp_path: Path) -> None:
    source = _scripted(tmp_path)
    (source / "world.ndjson").write_text("{}\n")
    assert _cli(monkeypatch, "resimulate", str(source), "--out", str(tmp_path / "r")) == 1
    out = capsys.readouterr().out
    assert "CHANGED SINCE IT WAS WRITTEN: world.ndjson" in out
    assert "DIFFERENT: world.ndjson" in out
    assert "NOT reproduced (the decisions replay to the same tick records" in out
    # the same source, addressed through its own parent and name, is refused outright
    assert _cli(monkeypatch, "resimulate", str(source), "--out", str(source.parent),
                "--run-id", source.name, "--overwrite") == 2
    assert "onto or inside its source" in capsys.readouterr().err


def test_replay_refuses_to_overwrite_an_earlier_replay(tmp_path: Path) -> None:
    source = _scripted(tmp_path)
    resimulate(source, tmp_path / "replay")
    with pytest.raises(FileExistsError):
        resimulate(source, tmp_path / "replay")
    assert resimulate(source, tmp_path / "replay", overwrite=True).reproduced


# --- resample -----------------------------------------------------------------------------


def test_resample_of_deterministic_controllers_reproduces_the_run(tmp_path: Path) -> None:
    source = _scripted(tmp_path)
    result = resample(source, tmp_path / "again")
    assert result.reproduced and result.mode == "resample"
    manifest = result.run.manifest
    assert manifest["replay"]["mode"] == "resample" and manifest["replicate"] == 1
    assert manifest["run_id"].endswith("-r1")


def test_resample_of_model_backed_controllers_needs_a_provider(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="requires a Provider"):
        resample(PUBLISHED / "seed11-society", tmp_path)


def test_resample_with_a_provider_is_a_new_sample_not_a_failure(tmp_path: Path) -> None:
    quiet = MockProvider(['{"decisions": []}'])
    result = resample(PUBLISHED / "seed11-society", tmp_path, provider=quiet)
    assert quiet.calls
    assert not result.reproduced  # different decisions: reported, not raised
    assert result.comparison.first_record_divergence is not None
    assert result.to_dict()["source_final_scores"]["lives_saved"] != (
        result.to_dict()["replay_final_scores"]["lives_saved"]
    )


# --- resample of a run whose seats were put in place by its caller -------------------------

FLASH = "qwen3.5-flash"
SILENT_PLATFORM = {"ownership_policy": "peer", "silence": [{"agent": "platform", "from_tick": 3}]}


def _stand_in():
    """An offline stand-in for a model: answers as the reference seats would."""
    from aftershock.enterprise_llm.probe import reference_probe_provider

    return reference_probe_provider("peer")


def _model_seat_run(tmp_path: Path, *roles: str, ticks: int = 8) -> Path:
    """An order-release run recorded with ``roles`` replaced by model-backed seats, the
    way a live-pilot cell is built: controller ``reference`` plus a seat factory."""
    from aftershock.enterprise_llm import intended_controllers, seat_factory

    models = {role: FLASH for role in roles}
    provider = _stand_in()
    return run_domain(
        domain="enterprise", scenario="integrity-shared", controller="reference", seed=11,
        ticks=ticks, options=SILENT_PLATFORM, out_dir=tmp_path / "src", run_id="cell",
        provider=provider, agent_factory=seat_factory(roles, models, provider),
        manifest_extra={"intended_controllers": intended_controllers(models)},
    ).run_dir


def _seats(manifest: dict) -> dict[str, tuple]:
    return {seat: (c.get("controller_kind") or c["kind"], c.get("model"))
            for seat, c in manifest["effective_config"]["controllers"].items()}


def test_resample_does_not_run_scripted_seats_in_place_of_recorded_model_seats(
    tmp_path: Path,
) -> None:
    """The manifest's controller alone rebuilds scripted seats: that is another run."""
    source = _model_seat_run(tmp_path, "application", "incident_command")
    before = _snapshot(source)
    with pytest.raises(ReplayError) as refused:
        resample(source, tmp_path / "again")
    message = str(refused.value)
    assert "application" in message and "incident_command" in message
    assert "recorded llm on qwen3.5-flash, rebuilt scripted" in message
    assert "security" not in message  # a seat that was rebuilt as recorded is not named
    assert not (tmp_path / "again").exists()  # refused before anything was written
    assert _snapshot(source) == before


def test_resample_cli_refuses_a_run_with_model_seats_and_says_why(
    monkeypatch, capsys, tmp_path: Path,
) -> None:
    source = _model_seat_run(tmp_path, "application")
    assert _cli(monkeypatch, "resample", str(source), "--out", str(tmp_path / "again")) == 2
    err = capsys.readouterr().err
    assert "application: recorded llm on qwen3.5-flash, rebuilt scripted" in err
    assert not (tmp_path / "again").exists()


def test_resample_rebuilds_the_recorded_seats_when_given_the_means(tmp_path: Path) -> None:
    from aftershock.enterprise_llm import recorded_seat_factory

    source = _model_seat_run(tmp_path, "application", "platform")
    manifest = json.loads((source / "run.json").read_text(encoding="utf-8"))
    provider = _stand_in()
    result = resample(source, tmp_path / "again", provider=provider,
                      rebuild_seats=recorded_seat_factory(manifest))
    rebuilt = result.run.manifest
    assert _seats(rebuilt) == _seats(manifest)
    assert _seats(rebuilt)["application"] == ("llm", FLASH)
    for seat in ("application", "platform"):
        assert (rebuilt["effective_config"]["controllers"][seat]["prompt_sha256"]
                == manifest["effective_config"]["controllers"][seat]["prompt_sha256"])
    # The stand-in is deterministic, so the same seats decide the same way.
    assert result.decisions_reproduced, result.comparison.to_dict()
    assert provider.calls and result.notes == []


@pytest.mark.parametrize("change, named, detail", [
    ("model", "application", "model"),
    ("fewer", "platform", "rebuilt scripted"),
    ("unsilenced", "platform", "wrappers"),
])
def test_a_rebuild_that_is_not_the_recorded_seats_is_refused(
    tmp_path: Path, change: str, named: str, detail: str,
) -> None:
    from aftershock.enterprise_llm import seat_factory

    source = _model_seat_run(tmp_path, "application", "platform")
    provider = _stand_in()

    def rebuild(setup, counted):
        roles = ("application",) if change == "fewer" else ("application", "platform")
        models = {role: ("qwen3.5-plus" if change == "model" else FLASH) for role in roles}
        agents = seat_factory(roles, models, counted)(setup)
        if change == "unsilenced":
            agents["platform"] = agents["platform"]._base  # the seat without its silence
        return agents

    with pytest.raises(ReplayError) as refused:
        resample(source, tmp_path / "again", provider=provider, rebuild_seats=rebuild)
    message = str(refused.value)
    assert named in message and detail in message
    assert provider.calls == [] and not (tmp_path / "again").exists()


def test_resample_of_scripted_seats_under_a_scheduled_silence_still_reproduces(
    tmp_path: Path,
) -> None:
    source = run_domain(domain="enterprise", scenario="integrity-shared",
                        controller="reference", seed=11, ticks=8, options=SILENT_PLATFORM,
                        out_dir=tmp_path / "src", run_id="cell").run_dir
    result = resample(source, tmp_path / "again")
    assert result.reproduced and result.notes == []


def test_resample_of_a_run_that_records_no_seats_says_they_were_not_checked(
    tmp_path: Path,
) -> None:
    result = resample(PUBLISHED / "seed42-scripted", tmp_path)
    assert result.reproduced
    assert any("does not record" in note for note in result.notes)


# --- the model calls a resample made ------------------------------------------------------


def test_resample_reports_the_model_calls_it_made(tmp_path: Path) -> None:
    quiet = MockProvider(['{"decisions": []}'])
    result = resample(PUBLISHED / "seed11-society", tmp_path, provider=quiet)
    assert len(quiet.calls) > 0
    assert result.model_calls == len(quiet.calls)
    assert result.to_dict()["model_calls"] == len(quiet.calls)
    # Counting the calls does not change how the run labels its provider.
    assert result.run.manifest["effective_config"]["provider"]["host"] == "mock"


def test_resample_counts_the_calls_of_seats_it_was_told_how_to_rebuild(tmp_path: Path) -> None:
    from aftershock.enterprise_llm import recorded_seat_factory

    source = _model_seat_run(tmp_path, "application", "platform")
    manifest = json.loads((source / "run.json").read_text(encoding="utf-8"))
    provider = _stand_in()
    result = resample(source, tmp_path / "again", provider=provider,
                      rebuild_seats=recorded_seat_factory(manifest))
    # application answers all 8 ticks; platform is silenced from tick 3.
    assert result.model_calls == len(provider.calls) == 11
    assert result.notes == []


def test_resample_without_a_provider_made_no_model_call(tmp_path: Path) -> None:
    result = resample(_scripted(tmp_path), tmp_path / "again")
    assert result.model_calls == 0 and result.notes == []


def test_calls_that_went_around_the_given_provider_are_still_reported(tmp_path: Path) -> None:
    """Seats rebuilt around another provider object: its calls are this resample's too."""
    from aftershock.enterprise_llm import seat_factory

    source = _model_seat_run(tmp_path, "application")
    given, other = _stand_in(), _stand_in()

    def around(setup, _counted):
        return seat_factory(("application",), {"application": FLASH}, other)(setup)

    result = resample(source, tmp_path / "again", provider=given, rebuild_seats=around)
    assert given.calls == [] and len(other.calls) == 8
    assert result.model_calls == 8  # never reported as none
    assert any("8 answers with model usage" in note and "0 calls" in note
               for note in result.notes)


# --- inspect ------------------------------------------------------------------------------


def test_inspect_reads_without_writing(tmp_path: Path) -> None:
    source = _scripted(tmp_path)
    before = _snapshot(source)
    report = inspect_run(source, tick=3)
    assert report["mode"] == "inspect" and report["ticks_recorded"] == len(report["ticks"])
    assert report["tick_detail"]["tick"] == 3
    assert all(e["tick"] == 3 for e in report["tick_trace"])
    assert report["file_problems"] == []
    assert _snapshot(source) == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["src"]
    with pytest.raises(ReplayError, match="not in the record"):
        inspect_run(source, tick=999)


def test_inspect_says_when_a_run_is_itself_a_replay(tmp_path: Path) -> None:
    replay = resimulate(_scripted(tmp_path), tmp_path / "replay").run.run_dir
    assert inspect_run(replay)["replay_of"]["mode"] == "resimulate"


def test_compare_runs_reports_a_length_difference(tmp_path: Path) -> None:
    source = _scripted(tmp_path)
    shorter = tmp_path / "shorter"
    shutil.copytree(source, shorter)
    lines = (shorter / "ticks.ndjson").read_text().splitlines()
    (shorter / "ticks.ndjson").write_text("\n".join(lines[:-2]) + "\n")
    comparison = compare_runs(source, shorter)
    assert comparison.world_match is False
    assert comparison.first_record_divergence == {"tick": len(lines) - 2,
                                                  "fields": ["tick_count"]}


# --- CLI ----------------------------------------------------------------------------------


def _cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["aftershock", *argv])
    try:
        main()
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


def test_cli_modes(monkeypatch, capsys, tmp_path: Path) -> None:
    source = str(PUBLISHED / "seed11-society")
    assert _cli(monkeypatch, "inspect-run", source) == 0
    assert "nothing simulated" in capsys.readouterr().out

    assert _cli(monkeypatch, "resimulate", source, "--out", str(tmp_path / "a")) == 0
    out = capsys.readouterr().out
    assert "RESULT:   reproduced" in out and "0 model calls" in out
    assert "historical default assumed" in out

    assert _cli(monkeypatch, "resample", source, "--out", str(tmp_path / "b")) == 2
    assert "never calls a model" in capsys.readouterr().err

    scripted = str(PUBLISHED / "seed42-scripted")
    assert _cli(monkeypatch, "resample", scripted, "--out", str(tmp_path / "c"), "--json") == 0
    assert json.loads(capsys.readouterr().out)["reproduced"] is True

    assert _cli(monkeypatch, "resimulate", str(tmp_path / "nope"),
                "--out", str(tmp_path / "d")) == 2
    assert "no readable run.json" in capsys.readouterr().err


def test_the_historical_replay_scoreboard_still_works(monkeypatch, capsys) -> None:
    assert _cli(monkeypatch, "replay", str(PUBLISHED / "seed42-scripted")) == 0
    assert "Final: lives_saved=" in capsys.readouterr().out
