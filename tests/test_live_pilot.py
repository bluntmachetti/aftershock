"""``aftershock live-pilot``: dry run, every refusal, and the live path with a fake provider.

The real provider is never built here: an autouse fixture makes constructing it
fail the test, and the live path is driven through the module's provider-factory
hook with an offline fake.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from aftershock.cli import main
from aftershock.commands import live_pilot
from aftershock.enterprise_llm import probe as probe_module
from aftershock.enterprise_llm.probe import reference_probe_provider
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


def test_live_pilot_refuses_to_overwrite_an_existing_run(monkeypatch, tmp_path):
    fake = PolicyAwareFake(["peer", "peer"])
    _use_fake(monkeypatch, fake)
    out = tmp_path / "pilot"
    args = ("--out", str(out), "--live", "--max-usd", "1", "--max-calls", "300",
            "--arms", "D")
    assert _cli(monkeypatch, *args) == 0
    assert _cli(monkeypatch, *args) == 1
    assert "already holds a run" in _pilot(out)["stopped"]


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
