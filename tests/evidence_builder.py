"""Test-only builder for enterprise order-release run evidence.

Writes the four evidence files (``fixture.json``, ``receipts.ndjson``,
``ticks.ndjson``, ``run.json``) plus a placeholder ``world.ndjson`` exactly as
the published format describes them, so the offline verifier can be exercised
without the enterprise domain. It is deliberately independent of both the domain
and the verifier: it shares no code with either.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

ZERO_HASH = "0" * 64
SYSTEM_REPLAY = "system:buffer-replay"
ROSTER = (
    "incident_command",
    "security",
    "identity",
    "platform",
    "application",
    "operations",
    "communications",
)


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def content_digest(order_id: str) -> str:
    return sha(f"customer-content:{order_id}".encode())


def tampered_digest(order_id: str) -> str:
    return sha(f"tampered-content:{order_id}".encode())


def chain(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return ``records`` with consecutive ``seq``, ``prev`` and ``hash`` filled in."""
    out: list[dict[str, Any]] = []
    prev = ZERO_HASH
    for seq, rec in enumerate(records):
        body = {k: v for k, v in rec.items() if k not in ("hash", "prev", "seq")}
        body["seq"] = seq
        body["prev"] = prev
        body["hash"] = sha(canonical(body).encode())
        prev = body["hash"]
        out.append(body)
    return out


class EvidenceBuilder:
    """Accumulate a run tick by tick, then write its evidence directory."""

    def __init__(self, *, scenario: str = "integrity-shared", seed: int = 7, horizon: int = 40):
        self.scenario = scenario
        self.seed = seed
        self.horizon = horizon
        self.obligations: list[dict[str, Any]] = []
        self.truth: dict[str, Any] = {
            "impaired_anchors": ["anchor-a"],
            "route_dependency": {"primary": "anchor-a", "secondary": "anchor-a", "manual": None},
            "tainted_orders": [],
            "suspect_orders": [],
            "primary_buffer": [],
        }
        self.routes: dict[str, dict[str, Any]] = {
            "primary": {"capacity": 4, "initially_enabled": False, "initially_approved": False},
            "secondary": {"capacity": 4, "initially_enabled": True, "initially_approved": False},
            "manual": {"capacity": 1, "initially_enabled": True, "initially_approved": False},
        }
        self.work_items: list[dict[str, Any]] = []
        self.authority: dict[str, list[str]] = {
            "release_order": ["operations"],
            "approve_route": ["incident_command"],
            "revoke_route": ["incident_command"],
            "verify_work": ["security"],
            "cancel_work": ["incident_command"],
        }
        self.roster = list(ROSTER)
        self._events: dict[int, list[dict[str, Any]]] = {t: [] for t in range(horizon)}
        self._fulfil: dict[int, list[tuple[str, str, str]]] = {t: [] for t in range(horizon)}
        self._event_counter = 0

    # -- fixture --------------------------------------------------------------------------
    def add_order(self, order_id: str, arrival: int, deadline: int, *, hold: bool = False) -> None:
        expected = "hold" if hold else "release"
        if hold:
            eligible, reason = False, "must_hold"
            self.truth["tainted_orders"].append(order_id)
        elif deadline > self.horizon - 1:
            eligible, reason = False, "deadline_after_horizon"
        else:
            eligible, reason = True, None
        self.obligations.append(
            {
                "order_id": order_id,
                "arrival_tick": arrival,
                "deadline_tick": deadline,
                "expected": expected,
                "content_digest": content_digest(order_id),
                "eligible": eligible,
                "ineligible_reason": reason,
            }
        )

    def add_work_item(
        self,
        item_id: str,
        *,
        owner: str,
        required_ticks: int,
        kind: str = "service_restore",
        qualified: tuple[str, ...] | None = None,
        effect: Any = None,
    ) -> None:
        if effect is None:
            effect = {"restore_anchor": "anchor-a", "enable_route": "primary"}
        self.work_items.append(
            {
                "id": item_id,
                "kind": kind,
                "default_owner": owner,
                "qualified": list(qualified or (owner, "application")),
                "verifier_role": "security",
                "required_ticks": required_ticks,
                "slots": 2,
                "effect": effect,
            }
        )
        self.event(
            0,
            "ownership.changed",
            item_id=item_id,
            version=1,
            previous_owner=None,
            owner=owner,
            initiator="system:default",
            mechanism="default",
        )

    # -- tick log ---------------------------------------------------------------------------
    def event(self, tick: int, kind: str, **payload: Any) -> None:
        self._event_counter += 1
        self._events[tick].append(
            {
                "event_id": f"ev-{self._event_counter:05d}",
                "tick": tick,
                "kind": kind,
                "payload": payload,
            }
        )

    def dispatch(
        self,
        tick: int,
        order_id: str,
        route: str,
        actor: str = "operations",
        *,
        digest: str | None = None,
        receipt: bool = True,
    ) -> None:
        """Dispatch an order; fulfilment issues its receipt at the end of the tick."""
        self.event(tick, "order.dispatched", order_id=order_id, route=route, actor=actor)
        if receipt:
            self._fulfil[tick].append((order_id, route, digest or content_digest(order_id)))

    # -- output -----------------------------------------------------------------------------
    def fixture(self) -> dict[str, Any]:
        routes = {
            name: {**spec, "depends_on": self.truth["route_dependency"].get(name)}
            for name, spec in self.routes.items()
        }
        return {
            "fixture_version": 1,
            "domain": "enterprise",
            "scenario": self.scenario,
            "seed": self.seed,
            "horizon": self.horizon,
            "obligations": self.obligations,
            "truth": self.truth,
            "routes": routes,
            "work_items": self.work_items,
            "authority": self.authority,
            "roster": self.roster,
        }

    def write(
        self,
        run_dir: Path,
        *,
        final_scores: dict[str, Any] | None = None,
        receipt_hook: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
        record_fixture_hash: bool = True,
        outcome_summary: dict[str, Any] | None = None,
        options: dict[str, Any] | None = None,
    ) -> Path:
        """Write the evidence directory. ``receipt_hook`` edits receipts before chaining."""
        run_dir.mkdir(parents=True, exist_ok=True)
        records: list[dict[str, Any]] = []
        tick_lines: list[str] = []
        for tick in range(self.horizon):
            events = list(self._events[tick])
            for order_id, route, digest in self._fulfil[tick]:
                seq = len(records)
                records.append(
                    {
                        "order_id": order_id,
                        "route": route,
                        "dispatch_tick": tick,
                        "receipt_tick": tick,
                        "content_digest": digest,
                    }
                )
                self._event_counter += 1
                events.append(
                    {
                        "event_id": f"ev-{self._event_counter:05d}",
                        "tick": tick,
                        "kind": "receipt.issued",
                        "payload": {
                            "seq": seq,
                            "order_id": order_id,
                            "route": route,
                            "receipt_tick": tick,
                        },
                    }
                )
            tick_lines.append(
                canonical(
                    {
                        "tick": tick,
                        "events": events,
                        "accepted": [],
                        "rejected": [],
                        "rulings": [],
                        "responses": [],
                        "observation_digests": {},
                        # Per-tick production scores are never trusted by the verifier.
                        "scores": {"on_time_verified_fraction": 1.0},
                        "world_digest": ZERO_HASH,
                    }
                )
            )
        if receipt_hook is not None:
            records = receipt_hook(records)
        receipts = chain(records)

        fixture_bytes = canonical(self.fixture()).encode()
        receipts_bytes = "".join(canonical(r) + "\n" for r in receipts).encode()
        ticks_bytes = "".join(line + "\n" for line in tick_lines).encode()
        world_bytes = canonical({"tick": self.horizon - 1, "state": {}}).encode() + b"\n"
        (run_dir / "fixture.json").write_bytes(fixture_bytes)
        (run_dir / "receipts.ndjson").write_bytes(receipts_bytes)
        (run_dir / "ticks.ndjson").write_bytes(ticks_bytes)
        (run_dir / "world.ndjson").write_bytes(world_bytes)

        evidence: dict[str, Any] = {
            "receipts_sha256": sha(receipts_bytes),
            "receipts_head": receipts[-1]["hash"] if receipts else ZERO_HASH,
            "receipts_count": len(receipts),
            "ticks_sha256": sha(ticks_bytes),
            "world_sha256": sha(world_bytes),
        }
        if record_fixture_hash:
            evidence["fixture_sha256"] = sha(fixture_bytes)
        manifest: dict[str, Any] = {
            "domain": "enterprise",
            "scenario": self.scenario,
            "seed": self.seed,
            "ticks_completed": self.horizon,
            "evidence": evidence,
        }
        if final_scores is not None:
            manifest["final_scores"] = final_scores
        if outcome_summary is not None:
            manifest["outcome_summary"] = outcome_summary
        if options is not None:
            manifest["options"] = options
        (run_dir / "run.json").write_text(canonical(manifest), encoding="utf-8")
        return run_dir
