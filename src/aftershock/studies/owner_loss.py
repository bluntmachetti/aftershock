"""The owner-loss study (Town): runner, validity gates, eligibility and results.

Implements the frozen specification ``docs/studies/owner-loss-town.md``. Every
run is scripted, deterministic and offline. The order of work is enforced here:

1. the legacy reference runs (no ownership layer): scripted control and the
   ``infrastructure``-killed run for each seed;
2. the runs the validity gates inspect — the G1 layer-neutrality runs and the
   5 arms x 2 owner conditions — then gates G1-G5. If any gate fails,
   ``gates.json`` is written, the failure is printed and the study STOPS: no
   eligibility, no metric and no treatment comparison is computed;
3. the eligibility ledger, decided from arm A only (``eligibility.json``);
4. per-run results for the main runs;
5. the diagnostic controls (§8);
6. ``results.json`` and ``REPORT.md``.

G2-G5 are defined over the main runs themselves (§5), so those runs are executed
in step 2; "before any treatment comparison" therefore means that nothing beyond
the gate checks is computed from them until every gate has passed.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from aftershock.interventions import Silence, apply_silences
from aftershock.kernel.agents import Agent
from aftershock.kernel.engine import Engine
from aftershock.kernel.protocol import (
    AgentResponse,
    Decision,
    Observation,
    Proposal,
    ProposalKind,
    ProposalResponse,
)
from aftershock.kernel.recorder import (
    DestinationBusy,
    Recorder,
    Reservation,
    canonical_json,
    load_observations,
)
from aftershock.kernel.routing import CURRENT
from aftershock.kernel.versions import RUN_FORMAT_VERSION
from aftershock.ownership import (
    MECHANISM_ASSIGN,
    MECHANISM_CLAIM,
    MECHANISM_TIMEOUT,
)
from aftershock.studies import owner_loss_metrics as m
from aftershock.studies import reserve_output, stats
from aftershock.town.arms import ArmSetup, build_arm
from aftershock.town.counterfactual import Intervention
from aftershock.town.owned_work import owned_infra_actions
from aftershock.town.state import Mission, PendingArrival, TimelineEntry
from aftershock.town.work import INFRA_ITEM_KINDS, OwnershipOptions

STUDY_ID = "owner-loss-town"
SPEC_PATH = "docs/studies/owner-loss-town.md"
FIXTURES = {"tick5": "owner-loss", "midwork": "owner-loss-midwork"}

SEEDS: tuple[int, ...] = (11, 23, 37, 42, 57, 73)
TICKS = 60
INTERVENTION_TICK = 5
OWNER = "infrastructure"
BACKUPS: tuple[str, ...] = ("fire", "rescue")
TIMEOUT_TICKS = 3  # T, in every arm
MIN_ELIGIBLE = 4

PLAYBOOK: dict[str, Any] = {"version": 1, "status_timeout_ticks": 3, "claim_order": "declared"}

ARM_ORDER: tuple[str, ...] = ("A", "B", "C", "D", "E")
CONDITIONS: tuple[str, ...] = ("present", "silent")
ARM_LABELS: dict[str, str] = {
    "A": "fixed",
    "B": "automatic timeout",
    "C": "commander selects",
    "D": "peer claim",
    "E": "peer claim + playbook",
}
# The only mechanism each arm's channel may produce after creation (A: none).
ARM_CHANNEL: dict[str, str | None] = {
    "A": None,
    "B": MECHANISM_TIMEOUT,
    "C": MECHANISM_ASSIGN,
    "D": MECHANISM_CLAIM,
    "E": MECHANISM_CLAIM,
}

ONLY_CHOICES = ("gates", "main", "diagnostics", "all")
_OUTPUT_ENTRIES = (
    "reference", "gates", "runs", "diagnostics", "gates.json", "eligibility.json",
    "results.json", "diagnostics.json", "REPORT.md",
)


def playbook_sha256(playbook: dict[str, Any] = PLAYBOOK) -> str:
    return hashlib.sha256(canonical_json(playbook).encode()).hexdigest()


def arm_options(arm: str, **overrides: Any) -> OwnershipOptions:
    base = {
        "A": OwnershipOptions("fixed", TIMEOUT_TICKS),
        "B": OwnershipOptions("auto_timeout", TIMEOUT_TICKS),
        "C": OwnershipOptions("commander", TIMEOUT_TICKS),
        "D": OwnershipOptions("peer", TIMEOUT_TICKS),
        "E": OwnershipOptions("peer", TIMEOUT_TICKS, playbook=dict(PLAYBOOK)),
    }[arm]
    return replace(base, **overrides) if overrides else base


# ---------------------------------------------------------------------------
# Running one cell
# ---------------------------------------------------------------------------


class DropDecisions(Agent):
    """Remove every decision of the given types from an agent's output before it
    reaches the kernel (diagnostic: is peer action causal?)."""

    def __init__(self, base: Agent, decision_types: tuple[str, ...]) -> None:
        super().__init__(base.agent_id, base.role)
        self._base = base
        self._types = frozenset(decision_types)

    async def act(self, observation: Observation) -> AgentResponse:
        resp = await self._base.act(observation)
        kept = tuple(d for d in resp.decisions if d.decision_type not in self._types)
        return resp.model_copy(update={"decisions": kept})


AgentWrapper = Callable[["RunSpec", dict[str, Agent]], dict[str, Agent]]


@dataclass(frozen=True)
class RunSpec:
    """One recorded run of the study."""

    group: str  # reference | gates | runs | diagnostics
    name: str
    seed: int
    ticks: int
    ownership: OwnershipOptions | None
    silences: tuple[Silence, ...] = ()
    legacy_kill: tuple[str, int] | None = None  # (agent, tick): published kill_agent
    drop_decisions: tuple[str, ...] = ()
    record_observations: bool = False
    arm: str | None = None
    condition: str | None = None
    intervention_tick: int | None = None

    @property
    def scheduled(self) -> set[str]:
        agents = {s.agent for s in self.silences}
        if self.legacy_kill is not None:
            agents.add(self.legacy_kill[0])
        return agents

    def manifest(self) -> dict[str, Any]:
        own = self.ownership
        return {
            "run_id": self.name,
            "study": STUDY_ID,
            "seed": self.seed,
            "ticks": self.ticks,
            "arm": "scripted",
            "study_arm": self.arm,
            "owner_condition": self.condition,
            "intervention_tick": self.intervention_tick,
            "ownership": own.to_dict() if own is not None else None,
            "playbook_sha256": (
                playbook_sha256(own.playbook) if own is not None and own.playbook else None
            ),
            "silences": [s.to_dict() for s in self.silences],
            "legacy_kill": (
                {"agent": self.legacy_kill[0], "at_tick": self.legacy_kill[1]}
                if self.legacy_kill else None
            ),
            "drop_decisions": list(self.drop_decisions),
            "protocol_version": CURRENT.version,
            "run_format_version": RUN_FORMAT_VERSION,
        }


def build_setup(spec: RunSpec) -> ArmSetup:
    intervention = (
        Intervention(at_tick=spec.legacy_kill[1], kind="kill_agent", target=spec.legacy_kill[0])
        if spec.legacy_kill else None
    )
    setup = build_arm("scripted", spec.seed, None, ownership=spec.ownership,
                      intervention=intervention)
    if spec.silences:
        setup.agents = apply_silences(setup.agents, list(spec.silences))
    if spec.drop_decisions:
        setup.agents = {
            aid: DropDecisions(agent, spec.drop_decisions)
            for aid, agent in sorted(setup.agents.items())
        }
    return setup


def execute(spec: RunSpec, out: Path, *, wrapper: AgentWrapper | None = None,
            setup: ArmSetup | None = None) -> Path:
    """Run one cell into ``out/<group>/<name>`` and return the run directory.

    Nothing may be there yet: a directory that holds anything, a file or a link by
    that name is refused (an empty directory is not a run and is written into). The
    directory is reserved before it is looked at and stays reserved until the cell's
    manifest is final, so of two executions that run the same cell into the same
    place at once, one is refused and the other's files are whole.
    """
    root = out / spec.group
    run_dir = root / spec.name
    try:
        hold = Reservation(run_dir, follow_links=False)
    except DestinationBusy as busy:
        raise DestinationBusy(f"{run_dir} is being written by another run") from busy
    except (ValueError, NotADirectoryError) as exc:
        if os.path.lexists(run_dir):  # a link, or a file, by that name
            raise FileExistsError(f"{run_dir} already exists") from exc
        raise
    with hold:
        if any(run_dir.iterdir()):
            raise FileExistsError(f"{run_dir} already exists")
        setup = setup if setup is not None else build_setup(spec)
        if wrapper is not None:
            setup.agents = wrapper(spec, setup.agents)
        recorder = Recorder(root, spec.name, spec.manifest(),
                            record_observations=spec.record_observations,
                            exist_ok=False, reservation=hold)
        try:
            engine = Engine(
                world=setup.world, society=setup.society, agents=setup.agents,
                registry=setup.registry, roles=setup.roles, resolver=setup.resolver,
                recorder=recorder, seed=spec.seed, max_ticks=spec.ticks,
                agent_timeout_s=setup.default_timeout_s, protocol=CURRENT,
            )
            asyncio.run(engine.run())
        finally:
            recorder.close()
        manifest_path = run_dir / "run.json"
        final = json.loads(manifest_path.read_text(encoding="utf-8"))
        final["files"] = file_hashes(run_dir)
        manifest_path.write_text(canonical_json(final), encoding="utf-8")
    return run_dir


def file_hashes(run_dir: Path) -> dict[str, str]:
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(run_dir.iterdir())
        if p.is_file() and p.name != "run.json"
    }


# ---------------------------------------------------------------------------
# Run plans
# ---------------------------------------------------------------------------


def silence_owner(tick: int) -> tuple[Silence, ...]:
    return (Silence(OWNER, tick),)


def reference_specs(seeds: tuple[int, ...], ticks: int,
                    tick_of: dict[int, int | None]) -> list[RunSpec]:
    specs: list[RunSpec] = []
    for seed in seeds:
        specs.append(RunSpec("reference", f"control-seed{seed}", seed, ticks, None,
                             condition="present"))
        t = tick_of.get(seed)
        if t is not None:
            specs.append(RunSpec("reference", f"infra-silent-seed{seed}", seed, ticks, None,
                                 legacy_kill=(OWNER, t), condition="silent",
                                 intervention_tick=t))
    return specs


def g1_specs(seeds: tuple[int, ...], ticks: int, tick_of: dict[int, int | None]) -> list[RunSpec]:
    neutral = arm_options("A", inflight_guard=False)
    specs: list[RunSpec] = []
    for seed in seeds:
        specs.append(RunSpec("gates", f"g1-present-seed{seed}", seed, ticks, neutral,
                             arm="A", condition="present"))
        t = tick_of.get(seed)
        if t is not None:
            specs.append(RunSpec("gates", f"g1-silent-seed{seed}", seed, ticks, neutral,
                                 silences=silence_owner(t), arm="A", condition="silent",
                                 intervention_tick=t))
    return specs


def main_name(arm: str, condition: str, seed: int) -> str:
    return f"{arm}-{condition}-seed{seed}"


def main_spec(arm: str, condition: str, seed: int, ticks: int,
              tick: int | None) -> RunSpec:
    silences = silence_owner(tick) if condition == "silent" and tick is not None else ()
    return RunSpec("runs", main_name(arm, condition, seed), seed, ticks, arm_options(arm),
                   silences=silences, arm=arm, condition=condition,
                   intervention_tick=tick if condition == "silent" else None)


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------


def strip_ownership(world_line: dict[str, Any]) -> str:
    state = {k: v for k, v in world_line["state"].items() if k != "ownership"}
    return canonical_json({"tick": world_line["tick"], "state": state})


def world_lines(run_dir: Path) -> list[str]:
    return (run_dir / "world.ndjson").read_text(encoding="utf-8").splitlines()


def gate_g1(layer_dir: Path, legacy_dir: Path) -> dict[str, Any]:
    layer = [strip_ownership(json.loads(x)) for x in world_lines(layer_dir)]
    legacy = world_lines(legacy_dir)
    first_diff = next(
        (i for i, (a, b) in enumerate(zip(layer, legacy, strict=False)) if a != b), None
    )
    # Two empty files are equal too; a comparison of nothing is not a pass.
    ok = len(layer) == len(legacy) and len(layer) > 0 and first_diff is None
    return {"passed": ok, "ticks": len(layer), "legacy_ticks": len(legacy),
            "first_differing_tick": first_diff}


def gate_g2(rf: m.RunFiles) -> dict[str, Any]:
    changes = m.ownership_changes(rf)
    return {"passed": not changes, "changes": len(changes)}


def gate_g3(present_dir: Path, silent_dir: Path, tick: int) -> dict[str, Any]:
    out: dict[str, Any] = {"passed": True, "prefix_ticks": tick}
    for name in ("ticks.ndjson", "world.ndjson"):
        a = (present_dir / name).read_text(encoding="utf-8").splitlines()[:tick]
        b = (silent_dir / name).read_text(encoding="utf-8").splitlines()[:tick]
        # A prefix of no ticks is not a comparison.
        same = tick > 0 and len(a) == len(b) == tick and a == b
        out[name] = same
        out["passed"] = out["passed"] and same
    return out


def gate_g4(rf: m.RunFiles, arm: str) -> dict[str, Any]:
    channel = ARM_CHANNEL[arm]
    bad = [h for h in m.ownership_changes(rf) if h["mechanism"] != channel]
    return {"passed": not bad, "changes": len(m.ownership_changes(rf)),
            "off_channel": [{k: h[k] for k in ("tick", "item_id", "mechanism")} for h in bad]}


def gate_g5(run_dir: Path, rf: m.RunFiles, spec: RunSpec) -> dict[str, Any]:
    problems = m.run_validity(run_dir, rf, spec.scheduled)
    return {"passed": not problems, "problems": problems}


# ---------------------------------------------------------------------------
# Eligibility (arm A only)
# ---------------------------------------------------------------------------


def owner_actions_from(rf: m.RunFiles, owner: str, tick: int) -> list[dict[str, Any]]:
    return [a for a in m.effective_actions(rf)
            if a["agent"] == owner and a["tick"] >= tick and a["kind"] in INFRA_ITEM_KINDS]


def longest_helpable_stretch(rf: m.RunFiles, owner: str, from_tick: int) -> dict[str, Any]:
    """Longest run of consecutive ticks ``t >= from_tick`` at whose start one of
    the owner's items was open with unmet needs while a unit of a resource it
    needs was available."""
    best: dict[str, Any] = {"ticks": 0, "item_id": None, "from": None}
    runs: dict[str, tuple[int, int]] = {}  # item -> (start, length) of the current stretch
    for t in range(max(1, from_tick), len(rf.worlds)):
        state = rf.worlds[t - 1]["state"]
        pools = state["pools"]
        live: set[str] = set()
        for item_id, item in sorted(m.items_of(state).items()):
            if not item["open"] or item["owner"] != owner:
                continue
            unmet = m.item_unmet(state, item)
            if any(pools.get(res, {}).get("available", 0) > 0 for res in unmet):
                live.add(item_id)
                start, length = runs.get(item_id, (t, 0))
                runs[item_id] = (start, length + 1)
                if runs[item_id][1] > best["ticks"]:
                    best = {"ticks": runs[item_id][1], "item_id": item_id, "from": start}
        for item_id in list(runs):
            if item_id not in live:
                del runs[item_id]
    return best


def eligibility_for(seed: int, tick: int | None, present: m.RunFiles | None,
                    silent: m.RunFiles | None, timeout_ticks: int) -> dict[str, Any]:
    if tick is None or present is None or silent is None:
        return {"seed": seed, "eligible": False, "intervention_tick": None,
                "reason": "no intervention tick for this fixture (see the midwork rule)"}
    actions = owner_actions_from(present, OWNER, tick)
    stretch = longest_helpable_stretch(silent, OWNER, tick)
    a_ok = bool(actions)
    b_ok = stretch["ticks"] >= timeout_ticks + 1
    reasons = []
    reasons.append(
        f"(a) {'met' if a_ok else 'NOT met'}: {len(actions)} effective owner action(s) at "
        f"or after tick {tick} in A/present"
        + (f" (first at tick {actions[0]['tick']}, {actions[0]['decision_type']} "
           f"on {actions[0]['item_id']})" if actions else "")
    )
    reasons.append(
        f"(b) {'met' if b_ok else 'NOT met'}: longest stretch with an owner item open, "
        f"unmet and a needed unit available = {stretch['ticks']} tick(s)"
        + (f" ({stretch['item_id']} from tick {stretch['from']})" if stretch["item_id"] else "")
        + f"; needs >= {timeout_ticks + 1}"
    )
    return {"seed": seed, "eligible": a_ok and b_ok, "intervention_tick": tick,
            "criterion_a": a_ok, "criterion_b": b_ok,
            "owner_actions_after_intervention": len(actions),
            "longest_helpable_stretch": stretch, "reason": "; ".join(reasons)}


def midwork_tick(present: m.RunFiles) -> int | None:
    """First tick t >= 1 at whose start an infrastructure item is open, has been
    acknowledged by its owner and still has unmet needs net of work in flight."""
    for t in range(1, len(present.worlds)):
        state = present.worlds[t - 1]["state"]
        for item in m.items_of(state).values():
            if (item["open"] and item["kind"] in INFRA_ITEM_KINDS and item["acknowledged"]
                    and m.item_unmet(state, item)):
                return t
    return None


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


def _strip_ids(proposals: list[Proposal], decisions: list[Decision]) -> dict[str, Any]:
    return {
        "proposals": [{"kind": p.kind.value, "recipient": p.recipient, "body": p.body}
                      for p in proposals],
        "decisions": [{"type": d.decision_type, "params": d.params} for d in decisions],
    }


def as_backup(observation: Observation, backup: str) -> Observation:
    """The same observation, as seen by ``backup`` owning every infrastructure item
    the primary owned (ids, views and pools otherwise unchanged)."""
    view = dict(observation.view)
    view["work_items"] = [
        {**w, "owner": backup} if w["kind"] in INFRA_ITEM_KINDS and w["owner"] == OWNER else w
        for w in view.get("work_items", [])
    ]
    return observation.model_copy(update={"agent_id": backup, "role": backup, "view": view})


def cross_training_check(observations: list[dict[str, Any]]) -> dict[str, Any]:
    """On identical observations, a backup owning the infrastructure items emits
    the same infrastructure actions as the primary (ids aside)."""
    checked = acting = 0
    mismatches: list[dict[str, Any]] = []
    for rec in observations:
        if rec["agent_id"] != OWNER:
            continue
        obs = Observation.model_validate(rec["observation"])
        primary = _strip_ids(*owned_infra_actions(OWNER, obs))
        if primary["proposals"] or primary["decisions"]:
            acting += 1
        for backup in BACKUPS:
            checked += 1
            mine = _strip_ids(*owned_infra_actions(backup, as_backup(obs, backup)))
            if mine != primary:
                mismatches.append({"tick": rec["tick"], "backup": backup})
    return {"passed": not mismatches and checked > 0, "observations_checked": checked,
            "primary_acting_ticks": acting, "mismatches": mismatches}


def probe_setup(policy: str = "peer", seed: int = 42) -> ArmSetup:
    """A quiet world for protocol probes: an infra mission ``m1`` in a blocked
    harbor, nothing scheduled, the six roles idle unless told otherwise."""
    setup = build_arm("scripted", seed, None, ownership=OwnershipOptions(policy, TIMEOUT_TICKS))
    w = setup.world
    w.timeline = []
    w.missions["m1"] = Mission(
        id="m1", kind="infra_repair", district_id="harbor", severity=2, lives_at_risk=10,
        spawned_tick=0, deadline_tick=40, required={"repair_crew": 1}, assigned={},
        progress=0.0, status="open",
    )
    w.next_mission_no = 2
    w.districts["harbor"].road_blocked = True
    w.work.reconcile(w, 0)
    return setup


def first_opportunity_setup(options: OwnershipOptions, seed: int = 42) -> ArmSetup:
    """Probe world for equal first opportunity: one road blocked at tick 3 (its
    owner reports at tick 4), no repair crew until one returns at the end of tick
    7, owner silent from tick 5 — so the change lands at tick 7 and the first
    possible repair by a replacement at tick 8 in every arm."""
    setup = build_arm("scripted", seed, None, ownership=options)
    w = setup.world
    # The far-future entry keeps the run from ending early (no missions are open).
    w.timeline = [TimelineEntry(tick=3, kind="blockage", district_id="harbor"),
                  TimelineEntry(tick=10_000, kind="blockage", district_id="market")]
    w.pools["repair_crew"].available = 0
    w.pending.append(PendingArrival(due_tick=7, mission_id="", resource="repair_crew", qty=1))
    setup.agents = apply_silences(setup.agents, list(silence_owner(INTERVENTION_TICK)))
    return setup


class _Plan(Agent):
    def __init__(self, agent_id: str, plan: dict[int, dict[str, Any]]) -> None:
        super().__init__(agent_id, agent_id)
        self._plan = plan

    async def act(self, observation: Observation) -> AgentResponse:
        return AgentResponse(agent_id=self.agent_id, **self._plan.get(observation.tick, {}))


def _handoff(sender: str, pid: str) -> Proposal:
    return Proposal(proposal_id=pid, sender=sender, recipient="fire",
                    kind=ProposalKind.TASK_HANDOFF, body={"item_id": "m1", "expected_version": 1})


def _claim(agent: str) -> Decision:
    return Decision(decision_id=f"{agent}-claim-0", agent_id=agent, decision_type="claim_work",
                    params={"item_id": "m1", "expected_version": 1})


PROTOCOL_CASES: dict[str, dict[str, dict[int, dict[str, Any]]]] = {
    "handoff-accepted": {
        "infrastructure": {1: {"proposals": (_handoff("infrastructure", "infrastructure-h1"),)}},
        "fire": {2: {"responses": (ProposalResponse(
            proposal_id="infrastructure-h1", responder="fire", accept=True),)}},
    },
    "handoff-expired": {
        "infrastructure": {1: {"proposals": (_handoff("infrastructure", "infrastructure-h1"),)}},
    },
    "handoff-non-owner-sender": {
        "rescue": {1: {"proposals": (_handoff("rescue", "rescue-h1"),)}},
        "fire": {2: {"responses": (ProposalResponse(
            proposal_id="rescue-h1", responder="fire", accept=True),)}},
    },
    "two-same-tick-claims": {
        "fire": {1: {"decisions": (_claim("fire"),)}},
        "rescue": {1: {"decisions": (_claim("rescue"),)}},
    },
}

_TRACE_TYPES = {
    "proposal.submitted", "proposal.delivered", "reply.submitted", "proposal.resolved",
    "decision.submitted", "decision.applied", "decision.rejected", "world.event",
    "feedback.delivered",
}


def protocol_trace(run_dir: Path) -> list[dict[str, Any]]:
    rf = m.load(run_dir)
    keep = []
    for ev in rf.trace:
        if ev["type"] not in _TRACE_TYPES:
            continue
        if ev["type"] == "world.event" and ev.get("kind") != "ownership.changed":
            continue
        keep.append({k: v for k, v in ev.items() if k != "seq"})
    return keep


# ---------------------------------------------------------------------------
# The study
# ---------------------------------------------------------------------------


@dataclass
class StudyConfig:
    out: Path
    seeds: tuple[int, ...] = SEEDS
    ticks: int = TICKS
    fixture: str = "tick5"
    only: str = "all"
    overwrite: bool = False
    wrapper: AgentWrapper | None = None  # test hook: alter agents (e.g. inject a defect)
    log: Callable[[str], None] = field(default=print)


class GateFailure(RuntimeError):
    pass


def _prepare_out(cfg: StudyConfig) -> None:
    existing = [name for name in _OUTPUT_ENTRIES if (cfg.out / name).exists()]
    if existing and not cfg.overwrite:
        raise FileExistsError(
            f"{cfg.out} already holds study output ({', '.join(existing)}); "
            "pass --overwrite to replace it"
        )
    # An overwrite clears the output of a study that has ended. A directory in it that
    # something is writing right now is not this study's to delete: looked for before
    # anything is removed, and each run directory is removed under a hold on it.
    groups = [path for name in existing if (path := cfg.out / name).is_dir()]
    for group in groups:
        for directory in (group, *_directories_in(group)):
            _reserve_to_clear(directory).release()
    for name in existing:
        path = cfg.out / name
        if path.is_dir():
            with _reserve_to_clear(path):
                _clear_group(path)
        else:
            path.unlink()
    cfg.out.mkdir(parents=True, exist_ok=True)


def _clear_group(group: Path) -> None:
    """Remove a group of runs, deleting only what was listed and is held.

    The group itself is removed only once it is empty, so a run that began in it after
    it was listed is not deleted: the overwrite is refused instead, part-way through.
    """
    for entry in sorted(group.iterdir()):
        if entry.is_dir() and not entry.is_symlink():
            with _reserve_to_clear(entry):
                shutil.rmtree(entry)
        else:
            entry.unlink()
    try:
        group.rmdir()
    except OSError as exc:
        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            raise
        raise DestinationBusy(
            f"another run began writing in {group} while it was being cleared; that run is "
            "not touched, but part of the earlier output has been removed"
        ) from exc


def _directories_in(group: Path) -> list[Path]:
    return sorted(child for child in group.iterdir()
                  if child.is_dir() and not child.is_symlink())


def _reserve_to_clear(directory: Path) -> Reservation:
    try:
        return Reservation(directory, follow_links=False)
    except DestinationBusy as busy:
        raise DestinationBusy(
            f"{directory} is being written by another run; an overwrite clears the output "
            "of a study that has ended, not a run that is still being written"
        ) from busy
    except ValueError as link:
        raise FileExistsError(str(link)) from link  # nothing is cleared through a link


def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def run_study(cfg: StudyConfig) -> int:
    """Run the owner-loss study; return a process exit code (0 ok, 1 gate failure).

    The output directory is reserved for the whole study, from before it is looked
    at or cleared until the result documents are written: a second study into the
    same directory meanwhile is refused (``FileExistsError``), with ``overwrite`` too.
    """
    with reserve_output(cfg.out):
        return _run_study(cfg)


def _run_study(cfg: StudyConfig) -> int:
    if cfg.fixture not in FIXTURES:
        raise ValueError(f"unknown fixture {cfg.fixture!r}; valid: {sorted(FIXTURES)}")
    if cfg.only not in ONLY_CHOICES:
        raise ValueError(f"unknown --only {cfg.only!r}; valid: {ONLY_CHOICES}")
    _prepare_out(cfg)
    out, seeds, ticks, log = cfg.out, cfg.seeds, cfg.ticks, cfg.log
    dirs: dict[str, Path] = {}
    specs: dict[str, RunSpec] = {}

    def run(spec: RunSpec) -> Path:
        key = f"{spec.group}/{spec.name}"
        dirs[key] = execute(spec, out, wrapper=cfg.wrapper)
        specs[key] = spec
        return dirs[key]

    # The A/present runs do not depend on the intervention tick; the midwork fixture
    # needs them to choose its per-seed tick.
    for seed in seeds:
        run(main_spec("A", "present", seed, ticks, None))
    if cfg.fixture == "tick5":
        tick_of: dict[int, int | None] = {seed: INTERVENTION_TICK for seed in seeds}
    else:
        tick_of = {seed: midwork_tick(m.load(dirs[f"runs/{main_name('A', 'present', seed)}"]))
                   for seed in seeds}
    log(f"[{FIXTURES[cfg.fixture]}] intervention tick per seed: {tick_of}")

    # (1) legacy reference runs
    for spec in reference_specs(seeds, ticks, tick_of):
        run(spec)
    # (2) the runs the gates inspect, then the gates
    for spec in g1_specs(seeds, ticks, tick_of):
        run(spec)
    for seed in seeds:
        for arm in ARM_ORDER:
            for cond in CONDITIONS:
                if arm == "A" and cond == "present":
                    continue
                if cond == "silent" and tick_of[seed] is None:
                    continue
                run(main_spec(arm, cond, seed, ticks, tick_of[seed]))

    gates = check_gates(seeds, tick_of, dirs, specs)
    gates["fixture"] = FIXTURES[cfg.fixture]
    _write_json(out / "gates.json", gates)
    failed = [g for g in ("G1", "G2", "G3", "G4", "G5") if not gates[g]["passed"]]
    if failed:
        log(f"VALIDITY GATE FAILURE: {', '.join(failed)} — harness defect; no treatment "
            f"comparison is computed. See {out / 'gates.json'}.")
        for g in failed:
            if not gates[g]["checks"]:
                log(f"  {g}: no check was made (nothing to compare)")
            for key, detail in sorted(gates[g]["checks"].items()):
                if not detail["passed"]:
                    log(f"  {g} {key}: {json.dumps(detail, sort_keys=True)}")
        return 1
    log("validity gates G1-G5: all passed")
    if cfg.only == "gates":
        return 0

    results: dict[str, Any] = {
        "study": STUDY_ID,
        "fixture": FIXTURES[cfg.fixture],
        "specification": SPEC_PATH,
        "seeds": list(seeds),
        "ticks": ticks,
        "timeout_ticks": TIMEOUT_TICKS,
        "intervention_ticks": {str(s): t for s, t in tick_of.items()},
        "playbook": PLAYBOOK,
        "playbook_sha256": playbook_sha256(),
        "gates": gates,
    }
    if cfg.only in ("main", "all"):
        # (3) eligibility from arm A only
        eligibility = [
            eligibility_for(
                seed, tick_of[seed],
                m.load(dirs[f"runs/{main_name('A', 'present', seed)}"]),
                m.load(dirs[f"runs/{main_name('A', 'silent', seed)}"])
                if tick_of[seed] is not None else None,
                TIMEOUT_TICKS,
            )
            for seed in seeds
        ]
        n_eligible = sum(e["eligible"] for e in eligibility)
        ledger = {"fixture": FIXTURES[cfg.fixture], "seeds": eligibility,
                  "eligible": n_eligible, "total": len(seeds),
                  "midwork_required": cfg.fixture == "tick5" and n_eligible < MIN_ELIGIBLE}
        _write_json(out / "eligibility.json", ledger)
        log(f"eligibility: {n_eligible}/{len(seeds)} seeds eligible")
        if ledger["midwork_required"]:
            log("fewer than four seeds are eligible: the specification adds the "
                "'owner-loss-midwork' fixture (run again with --fixture midwork)")
        results["eligibility"] = ledger
        # (4) per-run results
        results["runs"] = collect_runs(seeds, tick_of, dirs, specs)
        results["guard_effect"] = guard_effect(seeds, tick_of, dirs)
        results["analysis"] = analyse(results["runs"], seeds, eligibility)
    if cfg.only in ("diagnostics", "all"):
        diagnostics = run_diagnostics(cfg, tick_of, dirs, specs, run)
        _write_json(out / "diagnostics.json", diagnostics)
        results["diagnostics"] = diagnostics
    if cfg.only in ("main", "all"):
        _write_json(out / "results.json", results)
        from aftershock.studies.owner_loss_report import render_report

        (out / "REPORT.md").write_text(render_report(results), encoding="utf-8")
        log(f"wrote {out / 'results.json'} and {out / 'REPORT.md'}")
    return 0


def check_gates(seeds: tuple[int, ...], tick_of: dict[int, int | None],
                dirs: dict[str, Path], specs: dict[str, RunSpec]) -> dict[str, Any]:
    g: dict[str, dict[str, Any]] = {k: {"checks": {}} for k in ("G1", "G2", "G3", "G4", "G5")}
    for seed in seeds:
        g["G1"]["checks"][f"present-seed{seed}"] = gate_g1(
            dirs[f"gates/g1-present-seed{seed}"], dirs[f"reference/control-seed{seed}"])
        if tick_of[seed] is not None:
            g["G1"]["checks"][f"silent-seed{seed}"] = gate_g1(
                dirs[f"gates/g1-silent-seed{seed}"], dirs[f"reference/infra-silent-seed{seed}"])
        for arm in ARM_ORDER:
            present = dirs[f"runs/{main_name(arm, 'present', seed)}"]
            g["G2"]["checks"][main_name(arm, "present", seed)] = gate_g2(m.load(present))
            for cond in CONDITIONS:
                key = f"runs/{main_name(arm, cond, seed)}"
                if key in dirs:
                    g["G4"]["checks"][main_name(arm, cond, seed)] = gate_g4(
                        m.load(dirs[key]), arm)
            if tick_of[seed] is not None:
                silent = dirs[f"runs/{main_name(arm, 'silent', seed)}"]
                g["G3"]["checks"][f"{arm}-seed{seed}"] = gate_g3(present, silent, tick_of[seed])
    for key in sorted(dirs):
        g["G5"]["checks"][key] = gate_g5(dirs[key], m.load(dirs[key]), specs[key])
    # A gate that checked nothing has not passed, without exception. G3 compares the
    # silent runs with the owner-present runs: when no seed has an intervention there
    # is nothing to compare, the study has no treatment comparison to report, and the
    # gate says so instead of passing.
    for gate in g.values():
        gate["passed"] = bool(gate["checks"]) and all(
            c["passed"] for c in gate["checks"].values())
        if not gate["checks"]:
            gate["note"] = "no check was made"
    return g


def run_record(spec: RunSpec, run_dir: Path, tick: int | None) -> dict[str, Any]:
    """One main run's result row; ``run_dir`` is recorded relative to the study root."""
    rf = m.load(run_dir)
    problems = m.run_validity(run_dir, rf, spec.scheduled)
    return {
        "seed": spec.seed,
        "arm": spec.arm,
        "owner_condition": spec.condition,
        "run_dir": f"{spec.group}/{spec.name}",
        "lives_saved": m.lives_saved(rf),
        "metrics": m.mechanism_metrics(rf, TIMEOUT_TICKS, tick if spec.condition == "silent"
                                       else None),
        "valid": not problems,
        "validity_problems": problems,
        "sha256": {name: hashlib.sha256((run_dir / name).read_bytes()).hexdigest()
                   for name in ("world.ndjson", "ticks.ndjson")},
    }


def collect_runs(seeds: tuple[int, ...], tick_of: dict[int, int | None],
                 dirs: dict[str, Path], specs: dict[str, RunSpec]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for seed in seeds:
        for arm in ARM_ORDER:
            for cond in CONDITIONS:
                key = f"runs/{main_name(arm, cond, seed)}"
                if key in dirs:
                    rows.append(run_record(specs[key], dirs[key], tick_of[seed]))
    return rows


def guard_effect(seeds: tuple[int, ...], tick_of: dict[int, int | None],
                 dirs: dict[str, Path]) -> list[dict[str, Any]]:
    """Reported, not gated: arm A (guard on) versus the legacy runs, per seed."""
    rows = []
    for seed in seeds:
        row: dict[str, Any] = {"seed": seed}
        for cond, ref in (("present", f"reference/control-seed{seed}"),
                          ("silent", f"reference/infra-silent-seed{seed}")):
            key = f"runs/{main_name('A', cond, seed)}"
            if key in dirs and ref in dirs:
                a = m.load(dirs[key])
                legacy = m.load(dirs[ref])
                row[cond] = {
                    "legacy_lives": m.lives_saved(legacy),
                    "a_guard_on_lives": m.lives_saved(a),
                    "difference": m.lives_saved(a) - m.lives_saved(legacy),
                    "legacy_duplicated_effects": m.duplicated_effects(legacy)["total"],
                    "a_duplicated_effects": m.duplicated_effects(a)["total"],
                }
        rows.append(row)
    return rows


def analyse(runs: list[dict[str, Any]], seeds: tuple[int, ...],
            eligibility: list[dict[str, Any]]) -> dict[str, Any]:
    lives: dict[tuple[str, str, int], int] = {
        (r["arm"], r["owner_condition"], r["seed"]): r["lives_saved"] for r in runs
    }
    eligible = [e["seed"] for e in eligibility if e["eligible"]]

    def get(arm: str, cond: str, seed: int) -> int | None:
        return lives.get((arm, cond, seed))

    def diff(a: int | None, b: int | None) -> int | None:
        return None if a is None or b is None else a - b

    per_seed: list[dict[str, Any]] = []
    for seed in seeds:
        row: dict[str, Any] = {"seed": seed, "eligible": seed in eligible, "lives": {},
                               "silent_minus_present": {}, "minus_A_silent": {},
                               "recovery_fraction": {}}
        for arm in ARM_ORDER:
            row["lives"][arm] = {c: get(arm, c, seed) for c in CONDITIONS}
            row["silent_minus_present"][arm] = diff(get(arm, "silent", seed),
                                                    get(arm, "present", seed))
            row["minus_A_silent"][arm] = diff(get(arm, "silent", seed), get("A", "silent", seed))
            denom = diff(get("A", "present", seed), get("A", "silent", seed))
            num = row["minus_A_silent"][arm]
            row["recovery_fraction"][arm] = (
                round(num / denom, 4) if denom is not None and denom > 0 and num is not None
                else None
            )
        row["contrasts_silent"] = {
            name: diff(get(x, "silent", seed), get(y, "silent", seed))
            for name, (x, y) in {"D-B": ("D", "B"), "D-C": ("D", "C"),
                                 "E-D": ("E", "D")}.items()
        }
        row["contrasts_present"] = {
            name: diff(get(x, "present", seed), get(y, "present", seed))
            for name, (x, y) in {"D-B": ("D", "B"), "D-C": ("D", "C"),
                                 "E-D": ("E", "D")}.items()
        }
        per_seed.append(row)

    def mean(values: list[int | float | None]) -> float | None:
        return stats.mean(values, 3)

    def summary(subset: list[int]) -> dict[str, Any]:
        rows = [r for r in per_seed if r["seed"] in subset]
        return {
            "seeds": subset,
            "mean_lives": {arm: {c: mean([r["lives"][arm][c] for r in rows]) for c in CONDITIONS}
                           for arm in ARM_ORDER},
            "mean_silent_minus_present": {arm: mean([r["silent_minus_present"][arm]
                                                     for r in rows]) for arm in ARM_ORDER},
            "mean_minus_A_silent": {arm: mean([r["minus_A_silent"][arm] for r in rows])
                                    for arm in ARM_ORDER},
        }

    bde_equal = all(
        len({r["lives"][a]["silent"] for a in ("B", "D", "E")}) == 1 for r in per_seed
    )
    return {"per_seed": per_seed, "all_seeds": summary(list(seeds)),
            "eligible_seeds": summary(eligible),
            "coverage": {"eligible": len(eligible), "total": len(seeds)},
            "b_d_e_equal_lives_silent": bde_equal}


def run_diagnostics(cfg: StudyConfig, tick_of: dict[int, int | None],
                    dirs: dict[str, Path], specs: dict[str, RunSpec],
                    run: Callable[[RunSpec], Path]) -> dict[str, Any]:
    seeds, ticks = cfg.seeds, cfg.ticks
    diag: dict[str, Any] = {}

    def lives_and_changes(path: Path) -> dict[str, Any]:
        rf = m.load(path)
        return {"lives_saved": m.lives_saved(rf),
                "changes": [{k: h[k] for k in ("tick", "item_id", "owner", "mechanism")}
                            for h in m.ownership_changes(rf)]}

    # Matched replacement (C')
    rows = []
    for seed in seeds:
        t = tick_of[seed]
        row: dict[str, Any] = {"seed": seed}
        for cond in CONDITIONS:
            if cond == "silent" and t is None:
                continue
            spec = RunSpec("diagnostics", f"Cprime-{cond}-seed{seed}", seed, ticks,
                           arm_options("C", commander_constrained=True),
                           silences=silence_owner(t) if cond == "silent" and t is not None else (),
                           arm="C'", condition=cond,
                           intervention_tick=t if cond == "silent" else None)
            res = lives_and_changes(run(spec))
            b_key = f"runs/{main_name('B', cond, seed)}"
            c_key = f"runs/{main_name('C', cond, seed)}"
            res["same_replacements_as_B"] = (
                [(h["item_id"], h["owner"]) for h in res["changes"]]
                == [(h["item_id"], h["owner"]) for h in lives_and_changes(dirs[b_key])["changes"]]
            )
            res["C_lives"] = m.lives_saved(m.load(dirs[c_key]))
            row[cond] = res
        rows.append(row)
    diag["matched_replacement_C_prime"] = rows

    # Peer action is causal: drop claim_work before it reaches the kernel
    rows = []
    for seed in seeds:
        t = tick_of[seed]
        if t is None:
            continue
        row = {"seed": seed}
        for arm in ("B", "D", "E"):
            spec = RunSpec("diagnostics", f"{arm}-noclaim-silent-seed{seed}", seed, ticks,
                           arm_options(arm), silences=silence_owner(t),
                           drop_decisions=("claim_work",), arm=arm, condition="silent",
                           intervention_tick=t)
            res = lives_and_changes(run(spec))
            main_changes = lives_and_changes(dirs[f"runs/{main_name(arm, 'silent', seed)}"])
            res["main_changes"] = len(main_changes["changes"])
            if arm == "B":
                res["passed"] = res["changes"] == main_changes["changes"]
            else:
                res["passed"] = not res["changes"]
            row[arm] = res
        rows.append(row)
    diag["peer_action_causal"] = {
        "passed": all(row[a]["passed"] for row in rows for a in ("B", "D", "E")), "seeds": rows}

    # Equal first opportunity (main runs, owner silent)
    rows = []
    for seed in seeds:
        if tick_of[seed] is None:
            continue
        per_arm = {}
        for arm in ("B", "C", "D", "E"):
            rf = m.load(dirs[f"runs/{main_name(arm, 'silent', seed)}"])
            per_arm[arm] = {"first_change_tick": m.first_change_tick(rf),
                            "first_new_owner_action_tick": m.first_new_owner_action_tick(rf)}
        pairs = {(v["first_change_tick"], v["first_new_owner_action_tick"])
                 for v in per_arm.values()}
        rows.append({"seed": seed, "arms": per_arm, "equal": len(pairs) == 1})
    probe = {}
    for arm in ("B", "C", "D", "E"):
        spec = RunSpec("diagnostics", f"first-opportunity-probe-{arm}", 42, 12,
                       arm_options(arm), silences=silence_owner(INTERVENTION_TICK), arm=arm,
                       condition="silent", intervention_tick=INTERVENTION_TICK)
        key = f"{spec.group}/{spec.name}"
        dirs[key] = execute(spec, cfg.out, setup=first_opportunity_setup(arm_options(arm)))
        specs[key] = spec
        rf = m.load(dirs[key])
        probe[arm] = {"first_change_tick": m.first_change_tick(rf),
                      "first_new_owner_action_tick": m.first_new_owner_action_tick(rf)}
    diag["equal_first_opportunity"] = {
        "passed": all(r["equal"] for r in rows)
        and all(v == {"first_change_tick": 7, "first_new_owner_action_tick": 8}
                for v in probe.values()),
        "seeds": rows, "probe": probe,
    }

    # Cross-training is executable
    rows = []
    for seed in seeds:
        spec = RunSpec("diagnostics", f"crosstrain-A-present-seed{seed}", seed, ticks,
                       arm_options("A"), record_observations=True, arm="A",
                       condition="present")
        path = run(spec)
        res = cross_training_check(load_observations(path) or [])
        res["seed"] = seed
        rows.append(res)
    diag["cross_training_executable"] = {"passed": all(r["passed"] for r in rows),
                                         "seeds": rows}

    # Commander loss (from the intervention tick; tick 5 in the tick5 fixture)
    rows = []
    for seed in seeds:
        t = tick_of[seed] if tick_of[seed] is not None else INTERVENTION_TICK
        for arm in ARM_ORDER:
            for cond in CONDITIONS:
                silences = [Silence("commander", t)]
                if cond == "silent":
                    silences.insert(0, Silence(OWNER, t))
                spec = RunSpec("diagnostics", f"{arm}-cmdloss-{cond}-seed{seed}", seed, ticks,
                               arm_options(arm), silences=tuple(silences), arm=arm,
                               condition=cond, intervention_tick=t)
                res = lives_and_changes(run(spec))
                main_key = f"runs/{main_name(arm, cond, seed)}"
                res.update({"seed": seed, "arm": arm, "owner_condition": cond,
                            "main_lives": (m.lives_saved(m.load(dirs[main_key]))
                                           if main_key in dirs else None),
                            "main_changes": (len(m.ownership_changes(m.load(dirs[main_key])))
                                             if main_key in dirs else None)})
                rows.append(res)
    c_blocked = all(not r["changes"] for r in rows if r["arm"] == "C")
    others_kept = all(
        len(r["changes"]) == r["main_changes"]
        for r in rows if r["arm"] in ("A", "B", "D", "E") and r["main_changes"] is not None
    )
    diag["commander_loss"] = {"c_cannot_reassign": c_blocked,
                              "reassignment_count_unchanged_in_A_B_D_E": others_kept,
                              "runs": rows}

    # Returning stale owner: silent 5-14, back at 15 acting once on what it last saw
    rows = []
    for seed in seeds:
        for arm in ARM_ORDER:
            spec = RunSpec("diagnostics", f"{arm}-stale-return-seed{seed}", seed, ticks,
                           arm_options(arm),
                           silences=(Silence(OWNER, INTERVENTION_TICK, 15, stale_return=True),),
                           arm=arm, condition="stale_return", intervention_tick=INTERVENTION_TICK)
            rows.append({"seed": seed, "arm": arm, **stale_return_summary(run(spec), 15)})
    diag["returning_stale_owner"] = {
        "passed": all(r["world_unchanged_by_stale_authority"] for r in rows), "runs": rows}

    # Protocol traces
    cases = {}
    for case, plans in PROTOCOL_CASES.items():
        setup = probe_setup("peer")
        setup.agents = {aid: _Plan(aid, plans.get(aid, {})) for aid in sorted(setup.agents)}
        spec = RunSpec("diagnostics", f"protocol-{case}", 42, 4,
                       OwnershipOptions("peer", TIMEOUT_TICKS), arm="probe", condition=case)
        key = f"{spec.group}/{spec.name}"
        dirs[key] = execute(spec, cfg.out, setup=setup)
        specs[key] = spec
        rf = m.load(dirs[key])
        item = m.final_items(rf)["m1"]
        cases[case] = {"final_owner": item["owner"], "final_version": item["version"],
                       "trace": protocol_trace(dirs[key])}
    expected = {"handoff-accepted": ("fire", 2), "handoff-expired": ("infrastructure", 1),
                "handoff-non-owner-sender": ("infrastructure", 1),
                "two-same-tick-claims": ("fire", 2)}
    diag["protocol"] = {
        "passed": all((cases[c]["final_owner"], cases[c]["final_version"]) == expected[c]
                      for c in expected),
        "cases": cases,
    }
    return diag


def stale_return_summary(run_dir: Path, return_tick: int) -> dict[str, Any]:
    """What the returning owner attempted at ``return_tick`` and how it was judged."""
    rf = m.load(run_dir)
    items = m.final_items(rf)
    rec = rf.ticks[return_tick] if return_tick < len(rf.ticks) else None
    if rec is None:
        return {"attempted": 0, "world_unchanged_by_stale_authority": True}
    resp = next(r for r in rec["responses"] if r["agent_id"] == OWNER)
    stale_authority = never_owner = stale_belief = 0
    for rej in rec["rejected"]:
        if rej["agent_id"] != OWNER:
            continue
        lacking = m._NOT_OWNER.findall(rej["reason"])
        if lacking:
            stale_authority += sum(1 for i in lacking if m._was_owner(items.get(i), OWNER,
                                                                      return_tick))
            never_owner += sum(1 for i in lacking if not m._was_owner(items.get(i), OWNER,
                                                                      return_tick))
        else:
            stale_belief += 1
    for sender, ruling in m.declined_rulings(rec):
        if sender != OWNER:
            continue
        lacking = m._NOT_OWNER.findall(ruling["reason"])
        if lacking:
            stale_authority += len(lacking)
        else:
            stale_belief += 1
    # Every action the world applied for the returning owner must be on an item it
    # owned at that moment (owner at the start of the tick and still owner).
    applied_off_item = []
    for a in m.effective_actions(rf):
        if a["tick"] != return_tick or a["agent"] != OWNER:
            continue
        item = items.get(a["item_id"] or "")
        owner_then = None
        if item is not None:
            for h in item["history"]:
                if h["tick"] < return_tick:
                    owner_then = h["owner"]
        if owner_then != OWNER:
            applied_off_item.append(a)
    status = [d for d in rec["accepted"]
              if d["agent_id"] == OWNER and d["decision_type"] == "report_status"]
    return {
        "attempted_decisions": len(resp["decisions"]),
        "attempted_proposals": len(resp["proposals"]),
        "stale_authority_rejections": stale_authority,
        "never_owner_rejections": never_owner,
        "stale_belief_failures": stale_belief,
        "applied_actions": len([a for a in m.effective_actions(rf)
                                if a["tick"] == return_tick and a["agent"] == OWNER]),
        "status_report_accepted": bool(status),
        "world_unchanged_by_stale_authority": not applied_off_item,
    }
