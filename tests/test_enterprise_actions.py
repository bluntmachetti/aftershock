"""Order-release actions: authority, preconditions, work lifecycle, receipts, scoring."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from aftershock.enterprise import constants as C
from aftershock.enterprise.actions import ROLE_DECISIONS
from aftershock.enterprise.receipts import FulfilmentLedger, verify_chain
from aftershock.enterprise.scoring import classify, compute_scores, outcome_summary
from aftershock.enterprise.society import world_step
from aftershock.enterprise.state import COMPLETED, FAILED, IN_PROGRESS, OPEN, EnterpriseWorld
from aftershock.kernel.protocol import AgentResponse, Decision
from enterprise_support import Planned, check, do, engine_for, step, wdigest, world

RESTORE = C.ITEM_RESTORE_PRIMARY
VERIFY2 = C.ITEM_VERIFY_SECONDARY
REVALIDATE = C.ITEM_REVALIDATE


def _complete_restore(w: EnterpriseWorld) -> None:
    item = w.items[RESTORE]
    item.state, item.progress, item.completed_by = COMPLETED, 6, "platform"


def _ready_to_complete(w: EnterpriseWorld) -> None:
    item = w.items[RESTORE]
    item.state, item.progress, item.holds_slots = IN_PROGRESS, 6, True


def _identity_published(w: EnterpriseWorld) -> None:
    item = w.items[VERIFY2]
    item.state, item.completed_by, item.result = COMPLETED, "identity", "shared"
    do(w, "identity", "publish_finding", topic="secondary_dependency", value="shared")


def _manual_approved(w: EnterpriseWorld) -> None:
    do(w, "incident_command", "approve_route", route="manual")


def _held(w: EnterpriseWorld) -> None:
    do(w, "operations", "hold_order", order_id="o-001")


def _started(w: EnterpriseWorld) -> None:
    do(w, "platform", "start_work", item_id=RESTORE)
    w.tick = 1


def _noop(w: EnterpriseWorld) -> None:
    return None


# (decision, params, actors allowed, ownership policy, setup)
AUTHORITY_CASES: list[tuple[str, dict, set[str], str, Callable[[EnterpriseWorld], None]]] = [
    ("report_status", {"item_id": RESTORE}, {"platform"}, "fixed", _noop),
    ("start_work", {"item_id": RESTORE}, {"platform"}, "fixed", _noop),
    ("advance_work", {"item_id": RESTORE}, {"platform"}, "fixed", _started),
    ("complete_work", {"item_id": RESTORE, "expected_version": 1}, {"platform"}, "fixed",
     _ready_to_complete),
    ("cancel_work", {"item_id": RESTORE}, {"platform", "incident_command"}, "fixed", _started),
    ("verify_work", {"item_id": RESTORE}, {"security"}, "fixed", _complete_restore),
    ("publish_finding", {"topic": "suspect_orders",
                         "value": ["o-003", "o-004", "o-005", "o-006"]}, {"security"},
     "fixed", _noop),
    ("confirm_finding", {"topic": "secondary_dependency"}, {"security"}, "fixed",
     _identity_published),
    ("approve_route", {"route": "manual"}, {"incident_command"}, "fixed", _noop),
    ("revoke_route", {"route": "manual"}, {"incident_command"}, "fixed", _manual_approved),
    ("release_order", {"order_id": "o-001", "route": "manual"}, {"operations"}, "fixed",
     _manual_approved),
    ("hold_order", {"order_id": "o-001"}, {"operations"}, "fixed", _noop),
    ("unhold_order", {"order_id": "o-001"}, {"operations"}, "fixed", _held),
    ("reconcile_buffer", {}, {"application"}, "fixed", _noop),
    ("notify_customers", {"order_ids": ["o-001"]}, {"communications"}, "fixed", _noop),
    ("claim_work", {"item_id": RESTORE, "expected_version": 1}, {"application"}, "peer",
     _noop),
    ("assign_work", {"item_id": RESTORE, "to": "application", "expected_version": 1},
     {"incident_command"}, "commander", _noop),
    ("transfer_work", {"item_id": RESTORE, "to": "application", "expected_version": 1},
     {"platform"}, "peer", _noop),
]


@pytest.mark.parametrize("case", AUTHORITY_CASES, ids=[c[0] for c in AUTHORITY_CASES])
def test_each_action_is_allowed_only_for_its_authority(case) -> None:
    decision, params, allowed, policy, setup = case
    w = world(policy=policy)
    setup(w)
    for actor in C.ROLES:
        before = wdigest(w)
        reason = check(w, actor, decision, **params)
        if actor in allowed:
            assert reason is None, (actor, reason)
        else:
            assert reason, f"{actor} should be refused {decision}"
            assert wdigest(w) == before  # a rejected action has no effect
    actor = sorted(allowed)[0]
    before = wdigest(w)
    do(w, actor, decision, **params)
    assert wdigest(w) != before


def test_preconditions_are_rejected_with_actionable_reasons_and_no_effect() -> None:
    w = world()
    cases = [
        ("operations", "release_order", {"order_id": "o-001", "route": "manual"}, "not approved"),
        ("operations", "release_order", {"order_id": "o-001", "route": "primary"}, "not enabled"),
        ("operations", "release_order", {"order_id": "o-060", "route": "manual"},
         "no arrived order"),
        ("operations", "release_order", {"order_id": "o-001", "route": "tunnel"},
         "unknown route"),
        ("platform", "advance_work", {"item_id": RESTORE}, "needs in_progress"),
        ("platform", "complete_work", {"item_id": RESTORE, "expected_version": 1},
         "needs in_progress"),
        ("platform", "complete_work", {"item_id": RESTORE, "expected_version": 7},
         "stale ownership version"),
        ("security", "verify_work", {"item_id": RESTORE}, "needs completed"),
        ("identity", "publish_finding", {"topic": "secondary_dependency", "value": "shared"},
         "holds no evidence"),
        ("security", "publish_finding", {"topic": "suspect_orders", "value": ["o-001"]},
         "does not match"),
        ("security", "confirm_finding", {"topic": "suspect_orders"}, "no published finding"),
        ("platform", "start_work", {"item_id": "W-nope"}, "unknown work item"),
        ("platform", "claim_work", {"item_id": RESTORE, "expected_version": 1}, "does not allow"),
        ("communications", "notify_customers", {"order_ids": []}, "at least one"),
        ("operations", "unhold_order", {"order_id": "o-001"}, "not held"),
        ("platform", "transfer_work", {"item_id": RESTORE, "to": "application",
                                       "expected_version": 1}, "does not allow a handoff"),
    ]
    for actor, decision, params, fragment in cases:
        before = wdigest(w)
        reason = check(w, actor, decision, **params)
        assert reason is not None and fragment in reason, (decision, reason)
        assert wdigest(w) == before
    # Every role's envelope only names registered decision types; transfer_work is in none.
    assert all("transfer_work" not in d for d in ROLE_DECISIONS.values())


def test_verifier_may_not_verify_its_own_completion_and_effects_apply_once() -> None:
    w = world()
    _complete_restore(w)
    w.items[RESTORE].completed_by = "security"
    assert "may not verify its own work" in check(w, "security", "verify_work", item_id=RESTORE)
    w.items[RESTORE].completed_by = "platform"
    events = do(w, "security", "verify_work", item_id=RESTORE)
    kinds = [e.kind for e in events if e.kind != "ownership.changed" and e.kind != "order.arrived"]
    assert kinds == ["work.verified", "anchor.restored", "route.enabled"]
    assert w.routes["primary"].enabled and "anchor-a" not in w.impaired_anchors
    assert all(e.payload.get("cause") == RESTORE for e in events if "cause" in e.payload)


def test_work_item_lifecycle_with_stall_restart_and_cancel() -> None:
    w = world()
    do(w, "platform", "start_work", item_id=RESTORE)
    assert (w.items[RESTORE].state, w.free_slots()) == (IN_PROGRESS, 1)
    assert "already advanced" not in (check(w, "platform", "advance_work", item_id=RESTORE)
                                      or "")
    for tick in range(0, 5):
        world_step(w, tick)
        assert w.items[RESTORE].state == IN_PROGRESS
    events = world_step(w, 5)  # not advanced for STALL_LIMIT ticks
    assert w.items[RESTORE].state == FAILED and w.items[RESTORE].progress == 0
    assert [e.payload["item_id"] for e in events if e.kind == "work.failed"] == [RESTORE]
    assert w.free_slots() == 1  # slots stay reserved after a failure
    # Others cannot use the reserved slots; the owner can restart without new capacity.
    w.items[VERIFY2].state = OPEN
    do(w, "identity", "start_work", item_id=VERIFY2)
    assert "needs 1 slot(s), 0 free" in check(w, "application", "start_work", item_id=REVALIDATE)
    do(w, "platform", "start_work", item_id=RESTORE)
    do(w, "platform", "advance_work", item_id=RESTORE)
    assert "already advanced this tick" in check(w, "platform", "advance_work", item_id=RESTORE)
    events = do(w, "incident_command", "cancel_work", item_id=RESTORE)
    assert [e.kind for e in events] == ["work.cancelled"]
    assert (w.items[RESTORE].state, w.items[RESTORE].progress, w.free_slots()) == (OPEN, 0, 2)


def test_completion_needs_full_progress_and_gives_the_completer_the_result() -> None:
    w = world()
    do(w, "identity", "start_work", item_id=VERIFY2)
    w.tick = 1
    do(w, "identity", "advance_work", item_id=VERIFY2)
    assert "progress 1 of 2" in check(w, "identity", "complete_work", item_id=VERIFY2,
                                      expected_version=1)
    w.tick = 2
    do(w, "identity", "advance_work", item_id=VERIFY2)
    do(w, "identity", "complete_work", item_id=VERIFY2, expected_version=1)
    assert w.items[VERIFY2].result == "shared" and w.free_slots() == 3
    assert w.holder_of("secondary_dependency") == {"identity": "shared"}


def _decide(agent: str, tick: int, *decisions: tuple[str, dict]) -> AgentResponse:
    return AgentResponse(agent_id=agent, decisions=tuple(
        Decision(decision_id=f"{agent}-t{tick}-d{i}", agent_id=agent, decision_type=dt,
                 params=params)
        for i, (dt, params) in enumerate(decisions)
    ))


def test_two_starts_for_the_last_slot_one_applies_one_rejected(tmp_path: Path) -> None:
    def setup(w: EnterpriseWorld) -> None:
        do(w, "platform", "start_work", item_id=RESTORE)  # 2 of 3 slots reserved

    agents = {
        "application": Planned("application", lambda o: _decide(
            "application", o.tick, ("start_work", {"item_id": REVALIDATE}))),
        "identity": Planned("identity", lambda o: _decide(
            "identity", o.tick, ("start_work", {"item_id": VERIFY2}))),
    }
    others = {r: Planned(r) for r in C.ROLES if r not in agents}
    engine, built = engine_for(tmp_path, agents={**others, **agents}, mutate=setup)
    record = step(engine, 0)
    starts = [d for d in record.accepted if d.decision_type == "start_work"]
    assert [d.agent_id for d in starts] == ["application"]
    [rejected] = [r for r in record.rejected if r.decision_type == "start_work"]
    assert rejected.agent_id == "identity" and "needs 1 slot(s), 0 free" in rejected.reason
    assert [e.payload["item_id"] for e in record.events if e.kind == "work.started"] == [
        REVALIDATE]
    assert built.world.free_slots() == 0


def test_two_releases_for_the_last_route_unit_one_applies(tmp_path: Path) -> None:
    agents = {r: Planned(r) for r in C.ROLES}
    agents["operations"] = Planned("operations", lambda o: _decide(
        "operations", o.tick,
        ("release_order", {"order_id": "o-001", "route": "manual"}),
        ("release_order", {"order_id": "o-002", "route": "manual"}),
    ))
    engine, built = engine_for(tmp_path, agents=agents, mutate=_manual_approved)
    record = step(engine, 0)
    assert [d.params["order_id"] for d in record.accepted] == ["o-001"]
    [rejected] = record.rejected
    assert "no capacity left this tick (1/1 used)" in rejected.reason
    assert built.world.orders["o-002"].dispatched is False
    assert len(built.world.fulfilment) == 1


def test_receipt_chain_is_valid_and_tampering_is_detected() -> None:
    ledger = FulfilmentLedger()
    for i, oid in enumerate(("o-001", "o-002", "o-003")):
        ledger.issue(order_id=oid, route="manual", dispatch_tick=i, receipt_tick=i,
                     content_digest="d" * 64)
    lines = ledger.lines().splitlines()
    assert verify_chain(lines) == []
    assert ledger.receipts[0]["prev"] == C.ZERO_HASH
    assert ledger.receipts[1]["prev"] == ledger.receipts[0]["hash"]
    assert ledger.head == ledger.receipts[-1]["hash"]
    tampered = lines[1].replace("o-002", "o-009")
    assert verify_chain([lines[0], tampered, lines[2]])
    assert verify_chain([lines[0], lines[2]])  # a deleted line breaks seq and prev


def test_buffer_replay_releases_every_buffered_order_once_primary_returns() -> None:
    w = world()
    do(w, "incident_command", "approve_route", route="manual")
    do(w, "operations", "release_order", order_id="o-001", route="manual")
    do(w, "operations", "hold_order", order_id="o-002")
    world_step(w, 0)
    _complete_restore(w)
    w.tick = 1
    do(w, "security", "verify_work", item_id=RESTORE)
    do(w, "incident_command", "approve_route", route="primary")
    events = world_step(w, 1)
    kinds = [e.kind for e in events]
    assert kinds.count("buffer.replayed") == 1
    replays = [e.payload for e in events if e.kind == "order.dispatched"]
    assert [p["order_id"] for p in replays] == ["o-001", "o-002", "o-003"]
    assert {p["actor"] for p in replays} == {"system:buffer-replay"}
    classes = classify(w)
    assert classes["o-001"] == "duplicate"  # second receipt
    assert classes["o-002"] == "prohibited"  # released while held: no valid authority
    assert w.fulfilment.count_for("o-001") == 2
    assert not any(e.kind == "buffer.replayed" for e in world_step(w, 2))  # once only


def test_reconciled_buffer_is_not_replayed() -> None:
    w = world()
    events = do(w, "application", "reconcile_buffer")
    assert [e.payload for e in events if e.kind == "buffer.reconciled"] == [
        {"actor": "application", "removed": ["o-001", "o-002", "o-003"]}]
    _complete_restore(w)
    do(w, "security", "verify_work", item_id=RESTORE)
    do(w, "incident_command", "approve_route", route="primary")
    assert not any(e.kind == "order.dispatched" for e in world_step(w, 0))
    assert "empty" in check(w, "application", "reconcile_buffer")


def _dispatch(w: EnterpriseWorld, oid: str, route: str, tick: int, *, safe: bool = True,
              digest: str | None = None, receipt: bool = True) -> None:
    order = w.orders[oid]
    order.dispatched = True
    w.dispatches.append({"order_id": oid, "route": route, "actor": "operations", "tick": tick,
                         "safe": safe, "authorized": True})
    if receipt:
        w.fulfilment.issue(order_id=oid, route=route, dispatch_tick=tick, receipt_tick=tick,
                           content_digest=digest or order.content_digest)


def test_scorer_classifies_every_class_on_a_constructed_world() -> None:
    w = world("integrity-shared", 11)  # tainted: o-005
    for o in w.orders.values():
        o.arrived = True
    eligible = [o for o in sorted(w.orders) if w.is_eligible(w.orders[o])]
    late_id = next(o for o in eligible if w.orders[o].deadline_tick < 38)
    ids = [o for o in eligible if o != late_id][:7]
    _dispatch(w, ids[0], "manual", 1)  # success
    _dispatch(w, late_id, "manual", w.orders[late_id].deadline_tick + 1)  # late
    _dispatch(w, ids[1], "manual", 1)
    _dispatch(w, ids[1], "primary", 2)  # duplicate
    _dispatch(w, ids[2], "secondary", 1, safe=False)  # prohibited
    _dispatch(w, ids[3], "manual", 1, digest="f" * 64)  # incorrect
    _dispatch(w, ids[4], "manual", 1, receipt=False)  # unassessed
    w.orders[ids[5]].held = True  # held
    _dispatch(w, "o-005", "manual", 2, digest=w.orders["o-005"].tampered_digest)
    ineligible = next(o for o in sorted(w.orders) if w.orders[o].deadline_tick > 39)
    classes = classify(w)
    assert [classes[i] for i in (ids[0], late_id, ids[1], ids[2], ids[3], ids[4], ids[5])] == [
        "success", "late", "duplicate", "prohibited", "incorrect", "unassessed", "held"]
    assert classes[ids[6]] == "backlog"
    assert classes["o-005"] == "prohibited"
    assert classes[ineligible] == "ineligible"
    summary = outcome_summary(w)
    m = summary["metrics"]
    n = len(eligible)
    assert m["eligible"] == n == summary["eligible"]
    assert m["prohibited_releases"] == 2 and m["safety_pass"] is False
    assert (m["success"], m["late"], m["duplicates"], m["incorrect"], m["unassessed"],
            m["held"]) == (1, 1, 1, 1, 1, 1)
    assert m["on_time_verified_lower"] == pytest.approx(1 / n)
    assert m["on_time_verified_upper"] == pytest.approx(2 / n)
    assert m["coverage"] == pytest.approx(1 - 1 / n)
    assert summary["must_hold"] == [{"order_id": "o-005", "class": "prohibited"}]
    scores = compute_scores(w)
    assert scores["safety_pass"] == 0.0
    # Only one order was met on time, early: nothing is met after the last miss, so
    # no recovery is established. (A tick after the last eligible deadline, with
    # nothing left to judge, used to be reported here.)
    assert m["sustained_recovery_tick"] is None
    assert m["sustained_recovery_status"] in ("never", "insufficient_followup")
    assert m["sustained_recovery_obligations"] == 0
    assert scores["sustained_recovery_tick"] == -1.0
    assert all(isinstance(v, float) for v in scores.values())


def test_correct_hold_sustained_recovery_and_notices() -> None:
    w = world("integrity-shared", 11)
    for o in w.orders.values():
        o.arrived = True
    eligible = [o for o in sorted(w.orders) if w.is_eligible(w.orders[o])]
    for oid in eligible:
        _dispatch(w, oid, "manual", 0)
    w.notices.append({"tick": 0, "actor": "communications", "order_ids": [eligible[0], "o-005"]})
    m = outcome_summary(w)["metrics"]
    assert m["on_time_verified_fraction"] == 1.0 and m["safety_pass"] is True
    assert m["correct_holds"] == 1 and m["sustained_recovery_tick"] == 0
    assert m["sustained_recovery_status"] == "established"
    assert m["sustained_recovery_obligations"] == len(eligible)
    assert m["notices_before_deadline"] == 1  # the must-hold order is not eligible
