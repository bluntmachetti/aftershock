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
        assert body == {"available": False, "text_withheld": False,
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


def test_views_and_board_of_a_clean_run_are_served_unchanged(runs_root: Path,
                                                            client: TestClient) -> None:
    """Every tick of a real run: what is served is what was recorded, with nothing
    replaced, so the digest beside each view is the digest of what is shown."""
    from aftershock.board import board_for_run

    for tick in range(40):
        served = client.get("/api/runs/ent-peer-silent/views", params={"tick": tick}).json()
        assert served.pop("text_withheld") is False, tick
        assert served == json.loads(json.dumps(
            web._read_views(runs_root / "ent-peer-silent", tick))), tick
    board = client.get("/api/runs/ent-peer-silent/board").json()
    assert board == json.loads(json.dumps(board_for_run(runs_root / "ent-peer-silent")))
    assert web._WITHHELD_PATH not in json.dumps(board)


def test_paths_of_one_segment_and_keys_are_withheld_and_ordinary_text_is_not() -> None:
    marker = web._WITHHELD_PATH
    assert web._withhold("open /privatefile failed") == f"open {marker} failed"
    assert web._withhold("/privatefile") == marker
    assert web._withhold("see ~/notes and /srv/x/y.log, then C:\\Users\\me\\k.txt") == (
        f"see {marker} and {marker}, then {marker}")
    assert web._withhold({"/etc/shadow": {"https://endpoint.invalid/v1": ["/tmp/a"]}}) == {
        marker: {marker: [marker]}}
    assert web._withhold({3: "kept", "plain": 4}) == {3: "kept", "plain": 4}
    for path in ("//server/share", "//server/share/x.txt", "~bob/notes/x", "~/notes",
                 "../secret/key.pem", "./local/file", "C:/Users/me/k.txt",
                 "C:\\Users\\me\\k.txt", "\\\\server\\share\\f.txt", "file:///etc/passwd",
                 "/a", "$HOME/secret/key.pem", "${TMPDIR}/x",
                 "$" + "A" * 65 + "/secret", "${" + "B" * 300 + "}/x",
                 "~" + "u" * 300 + "/notes"):
        assert web._withhold(path) == marker, path
        assert web._withhold(f"see {path} now") == f"see {marker} now", path
        assert web._withhold(f"key=({path})") == f"key=({marker})", path
    for ordinary in ("orders/tick", "3/4 released", "and/or", "a / b", "n/a", "t5 -> t6",
                     "docs/studies/owner-loss-enterprise.md", "ticks.ndjson:4",
                     "approved on an impaired anchor", "1 / 2", "on-time/verified",
                     "50%/tick", "ratio 12:30", "x: y", "a.b.c", "...", "//", "/", "a\\b",
                     "T12 / 39", "version 2.0/3.0", "p=0.031", "silenced@3", "e.g. x",
                     "$5/order", "cost $0.31", "${x}"):
        assert web._withhold(ordinary) == ordinary, ordinary


def test_withholding_keeps_the_shape_of_a_record() -> None:
    """Keys are schema. An error text never renames one, and two keys that would be
    rewritten to the same text stay two keys."""
    marker, withheld = web._WITHHELD_PATH, web._WITHHELD_ERROR
    long_error = "ProviderError: connection refused by upstream"
    errors = web._error_texts(["tick", "ticks_recorded", long_error])
    record = {"tick": 4, "ticks": {"4": {}}, "ticks_recorded": [0, 1],
              "note": "tick", "file": "ticks.ndjson", long_error: "tick 4",
              "detail": f"failed: {long_error}"}
    assert web._withhold(record, errors) == {
        "tick": 4, "ticks": {"4": {}}, "ticks_recorded": [0, 1],
        "note": withheld,                    # a short error text, as the whole value
        "file": "ticks.ndjson",              # ... but never inside another word
        long_error: "tick 4",                # keys are not searched for error text
        "detail": f"failed: {withheld}"}
    # distinct path-like keys stay distinct, in order, and never take an existing name
    served = web._withhold({"/first": {"value": 1}, "/second": {"value": 2},
                            marker: {"value": 3}, "/third": {"value": 4}})
    assert served == {f"{marker} (2)": {"value": 1}, f"{marker} (3)": {"value": 2},
                      marker: {"value": 3}, f"{marker} (4)": {"value": 4}}
    assert list(web._withhold({"/a": 1, "/b": 2})) == [marker, f"{marker} (2)"]
    # many such keys cost time in proportion to their number
    import time

    many = {f"/k{n}": n for n in range(200_000)}
    started = time.perf_counter()
    assert len(web._withhold(many)) == len(many)
    assert time.perf_counter() - started < 10


def test_withholding_takes_time_in_proportion_to_the_text() -> None:
    """A long unbroken token once cost time in proportion to its length squared
    (eight seconds for 80 kB). Two megabytes of each shape now take well under a second;
    the allowance here is generous so that a slow machine does not fail the test."""
    import time

    marker = web._WITHHELD_PATH
    size = 2_000_000
    for text in ("a" * size, "a." * (size // 2), "/" * size, "a:/" * (size // 3),
                 "~/" * (size // 2), "x-" * (size // 2), "$" + "a" * size, "~" + "a" * size,
                 "$a" * (size // 2), " ~a.a-" * (size // 6), "${a" * (size // 3),
                 "\\" * size, "./" * (size // 2)):
        started = time.perf_counter()
        web._withhold(text)
        assert time.perf_counter() - started < 10, text[:6]
    # an address at the end of a long token is still withheld
    served = web._withhold("x" * 5000 + "https://secret.invalid/a b")
    assert "secret.invalid" not in served and served.endswith(f"{marker} b")
    assert served.startswith("x" * 4000)


def test_searching_for_seat_errors_has_a_work_allowance(monkeypatch: pytest.MonkeyPatch) -> None:
    errors = web._error_texts(["E" * 40, "F" * 400, "brief"])
    assert [len(e) for e in errors] == [400, 160, 40, 5]   # the short one is not searched for
    document = {"a": ["short", "x" * 1000, "y" * 1000], "b" * 50: "z"}
    # strings shorter than every error text cannot contain one and cost nothing, and
    # keys are not searched for error text at all
    charged = 3 * (1000 + 64) * 2
    monkeypatch.setattr(web, "_WITHHOLD_MAX_WORK", charged)
    assert web._withhold(document, errors) == document
    monkeypatch.setattr(web, "_WITHHOLD_MAX_WORK", charged - 1)
    with pytest.raises(web._TooMuchToWithhold):
        web._withhold(document, errors)
    # with no error text to look for there is nothing to charge
    monkeypatch.setattr(web, "_WITHHOLD_MAX_WORK", 0)
    assert web._withhold(document) == document


def test_a_response_with_too_much_to_search_is_refused_not_served_unsearched(
    runs_root: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _leaky_run(runs_root, "ent-leaky-work")
    monkeypatch.setattr(web, "_WITHHOLD_MAX_WORK", 1000)
    try:
        for route in ("evidence", "views?tick=0"):
            resp = client.get(f"/api/runs/ent-leaky-work/{route}")
            assert resp.status_code == 422, route
            assert resp.json()["detail"] == web._TOO_MUCH_TO_WITHHOLD
            assert "RAW-REPLY" not in resp.text
        # every string of this run's board is shorter than the error text, so there is
        # nothing to search and nothing to refuse
        board = client.get("/api/runs/ent-leaky-work/board")
        assert board.status_code == 200 and "RAW-REPLY" not in board.text
        # a run with no failed seat has nothing to search for and is served
        assert client.get("/api/runs/ent-peer-silent/evidence").status_code == 200
    finally:
        shutil.rmtree(run)


def _leaky_run(runs_root: Path, name: str) -> Path:
    """A copy of the observed run in which a seat failed with free text, and that text,
    a private path and an address also appear in what the seats were shown."""
    run = _copy_run(runs_root, "ent-peer-silent", name)
    ticks = [json.loads(line) for line in (run / "ticks.ndjson").read_text().splitlines()]
    failing = next(r for r in ticks[4]["responses"] if r["agent_id"] == "security")
    failing["error"] = FAILURE_TEXT
    (run / "ticks.ndjson").write_text("".join(json.dumps(row) + "\n" for row in ticks))
    rows = [json.loads(line) for line in (run / "observations.ndjson").read_text().splitlines()]
    for row in rows:
        if row["tick"] == 0:
            row["observation"]["note"] = f"last error: {FAILURE_TEXT}"
            row["observation"]["source"] = "/privatefile"
            row["observation"]["/home/someone/secret-plan"] = "https://internal.invalid/x"
            row["observation"]["quoted"] = f"error: {FAILURE_TEXT[:160]}"
    (run / "observations.ndjson").write_text("".join(json.dumps(row) + "\n" for row in rows))
    return run


LEAKS = ("endpoint.invalid", "/srv/private", "provider.log", "RAW-REPLY", "/privatefile",
         "secret-plan", "internal.invalid", "/home/someone")


def test_views_withhold_paths_addresses_and_seat_errors(runs_root: Path,
                                                        client: TestClient) -> None:
    run = _leaky_run(runs_root, "ent-leaky-views")
    try:
        resp = client.get("/api/runs/ent-leaky-views/views", params={"tick": 0})
        assert resp.status_code == 200
        for leaked in LEAKS:
            assert leaked not in resp.text, leaked
        body = resp.json()
        assert body["text_withheld"] is True
        seat = body["ticks"]["0"]["security"]
        recorded = next(json.loads(line) for line in
                        (run / "observations.ndjson").read_text().splitlines()
                        if '"tick": 0' in line and '"agent_id": "security"' in line)
        # the digest is the recorded one, and the flag says the text beside it is not
        assert seat["digest"] == recorded["digest"]
        assert seat["observation"]["note"] == f"last error: {web._WITHHELD_ERROR}"
        assert seat["observation"]["quoted"] == f"error: {web._WITHHELD_ERROR}"
        assert seat["observation"]["source"] == web._WITHHELD_PATH
        assert seat["observation"][web._WITHHELD_PATH] == web._WITHHELD_PATH
        assert seat["observation"]["view"] == recorded["observation"]["view"]
        # a tick with nothing to withhold is served as recorded
        later = client.get("/api/runs/ent-leaky-views/views", params={"tick": 7}).json()
        assert later["text_withheld"] is False
    finally:
        shutil.rmtree(run)


def test_all_three_routes_withhold_the_same_text(runs_root: Path, client: TestClient,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    import aftershock.board as board

    run = _leaky_run(runs_root, "ent-leaky-all")
    real_board = board.board_for_run

    def board_that_repeats_it(run_dir):
        document = real_board(run_dir)
        document["note"] = f"{document['note']} ({FAILURE_TEXT}) [/privatefile]"
        return document

    monkeypatch.setattr(board, "board_for_run", board_that_repeats_it)
    try:
        for route in ("evidence", "views?tick=0", "board"):
            resp = client.get(f"/api/runs/ent-leaky-all/{route}")
            assert resp.status_code == 200, route
            for leaked in LEAKS:
                assert leaked not in resp.text, (route, leaked)
        assert web._WITHHELD_ERROR in client.get("/api/runs/ent-leaky-all/board").json()["note"]
    finally:
        shutil.rmtree(run)


def test_seat_errors_are_read_from_the_tick_records(runs_root: Path) -> None:
    run = _leaky_run(runs_root, "ent-leaky-errors")
    try:
        texts = web._seat_error_texts(run)
        assert texts == (FAILURE_TEXT, FAILURE_TEXT[:160])   # longest first
        # scheduled silences are fixed markers and are not withheld
        assert web._seat_error_texts(runs_root / "ent-peer-silent") == ()
        (run / "ticks.ndjson").write_text("not json\n[1, 2]\n{\"responses\": 3}\n")
        assert web._seat_error_texts(run) == ()
        (run / "ticks.ndjson").unlink()
        assert web._seat_error_texts(run) == ()
    finally:
        shutil.rmtree(run)


def test_a_response_too_large_to_serve_is_refused(runs_root: Path, client: TestClient,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    run = _copy_run(runs_root, "ent-peer-silent", "ent-big-answer")
    monkeypatch.setattr(web, "_RECOVERY_MAX_RESPONSE_BYTES", 2000)
    try:
        for route in ("evidence", "views?tick=4", "board"):
            resp = client.get(f"/api/runs/ent-big-answer/{route}")
            assert resp.status_code == 422, route
            assert resp.json()["detail"] == web._RESPONSE_TOO_LARGE
        # the index of recorded ticks is small and still served
        assert client.get("/api/runs/ent-big-answer/views").status_code == 200
    finally:
        shutil.rmtree(run)


def test_a_board_larger_than_it_draws_is_unavailable_not_megabytes(
    runs_root: Path, client: TestClient,
) -> None:
    """The reviewer's case: 500 anchors on 100 frames, about 19 kB of input."""
    from aftershock.board import TOO_LARGE

    run = runs_root / "ent-amplifying"
    run.mkdir()
    try:
        source = runs_root / "ent-peer-silent"
        shutil.copy(source / "run.json", run / "run.json")
        fixture = json.loads((source / "fixture.json").read_text())
        small = {"truth": {"impaired_anchors": [f"a{n:03d}" for n in range(500)]},
                 "scenario_id": fixture.get("scenario_id")}
        (run / "fixture.json").write_text(json.dumps(small))
        state = json.loads((source / "world.ndjson").read_text().splitlines()[0])["state"]
        tiny = {**state, "orders": {}, "dispatches": []}
        (run / "world.ndjson").write_text(
            "".join(json.dumps({"tick": n, "state": tiny}) + "\n" for n in range(100)))
        resp = client.get("/api/runs/ent-amplifying/board")
        assert resp.status_code == 200
        assert resp.json() == {"board_version": 1, "available": False, "reason": TOO_LARGE}
        assert len(resp.content) < 200
    finally:
        shutil.rmtree(run)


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
    # ... and only as many bytes as it is allowed, oldest out first
    cache = web._DocumentCache(entries=10, max_bytes=100)
    cache.put("a", b"x" * 60)
    cache.put("b", ("y" * 30, "z" * 5))
    assert len(cache) == 2
    cache.put("c", b"w" * 30)
    assert cache.get("a") is None and cache.get("b") is not None and len(cache) == 2
    cache.put("d", b"v" * 500)            # larger than the whole allowance: not kept
    assert len(cache) == 0


def test_the_limits_are_practical_for_the_recorded_runs(runs_root: Path) -> None:
    """A study run is about a megabyte; the limits are within a small multiple of the
    largest thing the page is meant to show, not a formality."""
    size = sum(size for _name, size, _mtime in web._run_files_stamp(runs_root / "ent-peer-silent"))
    assert size < web._RECOVERY_MAX_RUN_BYTES <= 16 * 1024 * 1024
    assert size * 4 < web._RECOVERY_MAX_RUN_BYTES
    assert web._RECOVERY_MAX_RESPONSE_BYTES <= 8 * 1024 * 1024


def test_a_run_too_large_to_read_is_refused(runs_root: Path, client: TestClient,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web, "_RECOVERY_MAX_RUN_BYTES", 1000)
    for route in ("evidence", "views?tick=4", "board"):
        resp = client.get(f"/api/runs/ent-fixed-present/{route}")
        assert resp.status_code == 422, route
        assert resp.json()["detail"] == web._RUN_TOO_LARGE
    # the routes that existed before are not affected by the limit
    assert client.get("/api/runs/ent-fixed-present/ticks").status_code == 200

