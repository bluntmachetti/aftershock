"""The observatory's Recovery view routes: domain-aware run listing, the evidence
export, and the recorded per-seat views.

Covers an enterprise run (with an offline verifier and recorded observations), a
Town owner-loss run (ownership history, no verifier), and an old published run
(``demo_runs/seed11-society``: no manifest metrics, no trace, no observations).
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from aftershock import web
from aftershock.runner import run_domain
from aftershock.studies.owner_loss import execute, main_spec
from aftershock.web import create_app

REPO = Path(__file__).resolve().parents[1]
OLD_RUN = REPO / "demo_runs" / "seed11-society"

# The list fields every pre-existing /api/runs consumer reads (Map, Compare, Live).
LEGACY_LIST_FIELDS = {
    "run_id", "seed", "arm", "ticks", "final_scores", "cost", "has_world", "scenario",
    "counterfactual",
}
RECOVERY_LIST_FIELDS = {"domain", "scenario_id", "controller", "controller_kinds",
                        "primary_metric"}


@pytest.fixture(scope="module")
def runs_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("recovery") / "runs"
    root.mkdir()
    run_domain(
        domain="enterprise", scenario="integrity-shared", controller="reference", seed=11,
        ticks=40, out_dir=root, run_id="ent-peer-silent",
        options={"ownership_policy": "peer",
                 "silence": [{"agent": "platform", "from_tick": 3}]},
        record_observations=True,
    )
    run_domain(
        domain="enterprise", scenario="integrity-shared", controller="reference", seed=11,
        ticks=40, out_dir=root, run_id="ent-fixed-present",
        options={"ownership_policy": "fixed"},
    )
    spec = dataclasses.replace(main_spec("D", "silent", 11, 60, 5), group="town")
    town_dir = execute(spec, root.parent)
    shutil.move(str(town_dir), str(root / "town-peer-silent"))
    shutil.copytree(OLD_RUN, root / "seed11-society")
    (root / "not-a-run").mkdir()
    (root / "not-a-run" / "run.json").write_text("{}", encoding="utf-8")
    return root


@pytest.fixture(scope="module")
def client(runs_root: Path):
    with TestClient(create_app(runs_root), raise_server_exceptions=False) as c:
        yield c


def _rows(client: TestClient) -> dict[str, dict]:
    resp = client.get("/api/runs")
    assert resp.status_code == 200
    return {row["run_id"]: row for row in resp.json()}


def test_list_keeps_every_existing_field_and_adds_domain_fields(client: TestClient) -> None:
    rows = _rows(client)
    for run_id in ("ent-peer-silent", "town-peer-silent", "seed11-society"):
        assert set(rows[run_id]) == LEGACY_LIST_FIELDS | RECOVERY_LIST_FIELDS, run_id
    # The pre-existing `scenario` field keeps its meaning (real-data pack block or null).
    assert rows["ent-peer-silent"]["scenario"] is None
    assert rows["seed11-society"]["arm"] == "society"


def test_list_reports_domain_controller_and_primary_metric_with_unit(client: TestClient) -> None:
    rows = _rows(client)
    ent = rows["ent-peer-silent"]
    assert (ent["domain"], ent["scenario_id"], ent["controller"]) == (
        "enterprise", "integrity-shared", "reference")
    assert ent["controller_kinds"] == ["scripted"]
    metric = ent["primary_metric"]
    assert (metric["name"], metric["unit"], metric["direction"]) == (
        "on_time_verified_fraction", "fraction", "higher")
    assert 0.0 <= metric["value"] <= 1.0

    town = rows["town-peer-silent"]
    assert (town["domain"], town["scenario_id"], town["controller"]) == (
        "town", "synthetic", "scripted")
    assert town["primary_metric"]["name"] == "lives_saved"
    assert town["primary_metric"]["unit"] == "simulated lives"
    assert town["primary_metric"]["value"] == town["final_scores"]["lives_saved"]


def test_list_infers_town_for_an_old_published_run(client: TestClient) -> None:
    old = _rows(client)["seed11-society"]
    assert (old["domain"], old["scenario_id"], old["controller"]) == (
        "town", "synthetic", "society")
    # Old manifests do not describe controllers: reported as unknown, not guessed.
    assert old["controller_kinds"] is None
    assert old["primary_metric"]["name"] == "lives_saved"
    assert old["primary_metric"]["value"] == old["final_scores"]["lives_saved"]


def test_list_tolerates_a_manifest_it_cannot_read(client: TestClient) -> None:
    row = _rows(client)["not-a-run"]
    assert row["domain"] is None and row["primary_metric"] is None


def test_evidence_for_an_enterprise_run(client: TestClient, runs_root: Path) -> None:
    resp = client.get("/api/runs/ent-peer-silent/evidence")
    assert resp.status_code == 200
    export = resp.json()
    assert "index" not in export
    assert export["run"]["setup"]["domain"] == "enterprise"
    verification = export["verification"]
    assert verification["safety_pass"] is True
    assert verification["fixture"]["pinned"] is None  # not pinned from outside the run
    assert len(verification["fixture"]["sha256"]) == 64
    assert {o["class"] for o in verification["obligations"]} <= {
        "success", "late", "backlog", "held", "prohibited", "duplicate", "incorrect",
        "unassessed", "correct_hold", "ineligible"}
    mechanisms = {e["mechanism"] for e in export["ownership"]}
    assert "peer_claim" in mechanisms
    assert any(e["scheduled_silence"] for e in export["agent_errors"])
    assert str(runs_root) not in resp.text


def test_evidence_for_a_town_run_has_no_verifier(client: TestClient, runs_root: Path) -> None:
    resp = client.get("/api/runs/town-peer-silent/evidence")
    assert resp.status_code == 200
    export = resp.json()
    assert export["verification"] is None
    assert export["run"]["setup"]["domain"] == "town"
    assert any(e["mechanism"] == "peer_claim" for e in export["ownership"])
    assert export["rejections"]["count"] >= 1
    assert str(runs_root) not in resp.text


def test_evidence_for_an_old_published_run(client: TestClient, runs_root: Path) -> None:
    resp = client.get("/api/runs/seed11-society/evidence")
    assert resp.status_code == 200
    export = resp.json()
    assert export["run"]["setup"]["inferred"]
    assert export["ownership"] == []
    assert all(c["kind"] == "llm" for c in export["controllers"].values())
    assert str(runs_root) not in resp.text


def test_evidence_unknown_and_unreadable_runs(client: TestClient, runs_root: Path) -> None:
    assert client.get("/api/runs/no-such-run/evidence").status_code == 404
    resp = client.get("/api/runs/not-a-run/evidence")
    assert resp.status_code == 422
    assert "not a readable run" in resp.json()["detail"]
    assert str(runs_root) not in resp.text


def test_views_serve_the_recorded_observation_and_never_prompt_text(client: TestClient) -> None:
    resp = client.get("/api/runs/ent-peer-silent/views", params={"tick": 4})
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is True
    assert list(body["ticks"]) == ["4"]
    seats = body["ticks"]["4"]
    assert "platform" in seats and "security" in seats
    view = seats["security"]
    assert view["role"] == "security"
    assert view["observation"]["tick"] == 4
    assert "view" in view["observation"]
    assert "rendered" not in view
    assert body["ticks_recorded"] == list(range(40))

    # Without a tick the route lists what was recorded and serves no view.
    index = client.get("/api/runs/ent-peer-silent/views").json()
    assert index["available"] is True and index["ticks"] == {}
    assert index["ticks_recorded"] == list(range(40))
    # A tick the run did not record is an empty answer, not an error.
    assert client.get("/api/runs/ent-peer-silent/views", params={"tick": 400}).json()[
        "ticks"] == {}
    for bad in (-1, 10**9, "x"):
        assert client.get("/api/runs/ent-peer-silent/views",
                          params={"tick": bad}).status_code == 422


def test_views_are_unavailable_without_an_observations_file(client: TestClient) -> None:
    for run_id in ("ent-fixed-present", "town-peer-silent", "seed11-society"):
        body = client.get(f"/api/runs/{run_id}/views").json()
        assert body == {"available": False,
                        "reason": "this run was not recorded with observations", "ticks": {}}
    assert client.get("/api/runs/no-such-run/views").status_code == 404


def test_board_for_an_enterprise_run(client: TestClient, runs_root: Path) -> None:
    resp = client.get("/api/runs/ent-peer-silent/board")
    assert resp.status_code == 200
    board = resp.json()
    assert (board["board_version"], board["available"], board["scope"]) == (
        1, True, "simulator truth")
    assert [c["id"] for c in board["columns"]]
    assert sorted(board["frames"], key=int) == [str(t) for t in range(40)]
    frame = board["frames"]["10"]
    assert {"nodes", "links"} == set(frame)
    assert {"id", "column", "kind", "label", "state", "tone", "badges", "meter",
            "lines"} == set(frame["nodes"][0])
    assert str(runs_root) not in resp.text
    assert str(runs_root.parent) not in resp.text


def test_board_is_unavailable_for_town_and_old_runs(client: TestClient) -> None:
    for run_id in ("town-peer-silent", "seed11-society", "not-a-run"):
        resp = client.get(f"/api/runs/{run_id}/board")
        assert resp.status_code == 200, run_id
        body = resp.json()
        assert body["available"] is False and body["board_version"] == 1
        assert set(body) == {"board_version", "available", "reason"}


def test_board_unknown_and_unreadable_runs(client: TestClient, runs_root: Path) -> None:
    assert client.get("/api/runs/no-such-run/board").status_code == 404
    broken = runs_root / "ent-broken-world"
    broken.mkdir(exist_ok=True)
    (broken / "run.json").write_text(json.dumps({"domain": {"id": "enterprise"}}),
                                     encoding="utf-8")
    (broken / "fixture.json").write_text("{}", encoding="utf-8")
    (broken / "world.ndjson").write_text("not json\n", encoding="utf-8")
    resp = client.get("/api/runs/ent-broken-world/board")
    assert resp.status_code == 422
    assert resp.json()["detail"].startswith("not a readable run")
    assert str(runs_root) not in resp.text


@pytest.mark.parametrize("route", ["evidence", "views", "board"])
@pytest.mark.parametrize("bad_id", ["../etc", "..%2fetc", "%2e%2e", "/etc/passwd", "a/b",
                                    "a\\b"])
def test_recovery_routes_reject_traversal_like_the_other_run_routes(
    client: TestClient, route: str, bad_id: str,
) -> None:
    expected = client.get(f"/api/runs/{bad_id}/ticks").status_code
    resp = client.get(f"/api/runs/{bad_id}/{route}")
    assert resp.status_code == expected
    assert resp.status_code in (404, 422)


def test_traversal_never_reads_outside_the_runs_root(runs_root: Path, client: TestClient) -> None:
    secret = runs_root.parent / "secret"
    secret.mkdir(exist_ok=True)
    (secret / "run.json").write_text(json.dumps({"seed": 1, "arm": "SECRET"}), encoding="utf-8")
    (secret / "observations.ndjson").write_text("SECRET\n", encoding="utf-8")
    for route in ("evidence", "views", "board"):
        for attempt in ("../secret", "..%2fsecret", "%2e%2e%2fsecret"):
            resp = client.get(f"/api/runs/{attempt}/{route}")
            assert resp.status_code in (404, 422)
            assert "SECRET" not in resp.text


# --- hardening: links, withheld text, bounded and cached work --------------------------------


def _copy_run(runs_root: Path, source: str, name: str) -> Path:
    target = runs_root / name
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(runs_root / source, target)
    return target


def test_a_file_link_that_leaves_the_runs_root_is_refused(runs_root: Path,
                                                          client: TestClient) -> None:
    """The run id is checked, and so are the files read from inside the run."""
    outside = runs_root.parent / "outside"
    outside.mkdir(exist_ok=True)
    planted = outside / "observations.ndjson"
    planted.write_text(json.dumps({
        "tick": 0, "agent_id": "security", "role": "security", "digest": "x",
        "observation": {"note": "PLANTED-OUTSIDE-THE-ROOT"}}) + "\n", encoding="utf-8")
    run = _copy_run(runs_root, "ent-peer-silent", "ent-linked-out")
    (run / "observations.ndjson").unlink()
    (run / "observations.ndjson").symlink_to(planted)
    try:
        for route in ("evidence", "views?tick=0", "board", "ticks", ""):
            resp = client.get(f"/api/runs/ent-linked-out/{route}".rstrip("/"))
            assert resp.status_code == 404, route
            assert "PLANTED" not in resp.text
        # A dangling link to outside the root is refused as well.
        (run / "observations.ndjson").unlink()
        (run / "observations.ndjson").symlink_to(outside / "no-such-file")
        assert client.get("/api/runs/ent-linked-out/views?tick=0").status_code == 404
    finally:
        shutil.rmtree(run)

    # A link that stays inside the served root is still readable.
    run = _copy_run(runs_root, "ent-peer-silent", "ent-linked-in")
    try:
        (run / "observations.ndjson").unlink()
        (run / "observations.ndjson").symlink_to(
            runs_root / "ent-peer-silent" / "observations.ndjson")
        resp = client.get("/api/runs/ent-linked-in/views", params={"tick": 4})
        assert resp.status_code == 200 and "security" in resp.json()["ticks"]["4"]
    finally:
        shutil.rmtree(run)


FAILURE_TEXT = ("ProviderError: POST https://endpoint.invalid/compatible-mode/v1 failed; "
                "see /srv/private/aftershock/keys/provider.log for the reply "
                + "RAW-REPLY " * 30)


def _export_with_a_failed_seat() -> dict:
    return {
        "agent_errors": [
            {"tick": 3, "agent": "platform", "error": "silenced@3", "scheduled_silence": True,
             "record": {"file": "ticks.ndjson", "line": 4}},
            {"tick": 4, "agent": "security", "error": FAILURE_TEXT, "scheduled_silence": False,
             "record": {"file": "ticks.ndjson", "line": 5}},
        ],
        "anomalies": [
            {"source": "agents", "code": "AGENT_ERROR", "message": "a seat returned an error",
             "records": [{"file": "ticks.ndjson", "line": 5, "detail": FAILURE_TEXT}]},
            {"source": "validity", "code": "SEAT_FAILED", "message": "a seat failed",
             "records": [{"file": "trace.ndjson", "line": 9,
                          "detail": f"error: {FAILURE_TEXT[:160]}"}]},
            {"source": "kernel", "code": "KERNEL_ANOMALY",
             "message": "apply: [Errno 13] Permission denied: '/var/lib/aftershock/x/y.json'",
             "records": []},
        ],
        "setup": {"scenario_id": "integrity-shared", "unit": "orders/tick", "seed": 11,
                  "specification": "docs/studies/owner-loss-enterprise.md"},
    }


def test_served_evidence_withholds_what_a_failing_seat_reported() -> None:
    original = _export_with_a_failed_seat()
    public = web._public_evidence(original)
    text = json.dumps(public)
    for leaked in ("endpoint.invalid", "/srv/private", "provider.log", "RAW-REPLY",
                   "/var/lib/aftershock"):
        assert leaked not in text, leaked
    # the scheduled silence, the pointers and every structured value are kept
    assert public["agent_errors"][0] == original["agent_errors"][0]
    assert public["agent_errors"][1]["error"] == web._WITHHELD_ERROR
    assert public["agent_errors"][1]["record"] == {"file": "ticks.ndjson", "line": 5}
    assert public["anomalies"][0]["records"][0] == {
        "file": "ticks.ndjson", "line": 5, "detail": web._WITHHELD_ERROR}
    assert public["anomalies"][1]["records"][0]["detail"] == f"error: {web._WITHHELD_ERROR}"
    assert public["anomalies"][2]["message"] == (
        f"apply: [Errno 13] Permission denied: '{web._WITHHELD_PATH}'")
    assert public["setup"] == original["setup"]
    # the export handed in is not modified (the command-line export stays complete)
    assert original == _export_with_a_failed_seat()


def test_evidence_route_serves_the_withheld_form(runs_root: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    import aftershock.evidence as evidence

    monkeypatch.setattr(evidence, "export_run",
                        lambda run_dir, include_index=True: _export_with_a_failed_seat())
    with TestClient(create_app(runs_root), raise_server_exceptions=False) as fresh:
        resp = fresh.get("/api/runs/ent-peer-silent/evidence")
    assert resp.status_code == 200
    assert "RAW-REPLY" not in resp.text and "/srv/private" not in resp.text
    assert resp.json()["agent_errors"][1]["error"] == web._WITHHELD_ERROR


def test_a_clean_run_is_served_unchanged_by_the_withholding(runs_root: Path,
                                                            client: TestClient) -> None:
    """On a run with no failed seat and no path in its records, nothing is replaced."""
    from aftershock.evidence import export_run

    for run_id in ("ent-peer-silent", "town-peer-silent"):
        direct = json.loads(json.dumps(export_run(runs_root / run_id, include_index=False)))
        assert client.get(f"/api/runs/{run_id}/evidence").json() == direct, run_id
        assert web._WITHHELD_PATH not in json.dumps(direct)


def test_evidence_and_board_are_derived_once_until_a_file_changes(
    runs_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import aftershock.board as board
    import aftershock.evidence as evidence

    run = _copy_run(runs_root, "ent-peer-silent", "ent-cached")
    calls = {"evidence": 0, "board": 0}
    real_export, real_board = evidence.export_run, board.board_for_run

    def counting_export(run_dir, include_index=True):
        calls["evidence"] += 1
        return real_export(run_dir, include_index=include_index)

    def counting_board(run_dir):
        calls["board"] += 1
        return real_board(run_dir)

    monkeypatch.setattr(evidence, "export_run", counting_export)
    monkeypatch.setattr(board, "board_for_run", counting_board)
    try:
        with TestClient(create_app(runs_root), raise_server_exceptions=False) as fresh:
            first = fresh.get("/api/runs/ent-cached/evidence").json()
            assert fresh.get("/api/runs/ent-cached/evidence").json() == first
            first_board = fresh.get("/api/runs/ent-cached/board").json()
            assert fresh.get("/api/runs/ent-cached/board").json() == first_board
            assert calls == {"evidence": 1, "board": 1}
            # a rewritten file is a different run as far as the cache is concerned
            trace = run / "trace.ndjson"
            info = trace.stat()
            os.utime(trace, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
            fresh.get("/api/runs/ent-cached/evidence")
            fresh.get("/api/runs/ent-cached/board")
            assert calls == {"evidence": 2, "board": 2}
    finally:
        shutil.rmtree(run)


def test_the_document_cache_keeps_only_the_most_recent_entries() -> None:
    cache = web._DocumentCache(entries=2)
    cache.put("a", 1)
    cache.put("b", 2)
    assert cache.get("a") == 1          # "a" is now the most recently used
    cache.put("c", 3)
    assert cache.get("b") is None and cache.get("a") == 1 and cache.get("c") == 3
    assert len(cache) == 2


def test_a_run_too_large_to_read_is_refused(runs_root: Path, client: TestClient,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web, "_RECOVERY_MAX_RUN_BYTES", 1000)
    for route in ("evidence", "views?tick=4", "board"):
        resp = client.get(f"/api/runs/ent-fixed-present/{route}")
        assert resp.status_code == 422, route
        assert resp.json()["detail"] == web._RUN_TOO_LARGE
    # the routes that existed before are not affected by the limit
    assert client.get("/api/runs/ent-fixed-present/ticks").status_code == 200

