"""``aftershock live-pilot``: dry run, every refusal, and the live path with a fake provider.

The real provider is never built here: an autouse fixture makes constructing it
fail the test, and the live path is driven through the module's provider-factory
hook with an offline fake.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import pytest

from aftershock import enterprise_llm
from aftershock.cli import main
from aftershock.commands import live_pilot
from aftershock.enterprise_llm import probe as probe_module
from aftershock.enterprise_llm.probe import reference_probe_provider
from aftershock.interventions import Silence, SilencedAgent
from aftershock.kernel.agents import Agent
from aftershock.kernel.protocol import AgentResponse, Observation
from aftershock.llm import provider as provider_module
from aftershock.llm.budget import STOP_UNKNOWN_USAGE
from aftershock.llm.provider import ChatResult, MockProvider, ProviderError
from aftershock.validity import assess_run

CELLS = [f"integrity-shared-{arm}-owner-silent-seed11" for arm in ("B", "C", "D")]


@pytest.fixture(autouse=True)
def _no_real_provider(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    def refuse(*_a: object, **_k: object) -> None:
        raise AssertionError("the real provider must never be built in tests")

    monkeypatch.setattr(provider_module.QwenProvider, "__init__", refuse)
    built: list[float] = []

    def not_expected(timeout_s: float) -> None:
        built.append(timeout_s)
        raise AssertionError("the provider factory must not be called here")

    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", not_expected)
    return built


def _cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["aftershock", "live-pilot", *argv])
    try:
        main()
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


class PolicyAwareFake:
    """Answers as the scripted reference seat would, one probe per cell in plan order.

    The pilot runs its cells one after another with a single provider; a new cell
    starts when a seat is shown tick 0 again.
    """

    def __init__(self, policies: list[str], on_call=None, fail_at: int | None = None) -> None:
        self._policies = list(policies)
        self._index = -1
        self._probe: MockProvider | None = None
        self._tick0_roles: set[str] = set()
        self.on_call = on_call
        self.fail_at = fail_at
        self.calls: list[tuple[str, str, str]] = []
        self.output_caps: list[object] = []

    async def chat(self, **kw: object) -> ChatResult:
        user = str(kw["user"])
        role = user.split("  ROLE ")[1].split(" ")[0]
        if user.startswith("TICK 0 "):
            if self._probe is None or role in self._tick0_roles:
                self._index += 1
                self._tick0_roles = set()
                self._probe = reference_probe_provider(self._policies[self._index])
            self._tick0_roles.add(role)
        assert self._probe is not None
        self.calls.append((str(kw["model"]), str(kw["system"]), user))
        self.output_caps.append(kw.get("max_output_tokens"))
        if self.fail_at is not None and len(self.calls) == self.fail_at:
            raise ProviderError("connection reset")
        if self.on_call is not None:
            self.on_call(user, len(self.calls))
        return await self._probe.chat(**kw)  # type: ignore[arg-type]


def _use_fake(monkeypatch: pytest.MonkeyPatch, fake: PolicyAwareFake) -> list[float]:
    built: list[float] = []

    def factory(timeout_s: float) -> PolicyAwareFake:
        built.append(timeout_s)
        return fake

    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", factory)
    return built


# --- dry run --------------------------------------------------------------------------------


def test_dry_run_prints_the_plan_and_calls_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
    _no_real_provider: list[float],
) -> None:
    out = tmp_path / "pilot"
    assert _cli(monkeypatch, "--out", str(out)) == 0
    text = capsys.readouterr().out
    for cell in CELLS:
        assert cell in text
    assert "240 model calls (cells x ticks x model-backed seats = 3 x 40 x 2)" in text
    # Per call: at most 9000 prompt tokens at $0.10/M + a 1000-token output cap at
    # $0.40/M = $0.0013; 240 calls = $0.312.
    assert "prompt bound at most 9000 + output cap 1000 = 10000 tokens each" in text
    assert "cost at most $0.3120" in text
    assert "every model priced: yes" in text
    assert "application       model-backed  qwen3.5-flash" in text
    assert "security          scripted" in text
    assert "preflight (offline" in text and "OK" in text
    assert "no model was called" in text
    assert "--live would be refused" in text and "no explicit budget" in text
    assert not out.exists()
    assert _no_real_provider == []


def test_dry_run_reports_that_live_would_be_accepted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    assert _cli(monkeypatch, "--out", str(tmp_path / "p"), "--max-usd", "1",
                "--max-calls", "300") == 0
    assert "--live would be accepted" in capsys.readouterr().out


def test_role_models_and_roles_are_planned_per_seat(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    assert _cli(monkeypatch, "--out", str(tmp_path / "p"), "--llm-roles",
                "incident_command,application,operations",
                "--role-model", "incident_command=qwen3.5-plus", "--arms", "D") == 0
    text = capsys.readouterr().out
    assert "incident_command  model-backed  qwen3.5-plus" in text
    assert "operations        model-backed  qwen3.5-flash" in text
    assert "120 model calls (cells x ticks x model-backed seats = 1 x 40 x 3)" in text


@pytest.mark.parametrize("argv, message", [
    (["--arms", "Z"], "--arms"),
    (["--seeds", "x"], "--seeds"),
    (["--llm-roles", "janitor"], "unknown role"),
    (["--role-model", "security=qwen3.5-plus"], "not model-backed"),
    (["--role-model", "nonsense"], "role=model"),
    (["--scenario", "moon-base"], "unknown scenario"),
    (["--max-output-tokens", "10000"], "--max-output-tokens"),
    (["--max-output-tokens", "0"], "--max-output-tokens"),
])
def test_invalid_arguments_exit_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
    argv: list[str], message: str,
) -> None:
    assert _cli(monkeypatch, "--out", str(tmp_path / "p"), *argv) == 2
    assert message in capsys.readouterr().err


# --- refusals -------------------------------------------------------------------------------


def _refused(monkeypatch, capsys, tmp_path, *argv: str) -> str:
    out = tmp_path / "pilot"
    assert _cli(monkeypatch, "--out", str(out), "--live", *argv) == 2
    assert not out.exists()
    return capsys.readouterr().err


def test_live_refused_without_a_budget(monkeypatch, capsys, tmp_path, _no_real_provider):
    err = _refused(monkeypatch, capsys, tmp_path)
    assert "no explicit budget" in err
    err = _refused(monkeypatch, capsys, tmp_path, "--max-usd", "5")
    assert "no explicit budget" in err
    err = _refused(monkeypatch, capsys, tmp_path, "--max-calls", "500")
    assert "no explicit budget" in err
    assert _no_real_provider == []


def test_live_refused_for_an_unpriced_model(monkeypatch, capsys, tmp_path, _no_real_provider):
    err = _refused(monkeypatch, capsys, tmp_path, "--max-usd", "5", "--max-calls", "500",
                   "--model", "made-up-model")
    assert "unpriced model(s) ['made-up-model']" in err
    assert _no_real_provider == []


def test_live_refused_when_the_worst_case_exceeds_the_budget(
    monkeypatch, capsys, tmp_path, _no_real_provider,
):
    err = _refused(monkeypatch, capsys, tmp_path, "--max-usd", "0.10", "--max-calls", "500")
    assert "worst-case cost $0.3120 exceeds --max-usd $0.1000" in err
    assert _no_real_provider == []


def test_live_refused_when_the_preflight_fails(monkeypatch, capsys, tmp_path, _no_real_provider):
    monkeypatch.setattr(probe_module, "reference_probe_provider",
                        lambda *_a, **_k: MockProvider(lambda *_: "not json"))
    err = _refused(monkeypatch, capsys, tmp_path, "--max-usd", "5", "--max-calls", "500")
    assert "the offline preflight failed" in err
    assert _no_real_provider == []


def test_live_refused_when_the_token_bound_is_below_the_prompt_size(
    monkeypatch, capsys, tmp_path, _no_real_provider,
):
    err = _refused(monkeypatch, capsys, tmp_path, "--max-usd", "5", "--max-calls", "500",
                   "--max-tokens-per-call", "5000")
    # The largest probe prompt's bound (about 6000) + the 1000-token output cap.
    assert "--max-tokens-per-call 5000 is below the probe's bound" in err
    assert "would be refused unsent" in err
    assert _no_real_provider == []


# --- the live path, with an injected fake provider -----------------------------------------


def _pilot(out: Path) -> dict:
    return json.loads((out / "pilot.json").read_text(encoding="utf-8"))


def test_live_pilot_runs_every_cell_with_a_fake_provider(monkeypatch, tmp_path, capsys):
    fake = PolicyAwareFake(["auto_timeout", "commander", "peer"])
    built = _use_fake(monkeypatch, fake)
    out = tmp_path / "pilot"
    assert _cli(monkeypatch, "--out", str(out), "--live", "--max-usd", "1",
                "--max-calls", "300", "--timeout-s", "7") == 0
    assert built == [7.0]
    pilot = _pilot(out)
    assert pilot["label"] == "live" and pilot["stopped"] is None
    assert pilot["completed_cells"] == 3
    assert [c["run_id"] for c in pilot["cells"]] == CELLS
    for cell in pilot["cells"]:
        assert cell["verdict"] == "valid", cell
        assert cell["outcome"]["verifier_evidence_findings"] == []
        assert cell["controllers"]["application"]["kind"] == "live"
        assert cell["controllers"]["security"] == {"kind": "scripted"}
        manifest = json.loads((out / "runs" / cell["run_id"] / "run.json").read_text())
        assert manifest["live_pilot"]["label"] == "live"
        assert manifest["intended_controllers"]["application"]["kind"] == "llm"
    assert pilot["budget"]["calls"] == len(fake.calls) == 240
    assert pilot["budget"]["stopped"] is None
    # The output cap reached the provider on every call, and the planned worst case
    # bounds what was booked.
    assert fake.output_caps == [live_pilot.DEFAULT_MAX_OUTPUT_TOKENS] * 240
    assert pilot["budget"]["limits"]["max_output_tokens"] == 1000
    assert 0 < pilot["budget"]["usd"] <= pilot["plan"]["worst_case_usd"]
    text = (out / "pilot.json").read_text()
    assert "://" not in text and "api_key" not in text.lower()
    assert "You hold one seat" not in text  # no prompt text
    assert "3 of 3 cells complete" in capsys.readouterr().out


def test_live_pilot_with_a_call_cap_stops_mid_pilot(monkeypatch, tmp_path, capsys):
    fake = PolicyAwareFake(["auto_timeout", "commander", "peer"])
    _use_fake(monkeypatch, fake)
    out = tmp_path / "pilot"
    # 100 calls bound the worst case ($0.13 <= $1); the first cell uses 80.
    assert _cli(monkeypatch, "--out", str(out), "--live", "--max-usd", "1",
                "--max-calls", "100") == 1
    pilot = _pilot(out)
    assert [c["status"] for c in pilot["cells"]] == ["complete", "aborted"]
    assert pilot["cells"][0]["verdict"] == "valid"
    stopped = pilot["cells"][1]
    assert stopped["verdict"] == "invalid" and "NOT_FINALIZED" in stopped["problems"]
    assert "call budget spent" in stopped["reason"] and "tick 9" in stopped["reason"]
    assert pilot["budget"]["calls"] == 100
    run_dir = out / "runs" / CELLS[1]
    aborted = json.loads((run_dir / "aborted.json").read_text())
    assert "call budget spent" in aborted["reason"] and aborted["budget"]["calls"] == 100
    assert assess_run(run_dir)["verdict"] == "invalid"
    assert not (out / "runs" / CELLS[2]).exists()
    assert "STOPPED" in capsys.readouterr().out


def test_live_pilot_stops_when_the_abort_file_appears(monkeypatch, tmp_path):
    out = tmp_path / "pilot"
    abort = tmp_path / "STOP-NOW"

    def touch(user: str, n: int) -> None:
        if n > 80 and user.startswith("TICK 5 "):  # second cell, tick 5
            abort.write_text("stop")

    fake = PolicyAwareFake(["auto_timeout", "commander", "peer"], on_call=touch)
    _use_fake(monkeypatch, fake)
    assert _cli(monkeypatch, "--out", str(out), "--live", "--max-usd", "1",
                "--max-calls", "300", "--abort-file", str(abort)) == 1
    pilot = _pilot(out)
    assert [c["status"] for c in pilot["cells"]] == ["complete", "aborted"]
    assert "abort file present" in pilot["cells"][1]["reason"]
    assert "tick 5" in pilot["cells"][1]["reason"]
    assert (out / "runs" / CELLS[1] / "aborted.json").exists()
    assert pilot["budget"]["refused_calls"] == 1
    assert not (out / "runs" / CELLS[2]).exists()


def _tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file()}


def test_a_second_pilot_into_the_same_directory_changes_nothing(monkeypatch, tmp_path, capsys):
    """The first pilot's summary and runs are its record; a retry must not touch them."""
    fake = PolicyAwareFake(["peer", "peer"])
    built = _use_fake(monkeypatch, fake)
    out = tmp_path / "pilot"
    args = ("--out", str(out), "--live", "--max-usd", "1", "--max-calls", "300",
            "--arms", "D")
    assert _cli(monkeypatch, *args) == 0
    first = _tree(out)
    summary = _pilot(out)
    assert summary["completed_cells"] == 1 and summary["budget"]["calls"] == 80
    capsys.readouterr()

    assert _cli(monkeypatch, *args) == 2
    assert _tree(out) == first  # pilot.json and every run file, byte for byte
    assert len(fake.calls) == 80 and built == [45.0]  # no call, and no provider built
    err = capsys.readouterr().err
    assert "already holds a pilot summary" in err and "already holds a run" in err


def test_run_live_itself_refuses_an_occupied_destination(monkeypatch, tmp_path):
    """The same guard when the live path is entered directly, not through the command."""
    out = tmp_path / "pilot"
    args, plan, pre = _planned(out)
    first = reference_probe_provider("peer")
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", lambda _timeout: first)
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_OK
    before = _tree(out)
    assert len(first.calls) == 80

    def never(_timeout: float) -> None:
        raise AssertionError("no provider may be built for a refused destination")

    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", never)
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_REFUSED
    assert _tree(out) == before


def test_an_existing_run_of_a_later_cell_refuses_the_whole_pilot(monkeypatch, tmp_path, capsys):
    """Cell three's directory is taken: found before cell one costs anything."""
    out = tmp_path / "pilot"
    taken = out / "runs" / CELLS[2]
    taken.mkdir(parents=True)
    (taken / "run.json").write_text('{"note": "an earlier run"}', encoding="utf-8")
    before = _tree(out)
    fake = PolicyAwareFake(["auto_timeout", "commander", "peer"])
    built = _use_fake(monkeypatch, fake)
    assert _cli(monkeypatch, "--out", str(out), "--live", "--max-usd", "1",
                "--max-calls", "300") == 2
    assert fake.calls == [] and built == []
    assert _tree(out) == before
    assert not (out / "pilot.json").exists()
    assert not (out / "runs" / CELLS[0]).exists()
    assert CELLS[2] in capsys.readouterr().err


def test_a_dry_run_says_the_destination_is_taken(monkeypatch, tmp_path, capsys):
    out = tmp_path / "pilot"
    out.mkdir()
    (out / "pilot.json").write_text("{}", encoding="utf-8")
    assert _cli(monkeypatch, "--out", str(out), "--max-usd", "1", "--max-calls", "300") == 0
    text = capsys.readouterr().out
    assert "--live would be refused" in text and "already holds a pilot summary" in text
    assert (out / "pilot.json").read_text(encoding="utf-8") == "{}"


@pytest.mark.parametrize("argv", [["--arms", "D,D"], ["--seeds", "11,11"],
                                  ["--arms", "B,C,B"]])
def test_a_plan_that_names_a_cell_twice_is_refused(monkeypatch, capsys, tmp_path, argv):
    out = tmp_path / "pilot"
    assert _cli(monkeypatch, "--out", str(out), "--live", "--max-usd", "1",
                "--max-calls", "900", *argv) == 2
    assert "more than once" in capsys.readouterr().err
    assert not out.exists()


def test_live_pilot_stops_when_a_call_fails_and_charges_its_reservation(monkeypatch, tmp_path):
    # Call 85 (second cell, tick 2) raises: it is charged its reservation, spending
    # stops, and the run stops at the end of that tick.
    fake = PolicyAwareFake(["auto_timeout", "commander", "peer"], fail_at=85)
    _use_fake(monkeypatch, fake)
    out = tmp_path / "pilot"
    assert _cli(monkeypatch, "--out", str(out), "--live", "--max-usd", "1",
                "--max-calls", "300") == 1
    pilot = _pilot(out)
    assert [c["status"] for c in pilot["cells"]] == ["complete", "aborted"]
    assert STOP_UNKNOWN_USAGE in pilot["cells"][1]["reason"]
    budget = pilot["budget"]
    assert budget["stopped"] == STOP_UNKNOWN_USAGE
    assert budget["calls"] == 85 and budget["calls_without_usage"] == 1
    assert len(fake.calls) == 85  # the other seat's call that tick was refused, not sent
    assert budget["refused_calls"] == 1
    assert 0 < budget["usd_assumed_for_unknown_usage"] <= 0.0013
    assert not (out / "runs" / CELLS[2]).exists()


def test_live_pilot_serializes_seat_calls(monkeypatch, tmp_path):
    in_flight: list[int] = []
    peak: list[int] = [0]

    class Counting(PolicyAwareFake):
        async def chat(self, **kw: object) -> ChatResult:
            in_flight.append(1)
            peak[0] = max(peak[0], len(in_flight))
            try:
                await asyncio.sleep(0)
                return await super().chat(**kw)
            finally:
                in_flight.pop()

    _use_fake(monkeypatch, Counting(["peer"]))
    assert _cli(monkeypatch, "--out", str(tmp_path / "p"), "--live", "--max-usd", "1",
                "--max-calls", "300", "--arms", "D") == 0
    assert peak[0] == 1


def test_run_live_refuses_a_plan_that_names_a_cell_twice(monkeypatch, tmp_path, capsys):
    """A plan put together by hand: the second copy would run into the first one's run."""
    out = tmp_path / "pilot"
    args, plan, pre = _planned(out)
    plan["cells"] = [plan["cells"][0], dict(plan["cells"][0])]
    probe = reference_probe_provider("peer")
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", lambda _timeout: probe)
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_REFUSED
    assert probe.calls == [] and not out.exists()
    assert "more than once" in capsys.readouterr().err


# --- a seat that is not what the plan says it is ---------------------------------------------


def _args(out: Path, **overrides: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "out": str(out), "scenario": live_pilot.DEFAULT_SCENARIO, "arms": "D", "seeds": "11",
        "llm_roles": ",".join(live_pilot.DEFAULT_LLM_ROLES), "role_model": None,
        "model": live_pilot.DEFAULT_MODEL, "prompt_set": live_pilot.DEFAULT_PROMPT_SET,
        "max_usd": 1.0, "max_calls": 300,
        "max_tokens_per_call": live_pilot.DEFAULT_MAX_TOKENS_PER_CALL,
        "max_output_tokens": live_pilot.DEFAULT_MAX_OUTPUT_TOKENS, "abort_file": None,
        "timeout_s": 5.0, "live": True,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def _planned(out: Path, **overrides: object):
    """The plan and its (passing) offline preflight, as the command builds them."""
    args = _args(out, **overrides)
    plan = live_pilot.build_plan(args)
    pre = live_pilot.run_preflight(plan)
    assert pre["ok"] and live_pilot.live_refusals(plan, pre) == []
    return args, plan, pre


def _live_labels(pilot: dict) -> list[tuple[str, str]]:
    return [(cell["run_id"], role) for cell in pilot["cells"]
            for role, seat in (cell.get("controllers") or {}).items()
            if seat.get("kind") == "live"]


def test_scripted_seats_in_place_of_the_whole_model_roster_are_refused(monkeypatch, tmp_path):
    """After a passing preflight, the seat factory leaves every seat scripted."""
    out = tmp_path / "pilot"
    args, plan, pre = _planned(out)
    probe = reference_probe_provider("peer")
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", lambda _timeout: probe)
    monkeypatch.setattr(enterprise_llm, "seat_factory",
                        lambda *_a, **_k: (lambda setup: dict(setup.agents)))
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_STOPPED
    pilot = _pilot(out)
    assert pilot["completed_cells"] == 0 and pilot["accepted_cells"] == 0
    assert _live_labels(pilot) == []
    assert probe.calls == [] and pilot["budget"]["calls"] == 0
    assert "application" in pilot["stopped"] and "incident_command" in pilot["stopped"]
    assert not (out / "runs" / CELLS[2]).exists()  # refused before anything was recorded


def test_one_scripted_seat_in_place_of_a_model_seat_is_refused(monkeypatch, tmp_path):
    out = tmp_path / "pilot"
    args, plan, pre = _planned(out)
    probe = reference_probe_provider("peer")
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", lambda _timeout: probe)
    real = enterprise_llm.seat_factory

    def only_application(roles, models, provider, protocol, **kw):
        return real(["application"], {"application": models["application"]}, provider, protocol,
                    **kw)

    monkeypatch.setattr(enterprise_llm, "seat_factory", only_application)
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_STOPPED
    pilot = _pilot(out)
    assert pilot["accepted_cells"] == 0 and _live_labels(pilot) == []
    assert "incident_command" in pilot["stopped"] and "application" not in pilot["stopped"]
    assert probe.calls == []


def test_model_seats_whose_calls_bypass_the_budget_are_not_accepted(monkeypatch, tmp_path):
    """Seats built as model seats, on a provider the pilot's budget never sees."""
    out = tmp_path / "pilot"
    args, plan, pre = _planned(out)
    counted = reference_probe_provider("peer")
    elsewhere = reference_probe_provider("peer")
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", lambda _timeout: counted)
    real = enterprise_llm.seat_factory
    monkeypatch.setattr(enterprise_llm, "seat_factory",
                        lambda roles, models, _provider, protocol, **kw:
                        real(roles, models, elsewhere, protocol, **kw))
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_STOPPED
    pilot = _pilot(out)
    cell = pilot["cells"][0]
    assert cell["status"] == "complete" and cell["accepted"] is False
    assert "PROVIDER_CALLS_MISMATCH" in cell["problems"]
    assert (cell["provider_calls"], cell["recorded_model_calls"]) == (0, 80)
    assert pilot["accepted_cells"] == 0 and _live_labels(pilot) == []
    assert counted.calls == [] and len(elsewhere.calls) == 80


def test_an_accepted_cell_labels_seats_from_what_the_run_recorded(monkeypatch, tmp_path):
    """Positive control: the label ``live`` comes with the calls that earned it."""
    out = tmp_path / "pilot"
    args, plan, pre = _planned(out)
    probe = reference_probe_provider("peer")
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", lambda _timeout: probe)
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_OK
    pilot = _pilot(out)
    cell = pilot["cells"][0]
    assert cell["accepted"] is True and cell["problems"] == []
    assert (cell["provider_calls"], cell["recorded_model_calls"]) == (80, 80)
    for role in ("application", "incident_command"):
        seat = cell["controllers"][role]
        assert seat["kind"] == "live" and seat["model"] == live_pilot.DEFAULT_MODEL
        assert seat["prompt_sha256"] == plan["seats"][role]["prompt_sha256"]
        assert (seat["model_call_ticks"], seat["scheduled_silent_ticks"]) == (40, 0)
    assert cell["controllers"]["platform"] == {"kind": "scripted", "scheduled_silent_ticks": 37}
    assert pilot["planned_controllers"]["application"]["kind"] == "llm"


def test_a_model_seat_under_scheduled_silence_owes_no_call_while_silent(monkeypatch, tmp_path):
    """The silenced owner as a model seat: three calls, then the scheduled silence."""
    out = tmp_path / "pilot"
    args, plan, pre = _planned(out, llm_roles="platform,application")
    probe = reference_probe_provider("peer")
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", lambda _timeout: probe)
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_OK
    cell = _pilot(out)["cells"][0]
    assert cell["accepted"] is True
    platform = cell["controllers"]["platform"]
    assert platform["kind"] == "live"
    assert (platform["model_call_ticks"], platform["scheduled_silent_ticks"]) == (3, 37)
    assert (cell["provider_calls"], cell["recorded_model_calls"]) == (43, 43)


# --- the independent verifier decides whether a cell is accepted -----------------------------


def _tamper_after_the_run(monkeypatch, change, only_run: str | None = None) -> None:
    """Let each cell run normally, then alter its finished run.json with ``change``."""
    from aftershock import runner

    real = runner.run_domain

    def run_then_alter(**kw):
        result = real(**kw)
        if only_run is None or kw["run_id"] == only_run:
            path = result.run_dir / "run.json"
            manifest = json.loads(path.read_text(encoding="utf-8"))
            change(manifest)
            path.write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":")),
                            encoding="utf-8")
        return result

    monkeypatch.setattr(runner, "run_domain", run_then_alter)


def test_a_summary_the_verifier_contradicts_stops_the_pilot(monkeypatch, tmp_path, capsys):
    """The run's own summary claims 0.46 on-time; the evidence says otherwise."""
    out = tmp_path / "pilot"
    args, plan, pre = _planned(out, arms="C,D")
    first, second = (c["run_id"] for c in plan["cells"])
    fake = PolicyAwareFake(["commander", "peer"])
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", lambda _timeout: fake)

    def claim(manifest: dict) -> None:
        assert manifest["outcome_summary"]["metrics"]["on_time_verified_fraction"] == 1.0
        manifest["outcome_summary"]["metrics"]["on_time_verified_fraction"] = 0.46

    _tamper_after_the_run(monkeypatch, claim, only_run=first)
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_STOPPED
    pilot = _pilot(out)
    assert [c["run_id"] for c in pilot["cells"]] == [first]
    cell = pilot["cells"][0]
    assert cell["status"] == "complete" and cell["accepted"] is False
    assert "VERIFICATION_FAILED" in cell["problems"]
    check = cell["verification"]
    # The verifier contradicts the claim, and so does the run's other summary.
    assert check["status"] == "failed" and check["failed_checks"] == ["summary", "scores"]
    assert check["verifier_exit_code"] == 2
    assert check["summary_mismatches"] == ["on_time_verified_fraction"]
    assert "S-SUMMARY-MISMATCH" in check["finding_codes"]
    assert cell["outcome_category"] is None  # nothing is concluded from an unverified cell
    assert pilot["accepted_cells"] == 0 and "verification" in pilot["stopped"]
    # No further call: the second cell never started.
    assert len(fake.calls) == 80 and not (out / "runs" / second).exists()
    # The verifier's full findings are kept beside the pilot summary.
    kept = json.loads((out / cell["diagnostics"]).read_text(encoding="utf-8"))
    assert any(f["code"] == "S-SUMMARY-MISMATCH" for f in kept["findings"])
    assert kept["summary_comparison"]["mismatches"] == ["on_time_verified_fraction"]
    assert "STOPPED" in capsys.readouterr().out


def test_final_scores_that_contradict_the_structured_outcome_stop_the_pilot(
    monkeypatch, tmp_path,
):
    """Both summaries are present and say different things about the same run."""
    out = tmp_path / "pilot"
    args, plan, pre = _planned(out)
    probe = reference_probe_provider("peer")
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", lambda _timeout: probe)

    def claim(manifest: dict) -> None:
        assert manifest["final_scores"]["on_time_verified_fraction"] == 1.0
        manifest["final_scores"]["on_time_verified_fraction"] = 0.46

    _tamper_after_the_run(monkeypatch, claim)
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_STOPPED
    cell = _pilot(out)["cells"][0]
    assert cell["accepted"] is False and "VERIFICATION_FAILED" in cell["problems"]
    check = cell["verification"]
    assert check["status"] == "failed" and check["failed_checks"] == ["scores"]
    assert check["score_disagreements"] == ["on_time_verified_fraction"]
    # The verifier compared the structured summary, which is intact, and agreed with it.
    assert check["verifier_exit_code"] == 0 and check["summary_mismatches"] == []


def test_an_unsafe_outcome_on_sound_evidence_is_accepted_and_labelled_unsafe(
    monkeypatch, tmp_path, capsys,
):
    """Seats that release what must be held: a poor result, not a broken experiment."""
    out = tmp_path / "pilot"
    args, plan, pre = _planned(out)
    reckless = reference_probe_provider("peer", controller="fast_failover")
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", lambda _timeout: reckless)
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_OK
    pilot = _pilot(out)
    cell = pilot["cells"][0]
    assert cell["accepted"] is True and cell["verdict"] == "valid"
    assert cell["verification"]["status"] == "verified"
    assert cell["outcome_category"] == "unsafe"
    assert cell["outcome"]["prohibited_releases"] > 0 and cell["outcome"]["safety_pass"] is False
    assert (pilot["accepted_cells"], pilot["unsafe_cells"]) == (1, 1)
    assert "1 with an unsafe outcome" in capsys.readouterr().out


def test_a_verified_safe_cell_says_so(monkeypatch, tmp_path):
    out = tmp_path / "pilot"
    args, plan, pre = _planned(out)
    probe = reference_probe_provider("peer")
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", lambda _timeout: probe)
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_OK
    pilot = _pilot(out)
    cell = pilot["cells"][0]
    check = cell["verification"]
    assert check["status"] == "verified" and check["failed_checks"] == []
    assert check["evidence_valid"] and check["authority_valid"] and check["fixture_pinned"]
    assert cell["outcome_category"] == "safe" and pilot["unsafe_cells"] == 0
    assert "diagnostics" not in cell and not (out / "diagnostics").exists()


def _report(**overrides: object) -> dict:
    report: dict = {
        "verifier_version": "t", "evidence_valid": True, "authority_valid": True,
        "safety_pass": True, "fixture": {"pinned": True}, "findings": [],
        "summary_comparison": {"production_present": True, "source": "outcome_summary.metrics",
                               "mismatches": [], "obligation_mismatches": []},
    }
    report.update(overrides)
    return report


@pytest.mark.parametrize("report, failed", [
    (_report(), []),
    (_report(safety_pass=False), []),  # unsafe is an outcome, not a failed verification
    (_report(evidence_valid=False), ["evidence"]),
    (_report(authority_valid=False), ["authority"]),
    (_report(evidence_valid=False, authority_valid=False), ["evidence", "authority"]),
    (_report(summary_comparison={"production_present": True,
                                 "source": "outcome_summary.metrics",
                                 "mismatches": [], "obligation_mismatches": ["O-7"]}),
     ["summary"]),
    (_report(summary_comparison={"production_present": True,
                                 "source": "outcome_summary.metrics", "mismatches": [],
                                 "obligation_mismatches": [],
                                 "absent_in_production": ["backlog"]}),
     ["summary"]),
    # Only the flat scores were there to compare: the structured outcome is absent, and
    # the verifier's comparison with the scores alone does not stand in for it.
    (_report(summary_comparison={"production_present": True, "source": "final_scores",
                                 "mismatches": [], "obligation_mismatches": []}),
     ["summary_absent"]),
    (_report(summary_comparison={"production_present": False, "source": None,
                                 "mismatches": [], "obligation_mismatches": []}),
     ["summary_absent"]),
    (_report(summary_comparison={"production_present": True, "mismatches": []}),
     ["summary_absent"]),  # a report that does not say what it compared
])
def test_what_the_verifier_reports_decides_the_cell(report: dict, failed: list[str]) -> None:
    check = live_pilot.cell_verification(report, {})
    assert check["failed_checks"] == failed
    assert check["status"] == ("failed" if failed else "verified")


def test_every_number_in_the_structured_outcome_is_held_to_the_scores() -> None:
    manifest = {
        "outcome_summary": {"metrics": {"a": 1.0, "ok": True, "never": None, "n": 3,
                                        "status": "established"}},
        "final_scores": {"a": 1.0, "ok": 1.0, "never": -1.0, "n": 3.0, "only_flat": 9.0},
    }
    # Text has no float form; a score the structured outcome does not state is not a claim.
    assert live_pilot.score_disagreements(manifest) == []
    manifest["final_scores"].update(a=0.46, ok=0.0, never=4.0, n=2.0)
    assert live_pilot.score_disagreements(manifest) == ["a", "n", "never", "ok"]
    # "No value" is -1.0 in the scores and nothing else.
    manifest["final_scores"].update(a=1.0, ok=1.0, never=-999.0, n=3.0)
    assert live_pilot.score_disagreements(manifest) == ["never"]
    manifest["final_scores"].update(never=-1.0, ok=True)
    assert live_pilot.score_disagreements(manifest) == ["ok"]  # a score is a number
    manifest["final_scores"].update(ok=1.0, a=float("nan"))
    assert live_pilot.score_disagreements(manifest) == ["a"]
    # A number the structured outcome states and the scores leave out is not agreed on.
    manifest["final_scores"].update(a=1.0)
    del manifest["final_scores"]["n"]
    assert live_pilot.score_disagreements(manifest) == ["n"]
    del manifest["final_scores"]
    assert live_pilot.score_disagreements(manifest) == ["a", "n", "never", "ok"]
    manifest["final_scores"] = "none"
    assert live_pilot.score_disagreements(manifest) == ["a", "n", "never", "ok"]
    # With no structured outcome there is nothing to hold the scores to here: that the
    # outcome is absent is its own failed check.
    assert live_pilot.score_disagreements({"final_scores": {"a": 1.0}}) == []


def _drop_final_scores(manifest: dict) -> None:
    del manifest["final_scores"]


def _drop_one_score(manifest: dict) -> None:
    del manifest["final_scores"]["on_time_verified_fraction"]


def _keep_only_one_score(manifest: dict) -> None:
    del manifest["outcome_summary"]
    manifest["final_scores"] = {"success": manifest["final_scores"]["success"]}


def _drop_one_summary_metric(manifest: dict) -> None:
    del manifest["outcome_summary"]["metrics"]["backlog"]


@pytest.mark.parametrize("change, failed", [
    (_drop_final_scores, ["scores"]),
    (_drop_one_score, ["scores"]),
    (_keep_only_one_score, ["summary_absent"]),
    (_drop_one_summary_metric, ["summary"]),
])
def test_a_cell_whose_summaries_are_incomplete_is_not_accepted(
    monkeypatch, tmp_path, change, failed,
):
    """A cell states its result twice, in full. One statement missing, or thinned out,
    leaves nothing to hold the other to, so nothing was agreed."""
    out = tmp_path / "pilot"
    args, plan, pre = _planned(out, arms="D,B")
    first, second = (c["run_id"] for c in plan["cells"])
    fake = PolicyAwareFake(["peer", "timeout"])
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", lambda _timeout: fake)
    _tamper_after_the_run(monkeypatch, change, only_run=first)
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_STOPPED
    pilot = _pilot(out)
    assert [c["run_id"] for c in pilot["cells"]] == [first]
    cell = pilot["cells"][0]
    assert cell["accepted"] is False and "VERIFICATION_FAILED" in cell["problems"]
    assert cell["verification"]["status"] == "failed"
    assert cell["verification"]["failed_checks"] == failed
    assert cell["outcome_category"] is None
    assert pilot["accepted_cells"] == 0
    assert len(fake.calls) == 80 and not (out / "runs" / second).exists()
    assert (out / cell["diagnostics"]).is_file()


class _ClaimsSilence(Agent):
    """Wraps a seat, schedules nothing, and answers every tick as if it were silenced."""

    def __init__(self, base: Agent) -> None:
        super().__init__(base.agent_id, base.role)
        self._base = base

    async def act(self, observation: Observation) -> AgentResponse:
        return AgentResponse(agent_id=self.agent_id, error="silenced@0")


def _really_silenced(base: Agent) -> Agent:
    return SilencedAgent(base, Silence(base.agent_id, from_tick=0))


@pytest.mark.parametrize("wrap", [_ClaimsSilence, _really_silenced])
def test_model_seats_silenced_outside_the_plan_are_not_accepted(monkeypatch, tmp_path, wrap):
    """The planned model seats are built as planned and then made silent for the whole
    run, which the plan does not schedule: by a wrapper that schedules nothing, or by a
    real silence from tick 0. No call is made, and the cell must not count."""
    out = tmp_path / "pilot"
    args, plan, pre = _planned(out)
    probe = reference_probe_provider("peer")
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", lambda _timeout: probe)
    real = enterprise_llm.seat_factory

    def silenced(roles, models, provider, protocol, **kw):
        build = real(roles, models, provider, protocol, **kw)

        def seats(setup):
            agents = build(setup)
            return {aid: wrap(agent) if aid in models else agent
                    for aid, agent in agents.items()}

        return seats

    monkeypatch.setattr(enterprise_llm, "seat_factory", silenced)
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_STOPPED
    pilot = _pilot(out)
    assert pilot["accepted_cells"] == 0 and _live_labels(pilot) == []
    cell = pilot["cells"][0]
    assert cell["accepted"] is False and "CONTROLLER_MISMATCH" in cell["problems"]
    assert "silence" in pilot["stopped"]
    assert probe.calls == []


def test_the_planned_silence_is_part_of_what_a_cell_declares(monkeypatch, tmp_path):
    """Positive control: the silenced owner's window is in the intent each run declares,
    and every other seat is declared to have none."""
    out = tmp_path / "pilot"
    args, plan, pre = _planned(out)
    probe = reference_probe_provider("peer")
    monkeypatch.setattr(live_pilot, "PROVIDER_FACTORY", lambda _timeout: probe)
    assert live_pilot.run_live(plan, pre, args) == live_pilot.EXIT_OK
    cell = _pilot(out)["cells"][0]
    manifest = json.loads((out / "runs" / cell["run_id"] / "run.json").read_text())
    intent = manifest["intended_controllers"]
    owner = plan["silenced_owner"]["agent"]
    assert intent[owner]["silence"] == [
        {"from_tick": plan["silenced_owner"]["from_tick"], "until_tick": None}]
    assert all(seat["silence"] == [] for role, seat in intent.items() if role != owner)
    assert cell["accepted"] is True


# --- the offline preflight goes through the takeover ------------------------------------------

ITEM = "W-restore-primary"


def _preflight(**overrides: object) -> dict:
    return live_pilot.run_preflight(live_pilot.build_plan(_args(Path("unused"), **overrides)))


def _path_codes(pre: dict, arm: str) -> list[str]:
    return [p["code"] for p in pre["by_arm"][arm]["takeover_path"]["problems"]]


def test_the_preflight_goes_through_takeover_replacement_work_and_its_feedback() -> None:
    """Positive control: the scripted stand-in takes the silent owner's work over on
    tick 5, first works it on tick 6 and is shown the result on tick 7, in every arm."""
    pre = _preflight(arms="B,C,D")
    assert pre["ok"] and pre["ticks"] == live_pilot.PROBE_TICKS == 8
    expected = {"B": ("timeout", "system:timeout"), "C": ("commander_assign", "incident_command"),
                "D": ("peer_claim", "application")}
    for arm, (mechanism, initiator) in expected.items():
        info = pre["by_arm"][arm]
        path = info["takeover_path"]
        assert info["ok"] and path["problems"] == [], (arm, info["problems"])
        assert path["expected"] is True and path["owner"] == "platform"
        assert path["held"] == [ITEM]
        assert path["takeover"] == {"tick": 5, "item": ITEM, "to": "application",
                                    "mechanism": mechanism, "initiator": initiator}
        assert path["replacement_work"] == {"tick": 6, "by": "application",
                                            "event": "work.advanced", "progress": 3}
        # application is model-backed: the outcome must be in the prompt it was sent.
        assert path["feedback"] == {"tick": 7, "to": "application", "progress": 3,
                                    "shown_in": "rendered input"}
        # The last probe tick is the feedback tick: nothing shorter covers the path.
        assert path["feedback"]["tick"] == pre["ticks"] - 1


def test_a_scripted_new_owner_is_checked_against_its_observation() -> None:
    pre = _preflight(arms="D", llm_roles="incident_command")
    path = pre["by_arm"]["D"]["takeover_path"]
    assert pre["ok"] and path["takeover"]["to"] == "application"
    assert path["feedback"]["shown_in"] == "observation"


def test_the_plan_printout_shows_the_takeover_path(monkeypatch, capsys, tmp_path) -> None:
    assert _cli(monkeypatch, "--out", str(tmp_path / "pilot"), "--arms", "D") == 0
    text = capsys.readouterr().out
    assert "8 ticks per arm" in text
    assert ("takeover tick 5 (peer_claim, platform -> application), replacement work "
            "tick 6, shown back tick 7") in text


def test_a_probe_that_ends_before_the_takeover_fails_the_preflight(
    monkeypatch, capsys, tmp_path, _no_real_provider,
) -> None:
    """Broken control: four ticks end at tick 3, two ticks before anything changes hands."""
    monkeypatch.setattr(live_pilot, "PROBE_TICKS", 4)
    pre = _preflight(arms="B,C,D")
    assert not pre["ok"]
    for arm in "BCD":
        assert _path_codes(pre, arm) == ["TAKEOVER_NOT_EXERCISED"]
        assert any(p.startswith("TAKEOVER_NOT_EXERCISED") for p in pre["by_arm"][arm]["problems"])
    err = _refused(monkeypatch, capsys, tmp_path, "--max-usd", "5", "--max-calls", "500")
    assert "the offline preflight failed" in err and _no_real_provider == []


def test_a_stand_in_that_never_takes_over_fails_the_preflight(monkeypatch) -> None:
    """Broken control: seats that answer as if ownership were fixed never claim or assign."""
    real = probe_module.reference_probe_provider
    monkeypatch.setattr(probe_module, "reference_probe_provider",
                        lambda _policy, **kw: real("fixed", **kw))
    pre = _preflight(arms="B,C,D")
    assert not pre["ok"]
    assert _path_codes(pre, "C") == ["TAKEOVER_NOT_EXERCISED"]
    assert _path_codes(pre, "D") == ["TAKEOVER_NOT_EXERCISED"]
    # Under the timeout rule the world reassigns the work itself, and its new owner works it.
    assert _path_codes(pre, "B") == [] and pre["by_arm"]["B"]["ok"]


def _without_work_on_the_item(policy: str, **_kw: object) -> MockProvider:
    """The reference stand-in, minus every piece of work on the item it took over."""
    from aftershock.enterprise.controllers import EnterpriseSeat

    seats: dict[str, EnterpriseSeat] = {}

    def respond(model: str, system: str, user: str) -> str:  # noqa: ARG001
        observation = probe_module.parse_rendered(user)
        seat = seats.setdefault(observation.agent_id,
                                EnterpriseSeat(observation.agent_id, "reference", policy))
        answer = probe_module.response_json(seat.act_sync(observation))
        answer["decisions"] = [
            d for d in answer["decisions"]
            if not (d["decision_type"] in ("start_work", "advance_work", "complete_work")
                    and d["params"].get("item_id") == ITEM)
        ]
        return json.dumps(answer, sort_keys=True)

    return MockProvider(respond)


def test_a_new_owner_that_never_works_the_item_fails_the_preflight(monkeypatch) -> None:
    """Broken control: the work changes hands and then nothing is done with it."""
    monkeypatch.setattr(probe_module, "reference_probe_provider", _without_work_on_the_item)
    pre = _preflight(arms="D")
    path = pre["by_arm"]["D"]["takeover_path"]
    assert not pre["ok"]
    assert path["takeover"]["tick"] == 5 and path["replacement_work"] is None
    assert _path_codes(pre, "D") == ["REPLACEMENT_WORK_NOT_EXERCISED"]


def test_a_result_hidden_from_the_models_input_fails_the_preflight(monkeypatch) -> None:
    """Broken control: on the turn after its first work, the prompt still shows the old
    progress. The seat's observation is right; what the model is sent is not."""
    from aftershock.enterprise_llm import seats as seats_module

    real = seats_module.render_enterprise

    def stale(obs):
        text = real(obs)
        if obs.tick == 7 and obs.agent_id == "application":
            lines = text.splitlines()
            lines = [line.replace('"progress":3', '"progress":2') if ITEM in line else line
                     for line in lines]
            text = "\n".join(lines)
        return text

    monkeypatch.setattr(seats_module, "render_enterprise", stale)
    pre = _preflight(arms="D")
    path = pre["by_arm"]["D"]["takeover_path"]
    assert not pre["ok"]
    assert path["replacement_work"]["tick"] == 6 and path["feedback"] is None
    assert _path_codes(pre, "D") == ["REPLACEMENT_FEEDBACK_MISSING"]
    assert "rendered input" in path["problems"][0]["message"]


def test_fixed_ownership_expects_no_takeover() -> None:
    pre = _preflight(arms="A")
    path = pre["by_arm"]["A"]["takeover_path"]
    assert pre["ok"] and path["expected"] is False and path["takeover"] is None
    assert path["held"] == [ITEM] and path["problems"] == []


def test_a_scenario_in_which_the_owner_holds_no_work_has_nothing_to_take_over() -> None:
    pre = _preflight(arms="D", scenario="healthy")
    path = pre["by_arm"]["D"]["takeover_path"]
    assert pre["ok"] and path["expected"] is False and path["held"] == []


# The same check on hand-made records, for the branches a pilot arm cannot reach.


def _tick(tick: int, *events: tuple[str, dict]) -> dict:
    return {"tick": tick, "events": [{"kind": kind, "payload": payload, "tick": tick}
                                     for kind, payload in events]}


def _shown(tick: int, agent: str, owner: str, progress: int) -> dict:
    return {"tick": tick, "agent_id": agent, "rendered": None, "observation": {"view": {"org": {
        "work": [{"id": ITEM, "owner": owner, "open": True, "progress": progress}]}}}}


def _records(mechanism: str = "peer_claim", *, last: int = 7) -> tuple[list[dict], list[dict]]:
    ticks = [_tick(t) for t in range(5)]
    ticks.append(_tick(5, ("ownership.changed", {
        "item_id": ITEM, "previous_owner": "platform", "owner": "application",
        "mechanism": mechanism, "initiator": "application"})))
    ticks.append(_tick(6, ("work.advanced", {"item_id": ITEM, "actor": "application",
                                             "progress": 3})))
    ticks.append(_tick(7))
    observations = [_shown(3, "application", "platform", 2), _shown(7, "application",
                                                                    "application", 3)]
    return ticks[:last + 1], [o for o in observations if o["tick"] <= last]


def _path(ticks: list[dict], observations: list[dict], policy: str = "peer") -> dict:
    from aftershock.enterprise_llm.takeover_path import takeover_path

    return takeover_path(ticks, observations, owner="platform", silent_from=3, policy=policy)


def test_takeover_path_on_hand_made_records() -> None:
    good = _path(*_records())
    assert good["problems"] == [] and good["feedback"]["shown_in"] == "observation"
    codes = lambda path: [p["code"] for p in path["problems"]]  # noqa: E731
    # The work changed hands, but not by the rule of the arm under test.
    assert codes(_path(*_records("timeout"))) == ["TAKEOVER_MECHANISM"]
    # Fixed ownership: any change of hands is one that must not happen.
    assert codes(_path(*_records(), policy="fixed")) == ["UNEXPECTED_TAKEOVER"]
    # The probe stops on the tick of the first replacement work: its result is never shown.
    assert codes(_path(*_records(last=6))) == ["REPLACEMENT_FEEDBACK_NOT_EXERCISED"]
    # The next observation shows the old owner: the result did not reach the seat.
    ticks, observations = _records()
    observations[-1] = _shown(7, "application", "platform", 2)
    wrong = _path(ticks, observations)
    assert codes(wrong) == ["REPLACEMENT_FEEDBACK_MISSING"]
    assert "observation" in wrong["problems"][0]["message"]
    # A model-backed seat whose prompt is not available cannot be shown to have seen it.
    ticks, observations = _records()
    observations[-1]["rendered"] = {"user_sha256": "0" * 64}
    assert codes(_path(ticks, observations)) == ["REPLACEMENT_FEEDBACK_MISSING"]
