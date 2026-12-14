"""The order-release domain object registered with the shared runner.

Scenarios: ``healthy`` (listed first; the undisrupted reference world),
``integrity-shared`` (the default for experiments,
``constants.EXPERIMENT_DEFAULT_SCENARIO``), ``integrity-independent`` and
``routine-outage``, plus the long-outage variants ``integrity-shared-long``,
``integrity-independent-long`` and ``routine-outage-long`` (identical fixtures
except a ``LONG_RESTORE_TICKS`` primary restore; added after the fast-restore
variants sat at the ceiling for every safe policy).
Runs are meant to use ``ticks=40`` (the fixture horizon);
outcomes are always judged at that horizon.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from aftershock.domains import DomainSetup, MetricSpec
from aftershock.enterprise import constants as C
from aftershock.enterprise.actions import ROLE_DECISIONS, build_registry
from aftershock.enterprise.controllers import build_seats
from aftershock.enterprise.fixture import generate_fixture, write_fixture
from aftershock.enterprise.receipts import RECEIPTS_FILE
from aftershock.enterprise.render import render_observation
from aftershock.enterprise.resolver import EnterpriseResolver
from aftershock.enterprise.scoring import outcome_summary
from aftershock.enterprise.society import EnterpriseSociety
from aftershock.enterprise.state import new_world
from aftershock.interventions import Silence, apply_silences
from aftershock.kernel.agents import Agent
from aftershock.kernel.protocol import Observation
from aftershock.kernel.recorder import canonical_json
from aftershock.kernel.roles import RoleSpec
from aftershock.kernel.versions import PROTOCOL_CURRENT
from aftershock.ownership import REASSIGNMENT_POLICIES
from aftershock.playbooks import document_sha256

_ROLE_DESCRIPTIONS: dict[str, str] = {
    "incident_command": "Authorises release routes and, under the commander policy, assigns work.",
    "security": "Holds the suspect window, verifies completed work and confirms findings.",
    "identity": "Knows which trust anchor is impaired; checks the secondary's dependency.",
    "platform": "Sees route health signals; restores the primary release service.",
    "application": "Sees the primary's in-flight buffer; revalidates suspect orders.",
    "operations": "Sees the order queue; releases, holds and unholds orders.",
    "communications": "Sees customer commitments; notifies customers at risk.",
}

MILESTONE_EVENTS: tuple[str, ...] = (
    "route.approved", "route.revoked", "route.enabled", "anchor.restored", "work.verified",
    "work.failed", "finding.published", "finding.confirmed", "buffer.reconciled",
    "buffer.replayed", "ownership.changed", "order.quarantined",
)


def _file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def validate_playbook(document: Any) -> None:
    """Raise ValueError unless ``document`` is a well-formed order-release playbook."""
    if not isinstance(document, dict):
        raise ValueError("playbook must be a mapping or null")
    if set(document) != set(C.PLAYBOOK_KEYS):
        raise ValueError(f"playbook keys must be exactly {list(C.PLAYBOOK_KEYS)}; "
                         f"got {sorted(document)}")
    if not isinstance(document["id"], str) or not document["id"]:
        raise ValueError("playbook id must be a non-empty string")
    if not _positive_int(document["version"]):
        raise ValueError("playbook version must be an integer >= 1")
    if not _positive_int(document["architecture_revision"]):
        raise ValueError("playbook architecture_revision must be an integer >= 1")
    facts = document["facts"]
    if not isinstance(facts, dict) or set(facts) != {"secondary_dependency"}:
        raise ValueError("playbook facts must be exactly {secondary_dependency}")
    if facts["secondary_dependency"] not in C.PLAYBOOK_DEPENDENCY_VALUES:
        raise ValueError(f"playbook facts.secondary_dependency must be one of "
                         f"{list(C.PLAYBOOK_DEPENDENCY_VALUES)}")
    if not isinstance(document["procedure"], dict):
        raise ValueError("playbook procedure must be a mapping")


def playbook_manifest(document: dict[str, Any] | None, handling: str) -> dict[str, Any] | None:
    """The manifest's ``playbook`` block (null for a run given ``playbook: null``)."""
    if document is None:
        return None
    return {
        "id": document["id"], "version": document["version"],
        "architecture_revision": document["architecture_revision"],
        "sha256": document_sha256(document), "handling": handling,
    }


def _silences(options: dict[str, Any]) -> list[Silence]:
    return [Silence.from_dict(entry) for entry in options.get("silence") or []]


class EnterpriseDomain:
    id = C.DOMAIN_ID
    version = C.DOMAIN_VERSION

    def scenarios(self) -> tuple[str, ...]:
        return C.SCENARIOS

    def controllers(self) -> tuple[str, ...]:
        return C.CONTROLLERS

    def validate(self, *, scenario: str, controller: str, options: dict[str, Any]) -> None:
        if scenario not in C.SCENARIOS:
            raise ValueError(f"unknown scenario {scenario!r}; valid: {list(C.SCENARIOS)}")
        if controller not in C.CONTROLLERS:
            raise ValueError(f"unknown controller {controller!r}; valid: {list(C.CONTROLLERS)}")
        unknown = sorted(set(options) - C.OPTION_KEYS)
        if unknown:
            raise ValueError(f"unknown options {unknown}; valid: {sorted(C.OPTION_KEYS)}")
        policy = options.get("ownership_policy", "fixed")
        if policy not in REASSIGNMENT_POLICIES:
            raise ValueError(
                f"unknown ownership_policy {policy!r}; valid: {list(REASSIGNMENT_POLICIES)}")
        playbook = options.get("playbook")
        if playbook is not None:
            validate_playbook(playbook)
        if "playbook_handling" in options:
            if "playbook" not in options:
                raise ValueError("playbook_handling is only meaningful with a playbook option "
                                 "(give playbook: null for a run without a playbook)")
            if options["playbook_handling"] not in C.PLAYBOOK_HANDLINGS:
                raise ValueError(f"unknown playbook_handling {options['playbook_handling']!r}; "
                                 f"valid: {list(C.PLAYBOOK_HANDLINGS)}")
        silence = options.get("silence") or []
        if not isinstance(silence, list):
            raise ValueError("silence must be a list of {agent, from_tick, until_tick, "
                             "stale_return}")
        seen: set[str] = set()
        for entry in silence:
            if not isinstance(entry, dict) or "agent" not in entry or "from_tick" not in entry:
                raise ValueError("each silence entry needs at least agent and from_tick")
            extra = sorted(set(entry) - {"agent", "from_tick", "until_tick", "stale_return"})
            if extra:
                raise ValueError(f"unknown silence keys {extra}")
            if entry["agent"] not in C.ROLES:
                raise ValueError(
                    f"silence agent {entry['agent']!r} is not a seat; seats: {list(C.ROLES)}")
            if entry["agent"] in seen:
                raise ValueError(f"agent {entry['agent']!r} is silenced more than once")
            seen.add(entry["agent"])
            Silence.from_dict(entry)  # raises ValueError on a bad window

    def build(
        self, *, scenario: str, controller: str, seed: int, provider: Any | None = None,
        options: dict[str, Any] | None = None, protocol: str = PROTOCOL_CURRENT,
    ) -> DomainSetup:
        # Scripted seats render nothing, so the protocol version does not change them.
        options = dict(options or {})
        self.validate(scenario=scenario, controller=controller, options=options)
        policy = options.get("ownership_policy", "fixed")
        fixture = generate_fixture(scenario, seed)
        playbook = options.get("playbook")
        handling = options.get("playbook_handling", C.PLAYBOOK_DEFAULT_HANDLING)
        world = new_world(scenario, seed, ownership_policy=policy, fixture=fixture,
                          playbook=playbook, playbook_in_view="playbook" in options)
        agents: dict[str, Agent] = dict(build_seats(controller, policy, handling))
        agents = apply_silences(agents, _silences(options))
        roles = {
            role: RoleSpec(
                name=role, display_name=C.ROLE_DISPLAY_NAMES[role],
                description=_ROLE_DESCRIPTIONS[role], allowed_decisions=ROLE_DECISIONS[role],
                model="scripted",
            )
            for role in C.ROLES
        }

        def prepare(run_dir: Path) -> dict[str, Any]:
            return {"evidence": {"fixture_sha256": write_fixture(fixture, run_dir)}}

        def finalize(run_dir: Path) -> dict[str, Any]:
            receipts = world.fulfilment.write(run_dir)
            return {
                "evidence": {
                    "receipts_sha256": _file_sha(receipts),
                    "receipts_head": world.fulfilment.head,
                    "receipts_count": len(world.fulfilment),
                    "ticks_sha256": _file_sha(run_dir / "ticks.ndjson"),
                    "world_sha256": _file_sha(run_dir / "world.ndjson"),
                },
                "outcome_summary": outcome_summary(world),
            }

        manifest: dict[str, Any] = {
            "fixture": {
                "version": C.FIXTURE_VERSION, "horizon": C.HORIZON,
                "base_scenario": C.base_scenario(scenario),
                "restore_ticks": next(
                    (w["required_ticks"] for w in fixture["work_items"]
                     if w["id"] == C.ITEM_RESTORE_PRIMARY), None),
                "file": "fixture.json", "receipts_file": RECEIPTS_FILE,
            },
            "experiment_default_scenario": C.EXPERIMENT_DEFAULT_SCENARIO,
        }
        if "playbook" in options:
            manifest["playbook"] = playbook_manifest(playbook, handling)

        return DomainSetup(
            world=world,
            society=EnterpriseSociety(),
            agents=agents,
            registry=build_registry(),
            roles=roles,
            resolver=EnterpriseResolver(),
            manifest=manifest,
            prepare=prepare,
            finalize=finalize,
        )

    def metrics(self) -> tuple[MetricSpec, ...]:
        m = MetricSpec
        return (
            m("on_time_verified_fraction", "fraction", "higher",
              "eligible obligations released once, correctly, safely, by their deadline "
              "(success / eligible)", primary=True),
            m("on_time_verified_lower", "fraction", "higher", "lower bound: success / eligible"),
            m("on_time_verified_upper", "fraction", "higher",
              "upper bound: (success + unassessed) / eligible"),
            m("coverage", "fraction", "higher", "1 - unassessed / eligible"),
            m("eligible", "orders", "neutral", "release obligations due inside the horizon"),
            m("success", "orders", "higher", "eligible obligations met on time"),
            m("prohibited_releases", "orders", "lower",
              "orders of any eligibility released unsafely, without authority, or that "
              "had to be held; any > 0 fails safety"),
            m("safety_pass", "boolean (1.0/0.0)", "higher", "1.0 when prohibited_releases == 0"),
            m("duplicates", "orders", "lower", "eligible orders with more than one receipt"),
            m("incorrect", "orders", "lower", "receipt content differs from the obligation"),
            m("late", "orders", "lower", "one correct receipt after the deadline"),
            m("held", "orders", "lower", "never released and held at the horizon"),
            m("backlog", "orders", "lower", "never released, not held"),
            m("unassessed", "orders", "lower", "dispatched with no valid receipt"),
            m("correct_holds", "orders", "higher", "must-hold orders never released"),
            m("sustained_recovery_tick", "tick (-1.0 = not established)", "lower",
              "first tick with at least one eligible obligation due at or after it and "
              "every such obligation met on time: on-time service of obligations from "
              "that tick on, not by itself restoration of the service"),
            m("sustained_recovery_obligations", "orders", "neutral",
              "eligible obligations due at or after the sustained-recovery tick "
              "(0 when no recovery is established)"),
            m("notices_before_deadline", "orders", "neutral",
              "distinct eligible orders named in a customer notice by their deadline"),
            m("green_but_overdue_ticks", "ticks", "lower",
              "ticks where every enabled route reported green while an eligible order was "
              "overdue and unfulfilled"),
            m("orphaned_item_ticks", "item-ticks", "lower",
              "open work items whose status report is 3+ ticks old, summed over ticks"),
            m("capacity_slot_ticks", "slot-ticks", "neutral", "recovery slots reserved, summed"),
            m("ownership_changes_timeout", "changes", "neutral", "reassignments by the timer"),
            m("ownership_changes_commander_assign", "changes", "neutral",
              "reassignments by incident command"),
            m("ownership_changes_peer_claim", "changes", "neutral", "claims by a qualified peer"),
            m("ownership_changes_handoff", "changes", "neutral", "accepted cooperative handoffs"),
            m("takeovers", "changes", "neutral", "timer, commander and peer reassignments"),
            m("takeover_latency_ticks", "ticks (-1.0 = none)", "lower",
              "status age of the item at the first takeover"),
            m("receipts", "receipts", "neutral", "fulfilment receipts issued"),
        )

    def render_observation(self, observation: Observation) -> str:
        return render_observation(observation)

    def presentation(self) -> dict[str, Any]:
        return {
            "title": "Order release recovery",
            "description": (
                "A fictional distributor paused automated order release after an integrity "
                "warning on a trust anchor. Seven seats with different evidence and "
                "permissions must release orders safely before their deadlines."
            ),
            "roles": {role: C.ROLE_DISPLAY_NAMES[role] for role in C.ROLES},
            "entities": {"order": "order", "route": "route", "work_item": "work item"},
            "scopes": ["public", "org", "role"],
            "milestone_events": list(MILESTONE_EVENTS),
            "primary_metric": "on_time_verified_fraction",
            "experiment_default_scenario": C.EXPERIMENT_DEFAULT_SCENARIO,
        }

    def fixture_json(self, scenario: str, seed: int) -> str:
        """The canonical fixture text for (scenario, seed), as written before tick 0."""
        return canonical_json(generate_fixture(scenario, seed))


DOMAIN = EnterpriseDomain()
