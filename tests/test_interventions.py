"""SilencedAgent: scheduled unresponsiveness, optionally with a stale return."""

from __future__ import annotations

import pytest

from aftershock.interventions import (
    Silence,
    SilencedAgent,
    apply_silences,
    is_scheduled_silence,
)
from aftershock.kernel.agents import Agent
from aftershock.kernel.protocol import AgentResponse, Decision, Observation


class EchoAgent(Agent):
    """Emits one decision naming the tick and the marker it saw in its view."""

    def __init__(self, agent_id: str = "a") -> None:
        super().__init__(agent_id, "role")
        self.seen: list[tuple[int, object]] = []

    async def act(self, observation: Observation) -> AgentResponse:
        marker = observation.view.get("marker")
        self.seen.append((observation.tick, marker))
        return AgentResponse(
            agent_id=self.agent_id,
            decisions=(
                Decision(
                    decision_id=f"{self.agent_id}-t{observation.tick}-0",
                    agent_id=self.agent_id,
                    decision_type="echo",
                    params={"marker": marker},
                ),
            ),
        )


class StaleAwareAgent(EchoAgent):
    async def act_stale(self, remembered: Observation, current: Observation) -> AgentResponse:
        return AgentResponse(
            agent_id=self.agent_id,
            decisions=(
                Decision(
                    decision_id=f"{self.agent_id}-t{current.tick}-stale",
                    agent_id=self.agent_id,
                    decision_type="finish",
                    params={"believed": remembered.view.get("marker")},
                ),
            ),
        )


def _obs(tick: int, agent_id: str = "a") -> Observation:
    return Observation(tick=tick, agent_id=agent_id, role="role", view={"marker": f"m{tick}"})


async def _run(agent: Agent, ticks: range) -> list[AgentResponse]:
    return [await agent.act(_obs(t)) for t in ticks]


def test_silence_validation() -> None:
    with pytest.raises(ValueError, match="from_tick"):
        Silence(agent="a", from_tick=-1)
    with pytest.raises(ValueError, match="must be greater"):
        Silence(agent="a", from_tick=5, until_tick=5)
    with pytest.raises(ValueError, match="never returns"):
        Silence(agent="a", from_tick=5, stale_return=True)


def test_silence_round_trips_through_dict() -> None:
    silence = Silence(agent="a", from_tick=5, until_tick=15, stale_return=True)
    assert Silence.from_dict(silence.to_dict()) == silence
    assert Silence.from_dict({"agent": "a", "from_tick": 3}) == Silence(agent="a", from_tick=3)


async def test_permanent_silence_from_tick() -> None:
    base = EchoAgent()
    agent = SilencedAgent(base, Silence(agent="a", from_tick=2))
    responses = await _run(agent, range(5))
    assert [bool(r.decisions) for r in responses] == [True, True, False, False, False]
    assert [r.error for r in responses[2:]] == ["silenced@2"] * 3
    assert all(is_scheduled_silence(r.error) for r in responses[2:])
    # The wrapped controller is never consulted while silenced.
    assert [t for t, _ in base.seen] == [0, 1]


async def test_window_then_normal_return_uses_current_observation() -> None:
    base = EchoAgent()
    agent = SilencedAgent(base, Silence(agent="a", from_tick=1, until_tick=3))
    responses = await _run(agent, range(5))
    assert [bool(r.decisions) for r in responses] == [True, False, False, True, True]
    assert responses[3].decisions[0].params == {"marker": "m3"}
    assert base.seen == [(0, "m0"), (3, "m3"), (4, "m4")]


async def test_stale_return_acts_once_on_remembered_view_with_fresh_ids() -> None:
    base = EchoAgent()
    agent = SilencedAgent(base, Silence(agent="a", from_tick=2, until_tick=4, stale_return=True))
    responses = await _run(agent, range(6))
    stale = responses[4].decisions[0]
    # Believes what it saw at tick 1 (its last tick before the window) ...
    assert stale.params == {"marker": "m1"}
    # ... but the id it mints carries the current tick, so it cannot collide.
    assert stale.decision_id == "a-t4-0"
    # From the next tick on it reads the world again.
    assert responses[5].decisions[0].params == {"marker": "m5"}


async def test_stale_return_prefers_controller_act_stale() -> None:
    agent = SilencedAgent(
        StaleAwareAgent(), Silence(agent="a", from_tick=2, until_tick=4, stale_return=True)
    )
    responses = await _run(agent, range(6))
    stale = responses[4].decisions[0]
    assert (stale.decision_type, stale.params) == ("finish", {"believed": "m1"})
    assert responses[5].decisions[0].decision_type == "echo"


async def test_stale_return_without_any_memory_acts_normally() -> None:
    # Silenced from tick 0: nothing was ever observed, so there is nothing stale to act on.
    agent = SilencedAgent(
        EchoAgent(), Silence(agent="a", from_tick=0, until_tick=2, stale_return=True)
    )
    responses = await _run(agent, range(3))
    assert responses[2].decisions[0].params == {"marker": "m2"}


def test_scheduled_silence_is_distinguishable_from_failures() -> None:
    assert is_scheduled_silence("silenced@5")
    assert not is_scheduled_silence("timeout")
    assert not is_scheduled_silence("provider error: boom")
    assert not is_scheduled_silence("")


def test_apply_silences_wraps_only_targets_and_validates() -> None:
    agents: dict[str, Agent] = {"a": EchoAgent("a"), "b": EchoAgent("b")}
    wrapped = apply_silences(agents, [Silence(agent="b", from_tick=3)])
    assert wrapped["a"] is agents["a"]
    assert isinstance(wrapped["b"], SilencedAgent)
    assert wrapped["b"].base is agents["b"]
    assert agents["b"] is not wrapped["b"]  # the input mapping is not mutated
    with pytest.raises(ValueError, match="not in roster"):
        apply_silences(agents, [Silence(agent="zz", from_tick=1)])
    with pytest.raises(ValueError, match="more than once"):
        apply_silences(
            agents, [Silence(agent="a", from_tick=1), Silence(agent="a", from_tick=2)]
        )


def test_wrapper_must_target_its_own_agent() -> None:
    with pytest.raises(ValueError, match="targets"):
        SilencedAgent(EchoAgent("a"), Silence(agent="b", from_tick=1))
