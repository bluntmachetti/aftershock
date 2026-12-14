"""A promoted policy keeps its waiting limit, and limits nobody could check do not pass."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from aftershock.playbooks import PlaybookRegistry, document_sha256
from aftershock.studies.release_order import stage2, study
from aftershock.studies.release_order.__main__ import main
from aftershock.studies.release_order.limits import (
    GROUPS,
    count_groups,
    describe_limits,
    limit_groups,
    limit_problems,
)
from aftershock.studies.release_order.policy import (
    UNRESTRICTED,
    make_policy,
    policy_parts,
    validate_policy,
)
from aftershock.studies.release_order.rules import RuleError, validate_rule

RULE_SHA256 = "5a18e8484864e40ca29513b276154d246eecea1c5694e95f8edd1c8432d9568d"
RECORDED = Path(__file__).resolve().parents[1] / "bench" / "studies" / "order-release-rule"


# --- the policy document --------------------------------------------------------------------


def test_a_policy_is_the_rule_and_its_limit_under_one_hash() -> None:
    policy = make_policy(study.REVISED, 4)
    assert policy_parts(policy) == (study.REVISED, 4)
    assert document_sha256(policy["rule"]) == RULE_SHA256  # the rule's own hash is unchanged
    hashes = {document_sha256(make_policy(study.REVISED, w)) for w in (0, 1, 4, None)}
    assert len(hashes | {RULE_SHA256}) == 5
    assert make_policy(study.REVISED, None)["waiting_allowance"] == UNRESTRICTED
    assert policy_parts(make_policy(study.REVISED, None)) == (study.REVISED, None)


@pytest.mark.parametrize("change", [
    {"waiting_allowance": None}, {"waiting_allowance": -1}, {"waiting_allowance": True},
    {"waiting_allowance": 4.0}, {"waiting_allowance": "4"}, {"policy_format": 2},
    {"policy_format": True}, {"rule": study.INVALID}, {"rule": None}, {"extra": 1},
])
def test_malformed_policies_are_refused(change: dict) -> None:
    with pytest.raises(RuleError):
        validate_policy({**make_policy(study.REVISED, 4), **change})


def test_a_policy_without_a_limit_is_refused() -> None:
    with pytest.raises(RuleError, match="bare rule"):
        validate_policy(study.REVISED)
    policy = make_policy(study.REVISED, 4)
    del policy["waiting_allowance"]
    with pytest.raises(RuleError, match="exactly the keys"):
        validate_policy(policy)
    with pytest.raises(RuleError, match="bare rule"):
        PlaybookRegistry(validate_policy).create(study.REVISED, None, "t")


# --- reloading ------------------------------------------------------------------------------


def save(path: Path, document: dict[str, Any], validate: Any = validate_policy) -> str:
    registry = PlaybookRegistry(validate)
    sha = registry.create(document, None, "t")
    registry.propose(sha)
    registry.promote(sha, "t")
    path.write_text(registry.dumps(), encoding="utf-8")
    return sha


def run_active(path: Path, sha: str, out: Path, *more: str) -> int:
    return main(["run-active", "--registry", str(path), "--sha256", sha, "--condition",
                 "present", "--seed", "11", "--out", str(out), *more])


@pytest.mark.parametrize(("allowance", "shown"), [(4, "4"), (None, UNRESTRICTED)])
def test_reloading_runs_under_the_promoted_limit(
        allowance: int | None, shown: str, tmp_path: Path,
        capsys: pytest.CaptureFixture[str]) -> None:
    sha = save(tmp_path / "log.json", make_policy(study.REVISED, allowance))
    assert run_active(tmp_path / "log.json", sha, tmp_path / "out") == 0
    printed = json.loads(capsys.readouterr().out)
    direct = study.execute(study.job("direct", "present", 11, study.REVISED, allowance),
                           tmp_path)
    assert printed["waiting_allowance"] == direct["allowance"] == shown
    assert printed["files"] == direct["files"]
    (manifest,) = (tmp_path / "out").glob("*/*/run.json")
    assert json.loads(manifest.read_text())[study.MANIFEST_KEY]["waiting_allowance"] == shown


def test_the_limit_cannot_be_overridden_or_edited_on_reload(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "log.json"
    sha = save(path, make_policy(study.REVISED, 4))
    with pytest.raises(SystemExit):
        run_active(path, sha, tmp_path / "out", "--allowance", UNRESTRICTED)
    assert "--allowance" in capsys.readouterr().err
    data = json.loads(path.read_text())
    data["documents"][sha]["waiting_allowance"] = UNRESTRICTED
    path.write_text(json.dumps(data))
    with pytest.raises(study.StudyError, match="altered"):
        study.load_active(path, sha)
    assert not (tmp_path / "out").exists()


def test_a_log_that_promoted_a_bare_rule_is_refused(tmp_path: Path) -> None:
    """The format before the limit was part of the version."""
    sha = save(tmp_path / "log.json", study.REVISED, validate_rule)
    assert sha == RULE_SHA256
    with pytest.raises(RuleError, match="bare rule"):
        study.load_active(tmp_path / "log.json", sha)


# --- limits ---------------------------------------------------------------------------------


def test_every_order_is_in_one_group() -> None:
    shadow = {"early": 0, "met": 1, "late": 1, "lost": 2, "open": 7, "met-after": 8}
    released = {"early": 0, "met": 4, "late": 5, "met-after": 9, "extra": 3}
    groups = limit_groups([*shadow, "extra", "waits"], shadow, released, 3, 10)
    assert groups == {"met": ["early", "met", "met-after"], "missed": ["late", "lost"],
                      "open": ["open"], "never_set": ["extra", "waits"]}
    # The last tick of the run is inside it.
    assert limit_groups(["a"], {"a": 6}, {}, 3, 10)["missed"] == ["a"]
    sizes = count_groups(groups, shadow, 3, 10)
    assert sizes == {"met": 3, "missed": 2, "open": 1, "never_set": 2, "tested": 4}
    none = limit_groups([*shadow], shadow, released, None, 10)
    assert count_groups(none, shadow, None, 10) == {
        "met": 0, "missed": 0, "open": 0, "never_set": 6, "tested": 0}


def counts(met: int = 5, missed: int = 0, open_: int = 0, never_set: int = 0,
           tested: int | None = None) -> dict[str, int]:
    return {"met": met, "missed": missed, "open": open_, "never_set": never_set,
            "tested": met + missed if tested is None else tested}


BAD = [counts(met=0), counts(open_=1), counts(missed=1), counts(met=0, open_=3),
       counts(met=0, never_set=3), counts(tested=0)]


@pytest.mark.parametrize("bad", BAD)
def test_missed_open_and_untested_limits_are_problems(bad: dict) -> None:
    assert limit_problems(4, counts()) == limit_problems(4, counts(never_set=9)) == []
    assert limit_problems(4, bad)
    assert limit_problems(None, bad) == []
    assert describe_limits(None, bad) == "no limits set"
    assert "5 met" in describe_limits(4, counts())


# --- the adoption gate ----------------------------------------------------------------------

W4 = make_policy(study.REVISED, 4)
FREE = make_policy(study.REVISED, None)
ORIGINAL = make_policy(study.ORIGINAL, None)


def gate_rows(policy: dict, on_time: int, **changes: Any) -> list[dict[str, Any]]:
    rule, allowance = policy_parts(policy)
    return [{"condition": c, "seed": 11, "on_time": on_time, "eligible_unfinished": 0,
             "safety_pass": True, "duplicates": 0, "problems": [],
             "allowance": study.label(allowance), "rule_sha256": document_sha256(rule),
             "limits": counts(), **changes} for c in study.GATED]


def gate(rows: list[dict], policy: dict, parent: dict = ORIGINAL) -> dict[str, Any]:
    return study.adoption_gate(rows, gate_rows(parent, 5), (11,), policy, parent)


@pytest.mark.parametrize("bad", BAD)
def test_the_adoption_gate_fails_on_them(bad: dict) -> None:
    passed = gate(gate_rows(W4, 6), W4)
    assert passed["passed"] and passed["policy_sha256"] == document_sha256(W4)
    assert "5 met" in passed["inputs"][0]["limits"]
    assert not gate(gate_rows(W4, 6, limits=bad), W4)["passed"]


def test_an_unrestricted_policy_is_never_reported_as_having_met_limits() -> None:
    free = gate(gate_rows(FREE, 6, limits=counts(met=0, never_set=9)), FREE)
    assert free["passed"] and free["waiting_allowance"] == UNRESTRICTED
    assert {i["limits"] for i in free["inputs"]} == {"no limits set"}


def test_the_gate_judges_only_runs_of_the_two_policies() -> None:
    mixed = gate_rows(W4, 6)
    mixed[1]["allowance"] = UNRESTRICTED
    assert not gate(mixed, W4)["passed"]
    assert not gate(gate_rows(W4, 6), FREE)["passed"]
    assert not gate(gate_rows(FREE, 6), W4)["passed"]
    assert not gate(gate_rows(make_policy(study.HARMFUL, 4), 6), W4)["passed"]
    wrong_parent = study.adoption_gate(gate_rows(W4, 6), gate_rows(W4, 5), (11,), W4, ORIGINAL)
    assert not wrong_parent["passed"]


def test_the_gate_does_not_drop_or_loosen_a_limit() -> None:
    for looser in (FREE, make_policy(study.REVISED, 5)):
        refused = gate(gate_rows(looser, 6), looser, W4)
        assert refused["reasons"] == [
            f"the waiting limit is loosened from 4 to {looser['waiting_allowance']}"]
    tighter = make_policy(study.REVISED, 3)
    assert gate(gate_rows(tighter, 6), tighter, W4)["passed"]


def test_a_version_is_judged_against_the_policy_in_service() -> None:
    registry = PlaybookRegistry(validate_policy)
    original = registry.create(ORIGINAL, None, "t")
    registry.propose(original)
    with pytest.raises(study.StudyError, match="in service"):
        study.decide(registry, original, gate_rows(ORIGINAL, 5), [], (11,))
    registry.promote(original, "t")
    limited = registry.create(W4, original, "t")
    registry.propose(limited)
    assert study.decide(registry, limited, gate_rows(W4, 6), gate_rows(ORIGINAL, 5),
                        (11,))["passed"]
    free = registry.create(FREE, limited, "t")
    registry.propose(free)
    refused = study.decide(registry, free, gate_rows(FREE, 7), gate_rows(W4, 6), (11,))
    assert refused["reasons"] == ["the waiting limit is loosened from 4 to unrestricted"]
    assert registry.active() == limited and registry.status(free) == "rejected"
    # Rolling back a child of the original would restore the original, which has no limit.
    tighter = make_policy(study.REVISED, 3)
    stray = registry.create(tighter, original, "t")
    registry.propose(stray)
    with pytest.raises(study.StudyError, match="not created from the policy in service"):
        study.decide(registry, stray, gate_rows(tighter, 7), gate_rows(W4, 6), (11,))
    assert registry.active() == limited and registry.status(stray) == "candidate"


def test_a_forced_policy_is_then_judged_on_its_results() -> None:
    for on_time, passed in ((6, True), (4, False)):
        result = study.adoption_gate(gate_rows(FREE, on_time), gate_rows(W4, 5), (11,), FREE,
                                     W4, in_service=True)
        assert result["passed"] is passed


def test_a_limit_too_long_to_act_does_not_pass(tmp_path: Path) -> None:
    policy = make_policy(study.REVISED, study.HORIZON)

    def runs(variant: str, document: dict) -> list[dict[str, Any]]:
        return [study.execute(study.job(variant, c, 11, *policy_parts(document)), tmp_path)
                for c in study.GATED]

    rows = runs("long", policy)
    assert all(r["limits"]["met"] and not r["limits"]["tested"] for r in rows)
    result = study.adoption_gate(rows, runs("original", ORIGINAL), (11,), policy, ORIGINAL)
    assert len(result["reasons"]) == 2 and all("tested" in r for r in result["reasons"])


# --- stage 2 --------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", BAD)
def test_stage_two_fails_on_them_in_a_gated_condition_only(bad: dict) -> None:
    def summary(condition: str) -> dict[str, dict[str, Any]]:
        return stage2.limit_summary([
            {"condition": study.GATED[0], "seed": 1, "limits": counts()},
            {"condition": condition, "seed": 2, "limits": bad},
            {"condition": condition, "seed": 3, "crashed": "x"}])

    gated = summary(study.GATED[1])
    assert stage2.with_limits("pass", gated) == "fail"
    assert stage2.with_limits("invalid", gated) == "invalid"
    assert "seed 2" in gated[study.GATED[1]]["problems"][0]
    reported = summary(stage2.REPORTED[0])
    assert stage2.with_limits("pass", reported) == "pass"
    assert reported[stage2.REPORTED[0]]["problems"]


@pytest.mark.parametrize("spoiled", [None, study.GATED[1]])
def test_a_whole_stage_two_run_fails_and_says_so_on_an_open_limit(
        spoiled: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def finished(cells: Any, *_: Any) -> list[dict[str, Any]]:
        lateness = {"lateness": {"total": 1, "worst": 1}}
        return [{"condition": c, "seed": s, "distrust": [], "eligible": 100,
                 "original_on_time": 50, "on_time": 60 if c in study.GATED else 50,
                 "unsafe": False, "original_unsafe": False, "eligible_unfinished": 0,
                 "original_eligible_unfinished": 0, "missed_limits": [], "slots_fell_at": [],
                 "candidates_expired": 0, "files_identical": True, "to_late": [],
                 "measures": lateness, "original_measures": lateness, "releases": {},
                 "limits": counts(open_=int(c == spoiled))} for c, s in cells]

    monkeypatch.setattr(stage2, "run_all", finished)
    seeds = tmp_path / "seeds.json"
    seeds.write_text(json.dumps({"seeds": [11, 23], "set": "t", "salt": "0"}))
    now = stage2.identity()
    result = stage2.run_stage2(
        tmp_path / "out", [(seeds, hashlib.sha256(seeds.read_bytes()).hexdigest())],
        code=now["code_sha256"], rule=now["rule_sha256"], allowance=4, rehearsal=True)
    lines = stage2.report_lines(result)
    flagged = [line for line in lines if line.startswith("LIMITS:")]
    noted = [line for line in lines if "BUT its waiting limits" in line]
    assert result["overall"] == ("fail" if spoiled else "pass")
    assert (len(flagged), len(noted)) == ((2, 1) if spoiled else (0, 0))


def test_a_run_that_ends_too_early_has_open_limits(tmp_path: Path) -> None:
    row = study.execute(study.job("x", "no-takeover", 11, study.REVISED, 4), tmp_path)
    guard, limits = row["guard"], row["limits"]
    assert guard["kept"] and limits["missed"] == 0  # nothing broken, and yet:
    assert limits["open"] > 0 and limits["never_set"] > 0
    assert guard["tested"] + len(guard["untestable"]) == limits["met"] + limits["open"]
    assert limits["tested"] == guard["tested"]
    assert sum(limits[name] for name in GROUPS) == len(row["queue"]["first_seen"])


# --- what the report says about the recorded run --------------------------------------------


def test_the_report_states_the_recorded_limits_and_cost_without_gain() -> None:
    text = " ".join((RECORDED / "RESULTS.md").read_text(encoding="utf-8").split())
    cells = json.loads((RECORDED / "cells.json").read_text(encoding="utf-8"))

    def of(*conditions: str) -> list[dict[str, Any]]:
        return [r for r in cells if r["condition"] in conditions]

    def late(r: dict[str, Any]) -> int:
        return r["measures"]["lateness"]["total"] - r["original_measures"]["lateness"]["total"]

    for condition in study.GATED:
        assert sum(r["guard"]["tested"] for r in of(condition)) == 24_298
        assert not any(r["guard"]["untestable"] for r in of(condition))
    assert "all 24,298 limits" in text
    assert sum(r["guard"]["tested"] for r in of(*stage2.CONTROLS)) == 11_063
    assert "11,063" in text
    reported = of(*stage2.REPORTED)
    assert sum(r["guard"]["tested"] for r in reported) == 2_100
    assert sum(len(r["guard"]["untestable"]) for r in reported) == 240
    # Not released in both runs: those the original left, and those the rule left open.
    assert sum(len(r["extra_wait"]["not_released_in_both"]) for r in reported) - 1_289 == 190
    assert 2_100 + 240 - 190 == 2_150
    assert sum(r["original_measures"]["unfinished_total"] for r in reported) == 1_289
    for words in ("2,150 limits were met", "190 were still open", "1,289 orders"):
        assert words in text

    gated = of(*study.GATED)
    no_gain = [sum(late(r) > 0 and r["on_time"] == r["original_on_time"] for r in of(c))
               for c in study.GATED]
    assert no_gain == [62, 13]
    assert sum(late(r) > 0 for r in gated) == 731 and not any(late(r) < 0 for r in gated)
    assert ("In 75 of 800 comparisons (62 of 400 with the owner present, 13 of 400 with a "
            "takeover) total lateness rose and no extra order was on time. Total lateness "
            "rose in 731 of 800 and fell in none.") in text
