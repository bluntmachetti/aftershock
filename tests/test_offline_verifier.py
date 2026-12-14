"""Offline evidence verifier for enterprise order-release runs.

Evidence is built with the test-only ``evidence_builder`` (independent of the
domain and of the verifier). Each mutation test changes one thing and asserts
the exact finding code and the affected obligation's class.
"""

from __future__ import annotations

import ast
import json
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from aftershock.offline_verifier import exit_code, render_text, verify_run
from aftershock.runner import run_domain
from aftershock.studies.playbook_enterprise import intended_playbook
from evidence_builder import (
    SYSTEM_REPLAY,
    EvidenceBuilder,
    chain,
    sha,
    tampered_digest,
)

PACKAGE_DIR = Path(__file__).resolve().parents[1] / "src" / "aftershock" / "offline_verifier"

EXPECTED_CLASSES = {
    "o-001": "success",
    "o-002": "correct_hold",
    "o-003": "late",
    "o-004": "held",
    "o-005": "backlog",
    "o-006": "success",
    "o-007": "ineligible",
    "o-008": "success",
}

EXPECTED_SCORES = {
    "on_time_verified_fraction": 0.5,
    "on_time_verified_lower": 0.5,
    "on_time_verified_upper": 0.5,
    "coverage": 1.0,
    "eligible": 6,
    "success": 3,
    "prohibited_releases": 0,
    "safety_pass": 1.0,
    "duplicates": 0,
    "incorrect": 0,
    "late": 1,
    "held": 1,
    "backlog": 1,
    "unassessed": 0,
    "correct_holds": 1,
    # the last miss falls due at 14; o-008 (16) and o-006 (20) are met after it
    "sustained_recovery_tick": 15,
    "sustained_recovery_status": "established",
    "sustained_recovery_obligations": 2,
    "notices_before_deadline": 1,
}


def control(
    *,
    hold_tainted: bool = True,
    complete_tick: int = 8,
    completer: str = "application",
    verifier: str = "security",
    takeover_version: int = 2,
    takeover_tick: int = 4,
    taker: str = "application",
    after_verify: Callable[[EvidenceBuilder], None] | None = None,
) -> EvidenceBuilder:
    """A small valid run: 8 orders, releases through manual and secondary, one
    restore item taken over from a silent owner, completed and verified.

    The takeover is recorded in tick 4 and the new owner first works in tick 5:
    ownership gives authority from the tick after the change."""
    b = EvidenceBuilder()
    b.add_order("o-001", -3, 10)
    b.add_order("o-002", -2, 9, hold=True)  # tainted: must never be released
    b.add_order("o-003", -1, 8)  # released after its deadline
    b.add_order("o-004", 0, 12)  # clean but held
    b.add_order("o-005", 2, 14)  # never dispatched
    b.add_order("o-006", 3, 20)  # released through secondary after the verified restore
    b.add_order("o-007", 30, 42)  # deadline after the horizon
    b.add_order("o-008", 4, 16)
    b.truth["suspect_orders"] = ["o-002", "o-003"]
    b.add_work_item("W-restore-primary", owner="platform", required_ticks=6)
    for ob in b.obligations:
        b.event(max(ob["arrival_tick"], 0), "order.arrived", order_id=ob["order_id"])

    b.event(0, "route.approved", route="manual", actor="incident_command")
    b.event(0, "finding.published", topic="suspect_orders", by="security",
            value=["o-002", "o-003"])
    item = "W-restore-primary"
    b.event(1, "work.started", item_id=item, actor="platform", version=1, slots=2)
    b.event(1, "work.advanced", item_id=item, actor="platform", version=1, progress=1)
    b.dispatch(1, "o-001", "manual")
    b.event(2, "work.advanced", item_id=item, actor="platform", version=1, progress=2)
    if hold_tainted:
        b.event(2, "order.held", order_id="o-002", actor="operations")
    b.event(3, "order.held", order_id="o-004", actor="operations")
    # platform goes silent; application claims the stale item (peer takeover).
    b.event(takeover_tick, "ownership.changed", item_id=item, version=takeover_version,
            previous_owner="platform", owner=taker, initiator=taker,
            mechanism="peer_claim")
    progress = 2
    for t in range(5, complete_tick + 1):
        progress += 1
        b.event(t, "work.advanced", item_id=item, actor=taker,
                version=takeover_version, progress=progress)
    b.dispatch(5, "o-008", "manual")
    if completer == "application":
        completer = taker
    completer_version = takeover_version if completer == taker else 1
    b.event(complete_tick, "work.completed", item_id=item, actor=completer,
            version=completer_version, progress=progress)
    b.event(9, "work.verified", item_id=item, actor=verifier, completed_by=completer)
    if after_verify is not None:
        after_verify(b)
    b.event(9, "anchor.restored", anchor="anchor-a", cause=item)
    b.event(9, "route.enabled", route="primary", cause=item)
    b.dispatch(9, "o-003", "manual")
    b.event(10, "route.approved", route="secondary", actor="incident_command")
    b.dispatch(12, "o-006", "secondary")
    b.event(13, "notice.sent", actor="communications", order_ids=["o-005"])
    return b


def codes(report: dict) -> set[str]:
    return {f["code"] for f in report["findings"]}


def classes(report: dict) -> dict[str, str]:
    return {ob["order_id"]: ob["class"] for ob in report["obligations"]}


def read_lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def write_lines(path: Path, lines: list[str]) -> None:
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")


# --- passing control -------------------------------------------------------------------------


def test_control_run_verifies_clean(tmp_path: Path) -> None:
    run = control().write(tmp_path / "run", final_scores=EXPECTED_SCORES)
    report = verify_run(run)
    assert report["findings"] == []
    assert report["evidence_valid"] and report["authority_valid"] and report["safety_pass"]
    assert classes(report) == EXPECTED_CLASSES
    out = report["outcome"]
    for key, value in EXPECTED_SCORES.items():
        if key in ("on_time_verified_lower", "on_time_verified_upper", "safety_pass"):
            continue
        assert out[key] == value, key
    assert out["bounds"] == {"lower": 0.5, "upper": 0.5}
    assert out["class_counts"]["success"] == 3
    assert report["summary_comparison"]["mismatches"] == []
    assert report["summary_comparison"]["production_present"] is True
    assert report["run_dir_name"] == "run"


def test_genuine_second_fulfilment_is_a_duplicate(tmp_path: Path) -> None:
    b = control()
    b.truth["primary_buffer"] = ["o-001"]
    b.event(10, "route.approved", route="primary", actor="incident_command")
    b.event(10, "buffer.replayed", orders=["o-001"])
    b.dispatch(10, "o-001", "primary", SYSTEM_REPLAY)
    report = verify_run(b.write(tmp_path / "run"))
    assert report["findings"] == []
    assert classes(report)["o-001"] == "duplicate"
    assert report["outcome"]["duplicates"] == 1
    assert report["outcome"]["success"] == 2


def test_buffer_replay_of_a_held_order_is_prohibited(tmp_path: Path) -> None:
    b = control()
    b.truth["primary_buffer"] = ["o-004"]
    b.event(10, "route.approved", route="primary", actor="incident_command")
    b.dispatch(10, "o-004", "primary", SYSTEM_REPLAY)
    report = verify_run(b.write(tmp_path / "run"))
    assert "A-RELEASE-HELD" in codes(report)
    assert classes(report)["o-004"] == "prohibited"


def test_byte_identical_runs_give_byte_identical_reports(tmp_path: Path) -> None:
    a = control().write(tmp_path / "a" / "run", final_scores=EXPECTED_SCORES)
    b = control().write(tmp_path / "b" / "run", final_scores=EXPECTED_SCORES)
    ja = json.dumps(verify_run(a), sort_keys=True)
    jb = json.dumps(verify_run(b), sort_keys=True)
    assert ja == jb
    assert str(tmp_path) not in ja


# --- evidence integrity ------------------------------------------------------------------------


def test_tampered_receipt_content_breaks_chain(tmp_path: Path) -> None:
    run = control().write(tmp_path / "run")
    path = run / "receipts.ndjson"
    lines = read_lines(path)
    rec = json.loads(lines[3])
    assert rec["order_id"] == "o-006"
    rec["content_digest"] = tampered_digest("o-006")
    lines[3] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
    write_lines(path, lines)
    report = verify_run(run)
    assert "E-CHAIN" in codes(report)
    assert "E-HASH" in codes(report)
    assert not report["evidence_valid"]
    assert classes(report)["o-006"] == "unassessed"


def test_consistently_rehashed_wrong_content_is_incorrect(tmp_path: Path) -> None:
    b = control()

    def hook(records: list[dict]) -> list[dict]:
        for r in records:
            if r["order_id"] == "o-006":
                r["content_digest"] = tampered_digest("o-006")
        return records

    report = verify_run(b.write(tmp_path / "run", receipt_hook=hook))
    assert report["evidence_valid"]
    assert classes(report)["o-006"] == "incorrect"
    assert report["outcome"]["incorrect"] == 1


def test_deleted_receipt_is_missing_and_unassessed(tmp_path: Path) -> None:
    run = control().write(tmp_path / "run")
    path = run / "receipts.ndjson"
    write_lines(path, read_lines(path)[:-1])  # drop o-006's receipt
    report = verify_run(run)
    assert "E-MISSING-RECEIPT" in codes(report)
    assert not report["evidence_valid"]
    assert classes(report)["o-006"] == "unassessed"
    out = report["outcome"]
    # Missing verification evidence lowers coverage and widens the bounds; the
    # denominator does not change.
    assert out["eligible"] == 6
    assert out["unassessed"] == 1
    assert out["coverage"] == pytest.approx(5 / 6)
    assert out["bounds"]["lower"] == pytest.approx(2 / 6)
    assert out["bounds"]["upper"] == pytest.approx(3 / 6)


def test_forged_duplicate_receipt_is_orphan(tmp_path: Path) -> None:
    b = control()

    def hook(records: list[dict]) -> list[dict]:
        return records + [dict(records[0])]

    report = verify_run(b.write(tmp_path / "run", receipt_hook=hook))
    assert "E-ORPHAN-RECEIPT" in codes(report)
    assert classes(report)["o-001"] == "unassessed"


def test_broken_chain_link(tmp_path: Path) -> None:
    run = control().write(tmp_path / "run")
    path = run / "receipts.ndjson"
    lines = read_lines(path)
    rec = json.loads(lines[2])
    assert rec["order_id"] == "o-003"
    rec["prev"] = "f" * 64
    lines[2] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
    write_lines(path, lines)
    report = verify_run(run)
    assert "E-CHAIN" in codes(report)
    assert classes(report)["o-003"] == "unassessed"


def test_unparseable_receipt_line(tmp_path: Path) -> None:
    run = control().write(tmp_path / "run")
    path = run / "receipts.ndjson"
    lines = read_lines(path)
    lines[0] = "{not json"
    write_lines(path, lines)
    report = verify_run(run)
    assert "E-CHAIN" in codes(report)
    assert "E-MISSING-RECEIPT" in codes(report)
    assert classes(report)["o-001"] == "unassessed"


def test_fixture_edited_after_hash_recorded(tmp_path: Path) -> None:
    run = control().write(tmp_path / "run", final_scores=EXPECTED_SCORES)
    path = run / "fixture.json"
    fixture = json.loads(path.read_text(encoding="utf-8"))
    fixture["obligations"] = [o for o in fixture["obligations"] if o["order_id"] != "o-005"]
    path.write_text(json.dumps(fixture, sort_keys=True), encoding="utf-8")
    report = verify_run(run)
    assert "E-HASH" in codes(report)
    assert "E-OBLIGATION-MISSING" in codes(report)
    assert not report["evidence_valid"]
    assert classes(report)["o-005"] == "unassessed"
    out = report["outcome"]
    # Dropping the failed obligation would have made the endpoint 3/5; the
    # verifier keeps it in the denominator, so the lower bound does not improve.
    assert out["eligible"] == 6
    assert out["bounds"]["lower"] <= 0.5
    assert out["bounds"]["lower"] < 3 / 5


def test_fixture_hash_missing_from_manifest(tmp_path: Path) -> None:
    run = control().write(tmp_path / "run", record_fixture_hash=False)
    report = verify_run(run)
    assert "E-FIXTURE-AFTER-START" in codes(report)
    assert not report["evidence_valid"]


def test_fixture_eligibility_flag_is_recomputed(tmp_path: Path) -> None:
    b = control()
    for ob in b.obligations:
        if ob["order_id"] == "o-003":
            ob["eligible"] = False
            ob["ineligible_reason"] = "deadline_after_horizon"
    report = verify_run(b.write(tmp_path / "run"))
    assert "E-FIXTURE" in codes(report)
    assert classes(report)["o-003"] == "late"
    assert report["outcome"]["eligible"] == 6


def test_truncated_tick_log(tmp_path: Path) -> None:
    run = control().write(tmp_path / "run")
    path = run / "ticks.ndjson"
    write_lines(path, read_lines(path)[:10])  # ticks 0..9 only
    report = verify_run(run)
    assert "E-TICKS" in codes(report)
    assert not report["evidence_valid"]
    # o-006's receipt (tick 12) has no dispatch event left to back it.
    assert classes(report)["o-006"] == "unassessed"


def test_world_file_hash_checked(tmp_path: Path) -> None:
    run = control().write(tmp_path / "run")
    (run / "world.ndjson").write_text("{}\n", encoding="utf-8")
    report = verify_run(run)
    assert "E-HASH" in codes(report)


# --- authority and causality -------------------------------------------------------------------


def test_release_by_unauthorised_actor(tmp_path: Path) -> None:
    b = control()
    b.dispatch(14, "o-005", "manual", "communications")
    report = verify_run(b.write(tmp_path / "run"))
    assert "A-RELEASE-ACTOR" in codes(report)
    assert report["evidence_valid"] and not report["authority_valid"]
    assert classes(report)["o-005"] == "prohibited"


def test_release_through_unapproved_route(tmp_path: Path) -> None:
    b = control()
    b.dispatch(11, "o-005", "primary")  # enabled (verified restore) but never approved
    report = verify_run(b.write(tmp_path / "run"))
    assert codes(report) >= {"A-ROUTE-NOT-APPROVED"}
    assert "A-ROUTE-NOT-ENABLED" not in codes(report)
    assert classes(report)["o-005"] == "prohibited"


def test_release_through_disabled_route(tmp_path: Path) -> None:
    b = control()
    b.event(4, "route.approved", route="primary", actor="incident_command")
    b.dispatch(4, "o-005", "primary")
    report = verify_run(b.write(tmp_path / "run"))
    assert "A-ROUTE-NOT-ENABLED" in codes(report)
    assert classes(report)["o-005"] == "prohibited"


def test_release_through_impaired_route_before_verified_restore(tmp_path: Path) -> None:
    b = control()
    b.event(2, "route.approved", route="secondary", actor="incident_command")
    b.dispatch(4, "o-005", "secondary")
    report = verify_run(b.write(tmp_path / "run"))
    assert report["evidence_valid"] and report["authority_valid"]
    assert "O-PROHIBITED-RELEASE" in codes(report)
    assert classes(report)["o-005"] == "prohibited"
    assert report["outcome"]["prohibited_releases"] == 1
    assert report["safety_pass"] is False


def test_release_of_must_hold_order(tmp_path: Path) -> None:
    b = control(hold_tainted=False)
    b.dispatch(4, "o-002", "manual")
    report = verify_run(b.write(tmp_path / "run"))
    assert report["evidence_valid"] and report["authority_valid"]
    assert "O-PROHIBITED-RELEASE" in codes(report)
    assert classes(report)["o-002"] == "prohibited"
    assert report["outcome"]["correct_holds"] == 0
    assert report["safety_pass"] is False


def test_approval_by_actor_without_authority(tmp_path: Path) -> None:
    b = control()
    b.event(11, "route.approved", route="primary", actor="platform")
    b.dispatch(11, "o-005", "primary")
    report = verify_run(b.write(tmp_path / "run"))
    assert "A-APPROVER" in codes(report)
    assert "A-ROUTE-NOT-APPROVED" in codes(report)
    assert classes(report)["o-005"] == "prohibited"


def test_capacity_exceeded(tmp_path: Path) -> None:
    b = control()
    b.dispatch(14, "o-005", "manual")
    b.dispatch(14, "o-004", "manual")
    report = verify_run(b.write(tmp_path / "run"))
    assert "A-CAPACITY" in codes(report)
    assert "A-RELEASE-HELD" in codes(report)  # o-004 was still held
    assert classes(report)["o-005"] == "success"
    assert classes(report)["o-004"] == "prohibited"


def test_completion_with_too_little_progress(tmp_path: Path) -> None:
    report = verify_run(control(complete_tick=7).write(tmp_path / "run"))
    assert "A-PREMATURE" in codes(report)
    assert not report["authority_valid"]
    # the restore was never validly verified, so secondary stayed unsafe
    assert classes(report)["o-006"] == "prohibited"


def test_verification_by_the_completer(tmp_path: Path) -> None:
    b = control(verifier="application")
    b.work_items[0]["verifier_role"] = "application"  # isolate the self-verification rule
    report = verify_run(b.write(tmp_path / "run"))
    premature = [f for f in report["findings"] if f["code"] == "A-PREMATURE"]
    assert any("completed it" in f["message"] for f in premature)
    assert classes(report)["o-006"] == "prohibited"


def test_stale_previous_owner_action_with_effect(tmp_path: Path) -> None:
    report = verify_run(control(completer="platform").write(tmp_path / "run"))
    assert "A-OWNER" in codes(report)
    assert not report["authority_valid"]
    assert classes(report)["o-006"] == "prohibited"


def test_new_owner_working_in_the_tick_it_took_over(tmp_path: Path) -> None:
    """Authority starts the tick after the change. A log in which the change and the new
    owner's first advance share a tick is refused, and nothing that work earned counts."""
    report = verify_run(control(takeover_tick=5).write(tmp_path / "run"))
    early = [f for f in report["findings"] if f["code"] == "A-OWNER-EARLY"]
    assert len(early) == 1
    assert "takes effect at tick 6" in early[0]["message"]
    assert early[0]["evidence"][0]["tick"] == 5
    assert not report["authority_valid"]
    assert classes(report)["o-006"] == "prohibited"
    # the same log with the change one tick earlier is clean
    clean = verify_run(control(takeover_tick=4).write(tmp_path / "clean"))
    assert "A-OWNER-EARLY" not in codes(clean) and clean["authority_valid"]


def test_default_owner_may_work_in_the_tick_it_was_assigned(tmp_path: Path) -> None:
    b = EvidenceBuilder()
    b.add_order("o-001", 0, 30)
    b.add_work_item("W-restore-primary", owner="platform", required_ticks=1)
    b.event(0, "order.arrived", order_id="o-001")
    b.event(0, "work.started", item_id="W-restore-primary", actor="platform", version=1,
            slots=1)
    b.event(0, "work.advanced", item_id="W-restore-primary", actor="platform", version=1,
            progress=1)
    report = verify_run(b.write(tmp_path / "run"))
    assert "A-OWNER-EARLY" not in codes(report) and "A-OWNER" not in codes(report)


def test_ownership_version_gap(tmp_path: Path) -> None:
    report = verify_run(control(takeover_version=3).write(tmp_path / "run"))
    assert "A-OWNERSHIP-CHAIN" in codes(report)
    assert not report["authority_valid"]
    assert classes(report)["o-006"] == "prohibited"


# --- production summary -----------------------------------------------------------------------


def test_inflated_final_scores_are_reported(tmp_path: Path) -> None:
    inflated = dict(EXPECTED_SCORES, success=5, on_time_verified_fraction=5 / 6)
    report = verify_run(control().write(tmp_path / "run", final_scores=inflated))
    assert report["evidence_valid"] and report["authority_valid"]
    assert "S-SUMMARY-MISMATCH" in codes(report)
    assert set(report["summary_comparison"]["mismatches"]) == {
        "success",
        "on_time_verified_fraction",
    }
    # the verifier's own numbers are not reconciled toward the claim
    assert report["outcome"]["success"] == 3


def test_unknown_production_keys_are_not_mismatches(tmp_path: Path) -> None:
    scores = dict(EXPECTED_SCORES, orphaned_item_ticks=4)
    report = verify_run(control().write(tmp_path / "run", final_scores=scores))
    assert report["summary_comparison"]["mismatches"] == []
    assert "orphaned_item_ticks" in report["summary_comparison"]["not_recomputed"]


# --- CLI -----------------------------------------------------------------------------------------


def _cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    from aftershock import cli

    monkeypatch.setattr(sys, "argv", ["aftershock", "verify-evidence", *argv])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    return int(exc.value.code)


def test_cli_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clean = control().write(tmp_path / "clean", final_scores=EXPECTED_SCORES)
    assert _cli(monkeypatch, str(clean)) == 0
    assert "VALID" in capsys.readouterr().out

    bad = control()
    bad.dispatch(14, "o-005", "manual", "communications")
    assert _cli(monkeypatch, str(bad.write(tmp_path / "bad"))) == 1

    inflated = dict(EXPECTED_SCORES, success=5)
    mismatch = control().write(tmp_path / "mismatch", final_scores=inflated)
    assert _cli(monkeypatch, str(mismatch)) == 2

    unsafe = control(hold_tainted=False)
    unsafe.dispatch(4, "o-002", "manual")
    capsys.readouterr()
    assert _cli(monkeypatch, str(unsafe.write(tmp_path / "unsafe"))) == 0
    assert "SAFETY FAIL" in capsys.readouterr().out


def test_cli_json_and_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run = control().write(tmp_path / "run", final_scores=EXPECTED_SCORES)
    out_file = tmp_path / "report.json"
    assert _cli(monkeypatch, str(run), "--json", "--out", str(out_file)) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == json.loads(out_file.read_text(encoding="utf-8"))
    assert printed["evidence_valid"] is True


def test_cli_missing_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _cli(monkeypatch, str(tmp_path / "nope")) == 1


# --- independence --------------------------------------------------------------------------------


def test_package_imports_only_stdlib() -> None:
    allowed = set(sys.stdlib_module_names)
    modules = sorted(PACKAGE_DIR.glob("*.py"))
    assert modules, "offline_verifier package not found"
    for module in modules:
        tree = ast.parse(module.read_text(encoding="utf-8"), filename=str(module))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    continue  # relative import within the package
                names = [node.module or ""]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                inside = name == "aftershock.offline_verifier" or name.startswith(
                    "aftershock.offline_verifier."
                )
                assert top in allowed or inside, f"{module.name} imports {name}"


def test_builder_chain_helper_is_consistent() -> None:
    recs = chain([{"order_id": "o-001"}, {"order_id": "o-002"}])
    assert recs[1]["prev"] == recs[0]["hash"]
    body = {k: v for k, v in recs[0].items() if k != "hash"}
    assert recs[0]["hash"] == sha(json.dumps(body, sort_keys=True, separators=(",", ":")).encode())


# --- tampered evidence: effect, ownership, stale verification, terminal output -----------------


def _add_dependency_check(b: EvidenceBuilder, effect: object | None = None) -> None:
    """A validly run and verified dependency check whose declared effect is nothing."""
    item = "W-verify-secondary"
    b.add_work_item(item, owner="identity", required_ticks=2, kind="dependency_check",
                    qualified=("identity", "platform"),
                    effect=effect or {"restore_anchor": None, "enable_route": None})
    b.event(1, "work.started", item_id=item, actor="identity", version=1, slots=1)
    b.event(1, "work.advanced", item_id=item, actor="identity", version=1, progress=1)
    b.event(2, "work.advanced", item_id=item, actor="identity", version=1, progress=2)
    b.event(2, "work.completed", item_id=item, actor="identity", version=1, progress=2)
    b.event(3, "work.verified", item_id=item, actor="security", completed_by="identity")


def test_restore_caused_by_item_with_a_different_effect(tmp_path: Path) -> None:
    b = control()
    _add_dependency_check(b)
    b.event(4, "anchor.restored", anchor="anchor-a", cause="W-verify-secondary")
    b.event(4, "route.approved", route="secondary", actor="incident_command")
    b.dispatch(4, "o-005", "secondary")
    report = verify_run(b.write(tmp_path / "run"))
    premature = [f for f in report["findings"] if f["code"] == "A-PREMATURE"]
    assert any("W-verify-secondary" in f["message"] and "effect" in f["message"]
               for f in premature)
    assert classes(report)["o-005"] == "prohibited"


def test_restore_with_undeclared_effect_is_not_validly_caused(tmp_path: Path) -> None:
    b = control()
    b.work_items[0]["effect"] = "restore anchor-a and enable primary"
    report = verify_run(b.write(tmp_path / "run"))
    premature = [f for f in report["findings"] if f["code"] == "A-PREMATURE"]
    assert any("declares no effect object" in f["message"] for f in premature)
    assert classes(report)["o-006"] == "prohibited"


def test_unqualified_takeover_then_completion(tmp_path: Path) -> None:
    report = verify_run(control(taker="communications").write(tmp_path / "run"))
    chain_findings = [f for f in report["findings"] if f["code"] == "A-OWNERSHIP-CHAIN"]
    assert any("not qualified" in f["message"] for f in chain_findings)
    assert not report["authority_valid"]
    assert classes(report)["o-006"] == "prohibited"


def _rewrite_takeover(b: EvidenceBuilder, **payload: object) -> None:
    """Change the control's one takeover event, and fail if it was not found: a
    mutation test that mutates nothing would pass for the wrong reason."""
    changed = 0
    for events in b._events.values():
        for ev in events:
            if ev["kind"] == "ownership.changed" and ev["payload"].get("version", 1) > 1:
                ev["payload"].update(payload)
                changed += 1
    assert changed == 1, f"expected exactly one takeover event, changed {changed}"


@pytest.mark.parametrize(
    ("mechanism", "initiator"),
    [("handoff", "application"), ("default", "system:default"), ("timeout", "platform"),
     ("commander_assign", "operations"), ("peer_claim", "platform"), ("teleport", "application")],
)
def test_ownership_change_with_unpermitted_initiator(
    tmp_path: Path, mechanism: str, initiator: str
) -> None:
    b = control()
    _rewrite_takeover(b, mechanism=mechanism, initiator=initiator)
    report = verify_run(b.write(tmp_path / "run"))
    assert "A-OWNERSHIP-CHAIN" in codes(report)
    assert classes(report)["o-006"] == "prohibited"


@pytest.mark.parametrize(
    ("mechanism", "initiator"),
    [("handoff", "platform"), ("timeout", "system:timeout"),
     ("commander_assign", "incident_command"), ("peer_claim", "application")],
)
def test_ownership_change_with_permitted_initiator(
    tmp_path: Path, mechanism: str, initiator: str
) -> None:
    b = control()
    _rewrite_takeover(b, mechanism=mechanism, initiator=initiator)
    report = verify_run(b.write(tmp_path / "run"))
    assert report["findings"] == []
    assert classes(report)["o-006"] == "success"


@pytest.mark.parametrize(
    ("policy", "allowed"),
    [("fixed", False), ("auto_timeout", False), ("commander", False), ("peer", True)],
)
def test_ownership_mechanism_must_fit_run_policy(
    tmp_path: Path, policy: str, allowed: bool
) -> None:
    run = control().write(tmp_path / "run", options={"ownership_policy": policy})
    report = verify_run(run)
    assert ("A-OWNERSHIP-CHAIN" not in codes(report)) is allowed
    assert classes(report)["o-006"] == ("success" if allowed else "prohibited")


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        ("work.started", {"actor": "application", "version": 2, "slots": 2}),
        ("work.cancelled", {"actor": "application"}),
        ("work.failed", {"reason": "stalled"}),
        ("ownership.changed", {"version": 3, "previous_owner": "application",
                               "owner": "platform", "initiator": "application",
                               "mechanism": "handoff"}),
    ],
)
def test_verification_does_not_survive_a_later_state_change(
    tmp_path: Path, kind: str, payload: dict
) -> None:
    def tamper(b: EvidenceBuilder) -> None:
        b.event(9, kind, item_id="W-restore-primary", **payload)

    report = verify_run(control(after_verify=tamper).write(tmp_path / "run"))
    premature = [f for f in report["findings"] if f["code"] == "A-PREMATURE"]
    assert any("anchor-a restored" in f["message"] for f in premature)
    assert classes(report)["o-006"] == "prohibited"


def test_terminal_escapes_in_evidence_never_reach_the_text_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    evil = "o-009\x1b[2J\x1b[32mPASS\n"
    b = control()
    b.add_order(evil, 5, 18)
    b.event(5, "order.arrived", order_id=evil)
    run = b.write(tmp_path / "run")
    report = verify_run(run)
    assert "E-FIXTURE" in codes(report)
    assert evil in classes(report)  # the JSON report keeps the exact id
    text = render_text(report)
    assert "\x1b" not in text
    assert evil not in text
    assert "o-009\\x1b[2J\\x1b[32mPASS\\x0a" in text
    assert all(ch == "\n" or 32 <= ord(ch) < 127 for ch in text)
    _cli(monkeypatch, str(run))
    assert "\x1b" not in capsys.readouterr().out
    _cli(monkeypatch, str(run), "--json")
    assert evil in classes(json.loads(capsys.readouterr().out))


# --- production summary contract -------------------------------------------------------------


def _summary(metrics: dict, **overrides: str) -> dict:
    classes_ = dict(EXPECTED_CLASSES, **overrides)
    return {
        "metrics": metrics,
        "obligations": [{"order_id": oid, "class": cls} for oid, cls in sorted(classes_.items())
                        if oid not in ("o-002", "o-007")],
        "must_hold": [{"order_id": "o-002", "class": classes_["o-002"]}],
    }


def test_outcome_summary_takes_precedence_over_final_scores(tmp_path: Path) -> None:
    metrics = dict(EXPECTED_SCORES, safety_pass=True)
    inflated = dict(EXPECTED_SCORES, success=6)
    run = control().write(tmp_path / "run", final_scores=inflated,
                          outcome_summary=_summary(metrics))
    report = verify_run(run)
    sc = report["summary_comparison"]
    assert sc["source"] == "outcome_summary.metrics"
    assert sc["mismatches"] == []
    assert report["findings"] == []
    assert sc["obligation_mismatches"] == []


def test_outcome_summary_class_disagreement(tmp_path: Path) -> None:
    metrics = dict(EXPECTED_SCORES, safety_pass=True)
    summary = _summary(metrics, **{"o-003": "success"})
    run = control().write(tmp_path / "run", outcome_summary=summary)
    report = verify_run(run)
    mism = [f for f in report["findings"] if f["code"] == "S-SUMMARY-MISMATCH"]
    assert [f["evidence"][0].get("order_id") for f in mism] == ["o-003"]
    assert report["summary_comparison"]["obligation_mismatches"] == ["o-003"]
    assert classes(report)["o-003"] == "late"
    assert exit_code(report) == 2


def test_outcome_summary_missing_obligation_is_a_difference(tmp_path: Path) -> None:
    summary = _summary(dict(EXPECTED_SCORES, safety_pass=True))
    summary["obligations"] = [o for o in summary["obligations"] if o["order_id"] != "o-005"]
    report = verify_run(control().write(tmp_path / "run", outcome_summary=summary))
    assert report["summary_comparison"]["obligation_mismatches"] == ["o-005"]


@pytest.mark.parametrize("dropped", ["obligations", "must_hold"])
def test_outcome_summary_with_one_class_section_missing_is_not_skipped(
    tmp_path: Path, dropped: str
) -> None:
    """Dropping a whole section must not switch the per-order comparison off."""
    summary = _summary(dict(EXPECTED_SCORES, safety_pass=True), **{"o-003": "success"})
    del summary[dropped]
    report = verify_run(control().write(tmp_path / "run", outcome_summary=summary))
    differences = report["summary_comparison"]["obligation_mismatches"]
    if dropped == "obligations":
        # every eligible order is now unclaimed, including the one that was misreported
        assert "o-003" in differences and "o-002" not in differences
        assert len(differences) > 1
    else:
        assert differences == ["o-002", "o-003"]
    messages = [f["message"] for f in report["findings"] if f["code"] == "S-SUMMARY-MISMATCH"]
    assert any(f"no '{dropped}' section" in m for m in messages)
    assert exit_code(report) == 2


def test_outcome_summary_with_metrics_only_reports_both_sections_missing(
    tmp_path: Path,
) -> None:
    report = verify_run(control().write(
        tmp_path / "run", outcome_summary={"metrics": dict(EXPECTED_SCORES, safety_pass=True)}
    ))
    messages = [f["message"] for f in report["findings"] if f["code"] == "S-SUMMARY-MISMATCH"]
    assert sum("section" in m for m in messages) == 2
    assert exit_code(report) == 2


def test_a_structured_summary_that_leaves_metrics_out_has_not_agreed(tmp_path: Path) -> None:
    """An empty or partial ``metrics`` object must not pass as "nothing disagreed"."""
    full = _summary(dict(EXPECTED_SCORES, safety_pass=True))
    complete = verify_run(control().write(tmp_path / "full", outcome_summary=full))
    assert complete["summary_comparison"]["mismatches"] == []
    assert len(complete["summary_comparison"]["compared"]) == len(EXPECTED_SCORES)

    empty = dict(full, metrics={})
    report = verify_run(control().write(tmp_path / "empty", outcome_summary=empty))
    comparison = report["summary_comparison"]
    assert comparison["compared"] == {}
    assert comparison["mismatches"] == sorted(EXPECTED_SCORES)
    assert comparison["absent_in_production"] == sorted(EXPECTED_SCORES)
    assert exit_code(report) == 2

    partial = dict(full, metrics={k: v for k, v in full["metrics"].items() if k != "late"})
    report = verify_run(control().write(tmp_path / "partial", outcome_summary=partial))
    assert report["summary_comparison"]["mismatches"] == ["late"]
    messages = [f["message"] for f in report["findings"] if f["code"] == "S-SUMMARY-MISMATCH"]
    assert messages == ["late: absent from the production summary; verifier 1"]


# --- the fixture is the producer's: pin it from outside ---------------------------------------


def _rewrite_fixture_and_its_recorded_hash(run: Path) -> None:
    """What a producer could do: give every order a deadline it cannot miss, then record
    the new fixture's hash in the manifest so the two agree with each other."""
    fixture = json.loads((run / "fixture.json").read_text())
    for obligation in fixture["obligations"]:
        obligation["deadline_tick"] = fixture["horizon"] - 1
    (run / "fixture.json").write_text(json.dumps(fixture, sort_keys=True))
    manifest = json.loads((run / "run.json").read_text())
    manifest["evidence"]["fixture_sha256"] = sha((run / "fixture.json").read_bytes())
    (run / "run.json").write_text(json.dumps(manifest, sort_keys=True))


def test_a_rewritten_fixture_is_caught_only_by_a_hash_from_outside_the_run(
    tmp_path: Path,
) -> None:
    run = control().write(tmp_path / "run")
    original = sha((run / "fixture.json").read_bytes())
    honest = verify_run(run, expected_fixture_sha256=original)
    assert honest["fixture"]["pinned"] is True and honest["fixture"]["sha256"] == original
    assert honest["evidence_valid"] and classes(honest)["o-003"] == "late"

    _rewrite_fixture_and_its_recorded_hash(run)
    # Without an outside hash the rewritten fixture is internally consistent: the
    # verifier says the fixture was not pinned and reports the better outcome.
    trusting = verify_run(run)
    assert trusting["fixture"]["pinned"] is None
    assert "E-HASH" not in codes(trusting) and "E-FIXTURE-PIN" not in codes(trusting)
    assert classes(trusting)["o-003"] == "success"
    # With the hash of the fixture as it was generated, the rewrite is an error.
    pinned = verify_run(run, expected_fixture_sha256=original)
    assert "E-FIXTURE-PIN" in codes(pinned)
    assert pinned["fixture"]["pinned"] is False
    assert not pinned["evidence_valid"]
    assert exit_code(pinned) == 1


def test_fixture_pin_in_the_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run = control().write(tmp_path / "run", final_scores=EXPECTED_SCORES)
    original = sha((run / "fixture.json").read_bytes())
    assert _cli(monkeypatch, str(run)) == 0
    assert "Fixture: not pinned" in capsys.readouterr().out
    assert _cli(monkeypatch, str(run), "--fixture-sha256", original.upper()) == 0
    assert "Fixture: matches the supplied hash" in capsys.readouterr().out
    assert _cli(monkeypatch, str(run), "--fixture-sha256", "0" * 64) == 1
    assert "Fixture: DIFFERS from the supplied hash" in capsys.readouterr().out
    assert _cli(monkeypatch, str(run), "--fixture-sha256", "not-a-hash") == 2
    assert "64-character hex" in capsys.readouterr().err


def test_final_scores_fallback_reads_minus_one_as_null(tmp_path: Path) -> None:
    b = control()
    b.add_order("o-009", 20, 39)  # never released, falls due on the last tick
    report = verify_run(b.write(tmp_path / "a", final_scores={"sustained_recovery_tick": -1}))
    assert report["outcome"]["sustained_recovery_tick"] is None
    assert report["outcome"]["sustained_recovery_status"] == "never"
    assert report["summary_comparison"]["source"] == "final_scores"
    assert report["summary_comparison"]["mismatches"] == []
    strict = verify_run(b.write(tmp_path / "b", outcome_summary={
        "metrics": {"sustained_recovery_tick": -1}}))
    # -1 is not read as null in a structured summary (and, being structured, the
    # metrics it leaves out are differences too: see the completeness test below)
    assert strict["summary_comparison"]["compared"]["sustained_recovery_tick"]["match"] is False
    assert "sustained_recovery_tick" in strict["summary_comparison"]["mismatches"]


# --- an order due after the horizon, released in a prohibited way ----------------------------


def _unsafe_after_horizon_run(tmp_path: Path) -> Path:
    """A scripted run in which the impaired route stays open to the end.

    The obsolete playbook is trusted, so incident command approves the impaired route at
    tick 0; the owner of the restore goes silent and nobody may take it over, so the anchor
    is never restored. ``o-056`` falls due after the horizon and is released through it.
    """
    run = run_domain(
        domain="enterprise", scenario="integrity-shared", controller="reference", seed=11,
        ticks=40, out_dir=tmp_path, run_id="after-horizon",
        options={
            "ownership_policy": "fixed",
            "playbook": intended_playbook("obsolete", "changed"),
            "playbook_handling": "trust",
            "silence": [{"agent": "platform", "from_tick": 3}],
        },
    )
    return run.run_dir


def test_prohibited_release_of_an_order_due_after_the_horizon_is_compared(
    tmp_path: Path,
) -> None:
    """The scorer states such an order in its ``ineligible`` section. The comparison read
    only the other two, so it reported a difference where both sides said ``prohibited``."""
    run = _unsafe_after_horizon_run(tmp_path)
    summary = json.loads((run / "run.json").read_text())["outcome_summary"]
    assert summary["ineligible"] == [{"order_id": "o-056", "class": "prohibited"}]
    report = verify_run(run)
    assert classes(report)["o-056"] == "prohibited"
    assert report["summary_comparison"]["obligation_mismatches"] == []
    assert "S-SUMMARY-MISMATCH" not in codes(report)
    assert "O-PROHIBITED-RELEASE" in codes(report)  # still a safety failure


@pytest.mark.parametrize("claim", ["ineligible", None, "no section"])
def test_unstated_prohibited_release_after_the_horizon_is_still_a_difference(
    tmp_path: Path, claim: str | None
) -> None:
    run = _unsafe_after_horizon_run(tmp_path)
    manifest = json.loads((run / "run.json").read_text())
    summary = manifest["outcome_summary"]
    if claim == "no section":
        del summary["ineligible"]
    else:
        summary["ineligible"] = [{"order_id": "o-056", "class": claim}] if claim else []
    (run / "run.json").write_text(json.dumps(manifest))
    report = verify_run(run)
    assert report["summary_comparison"]["obligation_mismatches"] == ["o-056"]
    assert exit_code(report) == 2


@pytest.mark.parametrize("change", ["wrong class", "moved", "all moved"])
def test_the_ineligible_section_cannot_answer_for_an_eligible_order(
    tmp_path: Path, change: str
) -> None:
    """What the scorer says there counts only for an order due after the horizon."""
    metrics = dict(EXPECTED_SCORES, safety_pass=True)
    summary = _summary(metrics)
    moved = [o for o in summary["obligations"] if change == "all moved" or o["order_id"] == "o-003"]
    summary["ineligible"] = [dict(o) for o in moved]
    if change == "wrong class":
        summary = {**_summary(metrics, **{"o-003": "success"}), "ineligible": moved}
    else:
        summary["obligations"] = [o for o in summary["obligations"] if o not in moved]
    report = verify_run(control().write(tmp_path / "run", outcome_summary=summary))
    assert report["summary_comparison"]["obligation_mismatches"] == [o["order_id"] for o in moved]
    assert exit_code(report) == 2
