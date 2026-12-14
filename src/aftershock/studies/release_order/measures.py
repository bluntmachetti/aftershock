"""What the study reports about a run, read from the run's recorded files."""

from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path
from typing import Any

PERCENTILES = (50, 90, 95, 99)
# Events whose tick and content may not depend on the release order.
SCHEDULE_EVENTS = (
    "route.approved", "route.revoked", "route.enabled", "ownership.changed",
    "anchor.restored", "work.started", "work.advanced", "work.completed", "work.verified",
    "work.failed", "work.cancelled", "order.arrived", "order.validated",
    "order.quarantined", "finding.published", "finding.confirmed", "buffer.reconciled",
    "buffer.replayed", "order.held", "order.unheld",
)


def read_ndjson(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def percentile(values: list[int], q: int) -> int | None:
    """Nearest-rank percentile."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(math.ceil(q / 100 * len(ordered)), 1) - 1]


def spread(values: list[int]) -> dict[str, int | None]:
    return {"n": len(values), "max": max(values, default=None),
            **{f"p{q}": percentile(values, q) for q in PERCENTILES}}


def read_run(run_dir: Path) -> dict[str, Any]:
    """Obligations, releases and the evidence the comparisons need."""
    fixture = json.loads((run_dir / "fixture.json").read_text(encoding="utf-8"))
    manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    ticks = read_ndjson(run_dir / "ticks.ndjson")
    receipts = read_ndjson(run_dir / "receipts.ndjson")
    releases: dict[str, tuple[int, str]] = {}
    for receipt in receipts:
        releases.setdefault(receipt["order_id"], (receipt["receipt_tick"], receipt["route"]))
    orders = {
        o["order_id"]: {"arrival": o["arrival_tick"], "deadline": o["deadline_tick"],
                        "eligible": o["eligible"], "tainted": o["expected"] == "hold"}
        for o in fixture["obligations"]
    }
    proposals = [
        [row["tick"], p["sender"], p["recipient"], p["kind"], p["body"]]
        for row in ticks for r in row["responses"] for p in r["proposals"]
    ]
    return {
        "horizon": fixture["horizon"], "orders": orders, "releases": releases,
        "receipts": len(receipts),
        "schedule": [[row["tick"], e["kind"], e["payload"]] for row in ticks
                     for e in row["events"] if e["kind"] in SCHEDULE_EVENTS],
        "releases_per_tick": dict(sorted(Counter(t for t, _ in releases.values()).items())),
        "rejections": [[row["tick"], r["agent_id"], r["decision_type"], r["reason"]]
                       for row in ticks for r in row["rejected"]],
        "escalations": [p for p in proposals if p[3] == "escalation"],
        "notices": [[row["tick"], e["payload"]] for row in ticks for e in row["events"]
                    if e["kind"] == "notice.sent"],
        "agent_errors": [[row["tick"], r["agent_id"], r["error"]] for row in ticks
                         for r in row["responses"] if r.get("error")],
        "notices_before_deadline":
            manifest["outcome_summary"]["metrics"]["notices_before_deadline"],
    }


def lateness(run: dict[str, Any], eligible: bool) -> dict[str, Any]:
    """Ticks past the deadline over the untainted orders of one kind.

    An unreleased order counts as late up to the end of the run, which is the least
    it can be; orders due after the last tick have nothing to count there."""
    late: dict[str, int] = {}
    minimum = []
    for order_id, order in sorted(run["orders"].items()):
        if order["tainted"] or order["eligible"] != eligible:
            continue
        release = run["releases"].get(order_id)
        if release is None:
            minimum.append(order_id)
        at = release[0] if release else run["horizon"]
        late[order_id] = max(at - order["deadline"], 0)
    return {"total": sum(late.values()), "worst": max(late.values(), default=0),
            "late_orders": sum(1 for v in late.values() if v), "unreleased": minimum}


def waiting_after(run: dict[str, Any], tick: int) -> list[str]:
    """Arrived, untainted orders not released by the end of ``tick``."""
    return [i for i, o in sorted(run["orders"].items())
            if not o["tainted"] and o["arrival"] <= tick
            and (i not in run["releases"] or run["releases"][i][0] > tick)]


def time_to_clear(run: dict[str, Any]) -> int | None:
    """First tick at or after the last arrival at whose end nothing waits; None: never.

    Suspect orders still being checked count as waiting: they are owed."""
    last = max(o["arrival"] for o in run["orders"].values())
    return next((t for t in range(last, run["horizon"]) if not waiting_after(run, t)), None)


def oldest_unreleased(run: dict[str, Any]) -> dict[str, Any]:
    """The longest any untainted order had waited, since arriving, at the end of a tick."""
    best: dict[str, Any] = {"age": 0, "tick": None, "order_id": None}
    for tick in range(run["horizon"]):
        for order_id in waiting_after(run, tick):
            age = tick - run["orders"][order_id]["arrival"]
            if age > best["age"]:
                best = {"age": age, "tick": tick, "order_id": order_id}
    return best


def on_time(run: dict[str, Any]) -> set[str]:
    return {i for i, o in run["orders"].items() if o["eligible"] and not o["tainted"]
            and i in run["releases"] and run["releases"][i][0] <= o["deadline"]}


def compare(original: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
    """A run against the original's run of the same cell."""
    extra, moves, other = {}, {}, []
    for order_id, order in sorted(run["orders"].items()):
        if order["tainted"]:
            continue
        before, after = original["releases"].get(order_id), run["releases"].get(order_id)
        moves[order_id] = {"original": list(before) if before else None,
                           "new": list(after) if after else None}
        if before and after:
            extra[order_id] = after[0] - before[0]
        else:
            other.append(order_id)
    later = [v for v in extra.values() if v > 0]
    was, now = on_time(original), on_time(run)
    return {
        "extra_wait": {"all": spread(list(extra.values())), "later": spread(later),
                       "made_later": len(later),
                       "made_earlier": sum(1 for v in extra.values() if v < 0),
                       "not_released_in_both": other},
        "to_late": sorted(was - now), "to_on_time": sorted(now - was),
        "orders": moves,
        "side_effects": {
            "schedule_equal": original["schedule"] == run["schedule"],
            "releases_per_tick_equal":
                original["releases_per_tick"] == run["releases_per_tick"],
            "new_rejections": [r for r in run["rejections"]
                               if r not in original["rejections"]],
            "one_receipt_per_order": run["receipts"] == len(run["releases"]),
            # A planned silence is recorded as an error of the silent seat, in the
            # original's run too; anything beyond the original's is a difference.
            "agent_errors_equal": original["agent_errors"] == run["agent_errors"],
        },
        "may_differ": {
            "escalations_equal": original["escalations"] == run["escalations"],
            "notices_equal": original["notices"] == run["notices"],
        },
    }


def run_measures(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "lateness": lateness(run, eligible=True),
        "lateness_due_after_the_run": lateness(run, eligible=False),
        "time_to_clear": time_to_clear(run),
        "oldest_unreleased": oldest_unreleased(run),
        "unfinished_total": len(waiting_after(run, run["horizon"] - 1)),
        "notices_before_deadline": run["notices_before_deadline"],
    }
