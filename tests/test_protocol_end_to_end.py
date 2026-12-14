"""End to end, through the real society build and the rendered model input.

A mock provider plays every seat. Each test follows one message from what a model
wrote, through the adapter and the kernel, to the text that the SAME model is sent
on a later tick — the only place feedback actually matters. Nothing here calls a
real model.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from aftershock.kernel.engine import Engine
from aftershock.kernel.recorder import Recorder
from aftershock.kernel.routing import policy_for
from aftershock.llm.provider import MockProvider
from aftershock.town.arms import build_arm

SEED = 42
EMPTY = {"decisions": [], "proposals": [], "responses": []}
_TICK_RE = re.compile(r"^TICK (\d+)")


def _play(
    tmp_path: Path, name: str, protocol: str, script: dict[tuple[str, int], dict], ticks: int
) -> tuple[dict[tuple[str, int], str], Path]:
    """Run ``ticks`` ticks; return {(agent, tick): rendered user prompt} and the run dir."""
    policy = policy_for(protocol)
    prompts: dict[tuple[str, int], str] = {}
    agent_of_system: dict[str, str] = {}

    def respond(model: str, system: str, user: str) -> str:  # noqa: ARG001
        agent = agent_of_system[system]
        match = _TICK_RE.match(user)
        assert match is not None, user[:40]
        tick = int(match.group(1))
        prompts[(agent, tick)] = user
        return json.dumps(script.get((agent, tick), EMPTY))

    setup = build_arm("society", SEED, MockProvider(respond), protocol=policy.version)
    for agent_id, agent in setup.agents.items():
        agent_of_system[agent._system] = agent_id  # noqa: SLF001
    assert len(agent_of_system) == len(setup.agents), "system prompts must be distinct"

    recorder = Recorder(tmp_path, name, {"seed": SEED, "ticks": ticks})
    engine = Engine(
        world=setup.world,
        society=setup.society,
        agents=setup.agents,
        registry=setup.registry,
        roles=setup.roles,
        resolver=setup.resolver,
        recorder=recorder,
        seed=SEED,
        max_ticks=ticks,
        protocol=policy,
    )
    asyncio.run(engine.run())
    return prompts, tmp_path / name


def _escalation(recipient: str | None) -> dict:
    return {"kind": "escalation", "recipient": recipient, "body": {"why": "need a decision"}}


def _section(prompt: str, header: str) -> str:
    """The lines of one section of the rendered observation."""
    lines = prompt.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(header))
    out: list[str] = []
    for line in lines[start + 1 :]:
        if not line.strip():
            break
        out.append(line)
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Addressing: a proposal that cannot be routed comes back with what to do instead
# ---------------------------------------------------------------------------


def test_unroutable_proposals_come_back_to_their_author_with_valid_recipients(
    tmp_path: Path,
) -> None:
    script = {
        ("rescue", 0): {**EMPTY, "proposals": [_escalation(None)]},
        ("infrastructure", 0): {**EMPTY, "proposals": [_escalation("nobody")]},
        ("comms", 0): {**EMPTY, "proposals": [{"kind": "bogus_kind", "body": {}}]},
        ("fire", 0): {
            **EMPTY,
            "proposals": [{"kind": "resource_request", "recipient": "commander", "body": {}}],
        },
    }
    prompts, _ = _play(tmp_path, "addressing", "current", script, ticks=2)

    rescue = _section(prompts[("rescue", 1)], "RULINGS")
    assert "[rescue-t0-p0] declined: escalation requires a recipient" in rescue
    assert "valid recipients: commander, comms, fire, infrastructure, medical" in rescue

    infrastructure = _section(prompts[("infrastructure", 1)], "RULINGS")
    assert "[infrastructure-t0-p0] declined: unknown recipient 'nobody'" in infrastructure
    assert "valid recipients: commander, comms, fire, medical, rescue" in infrastructure

    fire = _section(prompts[("fire", 1)], "RULINGS")
    assert "[fire-t0-p0] declined: resource_request is arbitrated; omit the recipient" in fire

    comms = _section(prompts[("comms", 1)], "RECENTLY REJECTED")
    assert "[comms-t0-p0] proposal: unknown proposal kind 'bogus_kind'" in comms

    # Nobody else is shown someone else's mistake.
    for agent in ("commander", "medical"):
        assert _section(prompts[(agent, 1)], "RULINGS").strip() == "(none)"
        assert _section(prompts[(agent, 1)], "YOUR INBOX").strip() == "(empty)"


def test_legacy_protocol_gives_the_author_of_an_unaddressed_escalation_no_route(
    tmp_path: Path,
) -> None:
    """The published behaviour, kept reproducible: no recipient → 'no arbiter configured'."""
    script = {("rescue", 0): {**EMPTY, "proposals": [_escalation(None)]}}
    prompts, _ = _play(tmp_path, "legacy", "legacy", script, ticks=2)
    rulings = _section(prompts[("rescue", 1)], "RULINGS")
    assert "[rescue-t0-p0] declined" in rulings
    assert "no arbiter" in rulings
    assert "valid recipients" not in rulings
    assert _section(prompts[("commander", 1)], "YOUR INBOX").strip() == "(empty)"


# ---------------------------------------------------------------------------
# Bilateral: delivered to the recipient, answered once, outcome back to the sender
# ---------------------------------------------------------------------------


def test_escalation_is_delivered_answered_and_reported_to_its_sender(tmp_path: Path) -> None:
    script = {
        ("medical", 0): {**EMPTY, "proposals": [_escalation("commander")]},
        # tick 1: a third agent tries to answer for the commander; the commander declines.
        ("fire", 1): {**EMPTY, "responses": [{"proposal_id": "medical-t0-p0", "accept": True}]},
        ("commander", 1): {
            **EMPTY,
            "responses": [{"proposal_id": "medical-t0-p0", "accept": False, "note": "busy"}],
        },
    }
    prompts, run_dir = _play(tmp_path, "bilateral", "current", script, ticks=4)

    # Delivered to the recipient only, the tick after it was sent.
    assert "medical-t0-p0" in _section(prompts[("commander", 1)], "YOUR INBOX")
    for agent in ("comms", "fire", "infrastructure", "rescue"):
        assert "medical-t0-p0" not in prompts[(agent, 1)]

    # The sender hears nothing until there is an outcome, then hears it exactly once.
    assert "medical-t0-p0" not in _section(prompts[("medical", 1)], "RULINGS")
    assert "[medical-t0-p0] declined" in _section(prompts[("medical", 2)], "RULINGS")
    assert "medical-t0-p0" not in _section(prompts[("medical", 3)], "RULINGS")

    # The third agent's reply did not count and it is told why.
    rejected = _section(prompts[("fire", 2)], "RECENTLY REJECTED")
    assert "[medical-t0-p0] proposal_response: you are not the recipient" in rejected
    assert "(addressed to commander)" in rejected

    # Answered proposals leave the inbox.
    assert "medical-t0-p0" not in _section(prompts[("commander", 2)], "YOUR INBOX")

    # The recorded outcome is the commander's, not the third agent's.
    ticks = [json.loads(line) for line in (run_dir / "ticks.ndjson").read_text().splitlines()]
    rulings = [r for r in ticks[1]["rulings"] if r["proposal_id"] == "medical-t0-p0"]
    assert [(r["accepted"], r["decided_by"]) for r in rulings] == [(False, "commander")]


def test_unanswered_handoff_expires_and_late_or_stray_replies_are_refused(
    tmp_path: Path,
) -> None:
    script = {
        ("rescue", 0): {
            **EMPTY,
            "proposals": [{"kind": "task_handoff", "recipient": "fire", "body": {"task": "m1"}}],
        },
        # tick 1: fire says nothing. tick 2: fire answers too late; medical answers a
        # proposal that never existed.
        ("fire", 2): {**EMPTY, "responses": [{"proposal_id": "rescue-t0-p0", "accept": True}]},
        ("medical", 2): {**EMPTY, "responses": [{"proposal_id": "ghost-p9", "accept": True}]},
    }
    prompts, run_dir = _play(tmp_path, "expiry", "current", script, ticks=4)

    assert "rescue-t0-p0" in _section(prompts[("fire", 1)], "YOUR INBOX")
    # Expired at the end of its one response opportunity: gone from the inbox ...
    assert "rescue-t0-p0" not in _section(prompts[("fire", 2)], "YOUR INBOX")
    # ... and the sender is told it timed out, once.
    assert "[rescue-t0-p0] declined" in _section(prompts[("rescue", 2)], "RULINGS")
    assert "rescue-t0-p0" not in _section(prompts[("rescue", 3)], "RULINGS")

    late = _section(prompts[("fire", 3)], "RECENTLY REJECTED")
    assert "[rescue-t0-p0] proposal_response: proposal 'rescue-t0-p0' was already resolved" in late
    assert "(expired)" in late
    stray = _section(prompts[("medical", 3)], "RECENTLY REJECTED")
    assert "[ghost-p9] proposal_response: no proposal 'ghost-p9' is awaiting a response" in stray

    ticks = [json.loads(line) for line in (run_dir / "ticks.ndjson").read_text().splitlines()]
    timeouts = [r for r in ticks[1]["rulings"] if r["proposal_id"] == "rescue-t0-p0"]
    assert [(r["accepted"], r["decided_by"]) for r in timeouts] == [(False, "kernel:timeout")]
    # The late reply produced no second ruling for the proposal on any later tick.
    assert not [
        r for t in ticks[2:] for r in t["rulings"] if r["proposal_id"] == "rescue-t0-p0"
    ]


def test_legacy_adapter_still_drops_a_reply_to_a_proposal_outside_the_inbox(
    tmp_path: Path,
) -> None:
    script = {("medical", 0): {**EMPTY, "responses": [{"proposal_id": "ghost-p9", "accept": True}]}}
    prompts, _ = _play(tmp_path, "legacy-drop", "legacy", script, ticks=2)
    assert "ghost-p9" not in prompts[("medical", 1)]


# ---------------------------------------------------------------------------
# Messages alone never change the world
# ---------------------------------------------------------------------------


def test_protocol_traffic_without_decisions_leaves_the_world_untouched(tmp_path: Path) -> None:
    noisy = {
        ("medical", 0): {**EMPTY, "proposals": [_escalation("commander")]},
        ("rescue", 0): {
            **EMPTY,
            "proposals": [{"kind": "task_handoff", "recipient": "fire", "body": {"task": "m1"}}],
        },
        ("commander", 1): {
            **EMPTY, "responses": [{"proposal_id": "medical-t0-p0", "accept": True}],
        },
        ("fire", 1): {**EMPTY, "responses": [{"proposal_id": "rescue-t0-p0", "accept": True}]},
    }
    _, noisy_dir = _play(tmp_path, "noisy", "current", noisy, ticks=6)
    _, silent_dir = _play(tmp_path, "silent", "current", {}, ticks=6)
    assert (noisy_dir / "world.ndjson").read_bytes() == (silent_dir / "world.ndjson").read_bytes()
    # ... although both were accepted: an acknowledgement confers no authority.
    ticks = [json.loads(line) for line in (noisy_dir / "ticks.ndjson").read_text().splitlines()]
    accepted = {r["proposal_id"]: r["accepted"] for r in ticks[1]["rulings"]}
    assert accepted == {"medical-t0-p0": True, "rescue-t0-p0": True}
    assert all(not t["accepted"] for t in ticks), "no decision was ever applied"
