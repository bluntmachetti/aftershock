"""OwnershipLedger: one owner per item, versioned, compare-and-set reassignment."""

from __future__ import annotations

import pytest

from aftershock.ownership import (
    INITIATOR_DEFAULT,
    INITIATOR_TIMEOUT,
    MECHANISM_ASSIGN,
    MECHANISM_CLAIM,
    MECHANISM_DEFAULT,
    MECHANISM_HANDOFF,
    MECHANISM_TIMEOUT,
    POLICY_AUTO_TIMEOUT,
    POLICY_COMMANDER,
    POLICY_FIXED,
    POLICY_PEER,
    REASSIGNMENT_POLICIES,
    OwnershipLedger,
)

QUALIFIED = ("infrastructure", "rescue", "fire")


def _ledger(policy: str, **kw) -> OwnershipLedger:
    ledger = OwnershipLedger(policy=policy, assigners=("commander",), **kw)
    ledger.register("m1", "infra_repair", "infrastructure", QUALIFIED, tick=0)
    return ledger


# ---------------------------------------------------------------------------
# Construction and registration
# ---------------------------------------------------------------------------


def test_unknown_policy_rejected() -> None:
    with pytest.raises(ValueError, match="unknown ownership policy"):
        OwnershipLedger(policy="democratic")


def test_timeout_must_be_positive() -> None:
    with pytest.raises(ValueError, match="timeout_ticks"):
        OwnershipLedger(policy=POLICY_AUTO_TIMEOUT, timeout_ticks=0)


def test_register_creates_version_one_with_default_history() -> None:
    ledger = _ledger(POLICY_FIXED)
    item = ledger.get("m1")
    assert item is not None
    assert (item.owner, item.version, item.acknowledged, item.open) == (
        "infrastructure", 1, False, True,
    )
    assert len(item.history) == 1
    first = item.history[0]
    assert (first.previous_owner, first.owner, first.initiator, first.mechanism) == (
        None, "infrastructure", INITIATOR_DEFAULT, MECHANISM_DEFAULT,
    )


def test_register_rejects_duplicates_and_unqualified_default_owner() -> None:
    ledger = _ledger(POLICY_FIXED)
    with pytest.raises(ValueError, match="already registered"):
        ledger.register("m1", "infra_repair", "infrastructure", QUALIFIED, tick=1)
    with pytest.raises(ValueError, match="must be in its qualified list"):
        ledger.register("m2", "infra_repair", "medical", QUALIFIED, tick=1)
    with pytest.raises(ValueError, match="duplicate qualified"):
        ledger.register("m3", "infra_repair", "fire", ("fire", "fire"), tick=1)


# ---------------------------------------------------------------------------
# Authority belongs to the current owner only
# ---------------------------------------------------------------------------


def test_only_the_owner_has_authority() -> None:
    ledger = _ledger(POLICY_PEER)
    assert ledger.authority_error("m1", "infrastructure", tick=0) is None
    reason = ledger.authority_error("m1", "rescue", tick=0)
    assert reason == "not the owner of 'm1' (owner=infrastructure, version=1)"


def test_authority_errors_for_missing_and_closed_items() -> None:
    ledger = _ledger(POLICY_PEER)
    assert ledger.authority_error("nope", "rescue", tick=1) == "work item 'nope' not found"
    ledger.close("m1", tick=4)
    assert ledger.authority_error("m1", "infrastructure", tick=5) == "work item 'm1' is closed"
    assert ledger.get("m1").closed_tick == 4


def test_previous_owner_loses_authority_after_reassignment() -> None:
    ledger = _ledger(POLICY_PEER)
    ledger.claim("m1", "rescue", expected_version=1, tick=7)
    assert ledger.authority_error("m1", "rescue", tick=8) is None
    for tick in (7, 8, 20):
        assert ledger.authority_error("m1", "infrastructure", tick=tick) == (
            "not the owner of 'm1' (owner=rescue, version=2)"
        )


@pytest.mark.parametrize("policy", [POLICY_AUTO_TIMEOUT, POLICY_COMMANDER, POLICY_PEER])
def test_new_owner_may_act_from_the_tick_after_the_change_on_every_channel(policy: str) -> None:
    """A timer firing at the end of tick 7 and an agent action applied during tick 7
    must give the replacement the same first opportunity: tick 8."""
    ledger = _ledger(policy, timeout_ticks=3)
    ledger.report_status("m1", "infrastructure", tick=4)
    if policy == POLICY_AUTO_TIMEOUT:
        (change,) = ledger.sweep_timeouts(tick=7)
    elif policy == POLICY_COMMANDER:
        change = ledger.assign("m1", "commander", "rescue", expected_version=1, tick=7)
    else:
        change = ledger.claim("m1", "rescue", expected_version=1, tick=7)
    assert (change.tick, change.owner) == (7, "rescue")
    assert ledger.get("m1").authority_from_tick == 8
    assert ledger.authority_error("m1", "rescue", tick=7) == (
        "ownership of 'm1' takes effect at tick 8"
    )
    with pytest.raises(ValueError, match="takes effect at tick 8"):
        ledger.report_status("m1", "rescue", tick=7)
    assert ledger.authority_error("m1", "rescue", tick=8) is None
    ledger.report_status("m1", "rescue", tick=8)


def test_default_owner_may_act_in_the_tick_the_item_is_created() -> None:
    ledger = OwnershipLedger(policy=POLICY_FIXED)
    ledger.register("m9", "infra_repair", "infrastructure", QUALIFIED, tick=12)
    assert ledger.authority_error("m9", "infrastructure", tick=12) is None


def test_handoff_also_takes_effect_next_tick() -> None:
    ledger = _ledger(POLICY_PEER)
    ledger.transfer("m1", "infrastructure", "rescue", expected_version=1, tick=3)
    assert ledger.authority_error("m1", "rescue", tick=3) == (
        "ownership of 'm1' takes effect at tick 4"
    )
    assert ledger.authority_error("m1", "rescue", tick=4) is None


def test_status_report_updates_clock_and_acknowledges() -> None:
    ledger = _ledger(POLICY_FIXED)
    assert ledger.status_age("m1", tick=5) == 5
    ledger.report_status("m1", "infrastructure", tick=5)
    assert ledger.status_age("m1", tick=5) == 0
    assert ledger.status_age("m1", tick=8) == 3
    assert ledger.get("m1").acknowledged is True


def test_non_owner_cannot_report_status() -> None:
    ledger = _ledger(POLICY_FIXED)
    with pytest.raises(ValueError, match="may not report status"):
        ledger.report_status("m1", "rescue", tick=2)
    assert ledger.status_age("m1", tick=2) == 2


# ---------------------------------------------------------------------------
# Policy gates: exactly one reassignment channel is open per policy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("policy", REASSIGNMENT_POLICIES)
def test_peer_claim_only_under_peer_policy(policy: str) -> None:
    ledger = _ledger(policy)
    reason = ledger.claim_error("m1", "rescue", expected_version=1)
    if policy == POLICY_PEER:
        assert reason is None
    else:
        assert reason == "the ownership rule in force does not allow a peer claim"


@pytest.mark.parametrize("policy", REASSIGNMENT_POLICIES)
def test_assignment_only_under_commander_policy(policy: str) -> None:
    ledger = _ledger(policy)
    reason = ledger.assign_error("m1", "commander", "rescue", expected_version=1)
    if policy == POLICY_COMMANDER:
        assert reason is None
    else:
        assert reason == "the ownership rule in force does not allow an assignment"


@pytest.mark.parametrize("policy", REASSIGNMENT_POLICIES)
def test_no_refusal_reason_names_the_policy_in_force(policy: str) -> None:
    """A refusal is shown to the seat that asked. Naming the policy would tell a
    model-backed seat which experimental condition it is in."""
    ledger = _ledger(policy)
    reasons = [
        ledger.claim_error("m1", "rescue", expected_version=1),
        ledger.claim_error("m1", "rescue", expected_version=9),
        ledger.claim_error("m1", "nobody", expected_version=1),
        ledger.assign_error("m1", "commander", "rescue", expected_version=1),
        ledger.assign_error("m1", "rescue", "rescue", expected_version=1),
        ledger.transfer_error("m1", "infrastructure", "rescue", expected_version=1),
        ledger.transfer_error("m1", "rescue", "infrastructure", expected_version=1),
        ledger.authority_error("m1", "rescue", tick=0),
    ]
    # "commander" is also a seat's name in this ledger, so it may appear as an actor;
    # "peer claim" is the name of the action. Neither says which policy is in force.
    labels = [label for label in REASSIGNMENT_POLICIES if label != "commander"]
    for reason in reasons:
        if reason is None:
            continue
        assert "policy" not in reason, reason
        for label in labels:
            assert label not in reason.replace("peer claim", ""), reason


@pytest.mark.parametrize("policy", REASSIGNMENT_POLICIES)
def test_timer_only_under_auto_timeout_policy(policy: str) -> None:
    ledger = _ledger(policy, timeout_ticks=3)
    changes = ledger.sweep_timeouts(tick=10)
    if policy == POLICY_AUTO_TIMEOUT:
        assert [c.owner for c in changes] == ["rescue"]
    else:
        assert changes == []
        assert ledger.owner_of("m1") == "infrastructure"


@pytest.mark.parametrize("policy", REASSIGNMENT_POLICIES)
def test_handoff_allowed_everywhere_except_fixed(policy: str) -> None:
    ledger = _ledger(policy)
    reason = ledger.transfer_error("m1", "infrastructure", "rescue", expected_version=1)
    if policy == POLICY_FIXED:
        assert reason == "the ownership rule in force does not allow a handoff"
    else:
        assert reason is None


def test_fixed_policy_never_changes_owner() -> None:
    ledger = _ledger(POLICY_FIXED)
    assert ledger.claim_error("m1", "rescue", 1) is not None
    assert ledger.assign_error("m1", "commander", "rescue", 1) is not None
    assert ledger.transfer_error("m1", "infrastructure", "rescue", 1) is not None
    assert ledger.sweep_timeouts(tick=99) == []
    item = ledger.get("m1")
    assert (item.owner, item.version, len(item.history)) == ("infrastructure", 1, 1)


# ---------------------------------------------------------------------------
# Compare-and-set: two changes against one version cannot both apply
# ---------------------------------------------------------------------------


def test_two_claims_on_one_version_first_wins_second_is_stale() -> None:
    ledger = _ledger(POLICY_PEER)
    # Both peers decided against version 1; they are applied one after the other.
    assert ledger.claim_error("m1", "fire", 1) is None
    assert ledger.claim_error("m1", "rescue", 1) is None
    ledger.claim("m1", "fire", expected_version=1, tick=7)
    reason = ledger.claim_error("m1", "rescue", 1)
    assert reason == "stale ownership version for 'm1': expected 1, current 2 (owner=fire)"
    with pytest.raises(ValueError, match="stale ownership version"):
        ledger.claim("m1", "rescue", expected_version=1, tick=7)
    item = ledger.get("m1")
    assert (item.owner, item.version) == ("fire", 2)
    assert [c.owner for c in item.history] == ["infrastructure", "fire"]


def test_claim_rejects_unqualified_current_owner_and_stale_version() -> None:
    ledger = _ledger(POLICY_PEER)
    assert ledger.claim_error("m1", "medical", 1) == (
        "'medical' is not qualified for 'm1' (qualified: infrastructure, rescue, fire)"
    )
    assert ledger.claim_error("m1", "infrastructure", 1) == "already the owner of 'm1'"
    assert ledger.claim_error("m1", "rescue", 0).startswith("stale ownership version")
    assert ledger.claim_error("ghost", "rescue", 1) == "work item 'ghost' not found"


def test_claim_records_initiator_mechanism_and_resets_status_clock() -> None:
    ledger = _ledger(POLICY_PEER)
    ledger.report_status("m1", "infrastructure", tick=4)
    change = ledger.claim("m1", "rescue", expected_version=1, tick=7)
    assert (change.version, change.previous_owner, change.owner) == (2, "infrastructure", "rescue")
    assert (change.initiator, change.mechanism, change.tick) == ("rescue", MECHANISM_CLAIM, 7)
    item = ledger.get("m1")
    assert item.acknowledged is False  # the new owner has not reported yet
    assert ledger.status_age("m1", tick=7) == 0


def test_assignment_requires_assigner_qualified_target_and_current_version() -> None:
    ledger = _ledger(POLICY_COMMANDER)
    assert ledger.assign_error("m1", "rescue", "fire", 1) == (
        "'rescue' may not assign work (assigners: commander)"
    )
    assert ledger.assign_error("m1", "commander", "medical", 1).startswith(
        "'medical' is not qualified"
    )
    assert ledger.assign_error("m1", "commander", "infrastructure", 1) == (
        "'infrastructure' is already the owner of 'm1'"
    )
    change = ledger.assign("m1", "commander", "fire", expected_version=1, tick=7)
    assert (change.owner, change.initiator, change.mechanism) == (
        "fire", "commander", MECHANISM_ASSIGN,
    )
    assert ledger.assign_error("m1", "commander", "rescue", 1).startswith(
        "stale ownership version"
    )


def test_handoff_only_by_current_owner_to_another_qualified_agent() -> None:
    ledger = _ledger(POLICY_PEER)
    assert ledger.transfer_error("m1", "rescue", "fire", 1) == (
        "only the owner may hand off 'm1' (owner=infrastructure, version=1)"
    )
    assert ledger.transfer_error("m1", "infrastructure", "infrastructure", 1) == (
        "cannot hand off 'm1' to its current owner"
    )
    assert ledger.transfer_error("m1", "infrastructure", "medical", 1).startswith(
        "'medical' is not qualified"
    )
    change = ledger.transfer("m1", "infrastructure", "rescue", expected_version=1, tick=3)
    assert (change.owner, change.initiator, change.mechanism) == (
        "rescue", "infrastructure", MECHANISM_HANDOFF,
    )


def test_closed_item_accepts_no_ownership_action() -> None:
    ledger = _ledger(POLICY_PEER)
    ledger.close("m1", tick=5)
    assert ledger.claim_error("m1", "rescue", 1) == "work item 'm1' is closed"
    assert ledger.transfer_error("m1", "infrastructure", "rescue", 1) == (
        "work item 'm1' is closed"
    )
    ledger.close("m1", tick=9)  # idempotent
    assert ledger.get("m1").closed_tick == 5


# ---------------------------------------------------------------------------
# Automatic timeout
# ---------------------------------------------------------------------------


def test_timeout_fires_exactly_at_threshold_and_follows_declared_order() -> None:
    ledger = _ledger(POLICY_AUTO_TIMEOUT, timeout_ticks=3)
    ledger.report_status("m1", "infrastructure", tick=4)
    assert ledger.sweep_timeouts(tick=6) == []  # age 2
    changes = ledger.sweep_timeouts(tick=7)  # age 3
    assert len(changes) == 1
    change = changes[0]
    assert (change.owner, change.initiator, change.mechanism, change.version) == (
        "rescue", INITIATOR_TIMEOUT, MECHANISM_TIMEOUT, 2,
    )
    # The new owner gets a full timeout window of its own.
    assert ledger.sweep_timeouts(tick=9) == []
    assert [c.owner for c in ledger.sweep_timeouts(tick=10)] == ["fire"]
    # ... and the order wraps back to the first qualified agent.
    assert [c.owner for c in ledger.sweep_timeouts(tick=13)] == ["infrastructure"]


def test_timeout_leaves_reporting_owner_and_single_qualified_items_alone() -> None:
    ledger = OwnershipLedger(policy=POLICY_AUTO_TIMEOUT, timeout_ticks=3)
    ledger.register("solo", "medical_surge", "medical", ("medical",), tick=0)
    ledger.register("m1", "infra_repair", "infrastructure", QUALIFIED, tick=0)
    for tick in range(1, 20):
        ledger.report_status("m1", "infrastructure", tick=tick)
        assert ledger.sweep_timeouts(tick=tick) == []
    assert ledger.owner_of("solo") == "medical"
    assert ledger.owner_of("m1") == "infrastructure"


def test_timeout_visits_items_in_sorted_order_and_skips_closed() -> None:
    ledger = OwnershipLedger(policy=POLICY_AUTO_TIMEOUT, timeout_ticks=2)
    for item_id in ("m3", "m1", "m2"):
        ledger.register(item_id, "infra_repair", "infrastructure", QUALIFIED, tick=0)
    ledger.close("m2", tick=1)
    assert [c.item_id for c in ledger.sweep_timeouts(tick=2)] == ["m1", "m3"]


# ---------------------------------------------------------------------------
# Views and canonical state
# ---------------------------------------------------------------------------


def test_visible_exposes_status_age_but_no_liveness_flag() -> None:
    ledger = _ledger(POLICY_PEER)
    ledger.report_status("m1", "infrastructure", tick=4)
    (entry,) = ledger.visible(tick=7)
    assert entry == {
        "id": "m1",
        "kind": "infra_repair",
        "owner": "infrastructure",
        "version": 1,
        "qualified": ["infrastructure", "rescue", "fire"],
        "status_age": 3,
        "acknowledged": True,
        "authority_from_tick": 0,
    }
    assert not {"alive", "silent", "responsive", "killed"} & set(entry)


def test_visible_omits_closed_items() -> None:
    ledger = _ledger(POLICY_PEER)
    ledger.close("m1", tick=2)
    assert ledger.visible(tick=3) == []


def test_to_dict_is_canonical_and_carries_full_history() -> None:
    ledger = _ledger(POLICY_PEER)
    ledger.register("a0", "road_repair", "infrastructure", QUALIFIED, tick=0)
    ledger.claim("m1", "fire", expected_version=1, tick=7)
    state = ledger.to_dict()
    assert list(state["items"]) == ["a0", "m1"]
    assert state["policy"] == POLICY_PEER
    assert state["assigners"] == ["commander"]
    history = state["items"]["m1"]["history"]
    assert [h["mechanism"] for h in history] == [MECHANISM_DEFAULT, MECHANISM_CLAIM]
    assert history[1] == {
        "tick": 7,
        "item_id": "m1",
        "version": 2,
        "previous_owner": "infrastructure",
        "owner": "fire",
        "initiator": "fire",
        "mechanism": MECHANISM_CLAIM,
    }
