"""Explicit spending limits for model calls, an abort file, and a run stopper.

:class:`BudgetedProvider` wraps any :class:`~aftershock.llm.provider.Provider` and
refuses a call, before it is sent, when

- the model has no known price (:class:`UnpricedModel`) — an unpriced call can never
  be made through this wrapper, so a cost total is never silently incomplete;
- the abort file exists (:class:`RunAborted`);
- spending has already been stopped, the call budget is spent, the prompt is too
  long for the per-call bound, or the call could push the spend past a limit
  (:class:`BudgetExceeded`).

The wrapper fails closed:

**One call in flight.** The budget check, the call and the booking of its usage are
one critical section, held under an ``asyncio.Lock``. Seats that call at the same
time wait their turn (lock acquisition is first come, first served, so a
deterministic caller gets a deterministic order), and every check sees the spend of
every earlier call. The lock orders the callers of one event loop. A budget shared by
a second event loop or thread is not made to wait: a call that arrives while another
is in flight is refused and spending stops (:data:`STOP_OVERLAP`).

**A bound on every call before it is sent.** The output is capped: the wrapped
provider is passed ``max_output_tokens`` on every call (the configured cap, or, when
none is configured, the room the prompt leaves under ``max_tokens_per_call``). The
input is bounded by :func:`input_token_bound`: the UTF-8 byte length of the system
prompt, the user prompt and the serialized tools, plus a fixed allowance per message
for the chat template. The rule rests on one assumption about the endpoint: its
tokenizer is a byte-level BPE (as Qwen's is), in which every token covers at least
one byte of the text, so a text of ``n`` bytes is at most ``n`` tokens. A call whose
input bound plus output cap exceeds ``max_tokens_per_call`` is refused without being
sent. The call then reserves ``price(input bound, output cap)`` and is refused when
``spent + reservation`` would exceed the USD limit (or, when a token limit is set,
``tokens used + max_tokens_per_call`` would exceed it).

**Unknown usage is charged in full.** A call that raises (any exception, including
cancellation by a timeout), or whose reply does not state both a prompt and a
completion token count as positive integers (missing, partial, zero, negative or
malformed usage), is booked at its full reservation (and ``max_tokens_per_call``
tokens), reported separately, and stops spending (:data:`STOP_UNKNOWN_USAGE`). The
original exception is re-raised after booking.

**Residual.** A call that reports more tokens than its bound (an endpoint that
ignored the output cap, or a tokenizer the byte rule does not hold for) is booked
at its reported usage and stops spending (:data:`STOP_BOUND`). Because only one call
is ever in flight, the spend can then exceed the USD limit by at most that one
call's excess over its reservation.

A call is counted when it is sent, so a call that fails, times out or is cancelled
still uses up one unit of the call budget.

:func:`abort_when_exhausted` returns a tick listener for
:func:`aftershock.runner.run_domain` that stops the run at the end of the tick in
which the budget ran out or the abort file appeared, instead of letting the
remaining ticks run with failing seats. It raises :class:`RunStopped`, which
derives from ``BaseException`` because the engine deliberately swallows ordinary
exceptions raised by tick listeners. The stopped run never reaches its finalized
marker, so :func:`aftershock.validity.assess_run` reports it as not valid.
"""

from __future__ import annotations

import asyncio
import json
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aftershock.llm.provider import ChatResult, Provider, ProviderError, price_of

STOP_CALLS = "call budget spent"
STOP_USD = "USD budget spent"
STOP_TOKENS = "token budget spent"
STOP_ABORT_FILE = "abort file present"
STOP_UNPRICED = "unpriced model refused"
STOP_BOUND = "a call used more tokens than its pre-dispatch bound"
STOP_UNKNOWN_USAGE = "a call ended with unknown usage; charged at its reservation"
STOP_PROMPT_TOO_LONG = "a prompt's token bound plus the output cap exceeds max_tokens_per_call"
STOP_OVERLAP = "a call arrived while another was in flight"

# Chat-template allowance per message (role markers, separators); three messages are
# counted: system, user, and the assistant turn the template opens for the reply.
MESSAGE_OVERHEAD_TOKENS = 16
TEMPLATE_MESSAGES = 3
# Allowance for the text a chat template wraps around tool definitions.
TOOLS_OVERHEAD_TOKENS = 512


def input_token_bound(system: str, user: str, tools: list[dict] | None = None) -> int:
    """An upper bound on the prompt tokens of one chat call, computed before it is sent.

    UTF-8 bytes of the system and user text, plus the serialized tools (the longer
    of the ASCII-escaped and the raw UTF-8 JSON forms, indented, so the bound holds
    whichever form a template uses) and :data:`TOOLS_OVERHEAD_TOKENS`, plus
    :data:`MESSAGE_OVERHEAD_TOKENS` for each of :data:`TEMPLATE_MESSAGES` messages.
    Valid for byte-level BPE tokenizers, where every token covers at least one byte.
    """
    n = len(system.encode("utf-8")) + len(user.encode("utf-8"))
    n += TEMPLATE_MESSAGES * MESSAGE_OVERHEAD_TOKENS
    if tools:
        n += TOOLS_OVERHEAD_TOKENS + max(
            len(json.dumps(tools, indent=2, ensure_ascii=True).encode("utf-8")),
            len(json.dumps(tools, indent=2, ensure_ascii=False).encode("utf-8")),
        )
    return n


class BudgetExceeded(ProviderError):
    """The call would exceed (or the budget has already reached) a spending limit."""


class UnpricedModel(ProviderError):
    """The model has no known price, so its cost could not be bounded."""


class RunAborted(ProviderError):
    """The abort file exists; no further model call is made."""


class RunStopped(BaseException):  # noqa: N818 - a stop signal, not an error condition
    """Raised by :func:`abort_when_exhausted` to end a run after the current tick.

    A ``BaseException`` so that it passes through the engine's guard around tick
    listeners (which suppresses ``Exception``) and through the runner unfinalized.
    """

    def __init__(self, reason: str, report: dict[str, Any]) -> None:
        super().__init__(reason)
        self.reason = reason
        self.report = report


@dataclass(frozen=True)
class Budget:
    """Explicit limits. Every limit must be stated; there is no unlimited default.

    ``max_total_tokens`` must be passed: an int caps prompt plus completion tokens
    over all calls, ``None`` states that only calls and USD are capped.
    """

    max_calls: int
    max_usd: float
    max_total_tokens: int | None

    def __post_init__(self) -> None:
        if isinstance(self.max_calls, bool) or not isinstance(self.max_calls, int):
            raise ValueError("max_calls must be an integer")
        if self.max_calls <= 0:
            raise ValueError(f"max_calls must be positive, got {self.max_calls}")
        if not isinstance(self.max_usd, int | float) or isinstance(self.max_usd, bool):
            raise ValueError("max_usd must be a number")
        if not self.max_usd > 0 or self.max_usd == float("inf"):
            raise ValueError(f"max_usd must be positive and finite, got {self.max_usd}")
        if self.max_total_tokens is not None and (
            isinstance(self.max_total_tokens, bool)
            or not isinstance(self.max_total_tokens, int)
            or self.max_total_tokens <= 0
        ):
            raise ValueError(
                f"max_total_tokens must be a positive integer or None, "
                f"got {self.max_total_tokens!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_calls": self.max_calls,
            "max_usd": self.max_usd,
            "max_total_tokens": self.max_total_tokens,
        }


def worst_case_call_usd(
    model: str,
    max_tokens_per_call: int,
    price_lookup: Callable[[str], tuple[float, float] | None] = price_of,
    *,
    max_output_tokens: int | None = None,
) -> float | None:
    """Most the budget can charge for one call to ``model``. None if unpriced.

    With ``max_output_tokens`` set, the call's input bound is at most
    ``max_tokens_per_call - max_output_tokens`` tokens (a longer prompt is refused
    before it is sent), so the most it can be charged is that many input tokens at
    the input price plus the output cap at the output price. Without it, every token
    is billed at the higher price, an upper bound for any split.
    """
    prices = price_lookup(model)
    if prices is None:
        return None
    if max_output_tokens is None:
        return max_tokens_per_call * max(prices) / 1_000_000
    return _price(prices, max_tokens_per_call - max_output_tokens, max_output_tokens)


def _price(prices: tuple[float, float], prompt: int, completion: int) -> float:
    return (prompt * prices[0] + completion * prices[1]) / 1_000_000


# No call uses a billion tokens. A count above this is not a statement of cost.
_MOST_TOKENS_A_REPLY_CAN_REPORT = 1_000_000_000


def _positive_int(value: Any) -> bool:
    # Exactly an int: not a boolean, and not a subclass whose arithmetic is its own.
    return type(value) is int and 0 < value <= _MOST_TOKENS_A_REPLY_CAN_REPORT


def reported_usage(result: Any) -> tuple[int, int] | None:
    """(prompt tokens, completion tokens) when a reply states what it cost; else None.

    Both figures must be there, as positive integers no larger than a reply could
    use. A reply that states only one of them, a zero, a negative number, a number
    too large to be a token count or anything that is not an integer has not told us
    its cost: a provider fills a missing figure with zero, and a call that was
    answered used at least one token each way. Such a call is charged as unknown.
    An error raised by the reply object while it is read means the same. (Something
    that is not an error, such as a cancellation, passes through; the caller charges
    the call before letting it go on.)
    """
    try:
        usage = getattr(result, "usage", None)
        prompt = getattr(usage, "prompt_tokens", None)
        completion = getattr(usage, "completion_tokens", None)
        if not _positive_int(prompt) or not _positive_int(completion):
            return None
        return prompt, completion
    except Exception:  # noqa: BLE001 — a reply that cannot be read has stated no cost
        return None


def _stated_cost(result: Any, prices: tuple[float, float]) -> tuple[float, int, int] | None:
    """(USD, prompt tokens, completion tokens) a reply states, or None when it states
    no cost that can be booked. No error raised on the way gets out of here."""
    try:
        usage = reported_usage(result)
        if usage is None:
            return None
        cost = _price(prices, *usage)
        if type(cost) is not float or not math.isfinite(cost) or cost < 0:
            return None
        return cost, usage[0], usage[1]
    except Exception:  # noqa: BLE001 — a reply that cannot be priced has stated no cost
        return None


class BudgetedProvider:
    """A :class:`Provider` that enforces a :class:`Budget` and an abort file, fail closed.

    ``max_output_tokens`` is the output cap passed to the wrapped provider on every
    call; it must leave room for a prompt under ``max_tokens_per_call``. When it is
    None the cap of each call is the room its prompt leaves.
    """

    def __init__(
        self,
        inner: Provider,
        budget: Budget,
        *,
        max_tokens_per_call: int,
        max_output_tokens: int | None = None,
        price_of: Callable[[str], tuple[float, float] | None] = price_of,
        abort_file: Path | None = None,
    ) -> None:
        if not _positive_int(max_tokens_per_call):
            raise ValueError("max_tokens_per_call must be a positive integer")
        if max_output_tokens is not None and (
            not _positive_int(max_output_tokens) or max_output_tokens >= max_tokens_per_call
        ):
            raise ValueError(
                "max_output_tokens must be a positive integer below max_tokens_per_call")
        self._inner = inner
        self.budget = budget
        self.max_tokens_per_call = max_tokens_per_call
        self.max_output_tokens = max_output_tokens
        self._price_of = price_of
        self.abort_file = Path(abort_file) if abort_file is not None else None
        self.calls = 0
        self.calls_without_usage = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.assumed_tokens = 0
        self.spent_usd = 0.0
        self.assumed_usd = 0.0
        self.refused = 0
        self.stop_reason: str | None = None
        self.by_model: dict[str, dict[str, Any]] = {}
        # One lock per event loop: a lock is bound to the loop it first waits in, and
        # the pilot runs each cell in its own loop. Calls never span loops.
        self._loop_lock: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None
        # The lock above orders the calls of one event loop. This flag is the guarantee
        # itself: a call that finds another in flight (a second loop or thread sharing
        # this budget) is refused and spending stops; it never waits and never overlaps.
        self._flight_guard = threading.Lock()
        self._in_flight = False

    @property
    def base_url(self) -> str:
        """The wrapped provider's endpoint, for host labelling only (never recorded)."""
        url = getattr(self._inner, "base_url", None)
        if not isinstance(url, str):
            raise AttributeError("the wrapped provider has no base_url")
        return url

    @property
    def _timeout_s(self) -> Any:
        return getattr(self._inner, "_timeout_s", None)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens + self.assumed_tokens

    def abort_requested(self) -> bool:
        return self.abort_file is not None and self.abort_file.exists()

    def _stop(self, reason: str) -> None:
        if self.stop_reason is None:
            self.stop_reason = reason

    def _refuse(self, exc_type: type[ProviderError], reason: str, detail: str) -> ProviderError:
        self.refused += 1
        self._stop(reason)
        return exc_type(f"{reason}: {detail}")

    def _lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._loop_lock is None or self._loop_lock[0] is not loop:
            self._loop_lock = (loop, asyncio.Lock())
        return self._loop_lock[1]

    def exhausted(self) -> str | None:
        """Why no further call can be made, or None while one still could be."""
        if self.stop_reason is not None:
            return self.stop_reason
        if self.abort_requested():
            return STOP_ABORT_FILE
        if self.calls >= self.budget.max_calls:
            return STOP_CALLS
        if self.spent_usd >= self.budget.max_usd:
            return STOP_USD
        limit = self.budget.max_total_tokens
        if limit is not None and self.total_tokens >= limit:
            return STOP_TOKENS
        return None

    async def chat(
        self,
        *,
        model: str,
        system: str,
        user: str,
        temperature: float,
        json_mode: bool = True,
        tools: list[dict] | None = None,
        tool_choice: str | None = None,
        seed: int | None = None,
    ) -> ChatResult:
        async with self._lock():
            with self._flight_guard:
                overlap = self._in_flight
                self._in_flight = True
            if overlap:
                raise self._refuse(BudgetExceeded, STOP_OVERLAP, "no further model calls")
            try:
                prices, input_bound, output_cap, reservation = self._admit(
                    model, system, user, tools)
                self.calls += 1
                # Once the call is sent it must be charged, whatever happens next: the
                # provider raising, a cancellation, or a reply that cannot be read or
                # priced. Everything up to the booking is inside this one guard, and
                # what it does not turn into a stated cost is charged as unknown.
                try:
                    result = await self._inner.chat(
                        model=model, system=system, user=user, temperature=temperature,
                        json_mode=json_mode, tools=tools, tool_choice=tool_choice, seed=seed,
                        max_output_tokens=output_cap,
                    )
                    stated = _stated_cost(result, prices)
                except BaseException:
                    self._book_unknown(model, reservation)
                    raise
                if stated is None:
                    self._book_unknown(model, reservation)
                else:
                    cost, prompt, completion = stated
                    self._book(model, cost, prompt, completion)
                    if (prompt > input_bound or completion > output_cap
                            or prompt + completion > self.max_tokens_per_call):
                        self._stop(STOP_BOUND)
                return result
            finally:
                self._in_flight = False

    def _admit(
        self, model: str, system: str, user: str, tools: list[dict] | None
    ) -> tuple[tuple[float, float], int, int, float]:
        """Every pre-dispatch check; returns (prices, input bound, output cap, reservation)."""
        prices = self._price_of(model)
        if prices is None:
            raise self._refuse(UnpricedModel, STOP_UNPRICED, f"{model!r} has no known price")
        if self.abort_requested():
            raise self._refuse(RunAborted, STOP_ABORT_FILE, "no further model calls")
        if self.stop_reason is not None:
            raise self._refuse(BudgetExceeded, self.stop_reason, "no further model calls")
        if self.calls >= self.budget.max_calls:
            raise self._refuse(
                BudgetExceeded, STOP_CALLS, f"{self.calls} of {self.budget.max_calls} calls used")
        input_bound = input_token_bound(system, user, tools)
        output_cap = (self.max_output_tokens if self.max_output_tokens is not None
                      else self.max_tokens_per_call - input_bound)
        if output_cap <= 0 or input_bound + output_cap > self.max_tokens_per_call:
            raise self._refuse(
                BudgetExceeded, STOP_PROMPT_TOO_LONG,
                f"input bound {input_bound} + output cap {max(output_cap, 0)} tokens "
                f"exceeds max_tokens_per_call {self.max_tokens_per_call}")
        reservation = _price(prices, input_bound, output_cap)
        if self.spent_usd + reservation > self.budget.max_usd:
            raise self._refuse(
                BudgetExceeded, STOP_USD,
                f"spent ${self.spent_usd:.6f} + worst case ${reservation:.6f} for this call "
                f"(input bound {input_bound} + output cap {output_cap} tokens) exceeds "
                f"${self.budget.max_usd:.6f}")
        limit = self.budget.max_total_tokens
        if limit is not None and self.total_tokens + self.max_tokens_per_call > limit:
            raise self._refuse(
                BudgetExceeded, STOP_TOKENS,
                f"{self.total_tokens} tokens used + {self.max_tokens_per_call} for one call "
                f"exceeds {limit}")
        return prices, input_bound, output_cap, reservation

    def _model_row(self, model: str) -> dict[str, Any]:
        return self.by_model.setdefault(model, {
            "calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "usd": 0.0,
            "calls_without_usage": 0})

    def _book(self, model: str, cost: float, prompt: int, completion: int) -> None:
        # ``cost`` is priced from this wrapper's own table, so the budget never depends
        # on how the wrapped provider prices (or fails to price) a call. It is worked
        # out, and checked to be a finite amount, before anything is booked here.
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        self.spent_usd += cost
        row = self._model_row(model)
        row["calls"] += 1
        row["prompt_tokens"] += prompt
        row["completion_tokens"] += completion
        row["usd"] += cost

    def _book_unknown(self, model: str, reservation: float) -> None:
        """Charge a call whose usage is unknown at its full reservation, and stop."""
        self.calls_without_usage += 1
        self.assumed_tokens += self.max_tokens_per_call
        self.assumed_usd += reservation
        self.spent_usd += reservation
        row = self._model_row(model)
        row["calls"] += 1
        row["calls_without_usage"] += 1
        row["usd"] += reservation
        self._stop(STOP_UNKNOWN_USAGE)

    def report(self) -> dict[str, Any]:
        """Calls, tokens and USD spent, the limits, and why spending stopped (if it did).

        ``usd`` and ``total_tokens`` include what was charged for calls with unknown
        usage, which ``usd_assumed_for_unknown_usage`` and
        ``tokens_assumed_for_unknown_usage`` report on their own.
        """
        return {
            "limits": {**self.budget.to_dict(), "max_tokens_per_call": self.max_tokens_per_call,
                       "max_output_tokens": self.max_output_tokens},
            "calls": self.calls,
            "calls_without_usage": self.calls_without_usage,
            "refused_calls": self.refused,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "tokens_assumed_for_unknown_usage": self.assumed_tokens,
            "total_tokens": self.total_tokens,
            "usd": round(self.spent_usd, 8),
            "usd_assumed_for_unknown_usage": round(self.assumed_usd, 8),
            "by_model": {
                m: {**row, "usd": round(row["usd"], 8)} for m, row in sorted(self.by_model.items())
            },
            "stopped": self.exhausted(),
        }


def abort_when_exhausted(
    budgeted: BudgetedProvider, *, final_tick: int | None = None
) -> Callable[[Any, dict[str, Any]], None]:
    """A ``run_domain(tick_listener=...)`` that ends the run once spending must stop.

    At the end of every tick it raises :class:`RunStopped` if the budget can make no
    further call or the abort file exists. With ``final_tick`` set, the listener
    does not stop the run at that tick: the run is about to finish on its own, and
    the caller checks the budget before starting anything else.
    """

    def listener(record: Any, world_state: dict[str, Any]) -> None:  # noqa: ARG001
        if final_tick is not None and record.tick >= final_tick:
            return
        reason = budgeted.exhausted()
        if reason is not None:
            raise RunStopped(f"stopped after tick {record.tick}: {reason}", budgeted.report())

    return listener
