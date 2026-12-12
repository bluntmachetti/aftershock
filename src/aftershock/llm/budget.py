"""Explicit spending limits for model calls, an abort file, and a run stopper.

:class:`BudgetedProvider` wraps any :class:`~aftershock.llm.provider.Provider` and
refuses a call, before it is made, when

- the model has no known price (:class:`UnpricedModel`) — an unpriced call can never
  be made through this wrapper, so a cost total is never silently incomplete;
- the abort file exists (:class:`RunAborted`);
- the call budget is spent, or the next call could push the spend past a limit
  (:class:`BudgetExceeded`).

**Pre-call projection.** The wrapper cannot know a call's cost in advance, so it
assumes the worst: one call uses at most ``max_tokens_per_call`` tokens (prompt plus
completion), all billed at the model's higher per-token price. A call is refused
when ``spent_usd + reserved_usd + worst_case_cost_of_one_call > max_usd`` (and the
same for tokens when a token limit is set). ``reserved_usd`` is the worst case of
calls still in flight, so concurrent seats cannot all pass the check at once. The
bound is an assumption the caller makes, not something the endpoint enforces: when
a finished call reports more tokens than the bound, the budget records the
violation and refuses every later call.

A call is counted when it starts, so a call that fails, times out or is cancelled
still uses up one unit of the call budget. Its tokens are unknown and are not
billed; :meth:`BudgetedProvider.report` counts such calls separately.

:func:`abort_when_exhausted` returns a tick listener for
:func:`aftershock.runner.run_domain` that stops the run at the end of the tick in
which the budget ran out or the abort file appeared, instead of letting the
remaining ticks run with failing seats. It raises :class:`RunStopped`, which
derives from ``BaseException`` because the engine deliberately swallows ordinary
exceptions raised by tick listeners. The stopped run never reaches its finalized
marker, so :func:`aftershock.validity.assess_run` reports it as not valid.
"""

from __future__ import annotations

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
STOP_BOUND = "a call used more tokens than max_tokens_per_call"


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
) -> float | None:
    """Most one call can cost: every token billed at the higher price. None if unpriced."""
    prices = price_lookup(model)
    if prices is None:
        return None
    return max_tokens_per_call * max(prices) / 1_000_000


class BudgetedProvider:
    """A :class:`Provider` that enforces a :class:`Budget` and an abort file."""

    def __init__(
        self,
        inner: Provider,
        budget: Budget,
        *,
        max_tokens_per_call: int,
        price_of: Callable[[str], tuple[float, float] | None] = price_of,
        abort_file: Path | None = None,
    ) -> None:
        if (
            isinstance(max_tokens_per_call, bool)
            or not isinstance(max_tokens_per_call, int)
            or max_tokens_per_call <= 0
        ):
            raise ValueError("max_tokens_per_call must be a positive integer")
        self._inner = inner
        self.budget = budget
        self.max_tokens_per_call = max_tokens_per_call
        self._price_of = price_of
        self.abort_file = Path(abort_file) if abort_file is not None else None
        self.calls = 0
        self.calls_without_usage = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.spent_usd = 0.0
        self._reserved_usd = 0.0
        self._reserved_tokens = 0
        self.refused = 0
        self.stop_reason: str | None = None
        self.by_model: dict[str, dict[str, Any]] = {}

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
        return self.prompt_tokens + self.completion_tokens

    def abort_requested(self) -> bool:
        return self.abort_file is not None and self.abort_file.exists()

    def _stop(self, reason: str) -> None:
        if self.stop_reason is None:
            self.stop_reason = reason

    def _refuse(self, exc_type: type[ProviderError], reason: str, detail: str) -> ProviderError:
        self.refused += 1
        self._stop(reason)
        return exc_type(f"{reason}: {detail}")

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
        worst = worst_case_call_usd(model, self.max_tokens_per_call, self._price_of)
        if worst is None:
            raise self._refuse(UnpricedModel, STOP_UNPRICED, f"{model!r} has no known price")
        if self.abort_requested():
            raise self._refuse(RunAborted, STOP_ABORT_FILE, "no further model calls")
        if self.stop_reason is not None:
            raise self._refuse(BudgetExceeded, self.stop_reason, "no further model calls")
        if self.calls >= self.budget.max_calls:
            raise self._refuse(
                BudgetExceeded, STOP_CALLS, f"{self.calls} of {self.budget.max_calls} calls used")
        if self.spent_usd + self._reserved_usd + worst > self.budget.max_usd:
            raise self._refuse(
                BudgetExceeded, STOP_USD,
                f"spent ${self.spent_usd:.6f} + in flight ${self._reserved_usd:.6f} + worst "
                f"case ${worst:.6f} for one call exceeds ${self.budget.max_usd:.6f}")
        limit = self.budget.max_total_tokens
        if limit is not None and (
            self.total_tokens + self._reserved_tokens + self.max_tokens_per_call > limit
        ):
            raise self._refuse(
                BudgetExceeded, STOP_TOKENS,
                f"{self.total_tokens} tokens used + {self._reserved_tokens} in flight + "
                f"{self.max_tokens_per_call} for one call exceeds {limit}")

        self.calls += 1
        self._reserved_usd += worst
        self._reserved_tokens += self.max_tokens_per_call
        try:
            result = await self._inner.chat(
                model=model, system=system, user=user, temperature=temperature,
                json_mode=json_mode, tools=tools, tool_choice=tool_choice, seed=seed,
            )
        except BaseException:
            self.calls_without_usage += 1
            raise
        finally:
            self._reserved_usd -= worst
            self._reserved_tokens -= self.max_tokens_per_call
        self._book(model, result)
        return result

    def _book(self, model: str, result: ChatResult) -> None:
        usage = result.usage
        prices = self._price_of(model) or (0.0, 0.0)
        prompt = int(usage.prompt_tokens)
        completion = int(usage.completion_tokens)
        # Priced from this wrapper's own table, so the budget never depends on how
        # the wrapped provider prices (or fails to price) a call.
        cost = (prompt * prices[0] + completion * prices[1]) / 1_000_000
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        self.spent_usd += cost
        row = self.by_model.setdefault(
            model, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "usd": 0.0})
        row["calls"] += 1
        row["prompt_tokens"] += prompt
        row["completion_tokens"] += completion
        row["usd"] += cost
        if prompt + completion > self.max_tokens_per_call:
            self._stop(STOP_BOUND)

    def report(self) -> dict[str, Any]:
        """Calls, tokens and USD spent, the limits, and why spending stopped (if it did)."""
        return {
            "limits": {**self.budget.to_dict(), "max_tokens_per_call": self.max_tokens_per_call},
            "calls": self.calls,
            "calls_without_usage": self.calls_without_usage,
            "refused_calls": self.refused,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "usd": round(self.spent_usd, 8),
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
