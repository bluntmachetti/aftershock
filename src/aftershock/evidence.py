"""Machine-readable evidence export for one recorded run, for any domain.

``export_run`` gathers what a reviewer needs to audit a run without trusting a
summary: how the run was set up, which controllers sat in which seats, what the
scores mean, the validity verdict, the ownership history, every rejection with
its reason, and — where the domain has an offline verifier — the independently
recomputed outcome. Every anomaly points at the record it came from
(``file`` + 1-based ``line``, and an ``event_id`` or trace ``id`` where one
exists), and a compact index maps every world-event id and trace id to its line,
so a viewer can jump from an anomaly to the evidence.

The export is derived entirely from the run directory. It is deterministic and
contains no absolute paths, credentials or prompt text.
"""

from __future__ import annotations

import hashlib
import importlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

from aftershock.interventions import is_scheduled_silence
from aftershock.replay import ReplayError, load_run
from aftershock.validity import assess_run

EXPORT_VERSION = 1
TICKS_FILE = "ticks.ndjson"
TRACE_FILE = "trace.ndjson"
OWNERSHIP_EVENT = "ownership.changed"
WORK_PREFIX = "work."

# Domains that ship an offline verifier, as "module:function". Looked up lazily so
# this module depends on no domain.
VERIFIERS: dict[str, str] = {"enterprise": "aftershock.offline_verifier:verify_run"}

_CONTROLLER_KEYS = (
    "kind", "class", "role", "model", "mode", "prompt_sha256", "tools_sha256", "renderer",
    "provider", "protocol", "controller_kind", "wrappers",
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _pointer(file: str, line: int, **extra: Any) -> dict[str, Any]:
    return {"file": file, "line": line, **{k: v for k, v in extra.items() if v is not None}}


def _files(run_dir: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    present = {p.name: _sha256(p) for p in sorted(run_dir.iterdir())
               if p.is_file() and p.name != "run.json"}
    declared = manifest.get("files")
    mismatched: list[str] = []
    if isinstance(declared, dict):
        mismatched = sorted(name for name in set(declared) | set(present)
                            if declared.get(name) != present.get(name))
    return {
        "sha256": present,
        "declared_in_manifest": isinstance(declared, dict),
        "differ_from_manifest": mismatched,
    }


def _metrics(manifest: dict[str, Any], domain_id: str) -> list[dict[str, Any]]:
    specs = manifest.get("metrics")
    if not isinstance(specs, list):
        try:
            from aftershock.domains import get_domain

            specs = [m.to_dict() for m in get_domain(domain_id).metrics()]
        except ValueError:
            specs = []
    scores = manifest.get("final_scores") or {}
    known = {spec["name"] for spec in specs}
    out = [{**spec, "value": scores.get(spec["name"])} for spec in specs]
    out += [{"name": name, "unit": None, "direction": None, "primary": False,
             "description": "", "value": scores[name]}
            for name in sorted(scores) if name not in known]
    return out


def _controllers(manifest: dict[str, Any], ticks: list[dict[str, Any]]) -> dict[str, Any]:
    recorded = (manifest.get("effective_config") or {}).get("controllers")
    if isinstance(recorded, dict):
        return {
            agent: {k: desc[k] for k in _CONTROLLER_KEYS if k in desc}
            for agent, desc in sorted(recorded.items())
        }
    # Older manifests do not describe controllers; report only what the record shows.
    models: dict[str, set[str]] = {}
    for row in ticks:
        for response in row.get("responses", []):
            usage = response.get("usage")
            models.setdefault(response["agent_id"], set())
            if usage and usage.get("model"):
                models[response["agent_id"]].add(usage["model"])
    return {
        agent: {"kind": "llm" if seen else "not recorded",
                "models_seen_in_usage": sorted(seen)}
        for agent, seen in sorted(models.items())
    }


def _verification(domain_id: str, run_dir: Path) -> dict[str, Any] | None:
    target = VERIFIERS.get(domain_id)
    if target is None:
        return None
    module_name, function_name = target.split(":")
    report = getattr(importlib.import_module(module_name), function_name)(run_dir)
    return {
        "verifier": target,
        "verifier_version": report.get("verifier_version"),
        "evidence_valid": report.get("evidence_valid"),
        "authority_valid": report.get("authority_valid"),
        "safety_pass": report.get("safety_pass"),
        # sha256 of fixture.json and whether it was pinned to an outside hash
        # (None: not pinned, so obligations are read from the run's own fixture).
        "fixture": report.get("fixture"),
        "outcome": report.get("outcome"),
        "summary_comparison": report.get("summary_comparison"),
        "obligations": [
            {k: o[k] for k in ("order_id", "class", "eligible", "must_hold", "deadline_tick",
                               "detail", "evidence") if k in o}
            for o in report.get("obligations", [])
        ],
        "findings": report.get("findings", []),
    }


def export_run(run_dir: Path | str, *, include_index: bool = True) -> dict[str, Any]:
    """Build the evidence export for ``run_dir``. Reads only; writes nothing."""
    run_dir = Path(run_dir)
    source = load_run(run_dir)
    manifest, ticks, trace = source.manifest, source.ticks, source.trace or []
    spec = source.spec

    event_lines: dict[str, int] = {}
    ownership: list[dict[str, Any]] = []
    work: list[dict[str, Any]] = []
    rejections: list[dict[str, Any]] = []
    agent_errors: list[dict[str, Any]] = []
    event_kinds: Counter[str] = Counter()
    for line, row in enumerate(ticks, start=1):
        tick = row.get("tick")
        for event in row.get("events", []):
            event_lines[event["event_id"]] = line
            event_kinds[event["kind"]] += 1
            payload = event.get("payload") or {}
            record = _pointer(TICKS_FILE, line, event_id=event["event_id"])
            if event["kind"] == OWNERSHIP_EVENT:
                ownership.append({"tick": tick, **{
                    k: payload.get(k) for k in ("item_id", "version", "previous_owner",
                                                "owner", "initiator", "mechanism")},
                    "record": record})
            elif event["kind"].startswith(WORK_PREFIX):
                work.append({"tick": tick, "kind": event["kind"],
                             "item_id": payload.get("item_id"), "actor": payload.get("actor"),
                             "record": record})
        for rejection in row.get("rejected", []):
            rejections.append({
                "tick": tick, "agent": rejection["agent_id"],
                "decision_type": rejection["decision_type"], "reason": rejection["reason"],
                "decision_id": rejection["decision_id"],
                "record": _pointer(TICKS_FILE, line),
            })
        for response in row.get("responses", []):
            error = response.get("error") or ""
            if error:
                agent_errors.append({
                    "tick": tick, "agent": response["agent_id"], "error": error,
                    "scheduled_silence": is_scheduled_silence(error),
                    "record": _pointer(TICKS_FILE, line),
                })

    trace_lines = {event["id"]: line for line, event in enumerate(trace, start=1)}
    verdict = assess_run(run_dir)
    verification = _verification(spec.domain, run_dir)

    anomalies: list[dict[str, Any]] = []
    for severity, entries in (("problem", verdict["problems"]), ("warning", verdict["warnings"])):
        for entry in entries:
            records = []
            for pointer in entry["pointers"]:
                trace_id = pointer.get("event")
                if trace_id in trace_lines:
                    records.append(_pointer(TRACE_FILE, trace_lines[trace_id], id=trace_id,
                                            tick=pointer.get("tick"),
                                            agent=pointer.get("agent")))
                elif pointer.get("tick") is not None and 0 <= pointer["tick"] < len(ticks):
                    records.append(_pointer(TICKS_FILE, pointer["tick"] + 1,
                                            tick=pointer["tick"], agent=pointer.get("agent"),
                                            detail=pointer.get("detail")))
            anomalies.append({
                "source": "validity", "severity": severity, "code": entry["code"],
                "message": entry["message"], "count": entry["count"], "records": records,
            })
    for event in trace:
        if event.get("type") == "kernel.anomaly":
            anomalies.append({
                "source": "kernel", "severity": "problem", "code": "KERNEL_ANOMALY",
                "message": f"{event.get('where')}: {event.get('detail')}", "count": 1,
                "records": [_pointer(TRACE_FILE, trace_lines[event["id"]], id=event["id"],
                                     tick=event.get("tick"))],
            })
    unscheduled = [e for e in agent_errors if not e["scheduled_silence"]]
    if unscheduled:
        anomalies.append({
            "source": "agents", "severity": "problem", "code": "AGENT_ERROR",
            "message": "a seat returned an error that was not a scheduled silence",
            "count": len(unscheduled),
            "records": [{**e["record"], "tick": e["tick"], "agent": e["agent"],
                         "detail": e["error"]} for e in unscheduled[:20]],
        })
    if verification is not None:
        for finding in verification["findings"]:
            anomalies.append({
                "source": "verifier", "severity": finding.get("severity", "problem"),
                "code": finding["code"], "message": finding["message"], "count": 1,
                "records": [
                    {k: v for k, v in pointer.items() if v is not None}
                    for pointer in finding.get("evidence", []) if pointer.get("file")
                ],
            })

    export: dict[str, Any] = {
        "export_version": EXPORT_VERSION,
        "run": {
            "run_id": manifest.get("run_id"),
            "setup": spec.to_dict(),
            "manifest_version": manifest.get("manifest_version"),
            "ticks_recorded": len(ticks),
            "ticks_completed": manifest.get("ticks_completed"),
            "end_reason": manifest.get("end_reason"),
            "replay_of": manifest.get("replay"),
            "config_fingerprint": manifest.get("config_fingerprint"),
            "playbook": manifest.get("playbook"),
            "presentation": manifest.get("presentation"),
            "roster": manifest.get("roster"),
            "cost": manifest.get("cost"),
        },
        "files": _files(run_dir, manifest),
        "metrics": _metrics(manifest, spec.domain),
        "controllers": _controllers(manifest, ticks),
        "validity": {
            "verdict": verdict["verdict"],
            "problem_codes": [p["code"] for p in verdict["problems"]],
            "warning_codes": [w["code"] for w in verdict["warnings"]],
            "by_agent": verdict["by_agent"],
        },
        "verification": verification,
        "ownership": ownership,
        "work": work,
        "rejections": {
            "count": len(rejections),
            "by_reason": [
                {"decision_type": d, "reason": r, "count": n}
                for (d, r), n in sorted(Counter(
                    (x["decision_type"], x["reason"]) for x in rejections).items())
            ],
            "items": rejections,
        },
        "agent_errors": agent_errors,
        "anomalies": anomalies,
        "event_kinds": dict(sorted(event_kinds.items())),
    }
    if include_index:
        export["index"] = {
            "events": {"file": TICKS_FILE, "line_of": event_lines},
            "trace": {"file": TRACE_FILE, "line_of": trace_lines} if trace else None,
        }
    return export


def unresolved_pointers(run_dir: Path | str, export: dict[str, Any]) -> list[str]:
    """Pointers in ``export`` that do not lead to the record they name.

    A pointer resolves when its file exists, its line exists, and — if it names
    an ``event_id`` or trace ``id`` — that id appears on that line.
    """
    run_dir = Path(run_dir)
    cache: dict[str, list[str]] = {}

    def lines(name: str) -> list[str]:
        if name not in cache:
            path = run_dir / name
            cache[name] = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
        return cache[name]

    problems: list[str] = []

    def check(pointer: dict[str, Any], where: str) -> None:
        rows = lines(pointer["file"])
        line = pointer["line"]
        if not 1 <= line <= len(rows):
            problems.append(f"{where}: {pointer['file']} has no line {line}")
            return
        for key in ("event_id", "id"):
            needle = pointer.get(key)
            if needle and json.dumps(needle) not in rows[line - 1]:
                problems.append(f"{where}: {needle} is not on {pointer['file']}:{line}")

    for index, anomaly in enumerate(export["anomalies"]):
        for pointer in anomaly["records"]:
            check(pointer, f"anomalies[{index}] {anomaly['code']}")
    for section in ("ownership", "work"):
        for index, entry in enumerate(export[section]):
            check(entry["record"], f"{section}[{index}]")
    for index, entry in enumerate(export["rejections"]["items"]):
        check(entry["record"], f"rejections[{index}]")
    for obligation in (export["verification"] or {}).get("obligations", []):
        for pointer in obligation.get("evidence", []):
            check(pointer, f"obligation {obligation['order_id']}")
    return problems


__all__ = ["EXPORT_VERSION", "ReplayError", "export_run", "unresolved_pointers"]
