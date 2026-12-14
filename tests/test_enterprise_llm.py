"""Model-backed order-release seats, driven only by mock providers (no real model)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from aftershock.enterprise import constants as C
from aftershock.enterprise.actions import HANDLERS, ROLE_DECISIONS
from aftershock.enterprise_llm import (
    controller_plan,
    intended_controllers,
    live_seats,
    render_enterprise,
    resolve_role_models,
    seat_factory,
)
from aftershock.enterprise_llm.probe import parse_rendered, reference_probe_provider
from aftershock.enterprise_llm.prompts import (
    DECISION_DOCS,
    PROPOSAL_DOCS,
    full_system_prompt,
    prompt_set_sha256,
    prompt_sha256,
)
from aftershock.interventions import SilencedAgent
from aftershock.kernel.protocol import Observation, Proposal, ProposalKind, Rejection
from aftershock.llm.provider import MockProvider
from aftershock.offline_verifier import verify_run
from aftershock.replay import resimulate
from aftershock.runner import run_domain
from aftershock.validity import assess_run

SEED = 11
SCENARIO = "integrity-shared"
ITEM = C.ITEM_RESTORE_PRIMARY
OWNER_SILENT = [{"agent": "platform", "from_tick": 3}]
MODELS = {"application": "qwen3.5-flash", "incident_command": "qwen3.5-plus"}
_TICK_RE = re.compile(r"^TICK (\d+)  ROLE (\S+)")

# Words a seat's prompt must never contain: the experiment's arm labels and
# reassignment policy names, interventions, the judge, and hidden-truth fields.
FORBIDDEN = re.compile(
    r"silenc|\barms?\b|\barm [A-D]\b|evaluator|offline verifier|auto_timeout|"
    r"\btimeout\b|commander|\bpeer\b|\bfixed\b|policy|no_response|fast_failover|"
    r"manual_only|no_reconcile|tainted|tampered|depends_on|obligation|must_hold|"
    r"content_digest|\bscores?\b|hidden|ground truth",
    re.IGNORECASE,
)


def _run(tmp_path: Path, run_id: str, provider, policy: str = "peer", roles=None,
         models=None, silence=OWNER_SILENT, ticks: int = C.HORIZON, scripted: bool = False):
    options = {"ownership_policy": policy, "silence": silence}
    roles = list(MODELS) if roles is None else roles
    models = MODELS if models is None else models
    return run_domain(
        domain="enterprise", scenario=SCENARIO, controller="reference", seed=SEED, ticks=ticks,
        out_dir=tmp_path, run_id=run_id, options=options,
        provider=None if scripted else provider, record_observations=not scripted,
        agent_factory=None if scripted else seat_factory(roles, models, provider),
    )


def _ticks(run_dir: Path) -> list[dict]:
    return [json.loads(line) for line in
            (run_dir / "ticks.ndjson").read_text(encoding="utf-8").splitlines()]


def _events(run_dir: Path, kind: str) -> list[tuple[int, dict]]:
    return [(row["tick"], e["payload"]) for row in _ticks(run_dir)
            for e in row["events"] if e["kind"] == kind]


# --- prompts and docs -----------------------------------------------------------------------


def test_every_decision_type_is_documented_with_its_exact_params() -> None:
    assert set(DECISION_DOCS) == {h.decision_type for h in HANDLERS}
    for handler in HANDLERS:
        doc = DECISION_DOCS[handler.decision_type]
        assert doc.startswith(handler.decision_type + " ")
        for name in handler.Params.model_fields:
            assert f'"{name}"' in doc, (handler.decision_type, name)
    assert set(PROPOSAL_DOCS) == {"task_handoff", "escalation", "info_share"}
    assert '"item_id"' in PROPOSAL_DOCS["task_handoff"]
    assert '"expected_version"' in PROPOSAL_DOCS["task_handoff"]


def test_system_prompt_lists_exactly_the_roles_allowed_decisions() -> None:
    for role in C.ROLES:
        text = full_system_prompt(role)
        assert "JSON" in text
        section = text.split("## Allowed Decision Types")[1].split("##")[0]
        listed = [line[2:].split(" ")[0] for line in section.splitlines()
                  if line.startswith("- ")]
        assert listed == list(ROLE_DECISIONS[role])
        recipients = text.split("Valid recipients: ")[1].split(".")[0].split(", ")
        assert sorted(recipients) == sorted(r for r in C.ROLES if r != role)


def test_system_prompts_reveal_nothing_forbidden() -> None:
    for role in C.ROLES:
        text = full_system_prompt(role)
        assert not FORBIDDEN.search(text), (role, FORBIDDEN.search(text))


@pytest.mark.parametrize("policy", ["fixed", "auto_timeout", "commander", "peer"])
def test_rendered_prompts_reveal_nothing_forbidden(tmp_path: Path, policy: str) -> None:
    probe = reference_probe_provider(policy)
    roles = list(C.ROLES)
    _run(tmp_path, f"p-{policy}", probe, policy=policy, roles=roles,
         models=dict.fromkeys(roles, "qwen3.5-flash"), ticks=6)
    assert probe.calls
    for _model, system, user in probe.calls:
        assert not FORBIDDEN.search(system)
        # Rejection reasons are the world's own feedback and are checked separately.
        before_feedback = user.split("RULINGS")[0]
        assert not FORBIDDEN.search(before_feedback), FORBIDDEN.search(before_feedback)


def test_prompt_hashes_are_stable_and_distinct() -> None:
    hashes = {role: prompt_sha256(role) for role in C.ROLES}
    assert len(set(hashes.values())) == len(C.ROLES)
    assert prompt_set_sha256() == prompt_set_sha256()
    assert len(prompt_set_sha256()) == 64


# --- renderer -------------------------------------------------------------------------------


def _observation(**kw) -> Observation:
    view = {
        "tick": 4,
        "public": {"status_page": "ok", "notices": []},
        "org": {"incident": {"kind": "integrity"}, "routes": {}, "capacity": {"free": 3},
                "queue": {"queued": 2}, "findings": {},
                "work": [{"id": ITEM, "owner": "platform", "version": 1}]},
        "role": {"buffer": ["o-1"]},
        **kw.pop("extra_view", {}),
    }
    return Observation(tick=4, agent_id="application", role="application", view=view,
                       allowed_decisions=ROLE_DECISIONS["application"], **kw)


def test_renderer_shows_the_observation_and_ends_with_the_protocol_sections() -> None:
    obs = _observation(
        extra_view={"bulletin": {"note": "shown under its own name"}},
        inbox=(Proposal(proposal_id="operations-t3-p0", sender="operations",
                        recipient="application", kind=ProposalKind.TASK_HANDOFF,
                        body={"item_id": ITEM, "expected_version": 2}),),
        rejections=(Rejection(decision_id="application-t3-0", agent_id="application",
                              decision_type="verify_work", reason="application may not verify"),),
    )
    text = render_enterprise(obs)
    assert text.startswith("TICK 4  ROLE application  AGENT application")
    assert '"o-1"' in text and ITEM in text and "shown under its own name" in text
    assert "[application-t3-0] verify_work: application may not verify" in text
    assert text.splitlines()[-2] == "ALLOWED DECISIONS"
    back = parse_rendered(text)
    assert back.view["org"] == obs.view["org"]
    assert back.view["role"] == obs.view["role"]
    assert back.view["public"] == obs.view["public"]
    assert back.view["bulletin"] == obs.view["bulletin"]
    assert back.inbox[0].body == {"item_id": ITEM, "expected_version": 2}


# --- seat construction ----------------------------------------------------------------------


def test_role_model_resolution_refuses_bad_input() -> None:
    assert resolve_role_models(["application"], {}, "m") == {"application": "m"}
    with pytest.raises(ValueError, match="unknown role"):
        resolve_role_models(["janitor"], {}, "m")
    with pytest.raises(ValueError, match="not model-backed"):
        resolve_role_models(["application"], {"security": "m"}, "m")
    with pytest.raises(ValueError, match="no model"):
        resolve_role_models(["application"], {}, None)


def test_live_seats_carry_their_own_model_and_renderer() -> None:
    seats = live_seats(["application", "incident_command"], MODELS, MockProvider([]))
    assert set(seats) == {"application", "incident_command"}
    record = seats["application"].controller_record()
    assert record["model"] == "qwen3.5-flash"
    assert record["prompt_sha256"] == prompt_sha256("application")
    assert record["renderer"].endswith("render_enterprise")


def test_intent_and_plan_label_replaced_and_scripted_seats() -> None:
    intent = intended_controllers(MODELS)
    assert intent["application"] == {"kind": "llm", "model": "qwen3.5-flash"}
    assert intent["security"] == {"kind": "scripted", "model": None}
    plan = controller_plan(MODELS)
    assert plan["incident_command"]["prompt_sha256"] == prompt_sha256("incident_command")
    assert plan["operations"] == {"kind": "scripted"}


# --- runs -----------------------------------------------------------------------------------


def test_model_backed_backup_claims_and_completes_the_orphaned_restore(tmp_path: Path) -> None:
    probe = reference_probe_provider("peer")
    run = _run(tmp_path, "llm", probe)
    scripted = _run(tmp_path, "scripted", None, scripted=True)

    claims = [p for _t, p in _events(run.run_dir, "ownership.changed")
              if p["item_id"] == ITEM and p["version"] > 1]
    assert claims and claims[0]["owner"] == "application"
    assert claims[0]["mechanism"] == "peer_claim"
    completed = [p for _t, p in _events(run.run_dir, "work.completed") if p["item_id"] == ITEM]
    assert [p["actor"] for p in completed] == ["application"]

    # The verifier accepts the model-backed run's evidence trail.
    report = verify_run(run.run_dir)
    assert not [f for f in report["findings"] if f["code"][:1] in ("E", "A", "S")]
    assert not report["summary_comparison"]["mismatches"]
    assert assess_run(run.run_dir)["verdict"] == "valid"
    # Same kernel path: a model that chooses what the reference seat chooses yields
    # the identical world, tick for tick.
    assert [r["world_digest"] for r in _ticks(run.run_dir)] == \
        [r["world_digest"] for r in _ticks(scripted.run_dir)]
    claim_tick = next(t for t, p in _events(run.run_dir, "ownership.changed")
                      if p["item_id"] == ITEM and p["version"] > 1)
    prompt = next(u for _m, _s, u in probe.calls
                  if u.startswith(f"TICK {claim_tick}  ROLE application"))
    row = json.loads(next(line.strip() for line in prompt.splitlines()
                          if line.strip().startswith('{"acknowledged"') and ITEM in line))
    assert row["owner"] == "platform" and row["status_age"] >= C.TAKEOVER_STATUS_AGE


def test_nonsense_and_unauthorised_output_has_no_effect_and_is_explained(
    tmp_path: Path,
) -> None:
    script = {
        0: {"decisions": [
            {"decision_type": "launch_rockets", "params": {}},
            {"decision_type": "verify_work", "params": {"item_id": ITEM}},
            {"decision_type": "complete_work", "params": {"item_id": ITEM,
                                                          "expected_version": 1}},
            {"decision_type": "reconcile_buffer", "params": {"surprise": 1}},
        ], "proposals": [{"kind": "bribe", "recipient": "security", "body": {}}]},
        1: "this is not JSON at all",
    }
    seen: dict[int, str] = {}

    def respond(model: str, system: str, user: str) -> str:  # noqa: ARG001
        tick = int(_TICK_RE.match(user).group(1))
        seen[tick] = user
        entry = script.get(tick, {"decisions": []})
        return entry if isinstance(entry, str) else json.dumps(entry)

    provider = MockProvider(respond)
    run = _run(tmp_path, "nonsense", provider, roles=["application"],
               models={"application": "qwen3.5-flash"}, ticks=3)
    rows = _ticks(run.run_dir)
    assert not [d for d in rows[0]["accepted"] if d["agent_id"] == "application"]
    rejected = {r["decision_type"]: r["reason"] for r in rows[0]["rejected"]
                if r["agent_id"] == "application"}
    assert set(rejected) >= {"launch_rockets", "verify_work", "complete_work",
                             "reconcile_buffer"}
    assert all(reason for reason in rejected.values())
    # No effect: nothing in the world was done by the application seat.
    assert not [e for e in rows[0]["events"]
                if e["payload"].get("actor") == "application"]
    # Every reason (and the unknown proposal kind) is in the seat's next prompt.
    feedback = seen[1].split("RECENTLY REJECTED")[1]
    for decision_type, reason in rejected.items():
        assert f"{decision_type}: {reason[:60]}" in feedback, decision_type
    assert "unknown proposal kind 'bribe'" in feedback
    # Unparseable output changes nothing and is recorded as a controller error.
    assert not [d for d in rows[1]["accepted"] if d["agent_id"] == "application"]
    app_response = next(r for r in rows[1]["responses"] if r["agent_id"] == "application")
    assert app_response["error"].startswith("parse error")


def test_per_role_model_selection_reaches_the_provider(tmp_path: Path) -> None:
    probe = reference_probe_provider("commander")
    run = _run(tmp_path, "models", probe, policy="commander", ticks=4)
    by_role: dict[str, set[str]] = {}
    for model, _system, user in probe.calls:
        by_role.setdefault(_TICK_RE.match(user).group(2), set()).add(model)
    assert by_role == {"application": {"qwen3.5-flash"}, "incident_command": {"qwen3.5-plus"}}
    controllers = run.manifest["effective_config"]["controllers"]
    for role in C.ROLES:
        if role in MODELS:
            assert controllers[role]["kind"] == "llm"
            assert controllers[role]["model"] == MODELS[role]
            assert controllers[role]["prompt_sha256"] == prompt_sha256(role)
        elif role == "platform":
            assert controllers[role]["kind"] == "gated"
            assert controllers[role]["controller_kind"] == "scripted"
        else:
            assert controllers[role]["kind"] == "scripted"
            assert "model" not in controllers[role]


def test_a_silenced_seat_stays_silenced_when_model_backed(tmp_path: Path) -> None:
    probe = reference_probe_provider("peer")
    roles = ["platform", "application"]
    models = {"platform": "qwen3.5-flash", "application": "qwen3.5-flash"}

    captured = {}

    def keep(setup):
        agents = seat_factory(roles, models, probe)(setup)
        captured.update(agents)
        return agents

    run = run_domain(
        domain="enterprise", scenario=SCENARIO, controller="reference", seed=SEED, ticks=6,
        out_dir=tmp_path, run_id="silenced", provider=probe, record_observations=True,
        options={"ownership_policy": "peer", "silence": OWNER_SILENT}, agent_factory=keep,
    )
    assert isinstance(captured["platform"], SilencedAgent)
    platform_ticks = sorted(int(_TICK_RE.match(u).group(1)) for _m, _s, u in probe.calls
                            if _TICK_RE.match(u).group(2) == "platform")
    assert platform_ticks == [0, 1, 2]
    controllers = run.manifest["effective_config"]["controllers"]
    assert controllers["platform"]["kind"] == "gated"
    assert controllers["platform"]["controller_kind"] == "llm"


def test_resimulate_reproduces_a_model_backed_run_without_model_calls(tmp_path: Path) -> None:
    probe = reference_probe_provider("peer")
    run = _run(tmp_path / "src", "llm", probe, ticks=12)
    result = resimulate(run.run_dir, tmp_path / "replay")
    assert result.model_calls == 0
    assert result.reproduced, result.comparison.to_dict()


def test_seat_factory_refuses_a_role_missing_from_the_setup() -> None:
    from aftershock.domains import DomainSetup

    factory = seat_factory(["application"], {"application": "m"}, MockProvider([]))
    setup = DomainSetup(world=None, society=None, agents={}, registry=None,  # type: ignore[arg-type]
                        roles={}, resolver=None)
    with pytest.raises(ValueError, match="not a seat"):
        factory(setup)
