"""The evidence export: domain-neutral, deterministic, and every anomaly points at
the record it came from."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from aftershock.cli import main
from aftershock.evidence import EXPORT_VERSION, export_run, unresolved_pointers
from aftershock.runner import run_domain

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def unsafe_run(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """An enterprise run that releases orders through an unsafe route."""
    return run_domain(domain="enterprise", scenario="integrity-shared",
                      controller="fast_failover", seed=11, ticks=40,
                      out_dir=tmp_path_factory.mktemp("unsafe")).run_dir


@pytest.fixture(scope="module")
def takeover_run(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return run_domain(
        domain="enterprise", scenario="integrity-shared", controller="reference", seed=11,
        ticks=40, out_dir=tmp_path_factory.mktemp("takeover"),
        options={"ownership_policy": "peer",
                 "silence": [{"agent": "platform", "from_tick": 3, "until_tick": 12,
                              "stale_return": True}]},
    ).run_dir


def _line(run_dir: Path, pointer: dict) -> dict:
    return json.loads((run_dir / pointer["file"]).read_text().splitlines()[pointer["line"] - 1])


def test_export_describes_the_run_without_assuming_a_domain(unsafe_run: Path) -> None:
    export = export_run(unsafe_run)
    assert export["export_version"] == EXPORT_VERSION
    setup = export["run"]["setup"]
    assert (setup["domain"], setup["scenario"], setup["controller"], setup["seed"]) == (
        "enterprise", "integrity-shared", "fast_failover", 11)
    assert setup["inferred"] == []
    primary = [m for m in export["metrics"] if m["primary"]]
    assert [m["name"] for m in primary] == ["on_time_verified_fraction"]
    assert primary[0]["unit"] == "fraction" and primary[0]["direction"] == "higher"
    assert 0.0 <= primary[0]["value"] <= 1.0
    assert set(export["controllers"]) == set(export["run"]["roster"])
    assert all(c["kind"] == "scripted" for c in export["controllers"].values())
    assert export["files"]["declared_in_manifest"] is True
    assert export["files"]["differ_from_manifest"] == []
    assert export["validity"]["verdict"] == "valid"


def test_verifier_findings_become_anomalies_that_point_at_their_records(
    unsafe_run: Path,
) -> None:
    export = export_run(unsafe_run)
    assert export["verification"]["safety_pass"] is False
    prohibited = [a for a in export["anomalies"] if a["code"] == "O-PROHIBITED-RELEASE"]
    assert prohibited and all(a["source"] == "verifier" for a in prohibited)
    pointer = prohibited[0]["records"][0]
    row = _line(unsafe_run, pointer)
    event = next(e for e in row["events"] if e["event_id"] == pointer["event_id"])
    assert event["kind"] == "order.dispatched"
    assert event["payload"]["order_id"] == pointer["order_id"]
    # the index leads to the same line
    assert export["index"]["events"]["line_of"][pointer["event_id"]] == pointer["line"]
    assert unresolved_pointers(unsafe_run, export) == []


def test_ownership_history_work_and_rejections_carry_record_pointers(
    takeover_run: Path,
) -> None:
    export = export_run(takeover_run)
    changes = [c for c in export["ownership"] if c["version"] > 1]
    assert [(c["item_id"], c["previous_owner"], c["owner"], c["mechanism"]) for c in changes] == [
        ("W-restore-primary", "platform", "application", "peer_claim")]
    event = next(e for e in _line(takeover_run, changes[0]["record"])["events"]
                 if e["event_id"] == changes[0]["record"]["event_id"])
    assert event["kind"] == "ownership.changed"
    assert {w["kind"] for w in export["work"]} >= {"work.started", "work.completed"}
    # the returning owner's stale action is listed with the reason it was refused
    stale = [r for r in export["rejections"]["items"] if r["agent"] == "platform"]
    assert len(stale) == 1 and stale[0]["decision_type"] == "complete_work"
    assert stale[0]["reason"]
    refused_row = _line(takeover_run, stale[0]["record"])
    assert any(r["decision_id"] == stale[0]["decision_id"] for r in refused_row["rejected"])
    assert export["rejections"]["by_reason"][0]["count"] >= 1
    silences = [e for e in export["agent_errors"] if e["agent"] == "platform"]
    assert silences and all(e["scheduled_silence"] for e in silences)
    assert not [a for a in export["anomalies"] if a["code"] == "AGENT_ERROR"]
    assert unresolved_pointers(takeover_run, export) == []


def test_export_of_a_town_run_and_of_a_run_recorded_before_this_format(
    tmp_path: Path,
) -> None:
    town = run_domain(domain="town", seed=42, ticks=30, out_dir=tmp_path).run_dir
    export = export_run(town)
    assert export["run"]["setup"]["domain"] == "town"
    assert export["verification"] is None  # Town has no offline verifier
    assert [m["name"] for m in export["metrics"] if m["primary"]] == ["lives_saved"]
    assert unresolved_pointers(town, export) == []

    old = export_run(REPO / "demo_runs" / "seed11-society")
    assert "domain" in old["run"]["setup"]["inferred"]
    assert old["validity"]["verdict"] == "invalid"
    assert "UNROUTED" in old["validity"]["problem_codes"]
    unrouted = next(a for a in old["anomalies"] if a["code"] == "UNROUTED")
    assert unrouted["count"] >= 1 and unrouted["records"]
    assert old["index"]["trace"] is None  # no trace sidecar in that format
    assert any(c["models_seen_in_usage"] for c in old["controllers"].values())
    assert [m["name"] for m in old["metrics"] if m["primary"]] == ["lives_saved"]
    assert unresolved_pointers(REPO / "demo_runs" / "seed11-society", old) == []


def test_kernel_anomalies_and_unscheduled_errors_are_listed(tmp_path: Path) -> None:
    run = run_domain(domain="town", seed=42, ticks=6, out_dir=tmp_path).run_dir
    lines = (run / "ticks.ndjson").read_text().splitlines()
    row = json.loads(lines[2])
    row["responses"][0]["error"] = "timeout"
    lines[2] = json.dumps(row, sort_keys=True, separators=(",", ":"))
    (run / "ticks.ndjson").write_text("\n".join(lines) + "\n")
    export = export_run(run)
    errors = next(a for a in export["anomalies"] if a["code"] == "AGENT_ERROR")
    assert errors["count"] == 1 and errors["records"][0]["line"] == 3
    assert errors["records"][0]["detail"] == "timeout"


def test_export_is_deterministic_and_carries_no_local_paths(unsafe_run: Path) -> None:
    first = json.dumps(export_run(unsafe_run), sort_keys=True)
    assert first == json.dumps(export_run(unsafe_run), sort_keys=True)
    assert str(unsafe_run) not in first and str(unsafe_run.parent) not in first
    assert "system_prompt" not in first


def test_a_changed_file_shows_up_against_the_manifest(unsafe_run: Path, tmp_path: Path) -> None:
    import shutil

    copy = tmp_path / "copy"
    shutil.copytree(unsafe_run, copy)
    with (copy / "receipts.ndjson").open("a") as handle:
        handle.write("\n")
    assert export_run(copy)["files"]["differ_from_manifest"] == ["receipts.ndjson"]


def test_unresolved_pointers_are_detected(unsafe_run: Path) -> None:
    export = export_run(unsafe_run)
    export["ownership"][0]["record"]["line"] = 10_000
    export["work"][0]["record"]["event_id"] = "ev-99999"
    problems = unresolved_pointers(unsafe_run, export)
    assert len(problems) == 2
    assert "no line 10000" in problems[0] and "ev-99999 is not on" in problems[1]


def test_evidence_module_imports_no_domain() -> None:
    code = (
        "import sys, aftershock.evidence; "
        "bad = sorted(m for m in sys.modules if m.startswith(('aftershock.town', "
        "'aftershock.enterprise', 'aftershock.offline_verifier'))); print(','.join(bad))"
    )
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == ""


def _cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["aftershock", *argv])
    try:
        main()
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


def test_cli(monkeypatch, capsys, unsafe_run: Path, tmp_path: Path) -> None:
    out = tmp_path / "exports" / "e.json"
    assert _cli(monkeypatch, "export-evidence", str(unsafe_run), "--out", str(out)) == 0
    assert "validity valid" in capsys.readouterr().out
    saved = json.loads(out.read_text())
    assert saved["export_version"] == EXPORT_VERSION and "index" in saved

    assert _cli(monkeypatch, "export-evidence", str(unsafe_run), "--no-index", "--compact") == 0
    printed = json.loads(capsys.readouterr().out)
    assert "index" not in printed

    before = sorted(p.name for p in unsafe_run.iterdir())
    assert _cli(monkeypatch, "export-evidence", str(unsafe_run), "--out",
                str(unsafe_run / "export.json")) == 2
    assert "outside the run directory" in capsys.readouterr().err
    assert sorted(p.name for p in unsafe_run.iterdir()) == before

    assert _cli(monkeypatch, "export-evidence", str(tmp_path / "missing")) == 2
