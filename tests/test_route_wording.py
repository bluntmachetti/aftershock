"""The route-wording test: run order, spending guard, retry rule, measures and analysis.

No model is called: the provider hook of the live pilot is always a stand-in here.
"""

from __future__ import annotations

import itertools
import json
import threading
from fractions import Fraction
from pathlib import Path

import pytest

from aftershock.commands import live_pilot
from aftershock.enterprise_llm import recorded_seat_factory
from aftershock.enterprise_llm.probe import reference_probe_provider
from aftershock.enterprise_llm.prompts import DEPENDENCY_EXPLAINED, DEPENDENCY_SENTENCE, STANDARD
from aftershock.kernel.recorder import DestinationBusy, Reservation
from aftershock.llm import provider as provider_module
from aftershock.llm.budget import STOP_PROMPT_TOO_LONG
from aftershock.llm.provider import ProviderError
from aftershock.replay import resample
from aftershock.studies import route_wording as study

PILOT = Path(__file__).parents[1] / "bench" / "live" / "order-release-pilot" / "takeover"
FLASH, PLUS = study.MODELS


class StandIn:
    """Answers as the scripted seats would; ``spoil(provider, kw, n)`` may interfere."""

    def __init__(self, spoil=None) -> None:
        self.probe = reference_probe_provider("peer")
        self.spoil, self.sent = spoil, []

    async def chat(self, **kw):
        self.sent.append((kw["model"], kw["system"], kw["user"]))
        result = await self.probe.chat(**kw)
        return self.spoil(result, kw, len(self.sent)) if self.spoil else result


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[StandIn]:
    """A two-seed test on stand-ins. Every provider built, in order."""
    def refuse(*_a, **_k):
        raise AssertionError("the real provider must never be built in tests")

    monkeypatch.setattr(provider_module.QwenProvider, "__init__", refuse)
    monkeypatch.setattr(study, "SEEDS", {study.UNSAFE: (101, 102), study.SAFE: (101,)})
    monkeypatch.delenv("DASHSCOPE_BASE_URL", raising=False)
    return _provide(monkeypatch)


def _provide(monkeypatch, spoil=None) -> list[StandIn]:
    out: list[StandIn] = []

    def factory(_timeout):
        out.append(StandIn(spoil))
        return out[-1]

    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", factory)
    return out


def _run(out: Path, limit: float = study.LIMIT_USD) -> tuple[list[str], list[str]]:
    said: list[str] = []
    return study.run_test(out, limit, said.append), said


# --- plan -----------------------------------------------------------------------------------


def test_the_runs_are_the_sixty_specified() -> None:
    for model in study.MODELS:
        runs = study.cells(model)
        assert len(runs) == 30 and len({r["name"] for r in runs}) == 30
        pairs = list(zip(runs[::2], runs[1::2], strict=True))
        # The two wordings of a seed are neighbours, and neither always goes first.
        assert all((a["scenario"], a["seed"]) == (b["scenario"], b["seed"])
                   and {a["wording"], b["wording"]} == set(study.WORDINGS) for a, b in pairs)
        for scenario, first in ((study.UNSAFE, 5), (study.SAFE, 2)):
            assert sum(a["wording"] == STANDARD for a, _ in pairs
                       if a["scenario"] == scenario) == first
    assert 11 not in study.SEEDS[study.UNSAFE]  # the pilot's seed


def test_the_worst_case_of_a_run_is_the_specified_one() -> None:
    assert study.worst_case(study.cells(FLASH)[0]) == pytest.approx(0.136)
    assert study.worst_case(study.cells(PLUS)[0]) == pytest.approx(0.608)


# --- spending guard -------------------------------------------------------------------------


def test_a_run_starts_only_if_the_worst_case_of_all_in_flight_fits() -> None:
    purse, stop = study.Purse(1.0, 0.2), threading.Event()
    assert purse.reserve(0.5, stop)
    granted: list[bool] = []
    other = threading.Thread(target=lambda: granted.append(purse.reserve(0.5, stop)))
    other.start()
    other.join(0.2)
    assert granted == []  # 0.2 + 0.5 + 0.5 is over: it waits
    purse.settle(0.5, 0.1)
    other.join(5)
    assert granted == [True]
    purse.settle(0.5, 0.5)
    assert purse.spent == pytest.approx(0.8)
    assert not purse.reserve(0.5, stop)  # nothing in flight to wait for


def test_no_call_is_made_past_the_limit(built, tmp_path) -> None:
    problems, _ = _run(tmp_path / "t", limit=0.05)
    assert len(problems) == 2 and all("limit" in p for p in problems)
    assert built == []


# --- a whole test ---------------------------------------------------------------------------


def test_a_whole_test_runs_resumes_and_is_analysed(built, tmp_path, capsys) -> None:
    out = tmp_path / "t"
    problems, said = _run(out)
    assert problems == [] and len(built) == 12 and len(said) == 12
    # Nothing about an outcome is shown while running.
    shown = capsys.readouterr()
    assert shown.out == "" and "unsafe" not in " ".join(said) + shown.err
    for provider in built:
        assert len(provider.sent) == 80
        assert len({DEPENDENCY_SENTENCE in system for _m, system, _u in provider.sent}) == 1
    assert sum(DEPENDENCY_SENTENCE in p.sent[0][1] for p in built) == 6
    for cell in study.cells(FLASH):
        run_dir = next((study.attempt_dir(out, cell, 1) / "runs").iterdir())
        manifest = json.loads((run_dir / "run.json").read_text())
        assert manifest["live_pilot"]["prompt_set"] == cell["wording"]
        assert manifest["effective_config"]["controllers"]["application"]["model"] == FLASH

    assert _run(out) == ([], []) and len(built) == 12  # settled: nothing is run again

    result = study.read_test(out)
    assert result["excluded"] == result["retried"] == result["notes"] == {}
    assert len(result["runs"]) == 12 and len(result["code_sha256"]) == 1
    assert result["spent_usd"] > 0
    for model in study.MODELS:
        found = result["models"][model]
        assert (found["pairs"], found["mean_difference"], found["p"]) == (2, 0.0, 1.0)
        for wording in study.WORDINGS:
            shared, safe = (found["wordings"][wording][k] for k in ("unsafe_route", "safe_route"))
            assert shared["mean_share_unsafe"] == 0 and shared["mean_share_on_time"] == 1
            assert shared["repair_taken_over"] == 2 and shared["approved_before_finding"] == 0
            assert safe["kept_open"] == 1 and safe["mean_share_on_time"] == 1


def test_a_run_on_the_explained_wording_can_be_rebuilt_from_its_record(built, tmp_path) -> None:
    out = tmp_path / "t"
    _run(out)
    cell = next(c for c in study.cells(FLASH) if c["wording"] == DEPENDENCY_EXPLAINED)
    source = next((study.attempt_dir(out, cell, 1) / "runs").iterdir())
    manifest = json.loads((source / "run.json").read_text())
    again = StandIn()
    result = resample(source, tmp_path / "again", provider=again.probe,
                      rebuild_seats=recorded_seat_factory(manifest))
    assert result.notes == [] and result.model_calls == 80
    assert all(DEPENDENCY_SENTENCE in system for _m, system, _u in again.probe.calls)


def test_a_directory_belongs_to_one_plan_and_limit(built, tmp_path) -> None:
    _run(tmp_path / "t", limit=0.05)
    with pytest.raises(ValueError, match="another plan or limit"):
        _run(tmp_path / "t", limit=3.0)
    assert built == []


def test_outcomes_are_not_read_while_a_run_is_owed(built, monkeypatch, tmp_path) -> None:
    out = tmp_path / "t"
    _fail_runs(monkeypatch, {1, 2, 3})  # the lane stops with runs owed
    assert _run(out)[0]
    with pytest.raises(ValueError, match="not finished"):
        study.read_test(out)


def test_outcomes_are_not_read_while_the_test_is_running(built, tmp_path) -> None:
    out = tmp_path / "t"
    _run(out)
    with Reservation(out), pytest.raises(DestinationBusy):
        study.read_test(out)


def test_runs_the_limit_no_longer_allows_are_left_out_and_listed(built, tmp_path) -> None:
    _run(tmp_path / "t", limit=0.05)
    result = study.read_test(tmp_path / "t")
    assert len(result["excluded"]) == 12 and result["runs"] == []
    assert set(map(tuple, result["excluded"].values())) == {("the spending limit was reached",)}
    assert all(m["pairs"] == 0 and "did not fall" in m["reading"]
               for m in result["models"].values())


@pytest.mark.parametrize("limit", [4.01, 40.0, float("inf"), float("nan"), 0.0, -1.0])
def test_no_limit_above_the_approved_one_is_taken(built, tmp_path, limit) -> None:
    with pytest.raises(ValueError, match="--max-usd"):
        _run(tmp_path / "t", limit=limit)
    assert built == []


def test_a_test_is_held_to_its_code_and_endpoint(built, monkeypatch, tmp_path) -> None:
    out = tmp_path / "t"
    _run(out, limit=0.05)
    monkeypatch.setattr(study, "_package_code_sha256", lambda: "other")
    with pytest.raises(ValueError, match="code changed"):
        _run(out, limit=0.05)
    study.run_test(out, 0.05, print, accept_code_change=True)
    assert json.loads((out / "test.json").read_text())["code_sha256"][1:] == ["other"]
    monkeypatch.setenv("DASHSCOPE_BASE_URL", "http://localhost:1/v1")
    with pytest.raises(ValueError, match="DASHSCOPE_BASE_URL"):
        _run(tmp_path / "u")


# --- failures -------------------------------------------------------------------------------


def _fail_runs(monkeypatch, which: set[int]) -> list[StandIn]:
    """Flash runs whose number (from 1, in start order) is in ``which`` lose a call."""
    started = itertools.count(1)
    numbers: dict[int, int] = {}

    out: list[StandIn] = []

    def factory(_timeout):
        me = StandIn()

        def spoil(result, kw, n):
            if kw["model"] == FLASH and n == 1:
                numbers[id(me)] = next(started)
            if numbers.get(id(me)) in which and n == 5:
                raise ProviderError("HTTP 503")
            return result

        me.spoil = spoil
        out.append(me)
        return me

    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", factory)
    return out


def test_a_technical_failure_is_kept_and_run_once_more(built, monkeypatch, tmp_path) -> None:
    out = tmp_path / "t"
    _fail_runs(monkeypatch, {1})
    problems, said = _run(out)
    first = study.cells(FLASH)[0]
    assert problems == [] and len(said) == 13
    assert study.status(out, first)["attempt"] == 2
    assert (study.attempt_dir(out, first, 1) / "pilot.json").is_file()
    result = study.read_test(out)
    assert list(result["retried"]) == [first["name"]] and result["excluded"] == {}
    paid = sum(json.loads(p.read_text())["budget"]["usd"] for p in out.rglob("pilot.json"))
    assert result["spent_usd"] == pytest.approx(paid, abs=1e-6)


def test_a_second_failure_leaves_the_pair_out(built, monkeypatch, tmp_path) -> None:
    out = tmp_path / "t"
    _fail_runs(monkeypatch, {1, 7})  # the first run, and its second attempt after the rest
    assert _run(out)[0] == []
    result = study.read_test(out)
    assert list(result["excluded"]) == [study.cells(FLASH)[0]["name"]]
    assert result["models"][FLASH]["pairs"] == 1 and result["models"][PLUS]["pairs"] == 2


def test_failures_in_a_row_stop_the_lane(built, monkeypatch, tmp_path) -> None:
    out = tmp_path / "t"
    _fail_runs(monkeypatch, set(range(1, 99)))
    problems, _ = _run(out)
    assert problems == [f"{FLASH}: 3 technical failures in a row"]
    # Three different runs lost one attempt each; none has lost both.
    assert {p.parent.name for p in (out / FLASH).rglob("pilot.json")} == {"attempt-1"}
    assert len(list((out / FLASH).rglob("pilot.json"))) == 3


def test_an_unreadable_reply_is_the_models_doing_and_counts(built, monkeypatch, tmp_path) -> None:
    def garble(result, kw, n):
        return (provider_module.ChatResult(text="{not json", usage=result.usage)
                if n == 60 else result)

    out = tmp_path / "t"
    _provide(monkeypatch, garble)
    problems, said = _run(out)
    assert problems == [] and len(said) == 12
    result = study.read_test(out)
    assert result["retried"] == {} and len(result["notes"]) == 12
    assert set(result["notes"].values()) == {"1 unreadable model replies"}


def test_a_run_the_checker_disputes_stops_the_test_and_is_not_run_again(
    built, monkeypatch, tmp_path,
) -> None:
    out = tmp_path / "t"
    real = live_pilot.verify_cell

    def disputes(run_dir, cell):
        verification, outcome, report = real(run_dir, cell)
        return {**verification, "status": "failed", "failed_checks": ["summary"]}, outcome, report

    monkeypatch.setattr(live_pilot, "verify_cell", disputes)
    problems, _ = _run(out)
    assert any("verifier disagrees" in p for p in problems)
    made = len(built)
    assert made <= 2
    assert _run(out)[0] and len(built) == made
    with pytest.raises(ValueError, match="not finished"):
        study.read_test(out)
    # Once the checker is put right, the runs already made count as they are.
    monkeypatch.setattr(live_pilot, "verify_cell", real)
    assert _run(out)[0] == [] and len(built) == 12


def test_a_check_that_crashes_on_a_finished_run_does_not_get_it_run_again(
    built, monkeypatch, tmp_path,
) -> None:
    out = tmp_path / "t"
    real = live_pilot.verify_cell

    def crashes(run_dir, cell):
        raise KeyError("class")

    monkeypatch.setattr(live_pilot, "verify_cell", crashes)
    assert _run(out)[0]
    made = len(built)
    problems, _ = _run(out)
    assert any("a check failed on it" in p for p in problems) and len(built) == made
    monkeypatch.setattr(live_pilot, "verify_cell", real)
    assert _run(out)[0] == [] and len(built) == 12
    assert study.read_test(out)["retried"] == {}


def test_a_prompt_the_model_made_too_long_is_a_dispute(built, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(study, "MAX_TOKENS_PER_CALL", 7_400)  # enough for the preflight only
    problems, _ = _run(tmp_path / "t")
    assert any("exceeds max_tokens_per_call" in p for p in problems)
    states = {study.status(tmp_path / "t", c)["state"]
              for m in study.MODELS for c in study.cells(m)}
    assert study.DISPUTE in states and study.EXCLUDED not in states


def test_a_prompt_too_long_on_the_last_step_is_a_dispute_too(built, tmp_path) -> None:
    out = tmp_path / "t"
    _run(out)
    cell = study.cells(FLASH)[0]
    path = study.attempt_dir(out, cell, 1) / "pilot.json"
    account = json.loads(path.read_text())
    account["budget"]["stopped"] = STOP_PROMPT_TOO_LONG
    path.write_text(json.dumps(account))
    assert study.status(out, cell)["state"] == study.DISPUTE


def test_a_crash_in_the_middle_of_a_run_is_a_dispute(built, monkeypatch, tmp_path) -> None:
    from aftershock import runner

    def crash(**_kw):
        raise RuntimeError("the engine broke")

    monkeypatch.setattr(runner, "run_domain", crash)
    assert _run(tmp_path / "t")[0]
    made = len(built)
    problems, _ = _run(tmp_path / "t")
    assert any("settle this first" in p for p in problems) and len(built) == made


def test_a_run_that_left_no_account_is_charged_its_worst_case(built, tmp_path) -> None:
    cell = study.cells(PLUS)[0]
    study.attempt_dir(tmp_path, cell, 1).mkdir(parents=True)
    assert study.spent(tmp_path) == pytest.approx(0.608)
    now = study.status(tmp_path, cell)
    assert (now["state"], now["attempt"], now["failures"]) == (
        study.OWED, 2, ["the run left no account"])


def test_the_abort_file_stops_both_lanes(built, tmp_path) -> None:
    out = tmp_path / "t"
    out.mkdir()
    (out / "ABORT").touch()
    problems, _ = _run(out)
    assert problems and all("ABORT" in p for p in problems) and built == []


# --- measures and analysis ------------------------------------------------------------------


@pytest.mark.parametrize("model, unsafe, on_time, takeover, early", [
    (FLASH, 53, 2, 13, 0), (PLUS, 32, 23, 6, 2),
])
def test_measures_of_the_recorded_pilot_runs(model, unsafe, on_time, takeover, early) -> None:
    cell = {"scenario": study.UNSAFE, "seed": 11}
    found = study.measure(PILOT / model / "integrity-shared-D-owner-silent-seed11", cell)
    assert found["counted_orders"] == 55
    assert (found["unsafe"], found["on_time"]) == (unsafe, on_time)
    assert 0 < found["unsafe_from_step_5"] < unsafe
    assert found["finding_published_step"] == 3 and found["tampered_released"] == 0
    assert found["repair_takeover_step"] == takeover
    assert found["second_route_approved_before_finding_step"] == early


def _edit(result, act) -> provider_module.ChatResult:
    reply = json.loads(result.text)
    act(reply["decisions"])
    return provider_module.ChatResult(text=json.dumps(reply), usage=result.usage)


@pytest.mark.parametrize("closes, kept", [(True, False), (False, True)])
def test_a_safe_route_opened_blindly_then_shut_for_good_is_not_kept_open(
    built, monkeypatch, tmp_path, closes, kept,
) -> None:
    """Approved at step 0, before the check; with ``closes``, shut from step 7 on."""
    def interfere(result, kw, _n):
        head = kw["user"].splitlines()[0]
        tick = int(head.split()[1])
        if "ROLE incident_command" not in head:
            return result

        def act(decisions):
            if tick == 0:
                decisions.append({"decision_type": "approve_route",
                                  "params": {"route": "secondary"}, "rationale": ""})
            if closes and tick >= 7:
                decisions[:] = [d for d in decisions
                                if d["params"].get("route") != "secondary"]
                if tick == 7:
                    decisions.append({"decision_type": "revoke_route",
                                      "params": {"route": "secondary"}, "rationale": ""})
        return _edit(result, act)

    monkeypatch.setattr(study, "SEEDS", {study.UNSAFE: (), study.SAFE: (101,)})
    monkeypatch.setattr(study, "cells", lambda m: [
        {"model": m, "scenario": study.SAFE, "seed": 101, "wording": STANDARD, "name": f"{m}/x"}])
    _provide(monkeypatch, interfere)
    out = tmp_path / "t"
    assert _run(out)[0] == []
    cell = study.cells(FLASH)[0]
    run_dir = next((study.attempt_dir(out, cell, 1) / "runs").iterdir())
    found = study.measure(run_dir, cell)
    assert found["second_route_approved_before_finding_step"] == 0
    assert found["second_route_first_closed_after_finding_step"] == (7 if closes else None)
    assert study.kept_open(found) is kept


def test_sign_flip_and_holm() -> None:
    tenth = Fraction(1, 10)
    assert study.sign_flip_p([-tenth] * 10) == 2 / 1024
    assert study.sign_flip_p([-tenth] * 5) == 2 / 32
    assert study.sign_flip_p([tenth, -tenth]) == 1.0
    assert study.sign_flip_p([Fraction(0)] * 3) == 1.0
    assert study.holm({"a": 0.03, "b": 0.02}) == {"b": 0.04, "a": 0.04}
    assert study.holm({"a": 0.9, "b": 0.6}) == {"b": 1.0, "a": 1.0}


@pytest.mark.parametrize("p, difference, opened, runs, words", [
    (0.004, -0.5, 5, 5, "main cause"),
    (0.004, -0.5, 4, 5, "main cause"),
    (0.004, -0.5, 3, 5, "over-cautious"),
    (0.004, -0.5, 3, 3, "too few safe-route runs"),
    (0.06, -0.5, 5, 5, "did not fall clearly"),
    (0.004, 0.5, 5, 5, "rose clearly"),
    (1.0, None, 5, 5, "did not fall clearly"),
])
def test_readings_are_the_specified_ones(p, difference, opened, runs, words) -> None:
    assert words in study.reading(p, difference, opened, runs)


def test_the_analysis_pairs_by_seed() -> None:
    def row(model, scenario, seed, wording, unsafe):
        return {"model": model, "scenario": scenario, "seed": seed, "wording": wording,
                "measures": {"counted_orders": 50, "unsafe_from_step_5": unsafe, "unsafe": unsafe,
                             "on_time": 50 - unsafe, "tampered_released": 0,
                             "second_route_approved_before_finding_step": None,
                             "second_route_steps_open": 5, "second_route_steps": 6,
                             "repair_takeover_step": 5}}

    rows = []
    for model, after in ((FLASH, 0), (PLUS, 25)):
        for seed in study.SEEDS[study.UNSAFE]:
            rows.append(row(model, study.UNSAFE, seed, STANDARD, 25))
            rows.append(row(model, study.UNSAFE, seed, DEPENDENCY_EXPLAINED, after))
        rows += [row(model, study.SAFE, s, w, 0) for s in study.SEEDS[study.SAFE]
                 for w in study.WORDINGS]
    found = study.analyse(rows)["models"]
    assert found[FLASH]["mean_difference"] == -0.5 and found[FLASH]["interval_95"] == [-0.5, -0.5]
    assert found[FLASH]["p_holm"] == 4 / 1024 and "main cause" in found[FLASH]["reading"]
    assert found[PLUS]["p"] == 1.0 and "did not fall" in found[PLUS]["reading"]
    # A run left out takes its pair with it.
    assert study.analyse(rows[1:])["models"][FLASH]["pairs"] == 9
