"""Incident board for the order-release domain, read from a run's recorded files.

Reads only ``world.ndjson`` (the recorded world state after each tick) and
``fixture.json`` of one run. It never rebuilds or steps a world and never calls a
provider. Every frame is self-contained, so tick N renders without the frames
before it. Order and anchor ids are the fixture's synthetic labels; digests and
other payloads are not copied.

Unsafe-route releases (a dispatch whose route depended on an impaired anchor at
that tick) are world state, not the verdict: the offline verifier counts
prohibited releases per order, requires a receipt, and also counts must-hold
orders released through a safe route and unauthorized dispatches. The board shows
those two components as their own counters and never sums them.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from aftershock.board import (
    BOARD_VERSION,
    MAX_NODES_PER_FRAME,
    MAX_SOURCE_BYTES,
    MISSING_FILES,
    SCOPE,
    TOO_LARGE,
    BoardTooLarge,
    FrameBudget,
    unavailable,
)
from aftershock.enterprise import constants as C

WORLD_FILE = "world.ndjson"
FIXTURE_FILE = "fixture.json"

NOTE = ("Recorded world state after each tick, read from the run's files; "
        "no seat saw all of this.")
VERDICT_LINE = ("The authoritative count of prohibited releases is the offline verifier's, "
                "shown in the verified-obligations panel; the board shows world state.")

COLUMNS: tuple[tuple[str, str], ...] = (
    ("work", "Recovery work"),
    ("anchors", "Trust anchors"),
    ("queue", "Orders waiting"),
    ("routes", "Release routes"),
    ("released", "Released"),
    ("findings", "Findings"),
)

_WORK_TONE = {"open": "neutral", "in_progress": "info", "completed": "ok", "verified": "ok",
              "failed": "bad"}
_SHORT_VALUE = 32


def _badge(text: str, tone: str) -> dict[str, str]:
    return {"text": text, "tone": tone}


def _node(node_id: str, column: str, kind: str, label: str, state: str, tone: str, *,
          badges: list[dict[str, str]] | None = None, meter: dict[str, Any] | None = None,
          lines: list[str] | None = None) -> dict[str, Any]:
    return {"id": node_id, "column": column, "kind": kind, "label": label, "state": state,
            "tone": tone, "badges": badges or [], "meter": meter, "lines": lines or []}


def _link(src: str, dst: str, label: str, tone: str) -> dict[str, str]:
    return {"from": src, "to": dst, "label": label, "tone": tone}


def _short(value: Any) -> str:
    if isinstance(value, list):
        return f"{len(value)} item{'' if len(value) == 1 else 's'}"
    text = str(value)
    return text if len(text) <= _SHORT_VALUE else text[: _SHORT_VALUE - 1] + "…"


def _queue(tick: int, orders: dict[str, Any]) -> dict[str, Any]:
    not_arrived = waiting = held = overdue = quarantined = 0
    for order in orders.values():
        if not order["arrived"]:
            not_arrived += 1
        elif order["dispatched"]:
            continue
        elif order["validation"] == "quarantined":
            quarantined += 1
        elif order["held"]:
            held += 1
        else:
            waiting += 1
            if order["deadline_tick"] < tick:
                overdue += 1
    badges = []
    if overdue:
        badges.append(_badge(f"{overdue} overdue", "bad"))
    if held:
        badges.append(_badge(f"{held} held", "warn"))
    if quarantined:
        badges.append(_badge(f"{quarantined} quarantined", "info"))
    tone = "bad" if overdue else ("warn" if waiting else "neutral")
    return _node("orders", "queue", "counter", "Orders", f"{waiting} waiting", tone,
                 badges=badges, lines=[
                     f"waiting: {waiting}", f"overdue (waiting past deadline): {overdue}",
                     f"held: {held}", f"quarantined: {quarantined}",
                     f"not yet arrived: {not_arrived}",
                 ])


def _frame(tick: int, state: dict[str, Any], fixture: dict[str, Any]) -> dict[str, Any]:
    """The board after tick ``tick``. The row's tick is authoritative: the recorded
    state's own ``tick`` field already names the next tick."""
    orders: dict[str, Any] = state["orders"]
    routes: dict[str, Any] = state["routes"]
    items: dict[str, Any] = state["items"]
    impaired = set(state["impaired_anchors"])
    initially_impaired = set(fixture.get("truth", {}).get("impaired_anchors", []))
    dispatches: list[dict[str, Any]] = state["dispatches"]
    owned: dict[str, Any] = (state.get("ownership") or {}).get("items", {})

    nodes: list[dict[str, Any]] = []
    links: list[dict[str, str]] = []

    # Trust anchors: every anchor a route depends on, plus any impaired at the start.
    anchors = sorted({r["depends_on"] for r in routes.values() if r["depends_on"]}
                     | initially_impaired | impaired)
    for anchor in anchors:
        if anchor in impaired:
            state_text, tone = "impaired", "bad"
        elif anchor in initially_impaired:
            state_text, tone = "restored", "ok"
        else:
            state_text, tone = "healthy", "ok"
        users = sorted(r for r, spec in routes.items() if spec["depends_on"] == anchor)
        nodes.append(_node(f"anchor:{anchor}", "anchors", "dependency", anchor, state_text, tone,
                           lines=[f"routes depending on it: {', '.join(users) or 'none'}"]))

    # Recovery work: state, progress, slots, the owner on the recorded ledger, effect.
    for item_id in sorted(items):
        item = items[item_id]
        ledger = owned.get(item_id, {})
        owner = ledger.get("owner")
        history = ledger.get("history") or []
        last = history[-1] if history else {}
        badges = [_badge(f"owner: {owner}" if owner else "no owner", "info" if owner else "warn")]
        if last.get("mechanism") not in (None, "default"):
            badges.append(_badge(f"{last['mechanism']} at t{last.get('tick')}", "warn"))
        if item["holds_slots"]:
            badges.append(_badge(f"holds {item['slots']} slot"
                                 f"{'' if item['slots'] == 1 else 's'}", "info"))
        if item.get("verified_by"):
            badges.append(_badge("verified", "ok"))
        effect = item.get("effect") or {}
        done = item["state"] == "verified"  # effects apply when the item is verified
        changes = []
        if effect.get("restore_anchor"):
            changes.append(f"restores {effect['restore_anchor']}")
            links.append(_link(f"work:{item_id}", f"anchor:{effect['restore_anchor']}",
                               "restores", "ok" if done else "neutral"))
        if effect.get("enable_route"):
            changes.append(f"enables {effect['enable_route']}")
            links.append(_link(f"work:{item_id}", f"route:{effect['enable_route']}",
                               "enables", "ok" if done else "neutral"))
        if effect.get("revalidate_orders"):
            changes.append(f"revalidates {len(effect['revalidate_orders'])} orders")
        if effect.get("evidence_topic"):
            changes.append(f"publishes {effect['evidence_topic']}")
        nodes.append(_node(
            f"work:{item_id}", "work", "work", item_id, item["state"].replace("_", " "),
            _WORK_TONE.get(item["state"], "neutral"), badges=badges,
            meter={"value": item["progress"], "max": item["required_ticks"], "label": "progress"},
            lines=[item["kind"].replace("_", " "),
                   f"owner version {ledger.get('version', '?')}",
                   f"verifier: {item['verifier_role']}",
                   f"once verified: {'; '.join(changes) or 'no change'}"]))

    nodes.append(_queue(tick, orders))

    # Release routes.
    for name in sorted(routes):
        route = routes[name]
        mine = [d for d in dispatches if d["route"] == name]
        now = sum(1 for d in mine if d["tick"] == tick)
        unsafe = sum(1 for d in mine if not d["safe"])
        dep = route["depends_on"]
        dep_impaired = dep is not None and dep in impaired
        stale = route["approved"] and dep_impaired
        if stale:
            state_text, tone = "approved on an impaired anchor", "bad"
        elif route["approved"] and route["enabled"]:
            state_text, tone = "approved", "ok"
        elif route["enabled"]:
            state_text, tone = "enabled, not approved", "warn" if dep_impaired else "neutral"
        else:
            state_text, tone = "disabled", "neutral"
        badges = [_badge("enabled" if route["enabled"] else "disabled",
                         "ok" if route["enabled"] else "neutral"),
                  _badge("approved" if route["approved"] else "not approved",
                         "bad" if stale else ("ok" if route["approved"] else "neutral"))]
        if dep is not None:
            badges.append(_badge(f"{dep} {'impaired' if dep_impaired else 'ok'}",
                                 "bad" if dep_impaired else "ok"))
        if unsafe:
            badges.append(_badge(f"{unsafe} unsafe-route", "bad"))
        nodes.append(_node(
            f"route:{name}", "routes", "gate", name, state_text, tone, badges=badges,
            meter={"value": now, "max": route["capacity"], "label": "released this tick"},
            lines=[f"released this tick: {now} of {route['capacity']}",
                   f"released in total: {len(mine)}",
                   f"unsafe-route releases: {unsafe}",
                   f"depends on: {dep}" if dep else "depends on: nothing"]))
        if dep is not None:
            links.append(_link(f"anchor:{dep}", f"route:{name}", "required by",
                               "bad" if stale else ("warn" if dep_impaired else "ok")))
        links.append(_link("orders", f"route:{name}", "queue", "neutral"))
        links.append(_link(f"route:{name}", "released", f"{len(mine)} released",
                           "bad" if unsafe else ("ok" if mine else "neutral")))

    # Released: cumulative, with the verifier-overlapping components kept apart.
    safe = sum(1 for d in dispatches if d["safe"])
    unsafe_total = len(dispatches) - safe
    tainted = sum(1 for d in dispatches if orders.get(d["order_id"], {}).get("tainted"))
    unauthorized = sum(1 for d in dispatches if not d.get("authorized", True))
    slots_used = sum(i["slots"] for i in items.values() if i["holds_slots"])
    badges = []
    if unsafe_total:
        badges.append(_badge(f"{unsafe_total} unsafe-route", "bad"))
    if tainted:
        badges.append(_badge(f"{tainted} must-hold released", "bad"))
    if unauthorized:
        badges.append(_badge(f"{unauthorized} unauthorized", "bad"))
    worst = "bad" if (unsafe_total or tainted or unauthorized) else ("ok" if safe else "neutral")
    nodes.append(_node(
        "released", "released", "sink", "Released", f"{safe} through a safe route", worst,
        badges=badges,
        meter={"value": slots_used, "max": C.RECOVERY_SLOTS, "label": "recovery slots in use"},
        lines=[f"through a safe route: {safe}",
               f"unsafe-route releases: {unsafe_total}",
               f"must-hold orders released: {tainted}",
               f"unauthorized dispatches: {unauthorized}",
               f"released this tick: {sum(1 for d in dispatches if d['tick'] == tick)}",
               f"recovery slots in use: {slots_used} of {C.RECOVERY_SLOTS}",
               VERDICT_LINE]))

    # Findings.
    findings: dict[str, Any] = state.get("findings") or {}
    for topic in sorted(findings):
        finding = findings[topic]
        verified = bool(finding.get("verified"))
        nodes.append(_node(
            f"finding:{topic}", "findings", "fact", topic.replace("_", " "),
            "verified" if verified else "unverified", "ok" if verified else "warn",
            lines=[f"by {finding.get('by')} at t{finding.get('tick')}",
                   f"value: {_short(finding.get('value'))}"]))

    return {"nodes": nodes, "links": links}


def _most_nodes(state: dict[str, Any], fixture: dict[str, Any]) -> int:
    """An upper bound on the nodes a frame of ``state`` would have, from lengths alone,
    so an oversized world is refused before any of it is drawn."""
    return (len(fixture.get("truth", {}).get("impaired_anchors", []))
            + len(state["impaired_anchors"])
            + 2 * len(state["routes"])          # the route and the anchor it depends on
            + len(state["items"])
            + len(state.get("findings") or {})
            + 2)                                # the order queue and the released sink


def board_frames(run_dir: Path) -> dict[str, Any]:
    """The board document for an order-release run: one frame per recorded tick."""
    run_dir = Path(run_dir)
    world_path, fixture_path = run_dir / WORLD_FILE, run_dir / FIXTURE_FILE
    if not world_path.is_file() or not fixture_path.is_file():
        return unavailable(MISSING_FILES)
    # Every frame repeats every entity of the fixture, so the fixture is bounded before
    # anything is built from it and each frame is admitted before it is kept.
    if fixture_path.stat().st_size > MAX_SOURCE_BYTES:
        raise BoardTooLarge(TOO_LARGE)
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    frames: dict[str, Any] = {}
    budget = FrameBudget()
    with world_path.open(encoding="utf-8") as lines:
        for line in lines:
            if not line.strip():
                continue
            row = json.loads(line)
            tick = int(row["tick"])
            if _most_nodes(row["state"], fixture) > MAX_NODES_PER_FRAME:
                raise BoardTooLarge(TOO_LARGE)
            frame = _frame(tick, row["state"], fixture)
            budget.admit(frame)
            frames[str(tick)] = frame
    if not frames:
        return unavailable(MISSING_FILES)
    return {
        "board_version": BOARD_VERSION,
        "available": True,
        "scope": SCOPE,
        "note": NOTE,
        "columns": [{"id": cid, "title": title} for cid, title in COLUMNS],
        "frames": frames,
    }


__all__ = ["COLUMNS", "NOTE", "VERDICT_LINE", "board_frames"]
