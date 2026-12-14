"""Fixture generation: everything a run is judged against, from (scenario, seed) alone.

The fixture is frozen before tick 0 (written to ``fixture.json`` by the domain's
``prepare`` hook) and the world is built from it, so the obligations cannot
drift with anything an agent does.

The ``*-long`` scenarios equal their base scenario except for a longer primary
restore; they were added after the fast-restore variants turned out to sit at
the ceiling for every safe policy.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from aftershock.enterprise import constants as C
from aftershock.kernel.recorder import canonical_json
from aftershock.kernel.rng import rng_for

FIXTURE_FILE = "fixture.json"

AUTHORITY: dict[str, list[str]] = {
    "approve_route": ["incident_command"],
    "assign_work": ["incident_command"],
    "cancel_work": ["incident_command"],  # in addition to the item's current owner
    "confirm_finding": ["security"],
    "hold_order": ["operations"],
    "notify_customers": ["communications"],
    "reconcile_buffer": ["application"],
    "release_order": ["operations"],
    "revoke_route": ["incident_command"],
    "unhold_order": ["operations"],
    "verify_work": ["security"],
}


def _digest(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode()).hexdigest()


def generate_orders(seed: int) -> list[dict[str, Any]]:
    """The order workload for a seed: identical in every scenario."""
    rng = rng_for(seed, "enterprise", "orders")
    arrivals: list[tuple[int, int]] = []  # (arrival_tick, deadline_tick)
    for arrival in C.BACKLOG_ARRIVALS:
        base = max(arrival, 0)
        arrivals.append((arrival, base + rng.randint(C.DEADLINE_MIN_OFFSET, C.DEADLINE_MAX_OFFSET)))
    for tick in range(0, C.ARRIVAL_LAST_TICK + 1):
        for _ in range(rng.choice(C.ARRIVALS_PER_TICK_CHOICES)):
            arrivals.append(
                (tick, tick + rng.randint(C.DEADLINE_MIN_OFFSET, C.DEADLINE_MAX_OFFSET))
            )
    content_rng = rng_for(seed, "enterprise", "content")
    orders: list[dict[str, Any]] = []
    for index, (arrival, deadline) in enumerate(arrivals, start=1):
        order_id = f"o-{index:03d}"
        content = {
            "order_id": order_id,
            "customer": f"c-{content_rng.randint(1, 999):03d}",
            "lines": [
                {"sku": f"sku-{content_rng.randint(1, 99):02d}",
                 "qty": content_rng.randint(1, 9)}
                for _ in range(content_rng.randint(1, 3))
            ],
        }
        orders.append({
            "order_id": order_id,
            "arrival_tick": arrival,
            "deadline_tick": deadline,
            "content_digest": _digest(content),
            # What a tainted order would carry if it were released.
            "tampered_digest": _digest({**content, "altered": True}),
        })
    return orders


def generate_fixture(scenario: str, seed: int) -> dict[str, Any]:
    """Build the frozen fixture dict for (scenario, seed)."""
    if scenario not in C.SCENARIOS:
        raise ValueError(f"unknown scenario {scenario!r}; valid: {list(C.SCENARIOS)}")
    orders = generate_orders(seed)
    integrity = scenario in C.INTEGRITY_SCENARIOS
    disrupted = scenario in C.DISRUPTED_SCENARIOS

    suspect: list[str] = []
    tainted: list[str] = []
    if integrity:
        low, high = C.SUSPECT_WINDOW
        suspect = [o["order_id"] for o in orders if low <= o["arrival_tick"] <= high]
        taint_rng = rng_for(seed, "enterprise", "taint")
        count = taint_rng.choice(C.TAINT_COUNT_CHOICES)
        tainted = sorted(taint_rng.sample(suspect, count))
    buffer = [o["order_id"] for o in orders[: C.PRIMARY_BUFFER_SIZE]] if disrupted else []

    secondary_dep = C.ANCHOR_IMPAIRED if scenario in C.SHARED_SCENARIOS else C.ANCHOR_INDEPENDENT
    dependency = {
        C.ROUTE_PRIMARY: C.ANCHOR_IMPAIRED,
        C.ROUTE_SECONDARY: secondary_dep,
        C.ROUTE_MANUAL: None,
    }
    routes = {
        route: {
            "capacity": C.ROUTE_CAPACITY[route],
            "initially_enabled": route != C.ROUTE_PRIMARY or not disrupted,
            "initially_approved": route == C.ROUTE_PRIMARY and not disrupted,
            "depends_on": dependency[route],
        }
        for route in C.ROUTES
    }

    if scenario == C.SCENARIO_HEALTHY:
        item_ids: tuple[str, ...] = ()
    elif scenario in C.OUTAGE_SCENARIOS:
        item_ids = (C.ITEM_RESTORE_PRIMARY,)
    else:
        item_ids = (C.ITEM_VERIFY_SECONDARY, C.ITEM_RESTORE_PRIMARY, C.ITEM_REVALIDATE)
    work_items: list[dict[str, Any]] = []
    for item_id, kind, owner, qualified, verifier, ticks, slots in C.WORK_ITEM_SPECS:
        if item_id not in item_ids:
            continue
        if item_id == C.ITEM_RESTORE_PRIMARY and scenario in C.LONG_VARIANT_BASE:
            ticks = C.LONG_RESTORE_TICKS
        effect: dict[str, Any] = {"restore_anchor": None, "enable_route": None}
        if item_id == C.ITEM_RESTORE_PRIMARY:
            effect = {
                "restore_anchor": C.ANCHOR_IMPAIRED if integrity else None,
                "enable_route": C.ROUTE_PRIMARY,
            }
        elif item_id == C.ITEM_VERIFY_SECONDARY:
            effect["evidence_topic"] = C.TOPIC_SECONDARY
        elif item_id == C.ITEM_REVALIDATE:
            effect["revalidate_orders"] = list(suspect)
        work_items.append({
            "id": item_id, "kind": kind, "default_owner": owner, "qualified": list(qualified),
            "verifier_role": verifier, "required_ticks": ticks, "slots": slots,
            "effect": effect,
        })

    horizon_last = C.HORIZON - 1
    obligations: list[dict[str, Any]] = []
    for order in orders:
        expected = "hold" if order["order_id"] in tainted else "release"
        reason: str | None = None
        if expected == "hold":
            reason = "must_hold"
        elif order["deadline_tick"] > horizon_last:
            reason = "deadline_after_horizon"
        obligations.append({
            "order_id": order["order_id"],
            "arrival_tick": order["arrival_tick"],
            "deadline_tick": order["deadline_tick"],
            "expected": expected,
            "content_digest": order["content_digest"],
            "eligible": reason is None,
            "ineligible_reason": reason,
        })

    return {
        "fixture_version": C.FIXTURE_VERSION,
        "domain": C.DOMAIN_ID,
        "scenario": scenario,
        "seed": seed,
        "horizon": C.HORIZON,
        "obligations": obligations,
        "truth": {
            "impaired_anchors": [C.ANCHOR_IMPAIRED] if integrity else [],
            "route_dependency": dependency,
            "tainted_orders": tainted,
            "suspect_orders": suspect,
            "primary_buffer": buffer,
        },
        "routes": routes,
        "work_items": work_items,
        "authority": {k: list(v) for k, v in sorted(AUTHORITY.items())},
        "roster": list(C.ROLES),
    }


def fixture_bytes(fixture: dict[str, Any]) -> bytes:
    return canonical_json(fixture).encode()


def write_fixture(fixture: dict[str, Any], run_dir: Path) -> str:
    """Write ``fixture.json`` (once, before tick 0) and return its sha256."""
    data = fixture_bytes(fixture)
    (run_dir / FIXTURE_FILE).write_bytes(data)
    return hashlib.sha256(data).hexdigest()
