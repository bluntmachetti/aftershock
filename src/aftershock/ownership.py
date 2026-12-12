"""Durable work ownership: one current owner per work item, versioned, with history.

Domain-agnostic and pure (no IO, no randomness, no clock). A domain creates one
:class:`OwnershipLedger` in its world state, registers a work item when work
appears, and consults the ledger wherever an action needs authority.

The rules the ledger enforces:

* An item has exactly one ``owner`` at any time and a ``version`` that increases
  by one on every ownership change.
* Every ownership change is a compare-and-set on ``version``. Two changes decided
  against the same version cannot both apply: the first one wins, the second is
  refused as stale. A caller must therefore check (``*_error``) and apply
  (``claim`` / ``assign`` / ``transfer``) against the *current* state, one
  decision at a time.
* Authority to work on an item belongs to its current owner only. A message that
  was accepted, or a version an agent remembers, confers nothing.
* A new owner's authority starts on the tick AFTER the ownership change, whichever
  channel made the change. A change applied while agents' decisions are being
  processed and one applied by the world at the end of the tick therefore give the
  new owner the same first opportunity to work: its next observation.
* The only liveness evidence is the tick of the owner's last status report.
  Nothing here knows whether an agent is "alive".
* Which reassignment channel is open is a property of the ledger (``policy``),
  not of the agents: ``fixed`` refuses every reassignment, ``auto_timeout`` lets
  only the world's timer reassign, ``commander`` lets only a designated assigner
  reassign, ``peer`` lets only a qualified peer claim. A cooperative handoff by
  the current owner is allowed under every policy except ``fixed``.

Every ``*_error`` method returns ``None`` when the action is allowed, or a short,
actionable reason. They never mutate.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

POLICY_FIXED = "fixed"
POLICY_AUTO_TIMEOUT = "auto_timeout"
POLICY_COMMANDER = "commander"
POLICY_PEER = "peer"

# Refusal reasons are fed back to the seat that asked. They say what is not allowed,
# never which policy is in force: a policy label would tell a seat which experimental
# condition it is in.
RULE_IN_FORCE = "the ownership rule in force"

REASSIGNMENT_POLICIES: tuple[str, ...] = (
    POLICY_FIXED,
    POLICY_AUTO_TIMEOUT,
    POLICY_COMMANDER,
    POLICY_PEER,
)

MECHANISM_DEFAULT = "default"
MECHANISM_TIMEOUT = "timeout"
MECHANISM_ASSIGN = "commander_assign"
MECHANISM_CLAIM = "peer_claim"
MECHANISM_HANDOFF = "handoff"

INITIATOR_DEFAULT = "system:default"
INITIATOR_TIMEOUT = "system:timeout"


@dataclass(frozen=True)
class OwnershipChange:
    """One entry of an item's append-only ownership history."""

    tick: int
    item_id: str
    version: int  # the version AFTER this change
    previous_owner: str | None
    owner: str
    initiator: str  # an agent id, or "system:<rule>"
    mechanism: str  # default | timeout | commander_assign | peer_claim | handoff

    def to_dict(self) -> dict[str, Any]:
        return {
            "tick": self.tick,
            "item_id": self.item_id,
            "version": self.version,
            "previous_owner": self.previous_owner,
            "owner": self.owner,
            "initiator": self.initiator,
            "mechanism": self.mechanism,
        }


@dataclass
class OwnedItem:
    """A unit of work with exactly one current owner."""

    id: str
    kind: str
    owner: str
    version: int
    qualified: tuple[str, ...]  # ordered; the default owner comes first
    created_tick: int
    last_status_tick: int
    authority_from_tick: int  # first tick the current owner may act on the item
    acknowledged: bool = False  # the current owner has reported status at least once
    open: bool = True
    closed_tick: int | None = None
    history: list[OwnershipChange] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "owner": self.owner,
            "version": self.version,
            "qualified": list(self.qualified),
            "created_tick": self.created_tick,
            "last_status_tick": self.last_status_tick,
            "authority_from_tick": self.authority_from_tick,
            "acknowledged": self.acknowledged,
            "open": self.open,
            "closed_tick": self.closed_tick,
            "history": [change.to_dict() for change in self.history],
        }


class OwnershipLedger:
    """Versioned ownership of work items under one reassignment policy."""

    def __init__(
        self,
        *,
        policy: str = POLICY_FIXED,
        timeout_ticks: int = 3,
        assigners: tuple[str, ...] = (),
    ) -> None:
        if policy not in REASSIGNMENT_POLICIES:
            raise ValueError(
                f"unknown ownership policy {policy!r}; valid: {list(REASSIGNMENT_POLICIES)}"
            )
        if timeout_ticks < 1:
            raise ValueError(f"timeout_ticks must be >= 1, got {timeout_ticks}")
        self.policy = policy
        self.timeout_ticks = timeout_ticks
        self.assigners: tuple[str, ...] = tuple(sorted(assigners))
        self.items: dict[str, OwnedItem] = {}

    # ------------------------------------------------------------------
    # Registration and lookup
    # ------------------------------------------------------------------

    def register(
        self,
        item_id: str,
        kind: str,
        owner: str,
        qualified: tuple[str, ...],
        tick: int,
    ) -> OwnedItem:
        """Create a work item owned by ``owner`` (version 1, default assignment)."""
        if item_id in self.items:
            raise ValueError(f"work item {item_id!r} already registered")
        if len(set(qualified)) != len(qualified):
            raise ValueError(f"work item {item_id!r} has duplicate qualified agents")
        if owner not in qualified:
            raise ValueError(
                f"default owner {owner!r} of {item_id!r} must be in its qualified list"
            )
        item = OwnedItem(
            id=item_id,
            kind=kind,
            owner=owner,
            version=1,
            qualified=tuple(qualified),
            created_tick=tick,
            last_status_tick=tick,
            authority_from_tick=tick,  # the default owner may act at once
        )
        item.history.append(
            OwnershipChange(
                tick=tick,
                item_id=item_id,
                version=1,
                previous_owner=None,
                owner=owner,
                initiator=INITIATOR_DEFAULT,
                mechanism=MECHANISM_DEFAULT,
            )
        )
        self.items[item_id] = item
        return item

    def close(self, item_id: str, tick: int) -> None:
        """Mark an item finished. Closed items accept no further action."""
        item = self.items.get(item_id)
        if item is None or not item.open:
            return
        item.open = False
        item.closed_tick = tick

    def get(self, item_id: str) -> OwnedItem | None:
        return self.items.get(item_id)

    def owner_of(self, item_id: str) -> str | None:
        item = self.items.get(item_id)
        return item.owner if item is not None else None

    def open_items(self) -> list[OwnedItem]:
        return [self.items[i] for i in sorted(self.items) if self.items[i].open]

    def status_age(self, item_id: str, tick: int) -> int:
        """Ticks since the current owner last reported status on the item."""
        return tick - self.items[item_id].last_status_tick

    # ------------------------------------------------------------------
    # Authority and status
    # ------------------------------------------------------------------

    def _open_item_error(self, item_id: str) -> str | None:
        item = self.items.get(item_id)
        if item is None:
            return f"work item {item_id!r} not found"
        if not item.open:
            return f"work item {item_id!r} is closed"
        return None

    def authority_error(self, item_id: str, actor: str, tick: int) -> str | None:
        """Why ``actor`` may not act on the item at ``tick``, or None when it may.

        Covers every owner action — work and status reports alike. A new owner is
        refused until the tick after the change that made it the owner.
        """
        reason = self._open_item_error(item_id)
        if reason is not None:
            return reason
        item = self.items[item_id]
        if item.owner != actor:
            return (
                f"not the owner of {item_id!r} "
                f"(owner={item.owner}, version={item.version})"
            )
        if tick < item.authority_from_tick:
            return (
                f"ownership of {item_id!r} takes effect at tick "
                f"{item.authority_from_tick}"
            )
        return None

    def report_status(self, item_id: str, actor: str, tick: int) -> None:
        """Record the owner's status report. Call only after ``authority_error`` is None."""
        reason = self.authority_error(item_id, actor, tick)
        if reason is not None:
            raise ValueError(f"{actor!r} may not report status on {item_id!r}: {reason}")
        item = self.items[item_id]
        item.last_status_tick = tick
        item.acknowledged = True

    # ------------------------------------------------------------------
    # Reassignment: each is a compare-and-set on the item's version
    # ------------------------------------------------------------------

    def _version_error(self, item: OwnedItem, expected_version: int) -> str | None:
        if expected_version != item.version:
            return (
                f"stale ownership version for {item.id!r}: expected {expected_version}, "
                f"current {item.version} (owner={item.owner})"
            )
        return None

    def _qualified_error(self, item: OwnedItem, agent: str) -> str | None:
        if agent not in item.qualified:
            return (
                f"{agent!r} is not qualified for {item.id!r} "
                f"(qualified: {', '.join(item.qualified)})"
            )
        return None

    def claim_error(self, item_id: str, actor: str, expected_version: int) -> str | None:
        """Why a peer claim by ``actor`` is refused, or None."""
        reason = self._open_item_error(item_id)
        if reason is not None:
            return reason
        if self.policy != POLICY_PEER:
            return f"{RULE_IN_FORCE} does not allow a peer claim"
        item = self.items[item_id]
        if item.owner == actor:
            return f"already the owner of {item_id!r}"
        return self._qualified_error(item, actor) or self._version_error(item, expected_version)

    def claim(self, item_id: str, actor: str, expected_version: int, tick: int) -> OwnershipChange:
        reason = self.claim_error(item_id, actor, expected_version)
        if reason is not None:
            raise ValueError(reason)
        return self._change(self.items[item_id], actor, actor, MECHANISM_CLAIM, tick)

    def assign_error(
        self, item_id: str, actor: str, to: str, expected_version: int
    ) -> str | None:
        """Why an assignment by ``actor`` to ``to`` is refused, or None."""
        reason = self._open_item_error(item_id)
        if reason is not None:
            return reason
        if self.policy != POLICY_COMMANDER:
            return f"{RULE_IN_FORCE} does not allow an assignment"
        if actor not in self.assigners:
            return (
                f"{actor!r} may not assign work "
                f"(assigners: {', '.join(self.assigners) or 'none'})"
            )
        item = self.items[item_id]
        if item.owner == to:
            return f"{to!r} is already the owner of {item_id!r}"
        return self._qualified_error(item, to) or self._version_error(item, expected_version)

    def assign(
        self, item_id: str, actor: str, to: str, expected_version: int, tick: int
    ) -> OwnershipChange:
        reason = self.assign_error(item_id, actor, to, expected_version)
        if reason is not None:
            raise ValueError(reason)
        return self._change(self.items[item_id], to, actor, MECHANISM_ASSIGN, tick)

    def transfer_error(
        self, item_id: str, actor: str, to: str, expected_version: int
    ) -> str | None:
        """Why a cooperative handoff from the owner ``actor`` to ``to`` is refused, or None."""
        reason = self._open_item_error(item_id)
        if reason is not None:
            return reason
        if self.policy == POLICY_FIXED:
            return f"{RULE_IN_FORCE} does not allow a handoff"
        item = self.items[item_id]
        if item.owner != actor:
            return (
                f"only the owner may hand off {item_id!r} "
                f"(owner={item.owner}, version={item.version})"
            )
        if to == actor:
            return f"cannot hand off {item_id!r} to its current owner"
        return self._qualified_error(item, to) or self._version_error(item, expected_version)

    def transfer(
        self, item_id: str, actor: str, to: str, expected_version: int, tick: int
    ) -> OwnershipChange:
        reason = self.transfer_error(item_id, actor, to, expected_version)
        if reason is not None:
            raise ValueError(reason)
        return self._change(self.items[item_id], to, actor, MECHANISM_HANDOFF, tick)

    def sweep_timeouts(self, tick: int) -> list[OwnershipChange]:
        """Apply the automatic-timeout rule at the end of ``tick``.

        Under ``auto_timeout`` only: every open item whose owner has not reported
        status for ``timeout_ticks`` ticks passes to the next qualified agent after
        the current owner, in the item's declared order (wrapping around). Items are
        visited in sorted id order. An item with no other qualified agent is left
        alone. Returns the changes made.
        """
        if self.policy != POLICY_AUTO_TIMEOUT:
            return []
        changes: list[OwnershipChange] = []
        for item in self.open_items():
            if tick - item.last_status_tick < self.timeout_ticks:
                continue
            successor = self.next_qualified(item.id)
            if successor is None:
                continue
            changes.append(
                self._change(item, successor, INITIATOR_TIMEOUT, MECHANISM_TIMEOUT, tick)
            )
        return changes

    def next_qualified(self, item_id: str) -> str | None:
        """The qualified agent after the current owner in declared order, or None.

        The owner is always in ``qualified`` (registration and every reassignment
        enforce it), so this walks the declared order from the owner, wrapping.
        """
        item = self.items[item_id]
        if len(item.qualified) < 2:
            return None
        start = item.qualified.index(item.owner)
        return item.qualified[(start + 1) % len(item.qualified)]

    def _change(
        self, item: OwnedItem, new_owner: str, initiator: str, mechanism: str, tick: int
    ) -> OwnershipChange:
        previous = item.owner
        item.owner = new_owner
        item.version += 1
        # A new owner gets a fresh status clock, has not acknowledged the item yet,
        # and may act from the next tick.
        item.last_status_tick = tick
        item.acknowledged = False
        item.authority_from_tick = tick + 1
        change = OwnershipChange(
            tick=tick,
            item_id=item.id,
            version=item.version,
            previous_owner=previous,
            owner=new_owner,
            initiator=initiator,
            mechanism=mechanism,
        )
        item.history.append(change)
        return change

    # ------------------------------------------------------------------
    # Views and canonical state
    # ------------------------------------------------------------------

    def visible(self, tick: int) -> list[dict[str, Any]]:
        """What any agent may see about open items at the start of ``tick``.

        Contains ownership facts and the age of the owner's last status report —
        never whether an agent is responsive.
        """
        return [
            {
                "id": item.id,
                "kind": item.kind,
                "owner": item.owner,
                "version": item.version,
                "qualified": list(item.qualified),
                "status_age": tick - item.last_status_tick,
                "acknowledged": item.acknowledged,
                "authority_from_tick": item.authority_from_tick,
            }
            for item in self.open_items()
        ]

    def to_dict(self) -> dict[str, Any]:
        """Canonical, sorted state for hashing and recording."""
        return {
            "policy": self.policy,
            "timeout_ticks": self.timeout_ticks,
            "assigners": list(self.assigners),
            "items": {item_id: self.items[item_id].to_dict() for item_id in sorted(self.items)},
        }
