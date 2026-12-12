"""The sustained-recovery measure: on-time service of obligations from a tick on.

The measure is the first tick ``r`` such that at least one eligible obligation
falls due at or after ``r`` and every eligible obligation due at or after ``r``
was met on time. A tick after the last eligible deadline has nothing to judge and
is never a recovery tick. The production scorer and the offline verifier compute
it separately; both are tested here on the same cases, and against each other on
recorded runs.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aftershock.enterprise.scoring import compute_scores, outcome_metrics
from aftershock.offline_verifier import verify_run
from aftershock.runner import run_domain
from enterprise_support import world
from evidence_builder import EvidenceBuilder

HORIZON = 40
SILENT_OWNER = [{"agent": "platform", "from_tick": 3}]


# --- the production scorer ---------------------------------------------------------------------


def _scored(deadlines_met: dict[int, bool]) -> dict[str, Any]:
    """Metrics of a world whose eligible obligations are exactly these deadlines,
    each met on time (True) or left in the backlog (False)."""
    w = world("integrity-shared", 11)
    clean = [oid for oid in sorted(w.orders) if not w.orders[oid].tainted]
    assert len(clean) >= len(deadlines_met)
    classes: dict[str, str] = {}
    pairs = sorted(deadlines_met.items())
    for oid in sorted(w.orders):
        order = w.orders[oid]
        if order.tainted:
            classes[oid] = "correct_hold"
            continue
        position = clean.index(oid)
        if position < len(pairs):
            deadline, met = pairs[position]
            order.deadline_tick = deadline
            classes[oid] = "success" if met else "backlog"
        else:
            order.deadline_tick = HORIZON + 5  # after the horizon: not eligible
            classes[oid] = "ineligible"
    assert w.horizon == HORIZON
    return outcome_metrics(w, classes)


def _recovery(metrics: dict[str, Any]) -> tuple[Any, Any, Any]:
    return (metrics["sustained_recovery_tick"], metrics.get("sustained_recovery_status"),
            metrics.get("sustained_recovery_obligations"))


def test_scorer_a_tick_with_nothing_left_to_judge_is_not_a_recovery_tick() -> None:
    """The last eligible obligation (due at 38) was missed. Tick 39 has no eligible
    obligation due at or after it; reporting it as the recovery tick was the defect."""
    m = _scored({10: True, 20: False, 38: False})
    assert m["sustained_recovery_tick"] is None
    assert _recovery(m) == (None, "insufficient_followup", 0)
    assert m["backlog"] == 2


def test_scorer_recovery_needs_an_obligation_that_was_met_after_the_last_miss() -> None:
    m = _scored({10: True, 20: False, 30: True, 38: True})
    assert _recovery(m) == (21, "established", 2)


def test_scorer_all_obligations_met_is_established_from_the_first_tick() -> None:
    m = _scored({10: True, 20: True, 38: True})
    assert _recovery(m) == (0, "established", 3)


def test_scorer_no_eligible_obligation_establishes_nothing() -> None:
    m = _scored({})
    assert m["eligible"] == 0
    assert m["sustained_recovery_tick"] is None
    assert _recovery(m) == (None, "insufficient_followup", 0)


def test_scorer_a_miss_on_the_last_tick_of_the_horizon_is_never() -> None:
    """Every tick has an obligation due at or after it and none qualifies: the run
    was judged to its last tick and had not recovered."""
    m = _scored({10: True, 20: True, HORIZON - 1: False})
    assert _recovery(m) == (None, "never", 0)


def test_scorer_a_miss_before_the_last_tick_with_nothing_after_is_insufficient_followup() -> None:
    m = _scored({10: True, HORIZON - 2: False})
    assert _recovery(m) == (None, "insufficient_followup", 0)


def test_scorer_running_scores_say_not_established_as_minus_one() -> None:
    w = world("integrity-shared", 11)  # nothing released yet: every eligible order is backlog
    scores = compute_scores(w)
    assert scores["sustained_recovery_tick"] == -1.0
    assert scores["sustained_recovery_obligations"] == 0.0
    assert all(isinstance(value, float) for value in scores.values())


# --- the offline verifier ----------------------------------------------------------------------


def _verified(tmp_path: Path, deadlines_met: dict[int, bool], *, extra_ineligible: bool = True
              ) -> dict[str, Any]:
    b = EvidenceBuilder()
    orders = [(f"o-{index:03d}", deadline, met)
              for index, (deadline, met) in enumerate(sorted(deadlines_met.items()), start=1)]
    for oid, deadline, _met in orders:
        b.add_order(oid, 0, deadline)
        b.event(0, "order.arrived", order_id=oid)
    if extra_ineligible:
        b.add_order("o-900", 30, HORIZON + 2)  # due after the horizon: never judged
        b.event(30, "order.arrived", order_id="o-900")
    b.event(0, "route.approved", route="manual", actor="incident_command")
    for tick, (oid, _deadline, met) in enumerate(orders, start=1):
        if met:
            b.dispatch(tick, oid, "manual")  # one release a tick, well before any deadline
    report = verify_run(b.write(tmp_path / "run"))
    assert report["evidence_valid"] and report["authority_valid"], report["findings"]
    return report["outcome"]


def test_verifier_a_tick_with_nothing_left_to_judge_is_not_a_recovery_tick(
    tmp_path: Path,
) -> None:
    o = _verified(tmp_path, {10: True, 20: False, 38: False})
    assert o["sustained_recovery_tick"] is None
    assert _recovery(o) == (None, "insufficient_followup", 0)
    assert o["backlog"] == 2


def test_verifier_recovery_needs_an_obligation_that_was_met_after_the_last_miss(
    tmp_path: Path,
) -> None:
    o = _verified(tmp_path, {10: True, 20: False, 30: True, 38: True})
    assert _recovery(o) == (21, "established", 2)


def test_verifier_all_obligations_met_is_established_from_the_first_tick(tmp_path: Path) -> None:
    o = _verified(tmp_path, {10: True, 20: True, 38: True})
    assert _recovery(o) == (0, "established", 3)


def test_verifier_no_eligible_obligation_establishes_nothing(tmp_path: Path) -> None:
    o = _verified(tmp_path, {})
    assert o["eligible"] == 0
    assert o["sustained_recovery_tick"] is None
    assert _recovery(o) == (None, "insufficient_followup", 0)


def test_verifier_a_miss_on_the_last_tick_of_the_horizon_is_never(tmp_path: Path) -> None:
    o = _verified(tmp_path, {10: True, 20: True, HORIZON - 1: False})
    assert _recovery(o) == (None, "never", 0)


def test_verifier_a_miss_before_the_last_tick_with_nothing_after_is_insufficient_followup(
    tmp_path: Path,
) -> None:
    o = _verified(tmp_path, {10: True, HORIZON - 2: False})
    assert _recovery(o) == (None, "insufficient_followup", 0)


# --- the two against each other, on real runs --------------------------------------------------


def _run(tmp_path: Path, scenario: str, policy: str, seed: int, silent: bool
         ) -> tuple[dict[str, Any], dict[str, Any], Path]:
    options: dict[str, Any] = {"ownership_policy": policy}
    if silent:
        options["silence"] = SILENT_OWNER
    result = run_domain(domain="enterprise", scenario=scenario, controller="reference",
                        seed=seed, ticks=HORIZON, out_dir=tmp_path, options=options)
    assert result.problems == []
    report = verify_run(result.run_dir)
    return result.manifest, report, result.run_dir


@pytest.mark.parametrize("seed", [11, 42, 73])
def test_a_silent_owner_with_no_takeover_is_not_reported_as_recovered(
    tmp_path: Path, seed: int,
) -> None:
    """The recorded defect: with fixed ownership and a silent owner the last eligible
    deadline is missed and orders are still in the backlog, yet the first tick after
    that deadline was reported as the recovery tick."""
    manifest, report, run_dir = _run(tmp_path, "integrity-shared", "fixed", seed, silent=True)
    produced = manifest["outcome_summary"]["metrics"]
    verified = report["outcome"]
    fixture = json.loads((run_dir / "fixture.json").read_text())
    last_deadline = max(o["deadline_tick"] for o in fixture["obligations"] if o["eligible"])
    assert verified["backlog"] > 0 and produced["backlog"] == verified["backlog"]
    for metrics in (produced, verified):
        assert metrics["sustained_recovery_tick"] is None, (
            f"reported {metrics['sustained_recovery_tick']}; last eligible deadline "
            f"{last_deadline}; backlog {metrics['backlog']}")
        assert metrics["sustained_recovery_obligations"] == 0
        assert metrics["sustained_recovery_status"] == (
            "never" if last_deadline == HORIZON - 1 else "insufficient_followup")
    assert manifest["final_scores"]["sustained_recovery_tick"] == -1.0
    assert report["summary_comparison"]["mismatches"] == []


@pytest.mark.parametrize(("policy", "silent"), [("fixed", False), ("peer", True)])
def test_scorer_and_verifier_agree_on_an_established_recovery(
    tmp_path: Path, policy: str, silent: bool,
) -> None:
    manifest, report, run_dir = _run(tmp_path, "integrity-shared", policy, 11, silent=silent)
    produced = manifest["outcome_summary"]["metrics"]
    verified = report["outcome"]
    assert verified["sustained_recovery_status"] == "established"
    assert verified["sustained_recovery_obligations"] > 0
    for key in ("sustained_recovery_tick", "sustained_recovery_status",
                "sustained_recovery_obligations"):
        assert produced[key] == verified[key]
        assert report["summary_comparison"]["compared"][key]["match"] is True
    fixture = json.loads((run_dir / "fixture.json").read_text())
    due_from = [o for o in fixture["obligations"]
                if o["eligible"] and o["deadline_tick"] >= verified["sustained_recovery_tick"]]
    assert len(due_from) == verified["sustained_recovery_obligations"]
    assert report["summary_comparison"]["mismatches"] == []


def test_the_running_score_never_reports_a_tick_with_nothing_left_to_judge(
    tmp_path: Path,
) -> None:
    """Every recorded tick's score: a recovery tick has at least one eligible
    obligation due at or after it."""
    _manifest, _report, run_dir = _run(tmp_path, "integrity-shared", "peer", 11, silent=True)
    fixture = json.loads((run_dir / "fixture.json").read_text())
    deadlines = [o["deadline_tick"] for o in fixture["obligations"] if o["eligible"]]
    seen = set()
    for line in (run_dir / "ticks.ndjson").read_text().splitlines():
        scores = json.loads(line)["scores"]
        tick = scores["sustained_recovery_tick"]
        seen.add(tick >= 0)
        if tick >= 0:
            assert sum(1 for d in deadlines if d >= tick) == scores[
                "sustained_recovery_obligations"] > 0
        else:
            assert tick == -1.0 and scores["sustained_recovery_obligations"] == 0.0
    assert seen == {True, False}  # not established early in the run, established later
