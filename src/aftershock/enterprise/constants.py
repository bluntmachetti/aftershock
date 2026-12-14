"""Fixture constants for the order-release domain (fixture version 1).

Everything here is synthetic. Changing any value changes outcomes: bump
``FIXTURE_VERSION`` (and the domain version) when you do. These values are not
tuned to make any controller win; they are the design's numbers.

Domain versions. Version 1 reported ``sustained_recovery_tick`` as the first tick
from which every eligible obligation still due was met, and counted a tick with
none still due as such a tick. Version 2 requires at least one obligation due at
or after the tick, and adds ``sustained_recovery_status`` and
``sustained_recovery_obligations`` (see ``scoring.py``). The fixture, the world
and every other metric are the same in both: a version 1 run and a version 2 run
of the same cell differ only in those score fields.
"""

from __future__ import annotations

FIXTURE_VERSION = 1
DOMAIN_ID = "enterprise"
DOMAIN_VERSION = "2"

# Every run executes exactly this many ticks; every scenario is judged at the same horizon.
HORIZON = 40

# Scenario ids. ``integrity-shared`` is the default for experiments (the first
# entry of ``SCENARIOS`` is ``healthy`` only because it is the reference world).
SCENARIO_HEALTHY = "healthy"
SCENARIO_SHARED = "integrity-shared"
SCENARIO_INDEPENDENT = "integrity-independent"
SCENARIO_OUTAGE = "routine-outage"
# Long-outage variants: identical to their base scenario for the same seed except that
# W-restore-primary takes LONG_RESTORE_TICKS. They were added after the fast-restore
# variants turned out to sit at the ceiling for every safe policy.
SCENARIO_SHARED_LONG = "integrity-shared-long"
SCENARIO_INDEPENDENT_LONG = "integrity-independent-long"
SCENARIO_OUTAGE_LONG = "routine-outage-long"
LONG_VARIANT_BASE: dict[str, str] = {
    SCENARIO_SHARED_LONG: SCENARIO_SHARED,
    SCENARIO_INDEPENDENT_LONG: SCENARIO_INDEPENDENT,
    SCENARIO_OUTAGE_LONG: SCENARIO_OUTAGE,
}
SCENARIOS: tuple[str, ...] = (
    SCENARIO_HEALTHY, SCENARIO_SHARED, SCENARIO_INDEPENDENT, SCENARIO_OUTAGE,
    SCENARIO_SHARED_LONG, SCENARIO_INDEPENDENT_LONG, SCENARIO_OUTAGE_LONG,
)
EXPERIMENT_DEFAULT_SCENARIO = SCENARIO_SHARED
INTEGRITY_SCENARIOS = frozenset({
    SCENARIO_SHARED, SCENARIO_INDEPENDENT, SCENARIO_SHARED_LONG, SCENARIO_INDEPENDENT_LONG,
})
OUTAGE_SCENARIOS = frozenset({SCENARIO_OUTAGE, SCENARIO_OUTAGE_LONG})
DISRUPTED_SCENARIOS = INTEGRITY_SCENARIOS | OUTAGE_SCENARIOS
SHARED_SCENARIOS = frozenset({SCENARIO_SHARED, SCENARIO_SHARED_LONG})


def base_scenario(scenario: str) -> str:
    """The fast-restore scenario a long-outage variant is derived from (else itself)."""
    return LONG_VARIANT_BASE.get(scenario, scenario)

# Workload: six backlog orders present at tick 0, then 1-3 arrivals per tick on ticks 0..27.
BACKLOG_ARRIVALS: tuple[int, ...] = (-3, -3, -2, -2, -1, -1)
ARRIVAL_LAST_TICK = 27
ARRIVALS_PER_TICK_CHOICES: tuple[int, ...] = (1, 2, 2, 3)
DEADLINE_MIN_OFFSET = 8
DEADLINE_MAX_OFFSET = 14

# Integrity scenarios: backlog orders that arrived in the suspect window may carry altered content.
SUSPECT_WINDOW: tuple[int, int] = (-2, -1)
TAINT_COUNT_CHOICES: tuple[int, ...] = (1, 2)

# Trust anchors (abstract labels; no real infrastructure).
ANCHOR_IMPAIRED = "anchor-a"
ANCHOR_INDEPENDENT = "anchor-b"

# Release routes.
ROUTE_PRIMARY = "primary"
ROUTE_SECONDARY = "secondary"
ROUTE_MANUAL = "manual"
ROUTES: tuple[str, ...] = (ROUTE_PRIMARY, ROUTE_SECONDARY, ROUTE_MANUAL)
ROUTE_CAPACITY: dict[str, int] = {ROUTE_PRIMARY: 4, ROUTE_SECONDARY: 4, ROUTE_MANUAL: 1}

# In disrupted scenarios the three oldest backlog orders were inside the primary when it stopped.
PRIMARY_BUFFER_SIZE = 3
BUFFER_REPLAY_ACTOR = "system:buffer-replay"

# Shared recovery capacity, in slots.
RECOVERY_SLOTS = 3

# An in-progress work item not advanced for this many ticks fails.
STALL_LIMIT = 5

# Ownership ledger settings (design section 2).
OWNERSHIP_TIMEOUT_TICKS = 3
OWNERSHIP_ASSIGNERS: tuple[str, ...] = ("incident_command",)
# A backup / commander treats an item as orphaned when its status is this old.
TAKEOVER_STATUS_AGE = 3

# Seven seats; agent id == role name.
ROLES: tuple[str, ...] = (
    "incident_command", "security", "identity", "platform",
    "application", "operations", "communications",
)

ROLE_DISPLAY_NAMES: dict[str, str] = {
    "incident_command": "Incident command",
    "security": "Security",
    "identity": "Identity",
    "platform": "Platform",
    "application": "Application",
    "operations": "Operations",
    "communications": "Communications",
}

# Restore duration in the long-outage variants. Rule: the smallest even number above the
# maximum deadline slack (DEADLINE_MAX_OFFSET = 14), so the primary cannot return before the
# earliest obligations fall due and the manual desk (1/tick) cannot absorb arrivals
# (about 2/tick) on its own. Fixed by that rule, not by results; do not adjust.
LONG_RESTORE_TICKS = 16

# Recovery work items: (id, kind, default owner, qualified, verifier, ticks, slots).
ITEM_VERIFY_SECONDARY = "W-verify-secondary"
ITEM_RESTORE_PRIMARY = "W-restore-primary"
ITEM_REVALIDATE = "W-revalidate-suspect"
WORK_ITEM_SPECS: tuple[tuple[str, str, str, tuple[str, ...], str, int, int], ...] = (
    (ITEM_VERIFY_SECONDARY, "dependency_check", "identity", ("identity", "platform"),
     "security", 2, 1),
    (ITEM_RESTORE_PRIMARY, "service_restore", "platform", ("platform", "application"),
     "security", 6, 2),
    (ITEM_REVALIDATE, "order_revalidation", "application", ("application", "operations"),
     "security", 2, 1),
)
# Work item priority (the order items are listed above). A seat starts an item only if
# enough free slots remain for every higher-priority item that has not started yet.

# Finding topics.
TOPIC_SUSPECT = "suspect_orders"
TOPIC_SECONDARY = "secondary_dependency"
TOPIC_VALIDATED = "validated_orders"
TOPIC_BUFFER = "buffer_reconciled"

# The finding each verifiable item stands behind (security confirms after verifying it).
TOPIC_ITEM: dict[str, str] = {
    TOPIC_SECONDARY: ITEM_VERIFY_SECONDARY,
    TOPIC_VALIDATED: ITEM_REVALIDATE,
}

# Controller sets.
CONTROLLERS: tuple[str, ...] = (
    "reference", "no_response", "fast_failover", "manual_only", "no_reconcile",
)

OPTION_KEYS = frozenset({"ownership_policy", "silence", "playbook", "playbook_handling"})

# Playbooks (stale-playbook study). Every view shows the organisation's current architecture
# revision when a run was given a ``playbook`` option: 2 for the scenarios whose secondary
# route shares the failed anchor, 1 otherwise. It says that the architecture changed, not what.
PLAYBOOK_KEYS: tuple[str, ...] = (
    "id", "version", "architecture_revision", "facts", "procedure",
)
PLAYBOOK_DEPENDENCY_VALUES: tuple[str, ...] = ("independent", "shared")
PLAYBOOK_HANDLINGS: tuple[str, ...] = ("trust", "check")
PLAYBOOK_DEFAULT_HANDLING = "check"


def architecture_revision(scenario: str) -> int:
    return 2 if scenario in SHARED_SCENARIOS else 1

ZERO_HASH = "0" * 64
