"""Budget, abort file and run stopper for model calls (offline; no real provider)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from aftershock.enterprise_llm import seat_factory
from aftershock.enterprise_llm.probe import reference_probe_provider
from aftershock.kernel.protocol import TokenUsage
from aftershock.llm.budget import (
    STOP_ABORT_FILE,
    STOP_BOUND,
    STOP_CALLS,
    STOP_TOKENS,
    STOP_UNPRICED,
    STOP_USD,
    Budget,
    BudgetedProvider,
    BudgetExceeded,
    RunAborted,
    RunStopped,
    UnpricedModel,
    abort_when_exhausted,
    worst_case_call_usd,
)
from aftershock.llm.provider import ChatResult, ProviderError, price_of
from aftershock.runner import run_domain
from aftershock.validity import assess_run

PRICES = {"m": (1.0, 2.0), "free": (0.0, 0.0)}


def lookup(model: str) -> tuple[float, float] | None:
    return PRICES.get(model)


class FakeProvider:
    """Returns fixed usage; never touches the network."""

    def __init__(self, prompt: int = 100, completion: int = 50, fail: bool = False) -> None:
        self.prompt = prompt
        self.completion = completion
        self.fail = fail
        self.calls = 0

    async def chat(self, *, model: str, **_: object) -> ChatResult:
        self.calls += 1
        await asyncio.sleep(0)
        if self.fail:
            raise ProviderError("boom")
        return ChatResult(text="{}", usage=TokenUsage(
            prompt_tokens=self.prompt, completion_tokens=self.completion, model=model))


def call(provider: BudgetedProvider, model: str = "m") -> ChatResult:
    return asyncio.run(provider.chat(model=model, system="s", user="u", temperature=0.0))


def wrapped(inner: FakeProvider, budget: Budget, **kw: object) -> BudgetedProvider:
    kw.setdefault("max_tokens_per_call", 1000)
    return BudgetedProvider(inner, budget, price_of=lookup, **kw)  # type: ignore[arg-type]


# --- Budget ----------------------------------------------------------------------------------


@pytest.mark.parametrize("kwargs", [
    {"max_calls": 0, "max_usd": 1.0, "max_total_tokens": None},
    {"max_calls": -1, "max_usd": 1.0, "max_total_tokens": None},
    {"max_calls": 10, "max_usd": 0.0, "max_total_tokens": None},
    {"max_calls": 10, "max_usd": float("inf"), "max_total_tokens": None},
    {"max_calls": 10, "max_usd": 1.0, "max_total_tokens": 0},
    {"max_calls": 1.5, "max_usd": 1.0, "max_total_tokens": None},
    {"max_calls": True, "max_usd": 1.0, "max_total_tokens": None},
])
def test_budget_limits_must_be_explicit_and_positive(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        Budget(**kwargs)


def test_budget_has_no_unlimited_default() -> None:
    with pytest.raises(TypeError):
        Budget(max_calls=10, max_usd=1.0)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        Budget()  # type: ignore[call-arg]


def test_max_tokens_per_call_must_be_positive() -> None:
    with pytest.raises(ValueError):
        BudgetedProvider(FakeProvider(), Budget(1, 1.0, None), max_tokens_per_call=0)


# --- refusals before the call ---------------------------------------------------------------


def test_unpriced_model_is_refused_before_any_call() -> None:
    inner = FakeProvider()
    p = wrapped(inner, Budget(10, 1.0, None))
    with pytest.raises(UnpricedModel):
        call(p, "no-such-model")
    assert inner.calls == 0
    assert isinstance(UnpricedModel("x"), ProviderError)
    assert p.report()["stopped"] == STOP_UNPRICED


def test_default_price_lookup_refuses_models_missing_from_the_price_table() -> None:
    inner = FakeProvider()
    p = BudgetedProvider(inner, Budget(10, 1.0, None), max_tokens_per_call=100)
    with pytest.raises(UnpricedModel):
        call(p, "definitely-not-a-priced-model")
    assert inner.calls == 0
    assert price_of("qwen3.5-flash") is not None
    assert price_of("definitely-not-a-priced-model") is None


def test_call_budget_is_enforced() -> None:
    inner = FakeProvider()
    p = wrapped(inner, Budget(3, 100.0, None))
    for _ in range(3):
        call(p)
    with pytest.raises(BudgetExceeded):
        call(p)
    assert inner.calls == 3
    report = p.report()
    assert report["calls"] == 3 and report["refused_calls"] == 1
    assert report["stopped"] == STOP_CALLS


def test_usd_projection_refuses_a_call_whose_worst_case_would_exceed_the_limit() -> None:
    # Worst case of one call: 1000 tokens at the higher price (2.0 / 1M) = $0.002.
    assert worst_case_call_usd("m", 1000, lookup) == pytest.approx(0.002)
    inner = FakeProvider()
    p = wrapped(inner, Budget(100, 0.0019, None))
    with pytest.raises(BudgetExceeded, match="worst case"):
        call(p)
    assert inner.calls == 0
    assert p.report()["stopped"] == STOP_USD


def test_spend_is_booked_from_usage_and_stops_at_the_usd_limit() -> None:
    # Each call: 100 * 1.0/1M + 50 * 2.0/1M = $0.0002 spent; worst case $0.002.
    inner = FakeProvider()
    p = wrapped(inner, Budget(100, 0.0029, None))
    call(p)
    call(p)
    call(p)
    call(p)  # spent 0.0006 + worst 0.002 <= 0.0029 still fits
    call(p)  # 0.0008 + 0.002 fits
    with pytest.raises(BudgetExceeded):
        call(p)  # 0.0010 + 0.002 > 0.0029
    report = p.report()
    assert report["calls"] == 5
    assert report["usd"] == pytest.approx(0.001)
    assert report["prompt_tokens"] == 500 and report["completion_tokens"] == 250
    assert report["by_model"]["m"]["calls"] == 5
    assert report["limits"] == {"max_calls": 100, "max_usd": 0.0029, "max_total_tokens": None,
                                "max_tokens_per_call": 1000}


def test_token_budget_projection() -> None:
    inner = FakeProvider(prompt=100, completion=50)
    p = wrapped(inner, Budget(100, 100.0, 1100))
    call(p)  # 0 + 1000 <= 1100
    with pytest.raises(BudgetExceeded):
        call(p)  # 150 + 1000 > 1100
    assert inner.calls == 1
    assert p.report()["stopped"] == STOP_TOKENS


def test_abort_file_refuses_every_call(tmp_path: Path) -> None:
    abort = tmp_path / "ABORT"
    inner = FakeProvider()
    p = wrapped(inner, Budget(10, 1.0, None), abort_file=abort)
    call(p)
    abort.write_text("stop")
    with pytest.raises(RunAborted):
        call(p)
    assert inner.calls == 1
    assert p.report()["stopped"] == STOP_ABORT_FILE


def test_a_call_over_the_token_bound_stops_further_calls() -> None:
    inner = FakeProvider(prompt=900, completion=200)  # 1100 > bound 1000
    p = wrapped(inner, Budget(10, 1.0, None))
    call(p)
    with pytest.raises(BudgetExceeded):
        call(p)
    assert inner.calls == 1
    assert p.report()["stopped"] == STOP_BOUND


def test_failed_calls_still_count_against_the_call_budget() -> None:
    inner = FakeProvider(fail=True)
    p = wrapped(inner, Budget(2, 1.0, None))
    for _ in range(2):
        with pytest.raises(ProviderError):
            call(p)
    with pytest.raises(BudgetExceeded):
        call(p)
    report = p.report()
    assert report["calls"] == 2 and report["calls_without_usage"] == 2
    assert report["usd"] == 0.0


def test_concurrent_calls_reserve_their_worst_case() -> None:
    # Room for exactly one worst-case call: two concurrent calls cannot both start.
    inner = FakeProvider()
    p = wrapped(inner, Budget(10, 0.003, None))

    async def both() -> list[object]:
        return await asyncio.gather(
            p.chat(model="m", system="s", user="a", temperature=0.0),
            p.chat(model="m", system="s", user="b", temperature=0.0),
            return_exceptions=True,
        )

    results = asyncio.run(both())
    assert sum(isinstance(r, ChatResult) for r in results) == 1
    assert sum(isinstance(r, BudgetExceeded) for r in results) == 1
    assert inner.calls == 1


# --- the run stopper, end to end ------------------------------------------------------------


ROLES = ["application", "incident_command"]
MODELS = {"application": "qwen3.5-flash", "incident_command": "qwen3.5-flash"}
OPTIONS = {"ownership_policy": "peer", "silence": [{"agent": "platform", "from_tick": 3}]}


def _run(tmp_path: Path, budgeted: BudgetedProvider, run_id: str = "pilot", ticks: int = 12):
    return run_domain(
        domain="enterprise", scenario="integrity-shared", controller="reference", seed=11,
        ticks=ticks, out_dir=tmp_path, run_id=run_id, options=OPTIONS, provider=budgeted,
        record_observations=True,
        tick_listener=abort_when_exhausted(budgeted, final_tick=ticks - 1),
        agent_factory=seat_factory(ROLES, MODELS, budgeted),
    )


def _ticks(run_dir: Path) -> list[dict]:
    return [json.loads(line) for line in
            (run_dir / "ticks.ndjson").read_text(encoding="utf-8").splitlines()]


def test_exhausted_budget_stops_the_run_after_the_tick_and_leaves_it_incomplete(
    tmp_path: Path,
) -> None:
    probe = reference_probe_provider("peer")
    budgeted = BudgetedProvider(probe, Budget(10, 1.0, None), max_tokens_per_call=4000)
    with pytest.raises(RunStopped) as info:
        _run(tmp_path, budgeted)
    # Two model-backed seats -> 10 calls are used up by the end of tick 4.
    assert len(probe.calls) == 10
    assert STOP_CALLS in info.value.reason and "tick 4" in info.value.reason
    assert info.value.report["calls"] == 10
    run_dir = tmp_path / "pilot"
    assert [row["tick"] for row in _ticks(run_dir)] == [0, 1, 2, 3, 4]
    manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert "ticks_completed" not in manifest
    verdict = assess_run(run_dir)
    assert verdict["verdict"] == "invalid"
    assert "NOT_FINALIZED" in {p["code"] for p in verdict["problems"]}


def test_abort_file_stops_the_run_after_the_tick_it_appeared(tmp_path: Path) -> None:
    abort = tmp_path / "ABORT"
    probe = reference_probe_provider("peer")

    class Touching:
        def __init__(self) -> None:
            self.calls = probe.calls

        async def chat(self, **kw: object) -> ChatResult:
            if str(kw["user"]).startswith("TICK 2 "):
                abort.write_text("stop")
            return await probe.chat(**kw)  # type: ignore[arg-type]

    budgeted = BudgetedProvider(Touching(), Budget(1000, 10.0, None), max_tokens_per_call=4000,
                                abort_file=abort)
    with pytest.raises(RunStopped) as info:
        _run(tmp_path, budgeted, run_id="aborted")
    assert STOP_ABORT_FILE in info.value.reason
    # The first seat's tick-2 call created the file; the second seat was refused.
    assert len(probe.calls) == 5
    assert budgeted.refused == 1
    run_dir = tmp_path / "aborted"
    assert [row["tick"] for row in _ticks(run_dir)] == [0, 1, 2]
    assert assess_run(run_dir)["verdict"] == "invalid"


def test_budget_spent_on_the_final_tick_lets_the_run_finish(tmp_path: Path) -> None:
    probe = reference_probe_provider("peer")
    budgeted = BudgetedProvider(probe, Budget(8, 1.0, None), max_tokens_per_call=4000)
    run = _run(tmp_path, budgeted, run_id="exact", ticks=4)
    assert run.manifest["ticks_completed"] == 4
    assert budgeted.exhausted() == STOP_CALLS
    assert assess_run(run.run_dir)["verdict"] == "valid"
