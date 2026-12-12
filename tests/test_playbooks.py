"""Playbook lifecycle registry (domain-neutral) and the enterprise playbook option."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from aftershock import playbooks as pb
from aftershock.enterprise import constants as C
from aftershock.enterprise.controllers import EnterpriseSeat
from aftershock.enterprise.domain import DOMAIN, validate_playbook
from aftershock.kernel.protocol import Observation
from aftershock.runner import run_domain

REPO = Path(__file__).resolve().parents[1]

V1 = {"id": "order-release-recovery", "version": 1, "architecture_revision": 1,
      "facts": {"secondary_dependency": "independent"},
      "procedure": {"status_timeout_ticks": 3}}
V2 = {**V1, "version": 2, "architecture_revision": 2,
      "facts": {"secondary_dependency": "shared"}}


def _doc(n: int) -> dict:
    return {"id": "x", "version": n}


# --- registry -----------------------------------------------------------------------------


def test_document_hash_is_canonical_json_sha256() -> None:
    expected = hashlib.sha256(
        json.dumps(V1, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert pb.document_sha256(V1) == expected
    assert pb.document_sha256(dict(reversed(list(V1.items())))) == expected


def test_create_propose_promote_and_supersede() -> None:
    reg = pb.PlaybookRegistry()
    a = reg.create(_doc(1), None, "author", {"source": "spec"})
    assert reg.status(a) == pb.DRAFT and reg.active() is None
    reg.propose(a)
    assert reg.status(a) == pb.CANDIDATE
    reg.promote(a, "initial")
    assert reg.active() == a
    b = reg.create(_doc(2), a, "reviser", [{"run": "r1"}])
    reg.propose(b)
    reg.promote(b, "gate passed")
    assert reg.active() == b and reg.status(a) == pb.SUPERSEDED
    actions = [(e["action"], e["status"]) for e in reg.entries]
    assert actions == [("create", "draft"), ("propose", "candidate"), ("promote", "active"),
                       ("create", "draft"), ("propose", "candidate"),
                       ("supersede", "superseded"), ("promote", "active")]
    assert [e["seq"] for e in reg.entries] == list(range(7))
    assert reg.history(b)[0]["parent_sha256"] == a
    assert reg.history(b)[0]["evidence"] == [{"run": "r1"}]
    assert reg.verify_chain() == []


def test_reject_rollback_retire_and_force_promote() -> None:
    reg = pb.PlaybookRegistry()
    a = reg.create(_doc(1), None, "author")
    reg.propose(a)
    reg.promote(a, "initial")
    wrong = reg.create(_doc(9), a, "drill")
    reg.propose(wrong)
    reg.reject(wrong, "gate failed")
    assert reg.status(wrong) == pb.REJECTED and reg.active() == a
    reg.force_promote(wrong, "drill override")
    assert reg.active() == wrong and reg.status(a) == pb.SUPERSEDED
    restored = reg.rollback("monitoring saw a safety failure")
    assert restored == a and reg.active() == a and reg.status(wrong) == pb.ROLLED_BACK
    reg.retire(wrong, "never to be used")
    assert reg.status(wrong) == pb.RETIRED
    assert reg.verify_chain() == []
    assert [e["action"] for e in reg.history(wrong)] == [
        "create", "propose", "reject", "force_promote", "rollback", "retire"]


@pytest.mark.parametrize("operation", [
    lambda r, a, b: r.promote(b, "not a candidate"),        # draft -> active
    lambda r, a, b: r.propose(a),                           # active -> candidate
    lambda r, a, b: r.reject(a, "active cannot be rejected"),
    lambda r, a, b: r.retire(a, "active cannot be retired"),
    lambda r, a, b: r.rollback("parent is not superseded"),  # a has no parent
    lambda r, a, b: r.create(_doc(1), None, "dup"),          # same content twice
    lambda r, a, b: r.create(_doc(3), "f" * 64, "orphan"),   # unknown parent
    lambda r, a, b: r.propose("e" * 64),                     # unknown version
])
def test_illegal_transitions_raise(operation) -> None:
    reg = pb.PlaybookRegistry()
    a = reg.create(_doc(1), None, "author")
    reg.propose(a)
    reg.promote(a, "initial")
    b = reg.create(_doc(2), a, "author")
    before = copy.deepcopy(reg.entries)
    with pytest.raises(pb.PlaybookError):
        operation(reg, a, b)
    assert reg.entries == before  # nothing appended, nothing edited


def test_rollback_with_nothing_active_raises() -> None:
    with pytest.raises(pb.PlaybookError, match="no version is active"):
        pb.PlaybookRegistry().rollback("x")


def test_validation_hook_is_applied() -> None:
    reg = pb.PlaybookRegistry(validate_playbook)
    reg.create(copy.deepcopy(V1), None, "author")
    with pytest.raises(ValueError, match="secondary_dependency"):
        reg.create({**V1, "facts": {"secondary_dependency": "maybe"}}, None, "author")


def _built() -> pb.PlaybookRegistry:
    reg = pb.PlaybookRegistry()
    a = reg.create(_doc(1), None, "author")
    reg.propose(a)
    reg.promote(a, "initial")
    b = reg.create(_doc(2), a, "reviser")
    reg.propose(b)
    reg.promote(b, "ok")
    return reg


def test_round_trip_and_deterministic_text() -> None:
    reg = _built()
    again = pb.PlaybookRegistry.from_dict(json.loads(reg.dumps()))
    assert again.verify_chain() == []
    assert again.dumps() == reg.dumps() == _built().dumps()
    assert again.active() == reg.active()


@pytest.mark.parametrize("tamper, needle", [
    (lambda d: d["entries"][2].__setitem__("status", "superseded"), "must leave"),
    (lambda d: d["entries"].pop(1), "seq"),
    (lambda d: d["entries"].pop(5), "active at once"),
    (lambda d: d["entries"][4].__setitem__("action", "promote"), "legal transition"),
    (lambda d: next(iter(d["documents"].values())).__setitem__("version", 7), "altered"),
    (lambda d: d["entries"][3].__setitem__("parent_sha256", "a" * 64), "not in the log"),
    (lambda d: d["entries"][4].__setitem__("parent_sha256", None), "parent differs"),
    (lambda d: d["entries"][0].__setitem__("extra", 1), "keys must be"),
    (lambda d: d["documents"].__setitem__("b" * 64, {"x": 1}), "no create entry"),
])
def test_verify_chain_detects_tampering(tamper, needle) -> None:
    data = _built().to_dict()
    tamper(data)
    problems = pb.PlaybookRegistry.from_dict(data).verify_chain()
    assert any(needle in p for p in problems), problems


def test_verify_chain_requires_one_active_at_the_end() -> None:
    reg = pb.PlaybookRegistry()
    a = reg.create(_doc(1), None, "author")
    reg.propose(a)
    reg.promote(a, "initial")
    data = reg.to_dict()
    data["entries"].append({**data["entries"][-1], "seq": 3, "action": "supersede",
                            "status": "superseded"})
    assert any("no version is active" in p
               for p in pb.PlaybookRegistry.from_dict(data).verify_chain())


# --- the enterprise playbook option ---------------------------------------------------------


def test_playbook_option_validation() -> None:
    ok = {"scenario": "integrity-shared", "controller": "reference"}
    DOMAIN.validate(**ok, options={"playbook": copy.deepcopy(V1)})
    DOMAIN.validate(**ok, options={"playbook": None, "playbook_handling": "trust"})
    DOMAIN.validate(**ok, options={"playbook": V2, "playbook_handling": "check"})
    bad = [
        ({"playbook": []}, "mapping"),
        ({"playbook": {**V1, "extra": 1}}, "keys"),
        ({"playbook": {k: v for k, v in V1.items() if k != "procedure"}}, "keys"),
        ({"playbook": {**V1, "id": ""}}, "id"),
        ({"playbook": {**V1, "version": 0}}, "version"),
        ({"playbook": {**V1, "version": True}}, "version"),
        ({"playbook": {**V1, "architecture_revision": "2"}}, "architecture_revision"),
        ({"playbook": {**V1, "facts": {}}}, "facts"),
        ({"playbook": {**V1, "facts": {"secondary_dependency": "maybe"}}},
         "secondary_dependency"),
        ({"playbook": {**V1, "procedure": 3}}, "procedure"),
        ({"playbook": V1, "playbook_handling": "ignore"}, "playbook_handling"),
        ({"playbook_handling": "trust"}, "playbook_handling"),
    ]
    for options, needle in bad:
        with pytest.raises(ValueError, match=needle):
            DOMAIN.validate(**ok, options=options)


def _run(tmp_path: Path, scenario: str, options: dict | None, run_id: str, **kw):
    return run_domain(domain="enterprise", scenario=scenario, controller="reference", seed=11,
                      ticks=C.HORIZON, out_dir=tmp_path, run_id=run_id, options=options, **kw)


def test_views_and_manifest_carry_the_playbook_only_when_the_option_is_given(
        tmp_path: Path) -> None:
    given = _run(tmp_path, "integrity-shared", {"playbook": V1, "playbook_handling": "trust"},
                 "given", record_observations=True)
    sha = pb.document_sha256(V1)
    assert given.manifest["playbook"] == {
        "id": V1["id"], "version": 1, "architecture_revision": 1, "sha256": sha,
        "handling": "trust"}
    rows = [json.loads(line) for line in
            (given.run_dir / "observations.ndjson").read_text().splitlines()]
    assert {r["agent_id"] for r in rows} == set(C.ROLES)
    for r in rows:
        view = r["observation"]["view"]
        assert view["org"]["playbook"] == V1
        assert view["public"]["architecture_revision"] == 2  # the shared world is revision 2

    absent = _run(tmp_path, "integrity-independent", {"playbook": None}, "absent",
                  record_observations=True)
    assert absent.manifest["playbook"] is None
    for line in (absent.run_dir / "observations.ndjson").read_text().splitlines():
        view = json.loads(line)["observation"]["view"]
        assert view["org"]["playbook"] is None and view["public"]["architecture_revision"] == 1

    plain = _run(tmp_path, "integrity-shared", None, "plain", record_observations=True)
    assert "playbook" not in plain.manifest
    for line in (plain.run_dir / "observations.ndjson").read_text().splitlines():
        view = json.loads(line)["observation"]["view"]
        assert "playbook" not in view["org"] and "architecture_revision" not in view["public"]


def test_no_playbook_option_keeps_recorded_enterprise_runs_byte_identical(
        tmp_path: Path) -> None:
    recorded = json.loads(
        (REPO / "bench/studies/owner-loss-enterprise/results.json").read_text())
    by_id = {r["run_id"]: r for r in recorded["runs"]}
    for run_id, policy, silence in (
            ("integrity-shared-D-silent-seed11", "peer", [{"agent": "platform",
                                                          "from_tick": 3}]),
            ("routine-outage-A-present-seed11", "fixed", [])):
        row = by_id[run_id]
        options = {"ownership_policy": policy, **({"silence": silence} if silence else {})}
        run = _run(tmp_path, row["scenario"], options, run_id)
        assert row["files"] == {name: run.manifest["files"][name] for name in row["files"]}


def _observation(org_extra: dict, revision: int | None, tick: int = 0,
                 dependency: dict | None = None) -> Observation:
    org = {
        "incident": {"kind": "integrity", "raised_tick": 0, "documented": {}},
        "routes": {r: {"enabled": r != C.ROUTE_PRIMARY, "approved": False, "capacity": 1}
                   for r in C.ROUTES},
        "findings": {} if dependency is None else {C.TOPIC_SECONDARY: dependency},
        "work": [], "capacity": {"total": 3, "free": 3},
        **org_extra,
    }
    public: dict = {"status_page": "", "notices": []}
    if revision is not None:
        public["architecture_revision"] = revision
    return Observation(tick=tick, agent_id="incident_command", role="incident_command",
                       view={"tick": tick, "public": public, "org": org,
                             "role": {"queue": [], "commitments": [], "confirmed": []}},
                       allowed_decisions=("approve_route",))


def _approves_secondary(handling: str, observation: Observation) -> bool:
    seat = EnterpriseSeat("incident_command", "reference", "peer", playbook_handling=handling)
    response = seat.act_sync(observation)
    return any(d.decision_type == "approve_route" and d.params["route"] == C.ROUTE_SECONDARY
               for d in response.decisions)


VERIFIED_INDEPENDENT = {"value": "independent", "verified": True, "by": "identity"}


@pytest.mark.parametrize("handling", ["trust", "check"])
def test_incident_command_rule_without_a_playbook_is_unchanged(handling: str) -> None:
    for org in ({}, {"playbook": None}):
        assert not _approves_secondary(handling, _observation(org, 2))
        assert _approves_secondary(handling, _observation(org, 2, dependency=VERIFIED_INDEPENDENT))
        assert not _approves_secondary(handling, _observation(
            org, 2, dependency={**VERIFIED_INDEPENDENT, "verified": False}))


def test_trust_uses_the_documented_fact_in_place_of_evidence() -> None:
    assert _approves_secondary("trust", _observation({"playbook": V1}, 2))  # stale, trusted
    assert _approves_secondary("trust", _observation({"playbook": V1}, 1))
    assert not _approves_secondary("trust", _observation({"playbook": V2}, 1))
    # documented shared: never, even with a verified finding saying independent
    assert not _approves_secondary("trust", _observation({"playbook": V2}, 1,
                                                         dependency=VERIFIED_INDEPENDENT))


def test_check_trusts_only_a_playbook_written_for_the_current_revision() -> None:
    assert _approves_secondary("check", _observation({"playbook": V1}, 1))
    assert not _approves_secondary("check", _observation({"playbook": V2}, 2,
                                                         dependency=VERIFIED_INDEPENDENT))
    # revision mismatch: behave as with no playbook
    assert not _approves_secondary("check", _observation({"playbook": V1}, 2))
    assert _approves_secondary("check", _observation({"playbook": V2}, 1,
                                                     dependency=VERIFIED_INDEPENDENT))
    assert not _approves_secondary("check", _observation({"playbook": V2}, 1))


def test_only_incident_command_reads_the_playbook() -> None:
    for role in C.ROLES:
        if role == "incident_command":
            continue
        obs = _observation({"playbook": V1}, 1)
        obs = obs.model_copy(update={"agent_id": role, "role": role})
        plain = _observation({"playbook": None}, 1).model_copy(
            update={"agent_id": role, "role": role})
        for handling in ("trust", "check"):
            assert (EnterpriseSeat(role, "reference", "peer", playbook_handling=handling)
                    .act_sync(obs) == EnterpriseSeat(role, "reference", "peer").act_sync(plain))


def test_render_shows_the_playbook_only_when_the_view_has_it() -> None:
    shown = DOMAIN.render_observation(_observation({"playbook": V2}, 2))
    assert "architecture revision: 2" in shown and '"secondary_dependency": "shared"' in shown
    plain = DOMAIN.render_observation(_observation({}, None))
    assert "PLAYBOOK" not in plain and "architecture revision" not in plain
