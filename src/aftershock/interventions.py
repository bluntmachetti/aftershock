"""Scheduled interventions on agents, shared by every domain.

An intervention changes what a controller does without telling any other agent
that it happened: peers have to infer a problem from what they are allowed to
observe. The world is never touched from here.

:class:`SilencedAgent` makes one agent unresponsive for a window of ticks. While
silenced it returns an empty response whose ``error`` starts with
``"silenced@"`` so analysis can tell a scheduled silence apart from a provider
or harness failure. With ``stale_return`` the agent, on its first tick back,
acts once on what it knew before the window — its remembered observation —
rather than on the current one. Whatever it then attempts must be judged by the
world against current state; a correct world rejects every action that relied
on ownership or versions that have since changed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from aftershock.kernel.agents import Agent
from aftershock.kernel.protocol import AgentResponse, Observation

SILENCE_ERROR_PREFIX = "silenced@"


@dataclass(frozen=True)
class Silence:
    """Silence ``agent`` for ticks ``from_tick <= t < until_tick`` (forever if None)."""

    agent: str
    from_tick: int
    until_tick: int | None = None
    stale_return: bool = False

    def __post_init__(self) -> None:
        if self.from_tick < 0:
            raise ValueError(f"from_tick must be >= 0, got {self.from_tick}")
        if self.until_tick is not None and self.until_tick <= self.from_tick:
            raise ValueError(
                f"until_tick ({self.until_tick}) must be greater than "
                f"from_tick ({self.from_tick})"
            )
        if self.stale_return and self.until_tick is None:
            raise ValueError("stale_return needs an until_tick: the agent never returns")

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "from_tick": self.from_tick,
            "until_tick": self.until_tick,
            "stale_return": self.stale_return,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Silence:
        return cls(
            agent=data["agent"],
            from_tick=int(data["from_tick"]),
            until_tick=None if data.get("until_tick") is None else int(data["until_tick"]),
            stale_return=bool(data.get("stale_return", False)),
        )


def is_scheduled_silence(error: str) -> bool:
    """True when an ``AgentResponse.error`` marks a scheduled silence, not a failure."""
    return error.startswith(SILENCE_ERROR_PREFIX)


class SilencedAgent(Agent):
    """Wrap ``base`` so it is unresponsive during the :class:`Silence` window."""

    def __init__(self, base: Agent, silence: Silence) -> None:
        super().__init__(base.agent_id, base.role)
        if silence.agent != base.agent_id:
            raise ValueError(
                f"silence targets {silence.agent!r} but wraps agent {base.agent_id!r}"
            )
        self._base = base
        self._silence = silence
        self._remembered: Observation | None = None
        self._returned = False

    @property
    def base(self) -> Agent:
        return self._base

    @property
    def silence(self) -> Silence:
        return self._silence

    async def act(self, observation: Observation) -> AgentResponse:
        tick = observation.tick
        silence = self._silence
        if tick < silence.from_tick:
            self._remembered = observation
            return await self._base.act(observation)
        if silence.until_tick is None or tick < silence.until_tick:
            return AgentResponse(
                agent_id=self.agent_id,
                error=f"{SILENCE_ERROR_PREFIX}{silence.from_tick}",
            )
        if silence.stale_return and not self._returned and self._remembered is not None:
            self._returned = True
            return await self._act_stale(self._remembered, observation)
        self._returned = True
        return await self._base.act(observation)

    async def _act_stale(self, remembered: Observation, current: Observation) -> AgentResponse:
        """One action from pre-outage knowledge.

        A controller may define ``act_stale(remembered, current)`` to say what it
        does when it resumes without re-reading the world; otherwise it is simply
        shown its remembered observation stamped with the current tick (so the
        ids it mints are fresh while everything it believes is old).
        """
        act_stale = getattr(self._base, "act_stale", None)
        if act_stale is not None:
            return await act_stale(remembered, current)
        return await self._base.act(remembered.model_copy(update={"tick": current.tick}))

    def input_record(self) -> dict[str, Any] | None:
        record = getattr(self._base, "input_record", None)
        return record() if record is not None else None

    def pop_adapter_rejections(self) -> list[Any]:
        pop = getattr(self._base, "pop_adapter_rejections", None)
        return pop() if pop is not None else []


def apply_silences(agents: dict[str, Agent], silences: list[Silence]) -> dict[str, Agent]:
    """Return ``agents`` with each silenced agent wrapped. Unknown targets are an error."""
    wrapped = dict(agents)
    seen: set[str] = set()
    for silence in silences:
        if silence.agent not in wrapped:
            raise ValueError(
                f"silence target {silence.agent!r} not in roster {sorted(wrapped)}"
            )
        if silence.agent in seen:
            raise ValueError(f"agent {silence.agent!r} is silenced more than once")
        seen.add(silence.agent)
        wrapped[silence.agent] = SilencedAgent(wrapped[silence.agent], silence)
    return wrapped
