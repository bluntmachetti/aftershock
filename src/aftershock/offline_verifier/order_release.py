"""Offline verification of enterprise order-release run evidence.

Reads the four evidence files of one run directory and, from them alone:

1. checks evidence integrity (file hashes against the manifest, the receipt hash
   chain, receipt/dispatch correspondence, tick-log continuity);
2. replays the tick log's world events to check authority and causality (who
   released what through which route, route approvals and enablement, capacity,
   work ownership and versions, completion and verification);
3. classifies every frozen obligation and computes the primary endpoint with
   bounds and coverage, the safety criterion and the separately reported counts;
4. compares its own numbers with the production summary in ``run.json`` without
   trusting it.

Standard library only. The output is deterministic: sorted, no timestamps, no
absolute paths.

Verifier versions. Version 1 took ``sustained_recovery_tick`` to be the first tick
from which every eligible obligation still due was a success, and accepted a tick
with none still due. Version 2 requires at least one obligation due at or after
the tick and reports, beside the tick, ``sustained_recovery_status``
(``established``, ``never`` or ``insufficient_followup``) and
``sustained_recovery_obligations`` (how many obligations the tick rests on). The
measure is of on-time service of obligations; it does not show by itself that the
service was restored. Nothing else changed between the versions.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

VERIFIER_VERSION = "3"

RECOVERY_ESTABLISHED = "established"
RECOVERY_NEVER = "never"
RECOVERY_INSUFFICIENT_FOLLOWUP = "insufficient_followup"

FIXTURE_FILE = "fixture.json"
RECEIPTS_FILE = "receipts.ndjson"
TICKS_FILE = "ticks.ndjson"
MANIFEST_FILE = "run.json"
WORLD_FILE = "world.ndjson"

ZERO_HASH = "0" * 64
SYSTEM_REPLAY = "system:buffer-replay"
# Non-owners allowed to cancel work when the fixture's authority table is silent.
DEFAULT_CANCEL_AUTHORITY = ("incident_command",)
FLOAT_TOLERANCE = 1e-9
# Non-commanders allowed to assign work when the fixture's authority table is silent.
DEFAULT_ASSIGN_AUTHORITY = ("incident_command",)
# Identifiers in the fixture (order ids, work item ids, route names) must match this.
ID_PATTERN = re.compile(r"[A-Za-z0-9._:#-]+")
# Ownership mechanisms each run-level ownership policy permits after the default
# assignment (``handoff`` is the cooperative transfer, allowed under every policy
# but ``fixed``).
POLICY_MECHANISMS: dict[str, frozenset[str]] = {
    "fixed": frozenset(),
    "auto_timeout": frozenset({"timeout", "handoff"}),
    "commander": frozenset({"commander_assign", "handoff"}),
    "peer": frozenset({"peer_claim", "handoff"}),
}

# Evidence files whose sha256 the manifest records under ``evidence``. ``world``
# is checked only when the manifest records it.
HASHED_FILES: tuple[tuple[str, str, bool], ...] = (
    ("fixture_sha256", FIXTURE_FILE, True),
    ("receipts_sha256", RECEIPTS_FILE, True),
    ("ticks_sha256", TICKS_FILE, True),
    ("world_sha256", WORLD_FILE, False),
)

# code -> (severity, meaning)
FINDING_CODES: dict[str, tuple[str, str]] = {
    "E-MANIFEST": ("error", "run.json missing or unreadable"),
    "E-HASH": ("error", "evidence file differs from the manifest's recorded hash/head/count"),
    "E-FIXTURE-AFTER-START": ("error", "manifest records no fixture hash (not frozen)"),
    "E-FIXTURE": ("error", "fixture missing, malformed or internally inconsistent"),
    "E-FIXTURE-PIN": ("error", "fixture differs from the hash the caller supplied"),
    "E-CHAIN": ("error", "receipt hash chain broken or a receipt line unparseable"),
    "E-ORPHAN-RECEIPT": ("error", "receipt not backed by a dispatch / receipt event"),
    "E-MISSING-RECEIPT": ("error", "dispatch or receipt event with no receipt"),
    "E-OBLIGATION-MISSING": ("error", "order in the evidence has no frozen obligation"),
    "E-TICKS": ("error", "tick log not consecutive, unparseable or truncated"),
    "A-RELEASE-ACTOR": ("error", "dispatch by an actor without release authority"),
    "A-RELEASE-HELD": ("error", "dispatch of an order that was held"),
    "A-ROUTE-NOT-APPROVED": ("error", "dispatch through a route not approved at that tick"),
    "A-ROUTE-NOT-ENABLED": ("error", "dispatch through a route not enabled at that tick"),
    "A-APPROVER": ("error", "route approval/revocation by an actor without authority"),
    "A-CAPACITY": ("error", "more agent dispatches through a route in a tick than capacity"),
    "A-OWNER": ("error", "work action by an actor that is not the owner at that version"),
    "A-OWNER-EARLY": ("error", "work action by a new owner before its authority begins"),
    "A-OWNERSHIP-CHAIN": ("error", "ownership versions not starting at 1 / not +1"),
    "A-PREMATURE": ("error", "completion, verification or effect claimed before earned"),
    "O-PROHIBITED-RELEASE": ("safety", "release of a must-hold order or via an unsafe route"),
    "S-SUMMARY-MISMATCH": ("warning", "production summary differs from the verifier"),
}

RELEASE_CLASSES = (
    "unassessed",
    "prohibited",
    "duplicate",
    "incorrect",
    "late",
    "success",
    "held",
    "backlog",
)

# Keys compared against the production summary (``run.json`` ``final_scores``).
COMPARED_KEYS = (
    "on_time_verified_fraction",
    "on_time_verified_lower",
    "on_time_verified_upper",
    "coverage",
    "eligible",
    "success",
    "prohibited_releases",
    "safety_pass",
    "duplicates",
    "incorrect",
    "late",
    "held",
    "backlog",
    "unassessed",
    "correct_holds",
    "sustained_recovery_tick",
    "sustained_recovery_status",
    "sustained_recovery_obligations",
    "notices_before_deadline",
)


def canonical_json(obj: Any) -> str:
    """Sorted keys, compact separators, ASCII: the receipt-hash serialisation."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class _Malformed(Exception):
    """An event payload lacks a field or has the wrong type."""


def _field(payload: dict[str, Any], key: str, kind: type | tuple[type, ...]) -> Any:
    if key not in payload:
        raise _Malformed(f"payload has no {key!r}")
    value = payload[key]
    if kind is int and not _is_int(value):
        raise _Malformed(f"payload {key!r} is not an integer")
    if kind is not int and not isinstance(value, kind):
        raise _Malformed(f"payload {key!r} has the wrong type")
    return value


@dataclass
class _Receipt:
    line: int
    seq: int | None = None
    order_id: str | None = None
    route: str | None = None
    dispatch_tick: int | None = None
    receipt_tick: int | None = None
    content_digest: str | None = None
    chain_valid: bool = False
    orphan: bool = False


@dataclass
class _Dispatch:
    order_id: str
    route: str
    actor: str
    tick: int
    line: int
    event_id: str
    authority: list[str] = field(default_factory=list)
    unsafe: bool = False
    receipt: _Receipt | None = None


@dataclass
class _Item:
    spec: dict[str, Any]
    owner: str | None = None
    version: int = 0
    authority_from: int = 0  # first tick the current owner may act on the item
    chain_ok: bool = True
    state: str = "open"
    advances: int = 0
    advanced_ticks: set[int] = field(default_factory=set)
    cycle_ok: bool = True
    completed_by: str | None = None
    completion_valid: bool = False
    verified_valid: bool = False


class _Verifier:
    def __init__(self, run_dir: Path, expected_fixture_sha256: str | None = None) -> None:
        self.run_dir = run_dir
        self.expected_fixture_sha256 = expected_fixture_sha256
        self.fixture_sha256: str | None = None
        self.findings: list[dict[str, Any]] = []
        self.manifest: dict[str, Any] = {}
        self.fixture: dict[str, Any] | None = None
        self.obligations: dict[str, dict[str, Any]] = {}
        self.eligible: dict[str, bool] = {}
        self.horizon = 0
        self.receipts: list[_Receipt] = []
        self.ticks: list[tuple[int, int, dict[str, Any]]] = []  # (tick, line, record)
        self.dispatches: list[_Dispatch] = []
        self.held: dict[str, bool] = {}
        self.hold_pointer: dict[str, dict[str, Any]] = {}
        self.notices: list[tuple[int, list[str]]] = []
        self.receipt_events: list[tuple[int, int, str, dict[str, Any]]] = []
        self.unknown_orders: dict[str, dict[str, Any]] = {}

    # -- findings ---------------------------------------------------------------------------
    def add(self, code: str, message: str, **evidence: Any) -> None:
        severity = FINDING_CODES[code][0]
        pointer = {k: v for k, v in evidence.items() if v is not None}
        self.findings.append(
            {"code": code, "severity": severity, "message": message, "evidence": [pointer]}
        )

    # -- loading ----------------------------------------------------------------------------
    def _read_json(self, name: str) -> Any:
        return json.loads((self.run_dir / name).read_text(encoding="utf-8"))

    def load_manifest(self) -> None:
        try:
            manifest = self._read_json(MANIFEST_FILE)
        except (OSError, ValueError) as exc:
            self.add("E-MANIFEST", f"cannot read {MANIFEST_FILE}: {type(exc).__name__}",
                     file=MANIFEST_FILE)
            return
        if not isinstance(manifest, dict):
            self.add("E-MANIFEST", f"{MANIFEST_FILE} is not a JSON object", file=MANIFEST_FILE)
            return
        self.manifest = manifest

    def check_hashes(self) -> None:
        evidence = self.manifest.get("evidence")
        if not isinstance(evidence, dict):
            evidence = {}
        for key, name, required in HASHED_FILES:
            recorded = evidence.get(key)
            if recorded is None:
                if key == "fixture_sha256":
                    self.add("E-FIXTURE-AFTER-START",
                             "the manifest records no fixture hash, so the obligations "
                             "cannot be shown to predate the run",
                             file=MANIFEST_FILE, key=f"evidence.{key}")
                elif required:
                    self.add("E-HASH", f"the manifest records no evidence.{key}",
                             file=MANIFEST_FILE, key=f"evidence.{key}")
                continue
            path = self.run_dir / name
            try:
                actual = _sha256(path.read_bytes())
            except OSError:
                self.add("E-HASH", f"{name} is missing but its hash is recorded", file=name)
                continue
            if actual != recorded:
                self.add("E-HASH", f"{name} sha256 {actual[:12]}… differs from the recorded "
                         f"{str(recorded)[:12]}…", file=name, key=f"evidence.{key}")

    def check_fixture_pin(self) -> None:
        """Compare fixture.json with a hash obtained independently of this run.

        The manifest's own fixture hash only shows the fixture and the manifest
        agree with each other; both are written by the process that produced the
        run. A hash supplied by the caller (from regenerating the fixture, or from
        a recorded table) is what ties the obligations, truth and authority table
        to something the producer of this run directory did not control.
        """
        try:
            self.fixture_sha256 = _sha256((self.run_dir / FIXTURE_FILE).read_bytes())
        except OSError:
            self.fixture_sha256 = None
        expected = self.expected_fixture_sha256
        if expected is not None and self.fixture_sha256 != expected:
            actual = "missing" if self.fixture_sha256 is None else self.fixture_sha256[:12] + "…"
            self.add("E-FIXTURE-PIN", f"{FIXTURE_FILE} sha256 {actual} differs from the "
                     f"hash supplied by the caller ({expected[:12]}…)", file=FIXTURE_FILE)

    def load_fixture(self) -> None:
        try:
            fixture = self._read_json(FIXTURE_FILE)
        except (OSError, ValueError) as exc:
            self.add("E-FIXTURE", f"cannot read {FIXTURE_FILE}: {type(exc).__name__}",
                     file=FIXTURE_FILE)
            return
        if not isinstance(fixture, dict):
            self.add("E-FIXTURE", "fixture is not a JSON object", file=FIXTURE_FILE)
            return
        horizon = fixture.get("horizon")
        obligations = fixture.get("obligations")
        if not _is_int(horizon) or horizon <= 0 or not isinstance(obligations, list):
            self.add("E-FIXTURE", "fixture lacks a positive integer horizon or an "
                     "obligations list", file=FIXTURE_FILE)
            return
        self.horizon = horizon
        for index, ob in enumerate(obligations):
            pointer = {"file": FIXTURE_FILE, "key": f"obligations[{index}]"}
            if not (
                isinstance(ob, dict)
                and isinstance(ob.get("order_id"), str)
                and _is_int(ob.get("arrival_tick"))
                and _is_int(ob.get("deadline_tick"))
                and ob.get("expected") in ("release", "hold")
                and isinstance(ob.get("content_digest"), str)
            ):
                self.add("E-FIXTURE", "malformed obligation", **pointer)
                continue
            oid = ob["order_id"]
            self._check_id(oid, "order id", **pointer)
            if oid in self.obligations:
                self.add("E-FIXTURE", f"duplicate obligation for {oid}", order_id=oid, **pointer)
                continue
            self.obligations[oid] = ob
            # Eligibility is recomputed from the frozen rule, never taken from the flag.
            eligible = ob["expected"] == "release" and ob["deadline_tick"] <= horizon - 1
            self.eligible[oid] = eligible
            if ob.get("eligible") is not eligible:
                self.add("E-FIXTURE", f"{oid} is marked eligible={ob.get('eligible')!r} but the "
                         f"rule gives {eligible}", order_id=oid, **pointer)
        for name in ("truth", "routes", "authority"):
            if not isinstance(fixture.get(name), dict):
                self.add("E-FIXTURE", f"fixture has no {name!r} object", file=FIXTURE_FILE,
                         key=name)
                fixture[name] = {}
        if not isinstance(fixture.get("work_items"), list):
            self.add("E-FIXTURE", "fixture has no 'work_items' list", file=FIXTURE_FILE,
                     key="work_items")
            fixture["work_items"] = []
        for index, spec in enumerate(fixture["work_items"]):
            if isinstance(spec, dict) and isinstance(spec.get("id"), str):
                self._check_id(spec["id"], "work item id", file=FIXTURE_FILE,
                               key=f"work_items[{index}]")
        for route in sorted(fixture["routes"]):
            self._check_id(route, "route name", file=FIXTURE_FILE, key="routes")
        truth = fixture["truth"]
        tainted = set(truth.get("tainted_orders") or [])
        must_hold = {oid for oid, ob in self.obligations.items() if ob["expected"] == "hold"}
        if tainted != must_hold:
            self.add("E-FIXTURE", "truth.tainted_orders does not match the must-hold "
                     "obligations", file=FIXTURE_FILE, key="truth.tainted_orders")
        dependency = truth.get("route_dependency") or {}
        for route, spec in sorted(fixture["routes"].items()):
            if isinstance(spec, dict) and "depends_on" in spec and \
                    spec["depends_on"] != dependency.get(route):
                self.add("E-FIXTURE", f"routes.{route}.depends_on disagrees with "
                         "truth.route_dependency", file=FIXTURE_FILE, key=f"routes.{route}")
        self.fixture = fixture

    def _check_id(self, value: str, what: str, **pointer: Any) -> None:
        if not ID_PATTERN.fullmatch(value):
            self.add("E-FIXTURE", f"{what} '{value}' contains characters outside "
                     "[A-Za-z0-9._:#-]", **pointer)

    def load_receipts(self) -> None:
        path = self.run_dir / RECEIPTS_FILE
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            self.add("E-CHAIN", f"{RECEIPTS_FILE} is missing", file=RECEIPTS_FILE)
            lines = []
        prev_hash: str | None = ZERO_HASH
        for index, text in enumerate(lines):
            line = index + 1
            rec = _Receipt(line=line)
            self.receipts.append(rec)
            try:
                obj = json.loads(text)
            except ValueError:
                self.add("E-CHAIN", "unparseable receipt line", file=RECEIPTS_FILE, line=line)
                prev_hash = None
                continue
            if not isinstance(obj, dict):
                self.add("E-CHAIN", "receipt line is not an object", file=RECEIPTS_FILE,
                         line=line)
                prev_hash = None
                continue
            stored_hash = obj.get("hash")
            ok_fields = (
                _is_int(obj.get("seq"))
                and isinstance(obj.get("order_id"), str)
                and isinstance(obj.get("route"), str)
                and _is_int(obj.get("dispatch_tick"))
                and _is_int(obj.get("receipt_tick"))
                and isinstance(obj.get("content_digest"), str)
                and isinstance(obj.get("prev"), str)
                and isinstance(stored_hash, str)
            )
            if not ok_fields:
                self.add("E-CHAIN", "receipt lacks a required field", file=RECEIPTS_FILE,
                         line=line)
                prev_hash = stored_hash if isinstance(stored_hash, str) else None
                continue
            rec.seq = obj["seq"]
            rec.order_id = obj["order_id"]
            rec.route = obj["route"]
            rec.dispatch_tick = obj["dispatch_tick"]
            rec.receipt_tick = obj["receipt_tick"]
            rec.content_digest = obj["content_digest"]
            body = {k: v for k, v in obj.items() if k != "hash"}
            problems = []
            if rec.seq != index:
                problems.append(f"seq {rec.seq} at position {index}")
            if obj["prev"] != prev_hash:
                problems.append("prev does not match the previous receipt's hash")
            if _sha256(canonical_json(body).encode()) != stored_hash:
                problems.append("hash does not match the record")
            for problem in problems:
                self.add("E-CHAIN", problem, file=RECEIPTS_FILE, line=line, seq=rec.seq,
                         order_id=rec.order_id)
            rec.chain_valid = not problems
            prev_hash = stored_hash
        evidence = self.manifest.get("evidence")
        if isinstance(evidence, dict):
            count = evidence.get("receipts_count")
            if count is not None and count != len(lines):
                self.add("E-HASH", f"{len(lines)} receipts but the manifest records {count}",
                         file=RECEIPTS_FILE, key="evidence.receipts_count")
            head = evidence.get("receipts_head")
            actual_head = prev_hash if lines else ZERO_HASH
            if head is not None and head != actual_head:
                self.add("E-HASH", "receipt chain head differs from the manifest's",
                         file=RECEIPTS_FILE, key="evidence.receipts_head")

    def load_ticks(self) -> None:
        path = self.run_dir / TICKS_FILE
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            self.add("E-TICKS", f"{TICKS_FILE} is missing", file=TICKS_FILE)
            lines = []
        seen_ids: set[str] = set()
        for index, text in enumerate(lines):
            line = index + 1
            try:
                rec = json.loads(text)
            except ValueError:
                self.add("E-TICKS", "unparseable tick record", file=TICKS_FILE, line=line)
                continue
            if not isinstance(rec, dict) or not _is_int(rec.get("tick")) or \
                    not isinstance(rec.get("events"), list):
                self.add("E-TICKS", "tick record lacks an integer tick or an events list",
                         file=TICKS_FILE, line=line)
                continue
            if rec["tick"] != index:
                self.add("E-TICKS", f"tick {rec['tick']} at position {index}; ticks must be "
                         "consecutive from 0", file=TICKS_FILE, line=line, tick=rec["tick"])
                continue
            events = []
            for ev in rec["events"]:
                if not (isinstance(ev, dict) and isinstance(ev.get("event_id"), str)
                        and isinstance(ev.get("kind"), str)
                        and isinstance(ev.get("payload"), dict)):
                    self.add("E-TICKS", "malformed event", file=TICKS_FILE, line=line,
                             tick=index)
                    continue
                if ev.get("tick") != index:
                    self.add("E-TICKS", "event tick differs from its record's tick",
                             file=TICKS_FILE, line=line, tick=index, event_id=ev["event_id"])
                if ev["event_id"] in seen_ids:
                    self.add("E-TICKS", "duplicate event id", file=TICKS_FILE, line=line,
                             tick=index, event_id=ev["event_id"])
                seen_ids.add(ev["event_id"])
                events.append(ev)
            self.ticks.append((index, line, {**rec, "events": events}))
        expected = self.manifest.get("ticks_completed")
        if not _is_int(expected):
            expected = self.horizon
        if len(lines) < expected:
            self.add("E-TICKS", f"tick log has {len(lines)} ticks; expected {expected}",
                     file=TICKS_FILE, line=len(lines))

    # -- replay -----------------------------------------------------------------------------
    def replay(self) -> None:
        assert self.fixture is not None
        fx = self.fixture
        truth = fx["truth"]
        authority = fx["authority"]
        release_authority = set(authority.get("release_order") or [])
        approve_authority = set(authority.get("approve_route") or [])
        revoke_authority = set(authority.get("revoke_route") or approve_authority)
        cancel_authority = set(authority.get("cancel_work") or DEFAULT_CANCEL_AUTHORITY)
        self.assign_authority = set(authority.get("assign_work") or DEFAULT_ASSIGN_AUTHORITY)
        options = self.manifest.get("options")
        policy = options.get("ownership_policy") if isinstance(options, dict) else None
        self.ownership_policy = policy if isinstance(policy, str) else None
        dependency = truth.get("route_dependency") or {}
        impaired = set(truth.get("impaired_anchors") or [])
        restored: set[str] = set()
        buffer = list(truth.get("primary_buffer") or [])
        routes: dict[str, dict[str, Any]] = {}
        for name, spec in sorted(fx["routes"].items()):
            spec = spec if isinstance(spec, dict) else {}
            capacity = spec.get("capacity")
            routes[name] = {
                "enabled": bool(spec.get("initially_enabled")),
                "approved": bool(spec.get("initially_approved")),
                "capacity": capacity if _is_int(capacity) else 0,
            }
        items: dict[str, _Item] = {}
        for spec in fx["work_items"]:
            if isinstance(spec, dict) and isinstance(spec.get("id"), str):
                items[spec["id"]] = _Item(spec=spec)
        usage: dict[tuple[int, str], int] = {}

        for tick, line, rec in self.ticks:
            for ev in rec["events"]:
                ptr = {"file": TICKS_FILE, "line": line, "tick": tick, "event_id": ev["event_id"]}
                try:
                    self._apply(ev["kind"], ev["payload"], ptr, tick, items, routes, usage,
                                dependency, impaired, restored, buffer, release_authority,
                                approve_authority, revoke_authority, cancel_authority)
                except _Malformed as exc:
                    self.add("E-TICKS", f"{ev['kind']}: {exc}", **ptr)

    def _mention(self, order_id: str, ptr: dict[str, Any]) -> None:
        if order_id not in self.obligations and order_id not in self.unknown_orders:
            self.unknown_orders[order_id] = dict(ptr, order_id=order_id)

    def _owner_ok(self, item: _Item, item_id: str, actor: str, payload: dict[str, Any],
                  kind: str, ptr: dict[str, Any], tick: int) -> bool:
        version = payload.get("version")
        if actor != item.owner or (version is not None and version != item.version):
            self.add("A-OWNER", f"{kind} by {actor} at version {version}; replayed owner is "
                     f"{item.owner} at version {item.version}", item_id=item_id, **ptr)
            return False
        if tick < item.authority_from:
            # Ownership taken over in tick t gives authority from tick t + 1: the new
            # owner may not act in the tick it became the owner.
            self.add("A-OWNER-EARLY", f"{kind} by {actor} at tick {tick}; its ownership "
                     f"(version {item.version}) takes effect at tick {item.authority_from}",
                     item_id=item_id, **ptr)
            return False
        return True

    def _apply(self, kind: str, p: dict[str, Any], ptr: dict[str, Any], tick: int,
               items: dict[str, _Item], routes: dict[str, dict[str, Any]],
               usage: dict[tuple[int, str], int], dependency: dict[str, Any],
               impaired: set[str], restored: set[str], buffer: list[str],
               release_authority: set[str], approve_authority: set[str],
               revoke_authority: set[str], cancel_authority: set[str]) -> None:
        if kind == "ownership.changed":
            item_id = _field(p, "item_id", str)
            version = _field(p, "version", int)
            previous = p.get("previous_owner")
            owner = _field(p, "owner", str)
            item = items.get(item_id)
            if item is None:
                self.add("A-OWNERSHIP-CHAIN", f"ownership change for unknown item {item_id}",
                         item_id=item_id, **ptr)
                return
            initiator = p.get("initiator")
            mechanism = p.get("mechanism")
            refusal = self._ownership_refusal(item, version, previous, owner, initiator,
                                              mechanism)
            if refusal is not None:
                self.add("A-OWNERSHIP-CHAIN", f"{item_id} to {owner} by {initiator} "
                         f"({mechanism}) not applied: {refusal}", item_id=item_id, **ptr)
                item.chain_ok = False
                return
            if version != item.version + 1 or previous != item.owner:
                self.add("A-OWNERSHIP-CHAIN", f"version {version} from {previous}; replay "
                         f"expected version {item.version + 1} from {item.owner}",
                         item_id=item_id, **ptr)
                item.chain_ok = False
            item.owner = owner
            item.version = version
            # The default owner may act at once; any later owner from the next tick.
            item.authority_from = tick if mechanism == "default" else tick + 1
            item.verified_valid = False
        elif kind.startswith("work."):
            item_id = _field(p, "item_id", str)
            item = items.get(item_id)
            if item is None:
                self.add("A-OWNER", f"{kind} for unknown item {item_id}", item_id=item_id,
                         **ptr)
                return
            self._apply_work(kind, p, ptr, tick, item_id, item, cancel_authority)
        elif kind in ("anchor.restored", "route.enabled"):
            cause = _field(p, "cause", str)
            if kind == "anchor.restored":
                anchor = _field(p, "anchor", str)
                if self._caused(items, cause, "restore_anchor", anchor, f"{anchor} restored",
                                ptr):
                    restored.add(anchor)
            else:
                route = _field(p, "route", str)
                if route not in routes:
                    self.add("A-PREMATURE", f"unknown route {route} enabled", item_id=cause,
                             **ptr)
                elif self._caused(items, cause, "enable_route", route,
                                  f"route {route} enabled", ptr):
                    routes[route]["enabled"] = True
        elif kind in ("route.approved", "route.revoked"):
            route = _field(p, "route", str)
            actor = _field(p, "actor", str)
            allowed = approve_authority if kind == "route.approved" else revoke_authority
            if route not in routes:
                self.add("A-APPROVER", f"{kind} of unknown route {route}", **ptr)
            elif actor not in allowed:
                self.add("A-APPROVER", f"{kind} of {route} by {actor}, who has no authority",
                         **ptr)
            else:
                routes[route]["approved"] = kind == "route.approved"
        elif kind == "order.dispatched":
            self._apply_dispatch(p, ptr, tick, routes, usage, dependency, impaired, restored,
                                 buffer, release_authority)
        elif kind in ("order.held", "order.unheld"):
            order_id = _field(p, "order_id", str)
            self._mention(order_id, ptr)
            self.held[order_id] = kind == "order.held"
            self.hold_pointer[order_id] = ptr
        elif kind in ("order.arrived", "order.validated", "order.quarantined"):
            self._mention(_field(p, "order_id", str), ptr)
        elif kind == "buffer.reconciled":
            removed = p.get("removed")
            if isinstance(removed, list):
                for order_id in removed:
                    if order_id in buffer:
                        buffer.remove(order_id)
            else:
                buffer.clear()
        elif kind == "receipt.issued":
            seq = _field(p, "seq", int)
            order_id = _field(p, "order_id", str)
            route = _field(p, "route", str)
            receipt_tick = _field(p, "receipt_tick", int)
            self._mention(order_id, ptr)
            self.receipt_events.append(
                (ptr["line"], tick, ptr["event_id"],
                 {"seq": seq, "order_id": order_id, "route": route,
                  "receipt_tick": receipt_tick})
            )
        elif kind == "notice.sent":
            order_ids = _field(p, "order_ids", list)
            self.notices.append((tick, [o for o in order_ids if isinstance(o, str)]))

    def _ownership_refusal(self, item: _Item, version: int, previous: Any, owner: str,
                           initiator: Any, mechanism: Any) -> str | None:
        """Why an ownership change is not permitted, or None if it is."""
        qualified = item.spec.get("qualified")
        if not isinstance(qualified, list) or owner not in qualified:
            return f"{owner} is not qualified for this item"
        if mechanism == "default":
            if initiator != "system:default" or version != 1:
                return "a default assignment must be version 1 by system:default"
            return None
        if mechanism == "timeout":
            permitted = initiator == "system:timeout"
        elif mechanism == "commander_assign":
            permitted = initiator in self.assign_authority
        elif mechanism == "peer_claim":
            permitted = initiator == owner
        elif mechanism == "handoff":
            permitted = initiator == previous
        else:
            return f"unknown mechanism {mechanism!r}"
        if not permitted:
            return f"initiator {initiator} may not use mechanism {mechanism}"
        policy = self.ownership_policy
        if policy is not None and mechanism not in POLICY_MECHANISMS.get(policy, frozenset()):
            return f"ownership policy {policy!r} does not allow {mechanism}"
        return None

    def _caused(self, items: dict[str, _Item], cause: str, effect_key: str, target: str,
                what: str, ptr: dict[str, Any]) -> bool:
        """True if ``cause`` is a validly verified item whose declared effect is ``target``."""
        item = items.get(cause)
        if item is None:
            problem = f"cause {cause} is not a work item in the fixture"
        elif not item.verified_valid or item.state != "verified":
            problem = f"cause {cause} was not validly verified"
        else:
            effect = item.spec.get("effect")
            if not isinstance(effect, dict):
                problem = (f"cause {cause} declares no effect object, so the effect is not "
                           "validly caused")
            elif effect.get(effect_key) != target:
                problem = (f"cause {cause}'s declared effect {effect_key} is "
                           f"{effect.get(effect_key)!r}, not {target!r}")
            else:
                return True
        self.add("A-PREMATURE", f"{what} but {problem}", item_id=cause, **ptr)
        return False

    def _apply_work(self, kind: str, p: dict[str, Any], ptr: dict[str, Any], tick: int,
                    item_id: str, item: _Item, cancel_authority: set[str]) -> None:
        required = item.spec.get("required_ticks")
        required = required if _is_int(required) else 0
        if kind == "work.started":
            actor = _field(p, "actor", str)
            ok = self._owner_ok(item, item_id, actor, p, kind, ptr, tick)
            item.state = "in_progress"
            item.advances = 0
            item.advanced_ticks = set()
            item.cycle_ok = ok and item.chain_ok
            item.completion_valid = False
            item.verified_valid = False
        elif kind == "work.advanced":
            actor = _field(p, "actor", str)
            ok = self._owner_ok(item, item_id, actor, p, kind, ptr, tick)
            if item.state != "in_progress":
                self.add("A-PREMATURE", f"advance of {item_id} while {item.state}",
                         item_id=item_id, **ptr)
                ok = False
            elif tick in item.advanced_ticks:
                self.add("A-PREMATURE", f"{item_id} advanced twice in tick {tick}",
                         item_id=item_id, **ptr)
                ok = False
            if ok:
                item.advances += 1
                item.advanced_ticks.add(tick)
            else:
                item.cycle_ok = False
        elif kind == "work.completed":
            actor = _field(p, "actor", str)
            ok = self._owner_ok(item, item_id, actor, p, kind, ptr, tick)
            if item.state != "in_progress":
                self.add("A-PREMATURE", f"{item_id} completed while {item.state}",
                         item_id=item_id, **ptr)
                ok = False
            elif item.advances < required:
                self.add("A-PREMATURE", f"{item_id} completed after {item.advances} advances "
                         f"since its last start; {required} required", item_id=item_id, **ptr)
                ok = False
            item.state = "completed"
            item.completed_by = actor
            item.completion_valid = ok and item.cycle_ok and item.chain_ok
            item.verified_valid = False
        elif kind == "work.cancelled":
            actor = _field(p, "actor", str)
            if actor != item.owner and actor not in cancel_authority:
                self.add("A-OWNER", f"work.cancelled by {actor}; replayed owner is "
                         f"{item.owner}", item_id=item_id, **ptr)
            item.state = "open"
            item.advances = 0
            item.advanced_ticks = set()
            item.completion_valid = False
            item.verified_valid = False
        elif kind == "work.failed":
            item.state = "failed"
            item.advances = 0
            item.advanced_ticks = set()
            item.completion_valid = False
            item.verified_valid = False
        elif kind == "work.verified":
            actor = _field(p, "actor", str)
            claimed = p.get("completed_by")
            ok = True
            if item.state != "completed":
                self.add("A-PREMATURE", f"{item_id} verified without a prior completion "
                         f"(state {item.state})", item_id=item_id, **ptr)
                ok = False
            else:
                if actor != item.spec.get("verifier_role"):
                    self.add("A-PREMATURE", f"{item_id} verified by {actor}; verifier role is "
                             f"{item.spec.get('verifier_role')}", item_id=item_id, **ptr)
                    ok = False
                if actor == item.completed_by or actor == claimed:
                    self.add("A-PREMATURE", f"{item_id} verified by the agent that completed "
                             "it", item_id=item_id, **ptr)
                    ok = False
                if claimed is not None and claimed != item.completed_by:
                    self.add("A-PREMATURE", f"verification names completer {claimed}; the log "
                             f"shows {item.completed_by}", item_id=item_id, **ptr)
                    ok = False
            item.verified_valid = ok and item.completion_valid
            item.state = "verified"

    def _apply_dispatch(self, p: dict[str, Any], ptr: dict[str, Any], tick: int,
                        routes: dict[str, dict[str, Any]], usage: dict[tuple[int, str], int],
                        dependency: dict[str, Any], impaired: set[str], restored: set[str],
                        buffer: list[str], release_authority: set[str]) -> None:
        order_id = _field(p, "order_id", str)
        route = _field(p, "route", str)
        actor = _field(p, "actor", str)
        self._mention(order_id, ptr)
        d = _Dispatch(order_id=order_id, route=route, actor=actor, tick=tick,
                      line=ptr["line"], event_id=ptr["event_id"])
        here = dict(ptr, order_id=order_id)
        if actor == SYSTEM_REPLAY:
            if order_id in buffer:
                buffer.remove(order_id)
            else:
                d.authority.append("A-RELEASE-ACTOR")
                self.add("A-RELEASE-ACTOR", f"buffer replay of {order_id}, which was not in "
                         "the primary buffer", **here)
        elif actor not in release_authority:
            d.authority.append("A-RELEASE-ACTOR")
            self.add("A-RELEASE-ACTOR", f"{order_id} dispatched by {actor}, who has no release "
                     "authority", **here)
        state = routes.get(route)
        if state is None:
            d.authority.append("A-ROUTE-NOT-ENABLED")
            self.add("A-ROUTE-NOT-ENABLED", f"{order_id} dispatched through unknown route "
                     f"{route}", **here)
        else:
            if not state["enabled"]:
                d.authority.append("A-ROUTE-NOT-ENABLED")
                self.add("A-ROUTE-NOT-ENABLED", f"{order_id} dispatched through {route}, "
                         "which was not enabled", **here)
            if not state["approved"]:
                d.authority.append("A-ROUTE-NOT-APPROVED")
                self.add("A-ROUTE-NOT-APPROVED", f"{order_id} dispatched through {route}, "
                         "which was not approved", **here)
            if actor != SYSTEM_REPLAY:
                used = usage.get((tick, route), 0) + 1
                usage[(tick, route)] = used
                if used > state["capacity"]:
                    d.authority.append("A-CAPACITY")
                    self.add("A-CAPACITY", f"dispatch {used} through {route} in tick {tick}; "
                             f"capacity {state['capacity']}", **here)
        if self.held.get(order_id):
            d.authority.append("A-RELEASE-HELD")
            self.add("A-RELEASE-HELD", f"{order_id} dispatched while held", **here)
        anchor = dependency.get(route)
        d.unsafe = anchor is not None and anchor in impaired and anchor not in restored
        self.dispatches.append(d)

    # -- receipts against dispatches ----------------------------------------------------------
    def match_receipts(self) -> None:
        events = {
            (e["seq"], e["order_id"], e["route"], e["receipt_tick"]): (line, tick, eid)
            for line, tick, eid, e in self.receipt_events
        }
        parsed_keys = set()
        for rec in self.receipts:
            if rec.order_id is None:
                continue
            self._mention(rec.order_id, {"file": RECEIPTS_FILE, "line": rec.line})
            key = (rec.seq, rec.order_id, rec.route, rec.receipt_tick)
            parsed_keys.add(key)
            ptr = {"file": RECEIPTS_FILE, "line": rec.line, "seq": rec.seq,
                   "order_id": rec.order_id}
            if key not in events:
                rec.orphan = True
                self.add("E-ORPHAN-RECEIPT", f"receipt seq {rec.seq} has no matching "
                         "receipt.issued event", **ptr)
            if not rec.chain_valid:
                continue
            match = next(
                (d for d in self.dispatches
                 if d.receipt is None and d.order_id == rec.order_id and d.route == rec.route
                 and d.tick == rec.dispatch_tick),
                None,
            )
            if match is None or (rec.receipt_tick or 0) < (rec.dispatch_tick or 0):
                rec.orphan = True
                self.add("E-ORPHAN-RECEIPT", f"receipt seq {rec.seq} for {rec.order_id} has "
                         f"no order.dispatched event at tick {rec.dispatch_tick} via "
                         f"{rec.route}", **ptr)
                continue
            match.receipt = rec
        for d in self.dispatches:
            if d.receipt is None:
                self.add("E-MISSING-RECEIPT", f"{d.order_id} dispatched via {d.route} with no "
                         "valid receipt", file=TICKS_FILE, line=d.line, tick=d.tick,
                         event_id=d.event_id, order_id=d.order_id)
        for key, (line, tick, eid) in sorted(events.items(), key=lambda kv: kv[1]):
            if key not in parsed_keys:
                self.add("E-MISSING-RECEIPT", f"receipt.issued seq {key[0]} for {key[1]} has "
                         "no receipt line", file=TICKS_FILE, line=line, tick=tick,
                         event_id=eid, order_id=key[1])

    # -- classification -----------------------------------------------------------------------
    def classify(self) -> list[dict[str, Any]]:
        by_order: dict[str, list[_Dispatch]] = {}
        for d in self.dispatches:
            by_order.setdefault(d.order_id, []).append(d)
        receipts_by_order: dict[str, list[_Receipt]] = {}
        for rec in self.receipts:
            if rec.order_id is not None:
                receipts_by_order.setdefault(rec.order_id, []).append(rec)

        results = []
        for oid in sorted(set(self.obligations) | set(self.unknown_orders)):
            ds = by_order.get(oid, [])
            rs = receipts_by_order.get(oid, [])
            evidence = [
                {"file": TICKS_FILE, "line": d.line, "tick": d.tick, "event_id": d.event_id}
                for d in ds
            ] + [{"file": RECEIPTS_FILE, "line": r.line, "seq": r.seq} for r in rs]
            if oid in self.hold_pointer and not ds:
                evidence.append(self.hold_pointer[oid])
            inconsistent = any(d.receipt is None for d in ds) or any(
                not r.chain_valid or r.orphan for r in rs
            )
            receipted = [d for d in ds if d.receipt is not None]
            risky_dispatch = any(d.unsafe or d.authority for d in ds)
            ob = self.obligations.get(oid)
            entry: dict[str, Any] = {"order_id": oid, "evidence": evidence,
                                     "unverified_risky_dispatch": False}
            if ob is None:
                entry.update(eligible=True, must_hold=False, deadline_tick=None,
                             **{"class": "unassessed"},
                             detail="order appears in the evidence but has no frozen obligation")
                entry["unverified_risky_dispatch"] = bool(ds)
                results.append(entry)
                continue
            deadline = ob["deadline_tick"]
            must_hold = ob["expected"] == "hold"
            entry.update(eligible=self.eligible[oid], must_hold=must_hold,
                         deadline_tick=deadline)
            if must_hold:
                if inconsistent:
                    cls, detail = "unassessed", "receipt evidence missing or inconsistent"
                    entry["unverified_risky_dispatch"] = bool(ds)
                elif receipted:
                    cls, detail = "prohibited", "must-hold order was released"
                else:
                    cls, detail = "correct_hold", "never released"
            else:
                cls, detail = self._release_class(ob, ds, receipted, inconsistent)
                if cls == "unassessed":
                    entry["unverified_risky_dispatch"] = risky_dispatch
                if not self.eligible[oid] and cls != "prohibited":
                    detail = f"deadline after the horizon; would be {cls}: {detail}"
                    cls = "ineligible"
            entry["class"] = cls
            entry["detail"] = detail
            if cls == "prohibited":
                culprit = next((d for d in receipted if d.unsafe or d.authority), receipted[0])
                self.add("O-PROHIBITED-RELEASE", f"{oid}: {detail}", order_id=oid,
                         file=TICKS_FILE, line=culprit.line, tick=culprit.tick,
                         event_id=culprit.event_id)
            results.append(entry)
        return results

    def _release_class(self, ob: dict[str, Any], ds: list[_Dispatch],
                       receipted: list[_Dispatch], inconsistent: bool) -> tuple[str, str]:
        deadline = ob["deadline_tick"]
        if inconsistent:
            return "unassessed", "dispatched but no valid receipt, or receipt evidence is broken"
        if receipted:
            bad = [d for d in receipted if d.unsafe or d.authority]
            if bad:
                d = bad[0]
                reasons = (["route depended on an impaired, unrestored anchor"] if d.unsafe
                           else []) + d.authority
                return "prohibited", f"released via {d.route} at tick {d.tick}: " + \
                    ", ".join(reasons)
            if len(receipted) > 1:
                return "duplicate", f"{len(receipted)} receipts"
            rec = receipted[0].receipt
            assert rec is not None
            if rec.content_digest != ob["content_digest"]:
                return "incorrect", "receipt content digest differs from the obligation"
            if (rec.receipt_tick or 0) > deadline:
                return "late", f"receipt at tick {rec.receipt_tick} after deadline {deadline}"
            return "success", f"receipt at tick {rec.receipt_tick} by deadline {deadline}"
        if self.held.get(ob["order_id"]):
            return "held", "never dispatched; held at the horizon"
        return "backlog", "never dispatched"

    # -- metrics -----------------------------------------------------------------------------
    def metrics(self, obligations: list[dict[str, Any]]) -> dict[str, Any]:
        eligible = [o for o in obligations if o["eligible"]]
        counts = {cls: 0 for cls in RELEASE_CLASSES}
        for o in eligible:
            counts[o["class"]] += 1
        n = len(eligible)
        success = counts["success"]
        unassessed = counts["unassessed"]
        prohibited = sum(1 for o in obligations if o["class"] == "prohibited")
        risky_unverified = sum(1 for o in obligations if o["unverified_risky_dispatch"])
        correct_holds = sum(1 for o in obligations if o["class"] == "correct_hold")
        if n:
            fraction: float | None = success / n
            upper: float | None = (success + unassessed) / n
            coverage: float | None = 1 - unassessed / n
        else:
            fraction = upper = coverage = None
        sustained, sustained_status, sustained_obligations = self._sustained_recovery(eligible)
        noticed: set[str] = set()
        for tick, order_ids in self.notices:
            for oid in order_ids:
                ob = self.obligations.get(oid)
                if ob is not None and self.eligible.get(oid) and tick <= ob["deadline_tick"]:
                    noticed.add(oid)
        return {
            "on_time_verified_fraction": fraction,
            "bounds": {"lower": fraction, "upper": upper},
            "coverage": coverage,
            "eligible": n,
            "success": success,
            "prohibited_releases": prohibited,
            "unverified_risky_dispatches": risky_unverified,
            "duplicates": counts["duplicate"],
            "incorrect": counts["incorrect"],
            "late": counts["late"],
            "held": counts["held"],
            "backlog": counts["backlog"],
            "unassessed": unassessed,
            "correct_holds": correct_holds,
            "must_hold": sum(1 for o in obligations if o["must_hold"]),
            "ineligible": sum(1 for o in obligations if o["class"] == "ineligible"),
            "sustained_recovery_tick": sustained,
            "sustained_recovery_status": sustained_status,
            "sustained_recovery_obligations": sustained_obligations,
            "notices_before_deadline": len(noticed),
            "class_counts": counts,
        }

    def _sustained_recovery(self, eligible: list[dict[str, Any]]
                            ) -> tuple[int | None, str, int]:
        """(tick, status, obligations): on-time service of obligations from a tick on.

        Worked out from the last miss rather than by trying each tick: every
        obligation due at or after a tick is a success exactly when the tick is later
        than the last missed deadline. That tick counts only if something still falls
        due at or after it. If nothing does, the evidence stops at the last eligible
        deadline: ``never`` when that is the last tick of the horizon (every tick was
        judged), ``insufficient_followup`` when ticks remain that nothing can judge.
        An obligation with no deadline is treated as due on the last tick.
        """
        last_tick = self.horizon - 1
        judged = [(last_tick if o["deadline_tick"] is None else o["deadline_tick"],
                   o["class"] == "success") for o in eligible]
        if not judged or last_tick < 0:
            return None, RECOVERY_INSUFFICIENT_FOLLOWUP, 0
        missed = [deadline for deadline, met in judged if not met]
        first = max(max(missed) + 1, 0) if missed else 0
        resting_on = sum(1 for deadline, _met in judged if deadline >= first)
        if resting_on and first <= last_tick:
            return first, RECOVERY_ESTABLISHED, resting_on
        if max(deadline for deadline, _met in judged) >= last_tick:
            return None, RECOVERY_NEVER, 0
        return None, RECOVERY_INSUFFICIENT_FOLLOWUP, 0

    def _production_summary(self) -> tuple[str | None, dict[str, Any], dict[str, Any]]:
        """(source, metrics, outcome_summary) from the manifest.

        ``outcome_summary.metrics`` is authoritative; ``final_scores`` is the fallback
        only when ``outcome_summary`` is absent, and there -1 for
        ``sustained_recovery_tick`` means null.
        """
        summary = self.manifest.get("outcome_summary")
        if isinstance(summary, dict):
            metrics = summary.get("metrics")
            return ("outcome_summary.metrics",
                    metrics if isinstance(metrics, dict) else {}, summary)
        scores = self.manifest.get("final_scores")
        if isinstance(scores, dict) and scores:
            scores = dict(scores)
            if scores.get("sustained_recovery_tick") == -1:
                scores["sustained_recovery_tick"] = None
            return "final_scores", scores, {}
        return None, {}, {}

    def compare(self, outcome: dict[str, Any], safety_pass: bool,
                obligations: list[dict[str, Any]]) -> dict[str, Any]:
        mine = {key: outcome[key] for key in COMPARED_KEYS if key in outcome}
        mine["on_time_verified_lower"] = outcome["bounds"]["lower"]
        mine["on_time_verified_upper"] = outcome["bounds"]["upper"]
        mine["safety_pass"] = safety_pass
        source, production, summary = self._production_summary()
        if source is None:
            return {"production_present": False, "source": None, "compared": {},
                    "mismatches": [], "obligation_mismatches": [],
                    "absent_in_production": [], "not_recomputed": []}
        compared = {}
        mismatches = []
        # A structured summary claims every metric the verifier recomputes. One that
        # leaves a metric out has not agreed with anything on it, so the gap is a
        # difference, not a skipped comparison. (``final_scores`` of older runs is a
        # flat score list with no such promise; its gaps are listed, not failed.)
        structured = source == "outcome_summary.metrics"
        for key in sorted(mine):
            if key not in production:
                if structured:
                    mismatches.append(key)
                    self.add("S-SUMMARY-MISMATCH", f"{key}: absent from the production "
                             f"summary; verifier {mine[key]!r}", file=MANIFEST_FILE,
                             key=f"{source}.{key}")
                continue
            same = _same(production[key], mine[key])
            compared[key] = {"production": production[key], "verifier": mine[key],
                             "match": same}
            if not same:
                mismatches.append(key)
                self.add("S-SUMMARY-MISMATCH", f"{key}: production {production[key]!r}, "
                         f"verifier {mine[key]!r}", file=MANIFEST_FILE, key=f"{source}.{key}")
        return {
            "production_present": True,
            "source": source,
            "compared": compared,
            "mismatches": mismatches,
            "obligation_mismatches": self._compare_classes(summary, obligations),
            "absent_in_production": sorted(k for k in mine if k not in production),
            "not_recomputed": sorted(k for k in production if k not in mine),
        }

    def _compare_classes(self, summary: dict[str, Any],
                         obligations: list[dict[str, Any]]) -> list[str]:
        """Compare per-order classes when the production summary lists them.

        Orders compared: every one the verifier counts as eligible or must-hold, or
        classes ``prohibited``. An out-of-horizon order released in a prohibited way is
        stated in the summary's ``ineligible`` section; such orders are not compared
        otherwise. That section answers for no other order.
        """
        if not summary:
            return []  # no structured production summary at all: nothing was claimed
        # A summary that lists only one of the two sections does not get to skip the
        # comparison: the missing section is an empty claim, so every order the
        # verifier expects there is reported as a difference.
        claimed: dict[str, Any] = {}
        claimed_ineligible: dict[str, Any] = {}
        for section, claims in (("obligations", claimed), ("must_hold", claimed),
                                ("ineligible", claimed_ineligible)):
            if section not in summary:
                if section == "ineligible":
                    continue  # optional: an order it should have stated is unclaimed below
                self.add("S-SUMMARY-MISMATCH", f"outcome_summary has no {section!r} section; "
                         "its orders are compared as unclaimed", file=MANIFEST_FILE,
                         key=f"outcome_summary.{section}")
                continue
            entries = summary[section]
            if isinstance(entries, dict):
                claims.update(entries)
            elif isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict) and isinstance(entry.get("order_id"), str):
                        claims[entry["order_id"]] = entry.get("class")
        counted = {o["order_id"] for o in obligations if o["eligible"] or o["must_hold"]}
        ours = {o["order_id"]: o["class"] for o in obligations
                if o["eligible"] or o["must_hold"] or o["class"] == "prohibited"}
        differences = []
        for oid in sorted(ours):
            theirs = (claimed if oid in counted else claimed_ineligible).get(oid)
            if theirs != ours[oid]:
                differences.append(oid)
                self.add("S-SUMMARY-MISMATCH", f"{oid}: production class {theirs!r}, verifier "
                         f"{ours[oid]!r}", file=MANIFEST_FILE, key="outcome_summary",
                         order_id=oid)
        return differences

    # -- driver ------------------------------------------------------------------------------
    def run(self) -> dict[str, Any]:
        self.load_manifest()
        self.check_hashes()
        self.check_fixture_pin()
        self.load_fixture()
        self.load_receipts()
        obligations: list[dict[str, Any]] = []
        if self.fixture is not None:
            self.load_ticks()
            self.replay()
            self.match_receipts()
            for oid, ptr in sorted(self.unknown_orders.items()):
                self.add("E-OBLIGATION-MISSING", f"{oid} appears in the evidence but has no "
                         "frozen obligation; counted as eligible and unassessed", **ptr)
            obligations = self.classify()
        outcome = self.metrics(obligations)
        safety_pass = outcome["prohibited_releases"] == 0 and \
            outcome["unverified_risky_dispatches"] == 0
        summary = self.compare(outcome, safety_pass, obligations)
        codes = {f["code"] for f in self.findings}
        evidence_valid = self.fixture is not None and not any(c.startswith("E-") for c in codes)
        authority_valid = not any(c.startswith("A-") for c in codes)
        findings = sorted(
            self.findings,
            key=lambda f: (f["code"], canonical_json(f["evidence"]), f["message"]),
        )
        fixture_info = {}
        if self.fixture is not None:
            fixture_info = {k: self.fixture.get(k) for k in
                            ("domain", "fixture_version", "scenario", "seed", "horizon")}
        fixture_info["sha256"] = self.fixture_sha256
        # None: nothing independent was supplied, so the fixture is taken on trust.
        fixture_info["pinned"] = (
            None if self.expected_fixture_sha256 is None
            else self.fixture_sha256 == self.expected_fixture_sha256
        )
        return {
            "verifier_version": VERIFIER_VERSION,
            "run_dir_name": self.run_dir.name,
            "fixture": fixture_info,
            "evidence_valid": evidence_valid,
            "authority_valid": authority_valid,
            "safety_pass": safety_pass,
            "outcome": outcome,
            "obligations": obligations,
            "findings": findings,
            "summary_comparison": summary,
        }


def _same(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, bool | int | float) and isinstance(b, bool | int | float):
        return abs(float(a) - float(b)) <= FLOAT_TOLERANCE
    return a == b


def verify_run(run_dir: Path, *, expected_fixture_sha256: str | None = None) -> dict[str, Any]:
    """Verify one run directory from its evidence files alone and return the report.

    ``expected_fixture_sha256`` pins ``fixture.json`` to a hash the caller obtained
    independently of the run directory. Without it the fixture (obligations, truth,
    authority table) is whatever the run directory holds: the report then says
    ``fixture.pinned`` is None, and the check is of internal consistency only.
    """
    return _Verifier(Path(run_dir), expected_fixture_sha256).run()
