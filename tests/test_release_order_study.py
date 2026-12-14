"""Release-order rules: the rule format, the waiting guard, the bound, the adoption gate
and parity with the scripted seat."""

from __future__ import annotations

import copy
import itertools
import json
import random
from pathlib import Path

import pytest

from aftershock.enterprise import constants as C
from aftershock.enterprise.controllers import EnterpriseSeat
from aftershock.kernel.protocol import Observation
from aftershock.playbooks import document_sha256
from aftershock.studies.release_order import measures, study
from aftershock.studies.release_order.bound import Infeasible, Job, most_on_time
from aftershock.studies.release_order.policy import make_policy
from aftershock.studies.release_order.rules import (
    MAX_MAGNITUDE,
    RuleError,
    Waiting,
    check_permutation,
    order_by_rule,
    validate_rule,
)
from aftershock.studies.release_order.seat import RuleSeat

BENCH = Path(__file__).resolve().parents[1] / "bench" / "studies"


def rule(*key: object) -> dict:
    return {"format": 1, "id": "t", "version": 1, "key": list(key)}


# --- rules ----------------------------------------------------------------------------------


@pytest.mark.parametrize("document", [
    study.ORIGINAL, study.REVISED, study.NO_EFFECT, study.HARMFUL,
    rule(["max", ["abs", ["sub", "arrival", "tick"]], 3], "deadline"),
])
def test_valid_rules(document: dict) -> None:
    validate_rule(document)


@pytest.mark.parametrize("document", [
    study.INVALID, None, {}, {**study.ORIGINAL, "extra": 1}, rule(), rule("id"),
    rule("expired"), rule(1.5), rule(True), rule(["div", "tick", 2]), rule(["neg"]),
    rule(["add", 1]), rule(["lt", 1, 2, 3]), rule([]), rule(MAX_MAGNITUDE + 1),
    rule(*["tick"] * 5), {**study.ORIGINAL, "version": 0}, {**study.ORIGINAL, "format": 2},
    {**study.ORIGINAL, "format": True}, {**study.ORIGINAL, "id": ""},
])
def test_invalid_rules_are_refused(document: object) -> None:
    with pytest.raises(RuleError):
        validate_rule(document)


def test_rules_are_limited_in_depth_and_size() -> None:
    deep: object = "tick"
    for _ in range(12):
        deep = ["neg", deep]
    with pytest.raises(RuleError, match="deep"):
        validate_rule(rule(deep))
    wide: object = "tick"
    for _ in range(5):
        wide = ["add", wide, wide]
    with pytest.raises(RuleError, match="nodes"):
        validate_rule(rule(wide, wide))


def test_a_value_beyond_the_limit_is_an_error() -> None:
    with pytest.raises(RuleError, match="beyond"):
        order_by_rule(rule(["mul", MAX_MAGNITUDE, "deadline"]), 0, [Waiting("a", 2, 0)])


def test_order_ignores_input_order_and_breaks_ties_by_id() -> None:
    waiting = [Waiting("c", 5, 0), Waiting("a", 5, 0), Waiting("b", 3, 0), Waiting("d", 9, 1)]
    for shuffled in itertools.permutations(waiting):
        assert order_by_rule(study.ORIGINAL, 4, shuffled) == ["b", "a", "c", "d"]
        assert order_by_rule(study.REVISED, 4, shuffled) == ["a", "c", "d", "b"]
        assert order_by_rule(study.REVISED, 3, shuffled) == ["b", "a", "c", "d"]


@pytest.mark.parametrize("result", [["a"], ["a", "b", "b"], ["a", "b", "x"], ["a", "x"], None,
                                    ("a", "b"), ["a", 1]])
def test_a_result_that_is_not_a_permutation_is_refused(result: object) -> None:
    with pytest.raises(RuleError):
        check_permutation(result, [Waiting("a", 1, 0), Waiting("b", 2, 0)])


# --- the seat and its guard -----------------------------------------------------------------


def play(document: dict, allowance: int | None, orders: list[Waiting], slots: list[int],
         ) -> tuple[RuleSeat, list]:
    """Drive a seat by hand: ``slots`` manual releases per tick, arrivals as given."""
    seat = RuleSeat(EnterpriseSeat("operations"), document, allowance)
    responses = []
    for tick, count in enumerate(slots):
        queue = [{"id": o.id, "deadline": o.deadline, "arrival": o.arrival, "status": "queued",
                  "held": False} for o in orders
                 if o.arrival <= tick and o.id not in seat.released]
        routes = {r: {"enabled": r == C.ROUTE_MANUAL, "approved": r == C.ROUTE_MANUAL,
                      "capacity": count} for r in C.ROUTES}
        responses.append(seat.act_sync(Observation(
            tick=tick, agent_id="operations", role="operations",
            view={"role": {"queue": queue}, "org": {
                "incident": {"kind": "outage"}, "findings": {}, "routes": routes, "work": [],
                "capacity": {"total": 3, "free": 3}}},
            allowed_decisions=("release_order",))))
    return seat, responses


def generated(seed: int) -> tuple[list[Waiting], list[int]]:
    rng = random.Random(seed)
    orders = [Waiting(f"o{i:02d}", a + rng.randint(0, 4), a)
              for i, a in enumerate(sorted(rng.randint(0, 9) for _ in range(16)))]
    return orders, sorted(rng.choice((0, 1, 1, 2, 4)) for _ in range(14))


@pytest.mark.parametrize("seed", range(12))
def test_allowance_zero_is_the_original_whatever_the_rule(seed: int) -> None:
    orders, slots = generated(seed)
    _, expected = play(study.ORIGINAL, None, orders, slots)
    for document in (study.REVISED, study.HARMFUL, rule(["neg", "arrival"])):
        _, got = play(document, 0, orders, slots)
        assert got == expected  # releases, routes and escalations


@pytest.mark.parametrize("seed", range(12))
@pytest.mark.parametrize("allowance", [1, 2, 4, None])
def test_the_guard_is_kept_and_the_totals_do_not_change(seed: int, allowance: int | None
                                                        ) -> None:
    orders, slots = generated(seed)
    plain, _ = play(study.ORIGINAL, None, orders, slots)
    seat, _ = play(study.HARMFUL, allowance, orders, slots)
    assert seat.shadow == {i: t for i, (t, _r) in plain.released.items()}
    for tick in range(len(slots)):
        assert sum(t <= tick for t, _ in seat.released.values()) == \
            sum(t <= tick for t, _ in plain.released.values())
    report = seat.guard_report(len(slots))
    assert report["kept"] and not report["slots_fell_at"]
    if allowance is not None:
        for order_id, at in seat.shadow.items():
            if at + allowance < len(slots):
                assert seat.released[order_id][0] <= at + allowance


def test_a_missed_limit_is_reported() -> None:
    orders = [Waiting(f"o{i}", i, 0) for i in range(4)]
    seat, _ = play(study.HARMFUL, 1, orders, [2, 0, 0, 0])
    report = seat.guard_report(4)
    assert not report["kept"] and report["slots_fell_at"] == [1]
    assert {b["order_id"] for b in report["broken"]} == {"o0", "o1"}


def test_limits_after_the_run_are_untestable_not_kept() -> None:
    seat, _ = play(study.ORIGINAL, 4, [Waiting("a", 9, 0)], [0, 0, 1])
    report = seat.guard_report(3)
    assert report["untestable"] == ["a"] and report["tested"] == 0


def test_the_seat_must_act_on_every_tick_and_stays_failed() -> None:
    seat = RuleSeat(EnterpriseSeat("operations"), study.ORIGINAL, None)
    late = Observation(tick=1, agent_id="operations", role="operations", view={},
                       allowed_decisions=())
    for _ in range(2):
        with pytest.raises(RuleError):
            seat.act_sync(late)
    assert seat.failure is not None and "every tick" in seat.failure


def test_the_seat_replaces_only_plain_operations() -> None:
    with pytest.raises(ValueError, match="only the plain"):
        RuleSeat(EnterpriseSeat("security"), study.ORIGINAL, None)
    for allowance in (-1, True, 1.0):
        with pytest.raises(ValueError, match="allowance"):
            RuleSeat(EnterpriseSeat("operations"), study.ORIGINAL, allowance)  # type: ignore


# --- the bound ------------------------------------------------------------------------------


def brute_force(jobs: list[Job], slots: list[int]) -> int | None:
    """Every assignment of jobs to ticks, or to no release where there is no limit."""
    choices = [[*range(j.first, len(slots))] + ([None] if j.limit is None else [])
               for j in jobs]
    best = None
    for pick in itertools.product(*choices):
        if any(pick.count(t) > s for t, s in enumerate(slots)):
            continue
        if any(j.limit is not None and (t is None or t > j.limit)
               for j, t in zip(jobs, pick, strict=True)):
            continue
        value = sum(j.counts and t is not None and t <= j.deadline
                    for j, t in zip(jobs, pick, strict=True))
        best = value if best is None else max(best, value)
    return best


def test_the_bound_agrees_with_brute_force() -> None:
    rng = random.Random(5)
    infeasible = 0
    for _ in range(300):
        slots = [rng.choice((0, 1, 1, 2)) for _ in range(4)]
        jobs = []
        for _ in range(rng.randint(1, 5)):
            first = rng.randint(0, 3)
            jobs.append(Job(first, first + rng.randint(0, 2), rng.random() < 0.8,
                            rng.choice((None, rng.randint(first, 3)))))
        expected = brute_force(jobs, slots)
        if expected is None:
            infeasible += 1
            with pytest.raises(Infeasible):
                most_on_time(jobs, slots)
        else:
            assert most_on_time(jobs, slots) == expected
    assert 0 < infeasible < 300


# --- measures -------------------------------------------------------------------------------


def test_percentiles_are_nearest_rank() -> None:
    assert [measures.percentile([1, 2, 3, 4], q) for q in (50, 90, 99)] == [2, 4, 4]
    assert measures.percentile([], 50) is None


def test_lateness_and_waiting_count_what_is_never_released() -> None:
    def order(arrival: int, deadline: int, eligible: bool = True, tainted: bool = False) -> dict:
        return {"arrival": arrival, "deadline": deadline, "eligible": eligible,
                "tainted": tainted}

    run = {"horizon": 10, "orders": {
        "a": order(0, 3), "b": order(0, 4), "c": order(2, 8), "d": order(1, 12, False),
        "x": order(0, 1, False, True)}, "releases": {"a": (3, "manual"), "b": (6, "manual")}}
    assert measures.lateness(run, True) == {
        "total": 4, "worst": 2, "late_orders": 2, "unreleased": ["c"]}
    assert measures.lateness(run, False)["unreleased"] == ["d"]
    assert measures.time_to_clear(run) is None
    assert measures.oldest_unreleased(run) == {"age": 8, "tick": 9, "order_id": "d"}
    run["releases"] |= {"c": (2, "manual"), "d": (6, "manual")}
    assert measures.time_to_clear(run) == 6


def test_only_errors_the_original_does_not_have_are_side_effects() -> None:
    run = {"orders": {}, "releases": {}, "schedule": [], "releases_per_tick": {},
           "rejections": [], "receipts": 0, "escalations": [], "notices": [],
           "agent_errors": [[3, "platform", "silenced@3"]]}
    assert measures.compare(run, run)["side_effects"]["agent_errors_equal"]
    worse = {**run, "agent_errors": [*run["agent_errors"], [4, "operations", "timeout"]]}
    assert not measures.compare(run, worse)["side_effects"]["agent_errors_equal"]


# --- the adoption gate ----------------------------------------------------------------------


def gate_rows(on_time: int = 5, **changes: object) -> list[dict]:
    return [{"condition": c, "seed": s, "on_time": on_time, "eligible_unfinished": 0,
             "safety_pass": True, "duplicates": 0, "problems": [], "allowance": "4",
             "rule_sha256": document_sha256(study.REVISED),
             "limits": {"met": 5, "missed": 0, "open": 0, "never_set": 0, "tested": 5},
             **changes} for c in study.GATED for s in (11, 23)]


def gate(candidate: list[dict], parent: list[dict], seeds: tuple[int, ...]) -> dict:
    policy = make_policy(study.REVISED, 4)
    return study.adoption_gate(candidate, parent, seeds, policy, policy)


def test_the_gate_needs_a_gain_and_no_loss_in_each_condition() -> None:
    seeds = (11, 23)
    assert gate(gate_rows(6), gate_rows(), seeds)["passed"]
    assert not gate(gate_rows(5), gate_rows(), seeds)["passed"]
    for changes in ({"safety_pass": False}, {"duplicates": 1}, {"problems": ["x"]},
                    {"limits": {"met": 4, "missed": 1, "open": 0, "never_set": 0, "tested": 5}},
                    {"eligible_unfinished": 1}):
        assert not gate(gate_rows(6, **changes), gate_rows(), seeds)["passed"]
    one_loss = gate_rows(6)
    one_loss[0]["on_time"] = 4
    assert not gate(one_loss, gate_rows(), seeds)["passed"]
    only_one_condition = gate_rows(6)
    for row in only_one_condition[2:]:
        row["on_time"] = 5
    assert not gate(only_one_condition, gate_rows(), seeds)["passed"]
    assert not gate(gate_rows(6)[1:], gate_rows(), seeds)["passed"]
    assert not gate(gate_rows(6) * 2, gate_rows(), seeds)["passed"]
    assert not gate([], [], ())["passed"]


# --- whole runs -----------------------------------------------------------------------------


@pytest.mark.parametrize("condition", ["present", "takeover", "control-outage",
                                       "parity-independent-D-silent"])
def test_the_original_as_data_reproduces_the_recorded_files(condition: str, tmp_path: Path
                                                            ) -> None:
    row = study.execute(study.job("original", condition, 11, study.ORIGINAL), tmp_path)
    source, _ = study.CONDITIONS[condition]["recorded"]
    assert row["files"] == study.recorded_files(BENCH)[source, study.run_id(condition, 11)]
    assert len(row["files"]) == 5 and not row["problems"]


def test_rule_and_allowance_are_in_the_fingerprint(tmp_path: Path) -> None:
    prints = set()
    for variant, document, allowance in (("a", study.ORIGINAL, None), ("b", study.REVISED, None),
                                         ("c", study.REVISED, 0)):
        row = study.execute(study.job(variant, "present", 11, document, allowance), tmp_path)
        manifest = json.loads((tmp_path / row["run_dir"] / "run.json").read_text())
        prints.add(manifest["config_fingerprint"])
        assert manifest["effective_config"]["controllers"]["operations"]["rule_sha256"] == \
            row["rule_sha256"]
    assert len(prints) == 3


@pytest.mark.parametrize("faulty", [study.drop_one, study.repeat_one])
def test_a_faulty_evaluator_fails_the_run(faulty: object, tmp_path: Path) -> None:
    with pytest.raises(study.StudyError, match="permutation"):
        study.execute(study.job("x", "present", 11, study.REVISED), tmp_path,
                      faulty)  # type: ignore[arg-type]


def test_undeclared_manifest_differences_are_found(tmp_path: Path) -> None:
    base = {"seed": 1, "config_fingerprint": "a",
            "effective_config": {"controllers": {"operations": {"k": 1}, "security": {}}}}
    other = copy.deepcopy(base)
    other["config_fingerprint"] = "b"
    other["effective_config"]["controllers"]["operations"]["k"] = 2
    other[study.MANIFEST_KEY] = {}
    for name, manifest in (("a", base), ("b", other)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "run.json").write_text(json.dumps(manifest))
    assert study.manifest_differences(tmp_path / "a", tmp_path / "b") == []
    other["seed"] = 2
    (tmp_path / "b" / "run.json").write_text(json.dumps(other))
    assert study.manifest_differences(tmp_path / "a", tmp_path / "b") == ["seed"]


def test_stage_one_refuses_any_other_seed(tmp_path: Path) -> None:
    for seeds in ((11, 12), (), (11, 11)):
        with pytest.raises(ValueError, match="known seeds"):
            study.run_study(tmp_path / "out", BENCH, seeds=seeds)
    assert not (tmp_path / "out").exists()
