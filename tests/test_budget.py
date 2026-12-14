"""Budget, abort file and run stopper for model calls (offline; no real provider)."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from aftershock.enterprise_llm import seat_factory
from aftershock.enterprise_llm.probe import reference_probe_provider
from aftershock.kernel.protocol import TokenUsage
from aftershock.llm.budget import (
    MESSAGE_OVERHEAD_TOKENS,
    STOP_ABORT_FILE,
    STOP_BOUND,
    STOP_CALLS,
    STOP_OVERLAP,
    STOP_PROMPT_TOO_LONG,
    STOP_TOKENS,
    STOP_UNKNOWN_USAGE,
    STOP_UNPRICED,
    STOP_USD,
    TOOLS_OVERHEAD_TOKENS,
    Budget,
    BudgetedProvider,
    BudgetExceeded,
    RunAborted,
    RunStopped,
    UnpricedModel,
    abort_when_exhausted,
    input_token_bound,
    reported_usage,
    worst_case_call_usd,
)
from aftershock.llm.provider import ChatResult, ProviderError, QwenProvider, price_of
from aftershock.runner import run_domain
from aftershock.validity import assess_run

PRICES = {"m": (1.0, 2.0), "free": (0.0, 0.0)}


def lookup(model: str) -> tuple[float, float] | None:
    return PRICES.get(model)


class FakeProvider:
    """Returns fixed usage; never touches the network.

    The default usage (50 prompt tokens) stays within the input bound of the short
    prompts these tests send, as a real byte-level tokenizer's would.
    """

    def __init__(self, prompt: int = 50, completion: int = 75, fail: bool = False) -> None:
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
    # This call reserves 50 input-bound tokens at $1/M + a 950-token output cap at
    # $2/M = $0.00195, which does not fit $0.0019.
    inner = FakeProvider()
    p = wrapped(inner, Budget(100, 0.0019, None))
    with pytest.raises(BudgetExceeded, match="worst case"):
        call(p)
    assert inner.calls == 0
    assert p.report()["stopped"] == STOP_USD


def test_spend_is_booked_from_usage_and_stops_at_the_usd_limit() -> None:
    # Each call: 50 * 1.0/1M + 75 * 2.0/1M = $0.0002 spent; reservation $0.00195.
    inner = FakeProvider()
    p = wrapped(inner, Budget(100, 0.0029, None))
    call(p)
    call(p)
    call(p)
    call(p)  # spent 0.0006 + reservation 0.00195 <= 0.0029 still fits
    call(p)  # 0.0008 + 0.00195 fits
    with pytest.raises(BudgetExceeded):
        call(p)  # 0.0010 + 0.00195 > 0.0029
    report = p.report()
    assert report["calls"] == 5
    assert report["usd"] == pytest.approx(0.001)
    assert report["prompt_tokens"] == 250 and report["completion_tokens"] == 375
    assert report["by_model"]["m"]["calls"] == 5
    assert report["limits"] == {"max_calls": 100, "max_usd": 0.0029, "max_total_tokens": None,
                                "max_tokens_per_call": 1000, "max_output_tokens": None}


def test_token_budget_projection() -> None:
    inner = FakeProvider(prompt=50, completion=100)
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
    inner = FakeProvider(prompt=900, completion=200)  # over the input bound and over 1000
    p = wrapped(inner, Budget(10, 1.0, None))
    call(p)
    with pytest.raises(BudgetExceeded):
        call(p)
    assert inner.calls == 1
    assert p.report()["stopped"] == STOP_BOUND


def test_a_failed_call_counts_against_the_call_budget_and_stops_spending() -> None:
    inner = FakeProvider(fail=True)
    p = wrapped(inner, Budget(2, 1.0, None))
    with pytest.raises(ProviderError):
        call(p)
    with pytest.raises(BudgetExceeded):
        call(p)
    report = p.report()
    assert inner.calls == 1
    assert report["calls"] == 1 and report["calls_without_usage"] == 1
    assert report["usd"] == pytest.approx(0.00195)  # charged at its reservation


def test_concurrent_calls_reserve_their_worst_case() -> None:
    # Room for exactly one call: the first reserves $0.00195 and books $0.0002; the
    # second is checked after that booking and $0.0002 + $0.00195 > $0.0021.
    inner = FakeProvider()
    p = wrapped(inner, Budget(10, 0.0021, None))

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


# --- fail closed: one call in flight, unknown usage charged, pre-dispatch bound -----------


class Recording:
    """A stand-in that logs entry/exit, the kwargs it was sent, and returns fixed usage."""

    def __init__(self, prompt: int = 50, completion: int = 50, usage: bool = True) -> None:
        self.prompt = prompt
        self.completion = completion
        self.usage = usage
        self.log: list[tuple[str, str]] = []
        self.kwargs: list[dict] = []

    async def chat(self, **kw: object) -> ChatResult:
        user = str(kw["user"])
        self.log.append(("enter", user))
        self.kwargs.append(dict(kw))
        for _ in range(3):
            await asyncio.sleep(0)
        self.log.append(("exit", user))
        usage = TokenUsage(prompt_tokens=self.prompt, completion_tokens=self.completion,
                           model=str(kw["model"])) if self.usage else None
        return ChatResult(text="{}", usage=usage)  # type: ignore[arg-type]


def gather_calls(p: BudgetedProvider, users: list[str]) -> list[object]:
    async def run() -> list[object]:
        return await asyncio.gather(
            *[p.chat(model="m", system="s", user=u, temperature=0.0) for u in users],
            return_exceptions=True,
        )

    return asyncio.run(run())


# Input bound of system "s" + a one-byte user: 2 bytes + 3 messages x 16 tokens of overhead.
SMALL_BOUND = 2 + 3 * MESSAGE_OVERHEAD_TOKENS


def test_input_token_bound_counts_utf8_bytes_plus_message_overhead() -> None:
    assert input_token_bound("s", "u") == SMALL_BOUND == 50
    # "é" is one character but two UTF-8 bytes.
    assert input_token_bound("", "é" * 10) == 20 + 3 * MESSAGE_OVERHEAD_TOKENS
    tools = [{"type": "function", "function": {"name": "f"}}]
    assert input_token_bound("s", "u", tools) > SMALL_BOUND + TOOLS_OVERHEAD_TOKENS


def test_concurrent_oversized_calls_send_exactly_one_and_stop() -> None:
    # Reservation per call: 50 input tokens at $1/M + 450 output-cap tokens at $2/M =
    # $0.00095, so three calls would all fit $0.0035 at once. Each call reports
    # 2000 + 4000 tokens = $0.010, far over its bound.
    inner = Recording(prompt=2000, completion=4000)
    p = wrapped(inner, Budget(10, 0.0035, None), max_tokens_per_call=500)
    results = gather_calls(p, ["a", "b", "c"])
    assert len(inner.kwargs) == 1
    assert isinstance(results[0], ChatResult)
    assert all(isinstance(r, BudgetExceeded) for r in results[1:])
    report = p.report()
    reservation = (SMALL_BOUND * 1.0 + 450 * 2.0) / 1_000_000
    assert reservation == pytest.approx(0.00095)
    assert report["usd"] == pytest.approx(0.010)
    excess = 0.010 - reservation
    assert report["usd"] <= 0.0035 + excess + 1e-12
    assert report["stopped"] == STOP_BOUND
    assert report["calls"] == 1 and report["refused_calls"] == 2


def test_two_concurrent_calls_at_a_tiny_budget_send_at_most_one() -> None:
    # Budget $0.002; two concurrent calls each reporting usage worth $0.010.
    inner = Recording(prompt=2000, completion=4000)
    p = wrapped(inner, Budget(10, 0.002, None), max_tokens_per_call=500)
    results = gather_calls(p, ["a", "b"])
    assert len(inner.kwargs) == 1
    assert sum(isinstance(r, ChatResult) for r in results) == 1
    assert p.report()["usd"] == pytest.approx(0.010)


def test_concurrent_calls_are_sent_one_at_a_time_in_order() -> None:
    inner = Recording()
    p = wrapped(inner, Budget(10, 1.0, None))
    results = gather_calls(p, ["a", "b", "c"])
    assert all(isinstance(r, ChatResult) for r in results)
    assert inner.log == [("enter", "a"), ("exit", "a"), ("enter", "b"), ("exit", "b"),
                         ("enter", "c"), ("exit", "c")]


def test_the_wrapper_works_across_event_loops_under_contention() -> None:
    # The pilot runs one event loop per cell; the lock must not be bound to the first.
    inner = Recording()
    p = wrapped(inner, Budget(10, 1.0, None))
    gather_calls(p, ["a", "b"])
    gather_calls(p, ["c", "d"])
    assert [u for e, u in inner.log if e == "enter"] == ["a", "b", "c", "d"]


def test_a_raising_call_is_charged_at_its_reservation_and_stops() -> None:
    inner = FakeProvider(fail=True)
    p = wrapped(inner, Budget(10, 1.0, 100_000), max_output_tokens=300)
    with pytest.raises(ProviderError, match="boom"):
        call(p)
    reservation = (SMALL_BOUND * 1.0 + 300 * 2.0) / 1_000_000
    report = p.report()
    assert report["usd"] == pytest.approx(reservation)
    assert report["usd_assumed_for_unknown_usage"] == pytest.approx(reservation)
    assert report["calls_without_usage"] == 1
    assert report["tokens_assumed_for_unknown_usage"] == 1000
    assert report["total_tokens"] == 1000
    assert report["stopped"] == STOP_UNKNOWN_USAGE
    with pytest.raises(BudgetExceeded):
        call(p)
    assert inner.calls == 1


def test_a_cancelled_call_is_charged_at_its_reservation_and_stops() -> None:
    class Hanging:
        calls = 0

        async def chat(self, **_: object) -> ChatResult:
            Hanging.calls += 1
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    p = wrapped(Hanging(), Budget(10, 1.0, None))  # type: ignore[arg-type]

    async def timed_out() -> None:
        await asyncio.wait_for(p.chat(model="m", system="s", user="u", temperature=0.0), 0.01)

    with pytest.raises(TimeoutError):
        asyncio.run(timed_out())
    assert p.report()["stopped"] == STOP_UNKNOWN_USAGE
    assert p.report()["usd_assumed_for_unknown_usage"] > 0
    with pytest.raises(BudgetExceeded):
        call(p)
    assert Hanging.calls == 1


class StatedUsage:
    """Replies with whatever usage figures it is given, of any type."""

    def __init__(self, prompt: object, completion: object) -> None:
        self.prompt, self.completion, self.calls = prompt, completion, 0

    async def chat(self, **_: object) -> object:
        self.calls += 1
        await asyncio.sleep(0)
        return SimpleNamespace(text="{}", tool_calls=None, usage=SimpleNamespace(
            prompt_tokens=self.prompt, completion_tokens=self.completion))


@pytest.mark.parametrize("prompt,completion", [
    (1, 0),            # only the prompt was reported: a provider fills the gap with zero
    (0, 40),           # only the reply was reported
    (40, None),        # a figure missing altogether
    ("bad", 40),       # not a number
    (40, "12"),        # a number in a string
    (40.0, 12.0),      # not whole numbers
    (True, 12),        # a boolean is not a count
    (40, -1),
    (10**400, 1),      # too large to price: once an OverflowError, two calls, nothing booked
    (1, 10**400),
    (10**12, 10**12),  # no reply uses a trillion tokens
    (float("nan"), 12),
    (float("inf"), 12),
])
def test_partial_or_malformed_usage_is_charged_in_full_and_stops(prompt, completion) -> None:
    """A reply that has not stated both figures has not told us what it cost.

    Booking only the stated part would let a run spend far more than it books: with
    just the prompt reported, every reply's output tokens would go unbooked.
    """
    inner = StatedUsage(prompt, completion)
    p = wrapped(inner, Budget(50, 1.0, None), max_output_tokens=300)  # type: ignore[arg-type]
    call(p)  # the reply itself is returned; reading its usage never raises
    reservation = (SMALL_BOUND * 1.0 + 300 * 2.0) / 1_000_000
    report = p.report()
    assert report["usd"] == pytest.approx(reservation)
    assert report["calls_without_usage"] == 1
    assert report["stopped"] == STOP_UNKNOWN_USAGE
    for _ in range(3):
        with pytest.raises(BudgetExceeded):
            call(p)
    assert inner.calls == 1


def test_reported_usage_needs_both_figures_as_positive_integers() -> None:
    def reply(prompt: object, completion: object) -> object:
        return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=prompt,
                                                     completion_tokens=completion))

    assert reported_usage(reply(40, 12)) == (40, 12)
    assert reported_usage(reply(10**9, 1)) == (10**9, 1)   # the largest count believed

    class Raises:
        @property
        def usage(self) -> object:
            raise RuntimeError("reading this reply fails")

    class RaisesInside:
        @property
        def prompt_tokens(self) -> int:
            raise OverflowError("no")

        completion_tokens = 3

    for bad in (reply(40, 0), reply(0, 12), reply("40", 12), reply(40, None),
                reply(4.0, 12), reply(True, 12), reply(-4, 12), reply(10**9 + 1, 12),
                reply(12, 10**400), SimpleNamespace(usage=None), SimpleNamespace(), object(),
                Raises(), SimpleNamespace(usage=RaisesInside())):
        assert reported_usage(bad) is None


def test_a_reply_that_cannot_be_read_or_priced_is_still_charged_and_stops() -> None:
    """Once a call has been sent, nothing in the reply can leave it unbooked."""

    class Unreadable:
        text = "{}"
        tool_calls = None

        @property
        def usage(self) -> object:
            raise RuntimeError("reading this reply fails")

    class Returns:
        calls = 0

        def __init__(self, reply: object) -> None:
            self.reply = reply

        async def chat(self, **_: object) -> object:
            self.calls += 1
            return self.reply

    reservation = (SMALL_BOUND * 1.0 + 300 * 2.0) / 1_000_000
    for reply in (Unreadable(), None, 7, "text"):
        inner = Returns(reply)
        p = wrapped(inner, Budget(50, 1.0, None), max_output_tokens=300)  # type: ignore[arg-type]
        call(p)
        report = p.report()
        assert report["usd"] == pytest.approx(reservation), reply
        assert report["stopped"] == STOP_UNKNOWN_USAGE
        with pytest.raises(BudgetExceeded):
            call(p)
        assert inner.calls == 1


class _Returns:
    calls = 0

    def __init__(self, reply: object) -> None:
        self.reply = reply

    async def chat(self, **_: object) -> object:
        self.calls += 1
        return self.reply


@pytest.mark.parametrize("raised", [asyncio.CancelledError, KeyboardInterrupt, SystemExit])
def test_a_reply_whose_reading_is_cancelled_is_charged_before_the_cancellation_goes_on(
    raised: type[BaseException],
) -> None:
    """A cancellation is not an error and is not swallowed. The call was still sent."""

    class Cancels:
        text = "{}"
        tool_calls = None

        @property
        def usage(self) -> object:
            raise raised()

    inner = _Returns(Cancels())
    p = wrapped(inner, Budget(50, 1.0, None), max_output_tokens=300)  # type: ignore[arg-type]
    with pytest.raises(raised):
        call(p)
    report = p.report()
    assert report["usd"] == pytest.approx((SMALL_BOUND * 1.0 + 300 * 2.0) / 1_000_000)
    assert report["calls_without_usage"] == 1 and report["stopped"] == STOP_UNKNOWN_USAGE
    with pytest.raises(BudgetExceeded):
        call(p)
    assert inner.calls == 1


def test_a_count_that_is_not_exactly_an_integer_is_not_usage() -> None:
    """A subclass of int brings its own arithmetic; one whose multiplication raised
    once left a sent call unbooked. Only a plain int is a token count."""

    class Hostile(int):
        def __mul__(self, other: object) -> int:
            raise RuntimeError("no arithmetic for you")

        __rmul__ = __mul__

    class Polite(int):
        pass

    for prompt, completion in ((Hostile(40), 12), (40, Hostile(12)), (Polite(40), 12)):
        reply = SimpleNamespace(text="{}", tool_calls=None, usage=SimpleNamespace(
            prompt_tokens=prompt, completion_tokens=completion))
        assert reported_usage(reply) is None
        inner = _Returns(reply)
        p = wrapped(inner, Budget(50, 1.0, None), max_output_tokens=300)  # type: ignore[arg-type]
        call(p)
        report = p.report()
        assert report["usd"] == pytest.approx((SMALL_BOUND * 1.0 + 300 * 2.0) / 1_000_000)
        assert report["stopped"] == STOP_UNKNOWN_USAGE
        with pytest.raises(BudgetExceeded):
            call(p)
        assert inner.calls == 1


def test_no_failure_while_pricing_leaves_a_sent_call_unbooked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever goes wrong between the reply and the booking, the call is charged."""
    import aftershock.llm.budget as budget

    real = budget._price
    for failure in (RuntimeError("pricing failed"), MemoryError(), asyncio.CancelledError()):
        def broken(prices: tuple[float, float], prompt: int, completion: int,
                   failure: BaseException = failure) -> float:
            if (prompt, completion) == (40, 12):   # the reply's usage, after the call was sent
                raise failure
            return real(prices, prompt, completion)

        inner = StatedUsage(40, 12)
        p = wrapped(inner, Budget(50, 1.0, None), max_output_tokens=300)  # type: ignore[arg-type]
        with monkeypatch.context() as patch:
            patch.setattr(budget, "_price", broken)
            if isinstance(failure, Exception):
                call(p)
            else:
                with pytest.raises(type(failure)):
                    call(p)
        report = p.report()
        assert report["calls_without_usage"] == 1, failure
        assert report["usd"] > 0 and report["stopped"] == STOP_UNKNOWN_USAGE
        with pytest.raises(BudgetExceeded):
            call(p)
        assert inner.calls == 1


def test_usage_far_over_the_bound_is_booked_as_stated_and_stops() -> None:
    """A believable count that breaks the bound is booked at what it says."""
    inner = StatedUsage(10**9, 10**9)
    p = wrapped(inner, Budget(50, 1.0, None), max_output_tokens=300)  # type: ignore[arg-type]
    call(p)
    report = p.report()
    assert report["usd"] == pytest.approx((10**9 * 1.0 + 10**9 * 2.0) / 1_000_000)
    assert report["calls_without_usage"] == 0
    assert report["stopped"] is not None
    with pytest.raises(BudgetExceeded):
        call(p)
    assert inner.calls == 1


def test_a_budget_shared_by_two_event_loops_never_has_two_calls_in_flight() -> None:
    """The lock orders one loop's callers. A second loop is refused, not overlapped."""
    entered = threading.Event()
    release = threading.Event()

    class Blocking:
        calls = 0
        in_flight = 0
        peak = 0

        async def chat(self, **kw: object) -> ChatResult:
            Blocking.calls += 1
            Blocking.in_flight += 1
            Blocking.peak = max(Blocking.peak, Blocking.in_flight)
            entered.set()
            while not release.is_set():
                await asyncio.sleep(0.001)
            Blocking.in_flight -= 1
            return ChatResult(text="{}", usage=TokenUsage(
                prompt_tokens=50, completion_tokens=50, model=str(kw["model"])))

    p = wrapped(Blocking(), Budget(10, 1.0, None))  # type: ignore[arg-type]
    outcomes: dict[str, object] = {}

    def loop_one() -> None:
        outcomes["first"] = call(p)

    first = threading.Thread(target=loop_one)
    first.start()
    assert entered.wait(5)
    try:
        with pytest.raises(BudgetExceeded, match="another was in flight"):
            call(p)  # a second event loop, while the first call is still out
    finally:
        release.set()
        first.join(5)
    assert isinstance(outcomes["first"], ChatResult)
    assert (Blocking.calls, Blocking.peak) == (1, 1)
    assert p.report()["stopped"] == STOP_OVERLAP
    # the first call was booked from its usage; nothing further is sent
    assert p.report()["calls"] == 1
    with pytest.raises(BudgetExceeded):
        call(p)
    assert Blocking.calls == 1


@pytest.mark.parametrize("inner", [FakeProvider(prompt=0, completion=0),
                                   Recording(usage=False)])
def test_missing_or_zero_usage_is_charged_at_the_reservation_and_stops(inner) -> None:
    p = wrapped(inner, Budget(10, 1.0, None), max_output_tokens=300)
    call(p)  # returns normally
    reservation = (SMALL_BOUND * 1.0 + 300 * 2.0) / 1_000_000
    report = p.report()
    assert report["usd"] == pytest.approx(reservation)
    assert report["usd_assumed_for_unknown_usage"] == pytest.approx(reservation)
    assert report["calls_without_usage"] == 1
    assert report["stopped"] == STOP_UNKNOWN_USAGE
    with pytest.raises(BudgetExceeded):
        call(p)


def test_an_over_long_prompt_is_refused_before_it_is_sent() -> None:
    inner = Recording()
    p = wrapped(inner, Budget(10, 1.0, None), max_output_tokens=300)
    # 1000 - 300 = 700 tokens of room; 330 two-byte characters + "s" + overhead = 709.
    with pytest.raises(BudgetExceeded, match="exceeds max_tokens_per_call"):
        asyncio.run(p.chat(model="m", system="s", user="é" * 330, temperature=0.0))
    assert inner.kwargs == []
    report = p.report()
    assert report["calls"] == 0 and report["refused_calls"] == 1
    assert report["stopped"] == STOP_PROMPT_TOO_LONG


def test_the_output_cap_reaches_the_wrapped_provider_on_every_call() -> None:
    inner = Recording()
    p = wrapped(inner, Budget(10, 1.0, None), max_output_tokens=300)
    for user in ("a", "bb", "ccc"):
        asyncio.run(p.chat(model="m", system="s", user=user, temperature=0.0))
    assert [kw["max_output_tokens"] for kw in inner.kwargs] == [300, 300, 300]
    # Without an explicit cap, the cap is the room the prompt leaves.
    inner = Recording()
    p = wrapped(inner, Budget(10, 1.0, None))
    call(p)
    assert inner.kwargs[0]["max_output_tokens"] == 1000 - SMALL_BOUND


def test_the_reservation_never_exceeds_the_planned_worst_case() -> None:
    # A prompt that uses exactly the room the output cap leaves is charged the planned
    # worst case, and that worst case is below "every token at the higher price".
    inner = Recording(usage=False)
    p = wrapped(inner, Budget(10, 1.0, None), max_output_tokens=300)
    user = "x" * (700 - SMALL_BOUND + 1)
    assert input_token_bound("s", user) == 700
    asyncio.run(p.chat(model="m", system="s", user=user, temperature=0.0))
    planned = worst_case_call_usd("m", 1000, lookup, max_output_tokens=300)
    assert planned == pytest.approx((700 * 1.0 + 300 * 2.0) / 1_000_000)
    assert p.report()["usd"] == pytest.approx(planned)
    assert planned <= worst_case_call_usd("m", 1000, lookup)


def test_max_output_tokens_must_fit_the_per_call_bound() -> None:
    with pytest.raises(ValueError):
        BudgetedProvider(FakeProvider(), Budget(1, 1.0, None), max_tokens_per_call=100,
                         max_output_tokens=100)
    with pytest.raises(ValueError):
        BudgetedProvider(FakeProvider(), Budget(1, 1.0, None), max_tokens_per_call=100,
                         max_output_tokens=0)


def _body(max_output_tokens: int | None) -> dict:
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "{}"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

    provider = QwenProvider(api_key="k", base_url="https://dashscope-intl.example/v1",
                            transport=httpx.MockTransport(handler), max_retries=0)
    kwargs = {} if max_output_tokens is None else {"max_output_tokens": max_output_tokens}
    asyncio.run(provider.chat(model="qwen3.5-flash", system="sys", user="usr",
                              temperature=0.3, seed=7, **kwargs))
    return captured[0]


def test_request_bodies_are_unchanged_without_an_output_cap() -> None:
    expected = {
        "model": "qwen3.5-flash",
        "messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}],
        "temperature": 0.3, "seed": 7,
        "response_format": {"type": "json_object"}, "enable_thinking": False,
    }
    assert _body(None) == expected
    assert list(_body(None)) == list(expected)
    assert _body(256) == {**expected, "max_tokens": 256}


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
    budgeted = BudgetedProvider(probe, Budget(10, 1.0, None), max_tokens_per_call=10_000)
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

    budgeted = BudgetedProvider(Touching(), Budget(1000, 10.0, None), max_tokens_per_call=10_000,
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
    budgeted = BudgetedProvider(probe, Budget(8, 1.0, None), max_tokens_per_call=10_000)
    run = _run(tmp_path, budgeted, run_id="exact", ticks=4)
    assert run.manifest["ticks_completed"] == 4
    assert budgeted.exhausted() == STOP_CALLS
    assert assess_run(run.run_dir)["verdict"] == "valid"
