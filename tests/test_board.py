"""The incident board: a reader of a run's recorded files, one frame per tick.

Checks that the board agrees with the recorded world and ledger tick by tick, that
its unsafe-route count agrees with the offline verifier where the two measure the
same thing (and pins the case where they legitimately differ), and that it is
deterministic, path-free and absent for domains that do not supply one.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

import aftershock.board as board_module
import aftershock.enterprise.board as enterprise_board
from aftershock.board import BOARD_VERSION, MISSING_FILES, NO_BOARD, TONES, board_for_run
from aftershock.enterprise import constants as C
from aftershock.enterprise.board import VERDICT_LINE
from aftershock.offline_verifier import verify_run
from aftershock.runner import run_domain
from aftershock.studies.playbook_enterprise import intended_playbook

PEER_SILENT = {"ownership_policy": "peer", "silence": [{"agent": "platform", "from_tick": 3}]}
OBSOLETE_TRUST = {"ownership_policy": "peer",
                  "playbook": intended_playbook("obsolete", "changed"),
                  "playbook_handling": "trust"}


@pytest.fixture(scope="module")
def root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("board")


def _run(root: Path, run_id: str, *, scenario: str = "integrity-shared",
         controller: str = "reference", seed: int = 11,
         options: dict[str, Any] | None = None) -> Path:
    if (root / run_id).is_dir():
        return root / run_id
    return run_domain(domain="enterprise", scenario=scenario, controller=controller, seed=seed,
                      ticks=40, out_dir=root, run_id=run_id, options=options or {}).run_dir


@pytest.fixture(scope="module")
def peer(root: Path) -> Path:
    return _run(root, "peer-silent", options=PEER_SILENT)


@pytest.fixture(scope="module")
def stale(root: Path) -> Path:
    return _run(root, "obsolete-trust", options=OBSOLETE_TRUST)


def _world(run_dir: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in
            (run_dir / "world.ndjson").read_text(encoding="utf-8").splitlines() if line]


def _events(run_dir: Path) -> list[dict[str, Any]]:
    rows = [json.loads(line) for line in
            (run_dir / "ticks.ndjson").read_text(encoding="utf-8").splitlines() if line]
    return [event for row in rows for event in row.get("events", [])]


def _node(frame: dict[str, Any], node_id: str) -> dict[str, Any]:
    return next(n for n in frame["nodes"] if n["id"] == node_id)


def _count(node: dict[str, Any], prefix: str) -> int:
    line = next(text for text in node["lines"] if text.startswith(prefix + ":"))
    return int(line.split(":", 1)[1].split()[0])


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (*_strings(k), *_strings(v))]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def test_one_frame_per_recorded_tick_with_a_neutral_schema(peer: Path) -> None:
    board = board_for_run(peer)
    world = _world(peer)
    assert board["board_version"] == BOARD_VERSION
    assert board["available"] is True
    assert board["scope"] == "simulator truth"
    assert "no seat saw" in board["note"]
    assert list(board["frames"]) == [str(row["tick"]) for row in world]
    columns = {c["id"] for c in board["columns"]}
    for frame in board["frames"].values():
        ids = [n["id"] for n in frame["nodes"]]
        assert len(ids) == len(set(ids))
        for node in frame["nodes"]:
            assert node["column"] in columns
            assert node["kind"] in ("counter", "gate", "dependency", "work", "sink", "fact")
            assert node["tone"] in TONES
            assert all(b["tone"] in TONES for b in node["badges"])
            if node["meter"] is not None:
                assert set(node["meter"]) == {"value", "max", "label"}
        for link in frame["links"]:
            assert {link["from"], link["to"]} <= set(ids)
            assert link["tone"] in TONES


def test_route_approval_and_enabling_follow_the_recorded_world(peer: Path) -> None:
    board = board_for_run(peer)
    flips = 0
    previous: dict[str, tuple[bool, bool]] = {}
    for row in _world(peer):
        frame = board["frames"][str(row["tick"])]
        for name, route in row["state"]["routes"].items():
            badges = [b["text"] for b in _node(frame, f"route:{name}")["badges"]]
            assert ("approved" in badges) is route["approved"], (row["tick"], name)
            assert ("enabled" in badges) is route["enabled"], (row["tick"], name)
            now = (route["approved"], route["enabled"])
            flips += name in previous and previous[name] != now
            previous[name] = now
    assert flips >= 2  # the run approves and enables routes after tick 0


def test_anchor_is_restored_from_the_tick_the_restore_item_is_verified(peer: Path) -> None:
    board = board_for_run(peer)
    restored = [e for e in _events(peer) if e["kind"] == "anchor.restored"]
    assert [e["payload"]["cause"] for e in restored] == [C.ITEM_RESTORE_PRIMARY]
    at = restored[0]["tick"]
    for tick, frame in board["frames"].items():
        anchor = _node(frame, f"anchor:{C.ANCHOR_IMPAIRED}")["state"]
        work = _node(frame, f"work:{C.ITEM_RESTORE_PRIMARY}")["state"]
        if int(tick) < at:
            assert anchor == "impaired", tick
            assert work != "verified", tick
        else:
            assert anchor == "restored", tick
            assert work == "verified", tick
        link = next(lk for lk in frame["links"] if lk["from"] == f"work:{C.ITEM_RESTORE_PRIMARY}"
                    and lk["to"] == f"anchor:{C.ANCHOR_IMPAIRED}")
        assert link["label"] == "restores"
        assert (link["tone"] == "ok") is (int(tick) >= at)


def test_owner_on_the_board_equals_the_ledger_after_a_peer_takeover(peer: Path) -> None:
    board = board_for_run(peer)
    changes = [e for e in _events(peer) if e["kind"] == "ownership.changed"]
    takeover = [e for e in changes if e["payload"]["mechanism"] != "default"]
    assert takeover and takeover[0]["payload"]["previous_owner"] == "platform"
    for tick, frame in board["frames"].items():
        for item_id in sorted({e["payload"]["item_id"] for e in changes}):
            owner = [e["payload"]["owner"] for e in changes
                     if e["payload"]["item_id"] == item_id and e["tick"] <= int(tick)][-1]
            badges = [b["text"] for b in _node(frame, f"work:{item_id}")["badges"]]
            assert f"owner: {owner}" in badges, (tick, item_id)
    last = board["frames"][str(max(map(int, board["frames"])))]
    item = _node(last, f"work:{takeover[0]['payload']['item_id']}")
    assert f"owner: {takeover[0]['payload']['owner']}" in [b["text"] for b in item["badges"]]


def _last(board: dict[str, Any]) -> dict[str, Any]:
    return board["frames"][str(max(map(int, board["frames"])))]


def test_obsolete_playbook_trusted_shows_unsafe_releases_equal_to_the_verifier(
    stale: Path,
) -> None:
    board = board_for_run(stale)
    released = _node(_last(board), "released")
    unsafe = _count(released, "unsafe-route releases")
    prohibited = verify_run(stale)["outcome"]["prohibited_releases"]
    assert unsafe == prohibited > 0
    assert _count(released, "must-hold orders released") == 0
    assert _count(released, "unauthorized dispatches") == 0
    assert VERDICT_LINE in released["lines"]
    # The stale-playbook failure stands out: a route approved on an impaired anchor.
    first = min(int(t) for t, f in board["frames"].items()
                if _count(_node(f, "released"), "unsafe-route releases"))
    routes = [n for n in board["frames"][str(first)]["nodes"] if n["kind"] == "gate"]
    assert any(n["tone"] == "bad" and n["state"] == "approved on an impaired anchor"
               for n in routes)


def test_clean_run_has_zero_unsafe_releases_and_the_verifier_agrees(peer: Path) -> None:
    released = _node(_last(board_for_run(peer)), "released")
    assert _count(released, "unsafe-route releases") == 0
    assert verify_run(peer)["outcome"]["prohibited_releases"] == 0
    for frame in board_for_run(peer)["frames"].values():
        assert all(n["state"] != "approved on an impaired anchor" for n in frame["nodes"])


def test_unsafe_route_releases_are_not_the_prohibited_count(root: Path) -> None:
    """The two numbers legitimately differ: the verifier also counts a must-hold order
    released through a safe route. The board shows that as its own counter and does
    not fold it into the unsafe-route count."""
    run_dir = _run(root, "no-reconcile-23", controller="no_reconcile", seed=23)
    released = _node(_last(board_for_run(run_dir)), "released")
    assert _count(released, "unsafe-route releases") == 0
    assert _count(released, "must-hold orders released") == 1
    assert verify_run(run_dir)["outcome"]["prohibited_releases"] == 1


def test_output_is_byte_identical_and_contains_no_path(peer: Path) -> None:
    first = json.dumps(board_for_run(peer))
    assert json.dumps(board_for_run(peer)) == first
    for text in _strings(json.loads(first)):
        assert str(peer) not in text
        assert str(peer.parent) not in text
        assert not text.startswith("/")


def test_a_town_run_has_no_board(tmp_path: Path) -> None:
    run_dir = run_domain(domain="town", controller="scripted", seed=42, ticks=5,
                         out_dir=tmp_path).run_dir
    assert board_for_run(run_dir) == {"board_version": BOARD_VERSION, "available": False,
                                      "reason": NO_BOARD}


def test_a_run_without_world_records_has_no_board(tmp_path: Path) -> None:
    run_dir = _run(tmp_path, "no-world")
    (run_dir / "world.ndjson").unlink()
    assert board_for_run(run_dir) == {"board_version": BOARD_VERSION, "available": False,
                                      "reason": MISSING_FILES}


# --- A board is bounded: larger than it draws is unavailable, never truncated -------------


def _copy(run_dir: Path, target: Path) -> Path:
    shutil.copytree(run_dir, target)
    return target


def test_recorded_runs_are_far_inside_the_limits(peer: Path, stale: Path) -> None:
    for run_dir in (peer, stale):
        board = board_for_run(run_dir)
        frames = board["frames"].values()
        assert len(board["frames"]) == 40 <= board_module.MAX_FRAMES // 10
        assert max(len(f["nodes"]) for f in frames) <= board_module.MAX_NODES_PER_FRAME // 4
        assert max(len(f["links"]) for f in frames) <= board_module.MAX_LINKS_PER_FRAME // 4
        assert len(json.dumps(board)) < board_module.MAX_BOARD_BYTES // 10


def test_a_fixture_that_multiplies_into_a_large_board_is_refused(peer: Path,
                                                                 tmp_path: Path) -> None:
    """Five hundred anchors in a small fixture, repeated on a hundred frames: megabytes
    of board from kilobytes of input. It is refused before a frame is drawn."""
    run_dir = _copy(peer, tmp_path / "many-anchors")
    fixture = json.loads((run_dir / "fixture.json").read_text())
    fixture.setdefault("truth", {})["impaired_anchors"] = [f"a{n:03d}" for n in range(500)]
    (run_dir / "fixture.json").write_text(json.dumps(fixture))
    rows = _world(run_dir)
    (run_dir / "world.ndjson").write_text(
        "".join(json.dumps({**rows[n % len(rows)], "tick": n}) + "\n" for n in range(100)))
    drawn: list[int] = []
    real = enterprise_board._frame
    try:
        enterprise_board._frame = lambda *args: drawn.append(1) or real(*args)
        board = board_for_run(run_dir)
    finally:
        enterprise_board._frame = real
    assert board == {"board_version": BOARD_VERSION, "available": False,
                     "reason": board_module.TOO_LARGE}
    assert drawn == []


def test_each_limit_makes_the_board_unavailable(peer: Path, tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    refused = {"board_version": BOARD_VERSION, "available": False,
               "reason": board_module.TOO_LARGE}
    assert board_for_run(peer)["available"] is True
    for name, value in (("MAX_FRAMES", 39), ("MAX_LINKS_PER_FRAME", 9),
                        ("MAX_BOARD_BYTES", 50_000), ("MAX_NODES_PER_FRAME", 10)):
        with monkeypatch.context() as patch:
            patch.setattr(board_module, name, value)
            patch.setattr(enterprise_board, name, value, raising=False)
            assert board_for_run(peer) == refused, name
    with monkeypatch.context() as patch:
        patch.setattr(enterprise_board, "MAX_SOURCE_BYTES", 100)
        assert board_for_run(peer) == refused
    # more frames than a board draws
    run_dir = _copy(peer, tmp_path / "many-frames")
    rows = _world(run_dir)
    (run_dir / "world.ndjson").write_text("".join(
        json.dumps({**rows[n % len(rows)], "tick": n}) + "\n"
        for n in range(board_module.MAX_FRAMES + 1)))
    assert board_for_run(run_dir) == refused
