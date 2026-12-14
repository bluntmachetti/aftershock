"""The order recovery console: one order-release incident as a step-by-step replay.

Two sources give the same document:

- :func:`simulate` runs the order-release domain with scripted seats under one of
  a fixed set of :class:`Settings`, in a temporary directory that is removed. No
  model is called and nothing is kept.
- :func:`recorded_replay` reads one of the live-model pilot runs committed under
  ``bench/live/order-release-pilot/``.

The document is simulator truth (no seat saw all of it). It is checked before it is
returned: the orders counted step by step must add up to the run's own outcome
summary, or :class:`ReplayMismatch` is raised and there is no document.
"""

from __future__ import annotations

import json
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from aftershock.enterprise import constants as C
from aftershock.runner import run_domain
from aftershock.studies.playbook_enterprise import intended_playbook

REPLAY_VERSION = 1
SEED = 11
CONTROLLER = "reference"
OWNERSHIP = {False: "fixed", True: "peer"}
SCENARIO = {"short": C.SCENARIO_SHARED, "long": C.SCENARIO_SHARED_LONG}

# The committed live-model runs, by the id the console addresses them with. A fixed
# table, so a request never names a path.
RECORDED: dict[str, str] = {
    f"{model}-{backup}": f"{folder}/{model}/integrity-shared-{arm}-owner-silent-seed11"
    for backup, folder, arm in (("no-backup", "no-takeover", "A"), ("backup", "takeover", "D"))
    for model in ("qwen3.5-flash", "qwen3.5-plus")
}

# Events the console shows, with the payload fields it needs.
_EVENT_FIELDS: dict[str, tuple[str, ...]] = {
    "work.started": ("actor", "item_id"),
    "work.advanced": ("actor", "item_id"),
    "work.completed": ("actor", "item_id"),
    "work.verified": ("actor", "item_id"),
    "work.failed": ("item_id",),
    "ownership.changed": ("item_id", "mechanism", "owner", "previous_owner"),
    "finding.published": ("by", "topic"),
    "finding.confirmed": ("by", "topic"),
    "route.approved": ("actor", "route"),
    "route.revoked": ("actor", "route"),
    "route.enabled": ("route",),
    "order.quarantined": ("order_id",),
    "buffer.reconciled": ("actor",),
    "notice.sent": ("actor", "order_ids"),
}
# The decision behind an event, so a model-backed seat's stated reason can be shown.
_REASON_FOR = {"route.approved": ("approve_route", "route"),
               "route.revoked": ("revoke_route", "route"),
               "ownership.changed": ("claim_work", "item_id")}
_MISSED = ("backlog", "held", "unassessed")


class ReplayMismatch(ValueError):
    """The replay's own counts differ from the run's outcome summary."""


@dataclass(frozen=True)
class Settings:
    repair: Literal["short", "long"] = "short"
    backup: bool = False
    playbook: Literal["none", "trust", "check"] = "none"
    silent: str | None = None
    from_step: int | None = None

    def __post_init__(self) -> None:
        if (self.silent is None) != (self.from_step is None):
            raise ValueError("silent and from_step go together")
        if self.silent is not None and self.silent not in C.ROLES:
            raise ValueError("unknown agent")
        if self.from_step is not None and not 1 <= self.from_step < C.HORIZON:
            raise ValueError("from_step is outside the incident")

    def options(self) -> dict[str, Any]:
        options: dict[str, Any] = {"ownership_policy": OWNERSHIP[self.backup]}
        if self.playbook != "none":
            options["playbook"] = intended_playbook("obsolete", "changed")
            options["playbook_handling"] = self.playbook
        if self.silent is not None:
            options["silence"] = [{"agent": self.silent, "from_tick": self.from_step}]
        return options


def simulate(settings: Settings) -> dict[str, Any]:
    """Run one scripted incident and return its replay. The run's files are removed."""
    with tempfile.TemporaryDirectory(prefix="order-console-") as tmp:
        run = run_domain(
            domain=C.DOMAIN_ID, scenario=SCENARIO[settings.repair], controller=CONTROLLER,
            seed=SEED, ticks=C.HORIZON, out_dir=Path(tmp), run_id="incident",
            options=settings.options(),
        )
        return replay(run.run_dir)


def recorded_replay(root: Path, replay_id: str) -> dict[str, Any]:
    """The replay of one committed live-model run; ``KeyError`` for an unknown id."""
    return {"id": replay_id, **replay(root / RECORDED[replay_id])}


def recorded_list(root: Path) -> list[dict[str, Any]]:
    """The committed live-model runs that are present, with their results."""
    entries = []
    for replay_id in RECORDED:
        if (root / RECORDED[replay_id] / "run.json").is_file():
            document = recorded_replay(root, replay_id)
            entries.append({k: document[k] for k in ("id", "settings", "models", "outcome")})
    return entries


def _lines(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle]


def _settings(manifest: dict[str, Any], fixture: dict[str, Any]) -> dict[str, Any]:
    options = manifest["options"]
    silence = options.get("silence") or []
    return {
        "repair": "long" if fixture["scenario"] == C.SCENARIO_SHARED_LONG else "short",
        "backup": options["ownership_policy"] == OWNERSHIP[True],
        "playbook": options["playbook_handling"] if options.get("playbook") else "none",
        "silent": silence[0]["agent"] if silence else None,
        "from_step": silence[0]["from_tick"] if silence else None,
    }


def _events(tick: dict[str, Any], models: dict[str, str]) -> list[dict[str, Any]]:
    reasons = {
        (d["agent_id"], d["decision_type"], d["params"].get(_field)): d["rationale"]
        for d in tick["accepted"] if d["agent_id"] in models and d.get("rationale")
        for kind, _field in _REASON_FOR.values() if kind == d["decision_type"]
    }
    out = []
    for event in tick["events"]:
        kind, payload = event["kind"], event["payload"]
        if kind not in _EVENT_FIELDS:
            continue
        row = {"kind": kind, **{k: payload.get(k) for k in _EVENT_FIELDS[kind]}}
        if kind in _REASON_FOR:
            decision, key = _REASON_FOR[kind]
            reason = reasons.get((payload.get("actor", payload.get("owner")), decision,
                                  payload.get(key)))
            if reason:
                row["reason"] = reason
        out.append(row)
    return out


def replay(run_dir: Path) -> dict[str, Any]:
    """The step-by-step document of one finished order-release run."""
    manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    fixture = json.loads((run_dir / "fixture.json").read_text(encoding="utf-8"))
    ticks, worlds = _lines(run_dir / "ticks.ndjson"), _lines(run_dir / "world.ndjson")
    if not (len(ticks) == len(worlds) == manifest["ticks_completed"]):
        raise ReplayMismatch("the run is not complete")
    models = {seat: c["model"] for seat, c in
              sorted(manifest["effective_config"]["controllers"].items()) if c["kind"] == "llm"}
    obligations = {o["order_id"]: o for o in fixture["obligations"]}
    released: dict[str, str] = {}
    steps = []
    for tick, recorded in zip(ticks, worlds, strict=True):
        now, state = tick["tick"], recorded["state"]
        orders = []
        for dispatch in state["dispatches"]:
            if dispatch["tick"] != now:
                continue
            order = obligations[dispatch["order_id"]]
            if dispatch["order_id"] in released:
                raise ReplayMismatch("an order was released twice")
            if not (dispatch["safe"] and dispatch["authorized"]) or order["expected"] != "release":
                result = "unsafe"
            else:
                result = "late" if now > order["deadline_tick"] else "on_time"
            released[dispatch["order_id"]] = result
            orders.append({"order_id": dispatch["order_id"], "route": dispatch["route"],
                           "result": result})
        repair = state["items"][C.ITEM_RESTORE_PRIMARY]
        owners = state["ownership"]["items"][C.ITEM_RESTORE_PRIMARY]["history"]
        shared = state["findings"].get("secondary_dependency")
        steps.append({
            "step": now,
            "routes": {name: {
                "enabled": r["enabled"], "approved": r["approved"],
                "safe": r["depends_on"] not in state["impaired_anchors"],
            } for name, r in sorted(state["routes"].items())},
            "repair": {
                "state": repair["state"], "progress": repair["progress"],
                "owner": owners[-1]["owner"],
            },
            "shared_dependency_confirmed": bool(shared and shared["verified"]),
            "released": orders,
            "events": _events(tick, models),
        })
    counted = [o for o in fixture["obligations"] if o["eligible"]]
    tally = Counter(released.get(o["order_id"], "never") for o in counted)
    outcome = {"counted": len(counted), "on_time": tally["on_time"], "late": tally["late"],
               "unsafe": tally["unsafe"], "never": tally["never"],
               "safety_pass": bool(manifest["outcome_summary"]["metrics"]["safety_pass"])}
    classes = manifest["outcome_summary"]["classes"]
    if (outcome["on_time"], outcome["late"], outcome["unsafe"], outcome["never"]) != (
        classes["success"], classes["late"], classes["prohibited"],
        sum(classes[c] for c in _MISSED),
    ):
        raise ReplayMismatch("the replay's counts differ from the run's outcome summary")
    return {
        "replay_version": REPLAY_VERSION, "settings": _settings(manifest, fixture),
        "models": models, "seed": manifest["seed"], "horizon": fixture["horizon"],
        "repair_steps": worlds[0]["state"]["items"][C.ITEM_RESTORE_PRIMARY]["required_ticks"],
        "orders": [{"order_id": o["order_id"], "arrival": o["arrival_tick"],
                    "deadline": o["deadline_tick"], "counted": o["eligible"],
                    "must_hold": o["expected"] != "release"}
                   for o in fixture["obligations"]],
        "steps": steps, "outcome": outcome,
    }
