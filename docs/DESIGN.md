# Aftershock — Design

Aftershock is a small **agent-society kernel** plus its flagship society: a disaster-response
town. The kernel is generic — it knows nothing about earthquakes; the town package supplies
the world, the decision types, and the scenario.

```
src/aftershock/
├── kernel/          # reusable agent-society kernel
│   ├── protocol.py  # frozen message types (DONE — pinned by snapshot test)
│   ├── rng.py       # seed derivation
│   ├── recorder.py  # canonical JSON, digests, NDJSON run records, replay loading
│   ├── ledger.py    # token/cost accounting
│   ├── registry.py  # decision types: validate/apply plugins
│   ├── roles.py     # roles-as-YAML with decision envelopes
│   ├── agents.py    # Agent ABC
│   ├── negotiation.py  # Resolver protocol + DefaultResolver
│   ├── routing.py   # versioned protocol policy (LEGACY / CURRENT) + addressing table
│   ├── trace.py     # deterministic lifecycle trace events
│   ├── versions.py  # protocol / run-format / tick-accounting version markers
│   └── engine.py    # the tick loop
├── town/            # the disaster-response society
│   ├── state.py     # TownState, districts, missions, resource pools
│   ├── events.py    # scenario timeline + world dynamics (decay, arrivals, spread)
│   ├── decisions.py # registered decision handlers
│   ├── scoring.py   # per-tick score dict
│   ├── heuristics.py # scripted agents (the $0 baseline arm)
│   ├── society.py   # TownSociety + TownResolver (the contested-resource auction)
│   └── roles/*.yaml # one file per role
└── cli.py           # aftershock run | verify | replay
```

## Invariants

1. **Determinism.** Same seed + same agent responses ⇒ byte-identical run records.
   - All randomness flows from `rng.rng_for(seed, *parts)`. Never `random` module-level
     functions, `time.time()`, `datetime.now()`, `uuid4()`, or `os.urandom()` anywhere in
     the simulation path. IDs come from counters.
   - Iterate mappings in sorted-key order whenever order can affect outcomes.
   - Inter-agent state coupling uses values copied from the start-of-tick snapshot, never
     live mutation mid-phase.
2. **One agent's failure never kills the tick.** Timeouts and exceptions become an empty
   `AgentResponse` with `error` set; the world moves on.
3. **Every decision is validated; every rejection has a reason and is fed back** into the
   issuing agent's next observation (`Observation.rejections`).
4. **Rationale is simulation-inert.** Stored for replay, never read by the engine.
5. **Provenance.** Every tick writes a `TickRecord` (observation digests, all responses,
   rulings, accepted/rejected decisions, events, scores, world digest) as one NDJSON line,
   plus its lifecycle events to `trace.ndjson` (additive; `TickRecord` is unchanged).
6. **The kernel does no IO** except through `recorder.py`, and never imports from `town/`.

## Kernel module contracts

Import from submodules directly (`from aftershock.kernel.protocol import ...`).
`kernel/__init__.py` stays empty.

### rng.py

```python
def derive_seed(root_seed: int, *parts: str | int) -> int
    # blake2b over "root/part1/part2/..." → 63-bit int. Stable across runs and platforms.
def rng_for(root_seed: int, *parts: str | int) -> random.Random
    # random.Random(derive_seed(...))
```

### recorder.py

```python
def canonical_json(obj: Any) -> str
    # Pydantic models via model_dump(mode="json"); dicts with sorted keys; compact
    # separators; ensure_ascii. The single source of truth for hashing.
def digest(obj: Any) -> str           # sha256 hexdigest of canonical_json(obj)

class DestinationBusy(FileExistsError)   # another execution holds the directory

class Reservation:                       # an exclusive hold on one output directory
    def __init__(self, directory: Path, *, follow_links: bool = True) -> None
        # held on return, or DestinationBusy; never waits. A context manager.
    held: bool; created: bool
    def holds(self, directory: Path) -> bool
    def still_names(self) -> bool
    def release(self) -> None

class Recorder:
    def __init__(self, out_dir: Path, run_id: str, manifest: dict[str, Any], *,
                 trace: bool = True, record_observations: bool = False,
                 exist_ok: bool = True, reservation: Reservation | None = None) -> None
        # reserves out_dir/run_id/ (or uses the reservation it is lent), writes
        # run.json (manifest), opens ticks.ndjson, world.ndjson, trace.ndjson (when
        # trace) and observations.ndjson (when record_observations)
    def write_tick(self, record: TickRecord, world_state: dict | None = None) -> None
        # one canonical-JSON line each to ticks.ndjson / world.ndjson, flushed
    def write_trace(self, events: list[dict]) -> None        # no-op when trace=False
    def write_observation(self, record: dict) -> None        # no-op unless enabled
    def write_final_summary(self, final_scores, cost, extra: dict | None = None) -> None
        # rewrites run.json with final_scores, cost and extra merged in
    def close(self) -> None                            # also a context manager
    @property
    def run_dir(self) -> Path

def load_run(run_dir: Path) -> tuple[dict[str, Any], list[TickRecord], list[dict] | None]
def load_trace(run_dir: Path) -> list[dict] | None         # None when trace.ndjson absent
def load_observations(run_dir: Path) -> list[dict] | None  # None when not recorded
def verify_run_files(run_dir: Path) -> list[str]
    # problems (empty = consistent): run.json has the ticks_completed marker;
    # ticks.ndjson and world.ndjson each hold exactly ticks_completed parseable lines;
    # ticks are 0..n-1 consecutive; each world line's tick matches.
```

Run directory files: `run.json` (manifest; finalized with `final_scores`, `cost`,
`ticks_completed`, `end_reason`, `tick_accounting_version`, `protocol_version`,
`run_format_version`), `ticks.ndjson`, `world.ndjson`, `trace.ndjson`, and optionally
`observations.ndjson` — one line per (tick, agent):
`{"tick", "agent_id", "role", "digest", "observation", "rendered"}`, where `rendered` is
`Agent.input_record()` queried after `act` returns. A run directory is *finalized* iff
`run.json` has `ticks_completed`; runs recorded before these markers lack it and still
load (`load_trace` / `load_observations` return `None`).

**A run directory holds only its own run's files.** The recorder truncates the files it
writes and leaves every other file where it is, so `runner.run_domain` — whose finalized
manifest hashes every file in the directory into `run.json["files"]` — clears the
directory itself. Without `overwrite` it refuses (`FileExistsError`) a directory that
holds a `run.json` *or any other file*. With `overwrite`, once the request has passed
every check that can refuse it, it removes each file in the directory before the domain's
prepare hook and the recorder run. A run recorded without observations therefore never
carries, hashes or serves the `observations.ndjson` of a run it replaced, nor that run's
`aborted.json` or analysis files. Subdirectories are not touched. A run id must be the
name of one directory (`ValueError` for `.`, `..` or anything with a path separator) and
the run directory may not be a link (`ValueError`), so the directory that is written to
and cleared is always inside the output directory. "Every check that can refuse it" means
the checks on the request: domain, scenario, controller, options, run id, the declared
controllers, and that the manifest can be written as JSON. That the directory is not a
link is checked when the request arrives and again immediately before the clearing,
because the domain's build and the caller's `agent_factory` run in between. A failure
after the clearing, in the domain's prepare hook or in the run itself, leaves the
directory incomplete: the replaced run is gone and the new `run.json` has no
`ticks_completed`.

**An output directory has one writer at a time.** The checks above are made by looking at
a directory and then acting on what was seen; two executions that choose the same
directory at the same moment would both see it free. So whoever is about to look at a
destination, clear it or write to it first takes a `recorder.Reservation` on it and keeps
it until the last file there is final. Taking it is one atomic step that never waits: the
directory is held on return, or `DestinationBusy` (a `FileExistsError`) is raised and
nothing has been touched. Of two overlapping executions one is refused and the other's
files are not cleared, truncated or mixed with its own; this holds between threads and
between processes.

- *What is held.* The directory itself (`flock` on the directory, plus a table for the
  threads of one process), not its name and not a file in it. Nothing is added to the
  directory, so no manifest or file hash changes, and the same directory reached by
  another path is the same hold. A missing directory is created to be held; if the
  reservation is released with the directory still empty, it is removed again, and so is
  each parent the reservation created that is empty then, so a request refused before it
  writes leaves nothing. A parent is not held by the reservation that made it, so it is
  removed only if it can be taken first: one that another execution has reserved
  meanwhile (a pilot's `--out`, made a moment earlier by a run aimed inside it) stays.
- *When it ends.* On release, when the object is collected, and when the process ends,
  however it ends: the operating system drops the lock of a killed process and there is
  no lock file to go stale. What a retry finds is an ordinary directory, finished or not,
  and is treated as such (refused without `overwrite`, replaced with it).
- *Who takes it.* `Recorder` for as long as it has the run's files open, so no two
  recorders write one run directory at once, whichever command started them.
  `runner.run_domain` from before its first look at the run directory until the manifest
  is final, lending the hold to its recorder; just before clearing it also checks that the
  path still names the directory it holds. The Town study holds each cell's directory the
  same way, and each study holds its `--out` for the whole study. The Town study's
  `--overwrite`, which clears the earlier output as a whole, first looks for a run
  directory in it that is held and refuses if there is one, before removing anything. It
  then removes each run directory under a hold on it and on the group it is in, and the
  group only once it is empty, so a run that begins there after the look and is still
  being written is not deleted either: the study is refused, but by then part of the
  earlier output is gone. The live pilot holds its
  `--out` and the run directory of every planned cell from before the provider is built
  until `pilot.json` is in place (`docs/live-pilot.md`). `bench`, the ablations and
  repeated seeds hold every cell of their plan ("One writer per cell" below).
- *`overwrite`.* Replaces a run that is there. It does not replace one that is still being
  written: that request is refused like any other while the directory is held.
- *What is occupied.* A destination is in the way when it holds something: a directory
  with anything in it, a file, a link. An empty directory is not a run. (A writer that
  loses the race for a new directory can leave the empty directory it made to the one
  that holds it.)
- *Limits.* The hold binds the code that takes it; a program that writes to the directory
  without asking is not stopped. That includes one that moves the directory: `run_domain`
  checks that its path still names the held directory before it clears, and the prepare
  hook and the recorder then write through the path, so a rename made in that moment by
  code that does not take the hold is not noticed. The hold covers the directory it is
  taken on, not what is inside: a study does not hold each of its hundreds of finished run
  directories until it ends, so a run aimed with `overwrite` at a finished cell of a study
  that is still running replaces that cell (the study's `--compare` and the recorded file
  hashes show it); the pilot, with a handful of paid cells, does hold them all.
  On a platform without `fcntl`, or a filesystem that keeps no such lock on a directory (NFS), only the per-process table exists: threads are ordered, separate
  processes are not (the tidying of empty directories included), and a run is not stopped
  for the lack. Tidying holds an empty parent for the moment it takes to remove it; a
  reservation of that parent made in that moment is refused although no run is using it.
  Nothing is lost by it, and the same command can be given again.

### ledger.py

```python
class CostLedger:
    def record(self, tick: int, agent_id: str, usage: TokenUsage) -> None
    def totals(self) -> dict[str, Any]
        # {"prompt_tokens", "completion_tokens", "cost_usd",
        #  "by_agent": {agent_id: {...}}, "by_model": {model: {...}}}
```

### registry.py

```python
class DecisionHandler(ABC):
    decision_type: ClassVar[str]
    Params: ClassVar[type[BaseModel]]          # schema for Decision.params
    @abstractmethod
    def validate(self, world: Any, params: BaseModel) -> str | None
        # rejection reason, or None if valid
    @abstractmethod
    def apply(self, world: Any, params: BaseModel, tick: int, rng: random.Random) -> list[WorldEvent]
    def authorize(self, world, params, actor: str) -> str | None      # default: None
        # actor-aware check, run after validate with decision.agent_id
    def apply_as(self, world, params, tick, rng, actor: str) -> list[WorldEvent]
        # default: self.apply(world, params, tick, rng)

class DecisionRegistry:
    def register(self, handler: DecisionHandler) -> None      # duplicate type ⇒ ValueError
    def decision_types(self) -> tuple[str, ...]               # sorted
    def validate(self, world, decision: Decision, allowed: tuple[str, ...] | None
                 ) -> tuple[BaseModel | None, str | None]
        # Checks, in order: known decision_type; envelope (allowed=None means any);
        # Params parse (pydantic errors become the reason); handler.validate;
        # handler.authorize(world, params, decision.agent_id).
        # Returns (params, None) on success, (None, reason) on rejection.
    def validate_staged(self, world, decision, allowed) -> tuple[params, reason, stage]
        # same, plus the failing stage: "validate" | "authorize" | None
    def apply(self, world, decision: Decision, params: BaseModel, tick: int,
              rng: random.Random) -> list[WorldEvent]
        # handler.apply_as(..., actor=decision.agent_id); resolver-granted decisions
        # carry the requesting agent as agent_id, so they act as that agent
```

### roles.py

```python
class RoleSpec(BaseModel):       # frozen
    name: str
    display_name: str = ""
    description: str = ""
    allowed_decisions: tuple[str, ...] = ()
    system_prompt: str = ""      # consumed by LLM agents; unused by scripted agents
    model: str = ""              # model alias for LLM agents
    temperature: float = 0.3

def load_roles(path: Path) -> dict[str, RoleSpec]
    # loads every *.yaml in the directory; key = spec.name; duplicates ⇒ ValueError
```

### agents.py

```python
class Agent(ABC):
    def __init__(self, agent_id: str, role: str) -> None
    @abstractmethod
    async def act(self, observation: Observation) -> AgentResponse
    def input_record(self) -> dict | None            # default None; what the agent was
        # actually given (e.g. prompt hashes), for observations.ndjson
    def pop_adapter_rejections(self) -> list[Rejection]   # default []
        # output the agent's adapter had to skip during act; recorded in
        # TickRecord.rejected, fed back via Observation.rejections, traced with
        # stage "adapter"; agent_id is forced to the acting agent; no world effect

class ScriptedAgent(Agent):
    # convenience base: subclass implements `act_sync(observation) -> AgentResponse`,
    # `act` wraps it. Scripted agents must be pure functions of the observation
    # (deterministic, stable tie-breaking).
```

### routing.py — protocol versions and the addressing table

Routing is a versioned policy (`Engine(..., protocol: ProtocolPolicy = CURRENT)`;
CLI `aftershock run|verify|counterfactual --protocol {current,legacy}`):

```python
class Route(StrEnum): ARBITRATED; BROADCAST; DIRECT; BILATERAL
@dataclass(frozen=True)
class ProtocolPolicy:
    version: str                 # PROTOCOL_LEGACY / PROTOCOL_CURRENT (versions.py)
    typed_addressing: bool       # enforce the addressing table
    bind_responses: bool         # a reply must come from the recipient, once, in its lifetime
    sender_feedback: bool        # every outcome reaches its original sender exactly once
    bilateral_ttl_ticks: int = 1 # response opportunities after delivery (>= 1)
    validate_at_apply: bool = False  # re-validate each decision just before applying it
LEGACY  = ProtocolPolicy("society-protocol/1", False, False, False)
CURRENT = ProtocolPolicy("society-protocol/2", True, True, True, validate_at_apply=True)
def policy_for(name_or_version: str) -> ProtocolPolicy
def classify(policy, proposal, agent_ids) -> tuple[Route | None, str | None]
```

**LEGACY** reproduces the records of runs made before protocol v2 byte-for-byte:
`recipient=None` + `INFO_SHARE` ⇒ broadcast; `recipient=None` + any other kind ⇒ arbiter
(an unaddressed escalation is declined `kernel:default` "no arbiter configured"); any
addressed proposal ⇒ bilateral, silently dropped if the recipient is unknown; any agent's
reply counts (last one wins); a ruling reaches a sender only if it is recorded in the same
tick the proposal was sent (so bilateral outcomes never reach their sender); all decisions
are validated against the pre-apply world, then all accepted ones are applied.

**CURRENT** addressing table:

| kind | recipient None | recipient = known other agent |
|---|---|---|
| resource_request | ARBITRATED (resolver, same tick) | rejected: arbitrated, omit the recipient |
| info_share | BROADCAST (every other agent next tick, auto-accepted `kernel:broadcast`) | DIRECT (that agent's inbox next tick, auto-accepted `kernel:direct`, no reply expected) |
| escalation | rejected: recipient required | BILATERAL |
| task_handoff | rejected: recipient required | BILATERAL |

Also rejected: an unknown recipient, a self-addressed proposal, and a `proposal_id` that
was already used by any routed proposal earlier in the run (same tick, still pending, or
long closed) — an id names one proposal for the whole run, so a delayed reply to an expired
proposal can never be counted for a later one that reuses its id. Each rejection is
`ProposalRuling(accepted=False, decided_by="kernel:addressing", reason=...)`, recorded in
the tick it was sent and delivered to the sender next tick. Reasons name the valid
recipients (sorted, sender excluded), e.g. `escalation requires a recipient; valid
recipients: commander, comms, fire`; `unknown recipient 'x'; valid recipients: ...`;
`cannot address a proposal to yourself; valid recipients: ...`; `resource_request is
arbitrated; omit the recipient`; `duplicate proposal_id 'p'` (same tick) or `duplicate
proposal_id 'p' (already used at tick N)`.

**CURRENT bilateral lifecycle.** Sent at t ⇒ pending `{proposal, sent_tick,
deliver_tick=t+1, last_response_tick=t+ttl}`, in the recipient's inbox at t+1 and again on
each later tick up to `last_response_tick` while unanswered. A reply at tick u is valid iff
the proposal is pending and deliverable at u, the responder is its recipient, and it is
that responder's first reply. Anything else is refused with no effect on the proposal and
fed back to the responder as `Rejection(decision_id=<proposal_id>, agent_id=<responder>,
decision_type="proposal_response", reason=...)` (recorded in `TickRecord.rejected`, shown
in `Observation.rejections`):

- unknown id ⇒ `no proposal '<id>' is awaiting a response`
- closed earlier ⇒ `proposal '<id>' was already resolved at tick N (answered|expired)`
- wrong responder ⇒ `you are not the recipient of '<id>' (addressed to <recipient>)`
- duplicate ⇒ `duplicate response to '<id>'`
- reply to a broadcast/direct info_share ⇒ `proposal '<id>' does not take a response`

A valid reply ⇒ handed to the resolver as `answered`; still unanswered at
`last_response_tick` ⇒ `expired`. The kernel then guarantees exactly one ruling per
proposal handed to the resolver: none returned ⇒ synthesized `kernel:unresolved` "resolver
returned no ruling"; several ⇒ the first is kept and the rest are a `kernel.anomaly` trace
event. Sender feedback is built from explicit `(sender, ruling)` pairs: an answered or
expired bilateral sent at t and ruled at t+1 reaches its original sender at t+2, exactly
once. `kernel:identity` rulings reach the agent that submitted the spoofed item.
Acknowledgement confers no authority: with the default resolver an accepted and a
timed-out handoff leave the world identical.

**CURRENT validate-at-apply.** Decisions are processed in the same order (agent decisions
by `(agent_id, decision_id)`, then resolver grants in returned order) as one interleaved
pass: each is validated (including `authorize`) against the live world immediately before
it is applied, so two individually valid but conflicting decisions cannot both take effect.
The loser is recorded in `TickRecord.rejected` and fed back like any rejection; its trace
stage is `"apply"` when it would have passed against the pre-apply world. Handlers' own
apply-time guards remain as a second line of defence. (In the scripted Town this turns a
few silently no-op'd auction grants — a `dispatch` of `repair_crew` that a same-tick
`repair_road` already consumed — into visible rejections; world digests are unchanged.)

### negotiation.py

```python
class Resolver(Protocol):
    name: str
    def resolve(self, world: Any, tick: int,
                arbiter: list[Proposal],
                answered: list[tuple[Proposal, ProposalResponse]],
                expired: list[Proposal],
                rng: random.Random,
                ) -> tuple[list[ProposalRuling], list[Decision]]
        # Returns rulings for every proposal it was handed, plus zero or more
        # kernel-granted decisions (e.g. an auction win becomes a dispatch).
        # Granted decisions are validated against the full registry but are
        # exempt from role envelopes; use decision_id f"{proposal_id}-grant".

class DefaultResolver:
    # answered → ruling mirroring the response (decided_by=responder, reason=note)
    # expired  → declined, decided_by="kernel:timeout", reason="no response"
    # arbiter  → declined, decided_by="kernel:default", reason="no arbiter configured"
```

### engine.py

```python
class Society(Protocol):
    def agent_ids(self) -> tuple[str, ...]
    def role_of(self, agent_id: str) -> str
    def build_view(self, world: Any, agent_id: str, tick: int) -> dict[str, Any]
    def scheduled_events(self, world: Any, tick: int, rng: random.Random) -> list[WorldEvent]
        # world dynamics: scenario timeline, decay, arrivals. Mutates world.
    def score(self, world: Any, tick: int) -> dict[str, float]
    def is_over(self, world: Any, tick: int) -> bool
    def world_state(self, world: Any) -> dict[str, Any]   # canonical dict for digesting

@dataclass
class RunSummary:
    run_id: str; seed: int; ticks_run: int
    final_scores: dict[str, float]; cost: dict[str, Any]; run_dir: str
    end_reason: str = "cap"      # "empty" | "cap" | "terminated"

class Engine:
    def __init__(self, *, world, society: Society, agents: dict[str, Agent],
                 registry: DecisionRegistry, roles: dict[str, RoleSpec],
                 resolver: Resolver, recorder: Recorder, seed: int,
                 max_ticks: int, agent_timeout_s: float = 30.0,
                 rejection_memory_ticks: int = 3, tick_listener=None,
                 protocol: ProtocolPolicy = CURRENT) -> None
        # Boot validation (fail fast): every agent's role exists in roles; every
        # role's allowed_decisions exist in the registry; agent ids match
        # society.agent_ids().
    async def run(self) -> RunSummary
    async def step(self, tick: int) -> TickRecord
```

**Tick accounting** (`TICK_ACCOUNTING_VERSION` 2): `RunSummary.ticks_run` is the number of
completed steps — 0 for `max_ticks <= 0` (`end_reason="empty"`), N when the run stops at
its cap of N (`"cap"`), k when `society.is_over` ends it after k steps (`"terminated"`).
Version 1 reported `last_tick + 1`, one more than the ticks recorded when capped. The
engine finalizes `run.json` with `ticks_completed`, `end_reason`,
`tick_accounting_version`, `protocol_version` and `run_format_version`; summary dicts
that carry `ticks_run` (bench cell summaries, observatory live/counterfactual/replay
summaries) also carry `"tick_accounting_version": 2`.

Tick pipeline (one `rng = rng_for(seed, "tick", tick)` threaded through in this order):

1. **OBSERVE** — for each agent in sorted order, compose
   `Observation(tick, agent_id, role, view=society.build_view(...), inbox, rulings,
   rejections, allowed_decisions=roles[role].allowed_decisions)` from the feedback buffers
   filled last tick. Record `digest(observation)` per agent.
2. **ACT** — `asyncio.gather` over `agent.act(obs)` with `agent_timeout_s` per agent.
   Timeout/exception ⇒ `AgentResponse(agent_id=..., error="timeout"|repr(exc))`. Then, in
   sorted order, `agent.input_record()` and `agent.pop_adapter_rejections()` are queried
   (a hook that raises counts as nothing and emits a `kernel.anomaly` trace event).
   **Identity check:** decisions with `agent_id` ≠ the acting agent are rejected with
   reason `"identity mismatch"`; proposals/responses with mismatched `sender`/`responder`
   are dropped with a declined ruling. Duplicate `decision_id` within a tick ⇒ rejected.
3. **RESOLVE** — route this tick's proposals per the protocol policy (routing.py); pair
   pending bilaterals with this tick's responses; call
   `resolver.resolve(world, tick, arbiter, answered, expired, rng)`.
4. **VALIDATE** — agent decisions sorted by `(agent_id, decision_id)`, then resolver-granted
   decisions, through `registry.validate` (granted ones with `allowed=None`).
5. **APPLY** — `registry.apply` for each accepted decision, in validation order,
   accumulating `WorldEvent`s. Under `validate_at_apply` (CURRENT) phases 4-5 are one
   interleaved pass that re-validates each decision against the live world.
6. **WORLD** — `society.scheduled_events(world, tick, rng)`.
7. **SCORE** — `society.score(world, tick)`.
8. **RECORD** — ledger from `response.usage`; write `TickRecord` with
   `world_digest=digest(society.world_state(world))`, the world line, the observation
   records (if enabled) and the tick's trace events; then refill feedback buffers
   (next-tick inboxes, rulings, rejections) per the protocol policy.

### trace.py — the lifecycle trace

`trace.ndjson` holds one event per line, deterministic and ordered:
`{"id": "t0003-0012", "tick": 3, "seq": 12, "type": ..., "cause": [<earlier event ids>],
...fields}` (`seq` restarts each tick). Types:

- `agent.response` {agent, status: ok|silent|error, error_class?: timeout|exception|agent,
  error?} — `silent` is an empty response with no error; `timeout`/`exception` are kernel
  substitutions; `agent` is an error string the agent itself reported.
- `proposal.submitted` {proposal_id, sender, recipient, kind, route}
- `proposal.rejected` {proposal_id, sender, by, reason}
- `proposal.delivered` {proposal_id, to, mode} — in the OBSERVE phase of the tick whose
  observation contains it; cause = the submitted event
- `reply.submitted` {proposal_id, responder, accept}; `reply.rejected` {proposal_id,
  responder, reason}
- `proposal.resolved` {proposal_id, accepted, decided_by, reason}; cause = submitted
  (+ reply) events
- `feedback.delivered` {kind: ruling|rejection, ref, to} — in the OBSERVE phase when the
  ruling/rejection is in that agent's observation; cause = the resolved/rejected event
- `decision.submitted` {decision_id, agent, decision_type}
- `decision.rejected` {decision_id, agent, decision_type, stage: identity|duplicate|
  validate|authorize|apply|adapter, reason}
- `decision.applied` {decision_id, agent, decision_type, granted_by?, world_events}
- `world.event` {event_id, kind, source: decision|scheduled}
- `kernel.anomaly` {where, detail} — a raising agent hook, or extra/stray resolver rulings

## The town society

World dynamics constants live in `town/state.py` as module-level UPPERCASE values — round
numbers, easy to tweak.

### state.py

- `ResourceKind` (StrEnum): `ambulance, rescue_crew, fire_engine, repair_crew, supply_truck`
- `MissionKind` (StrEnum): `collapse_rescue, fire, medical_surge, infra_repair`
- `MissionStatus` (StrEnum): `open, resolved, failed`
- `District`: `id, name, road_blocked: bool`. Six districts: `old_town, harbor,
  hospital_district, market, residential_north, industrial`.
- `Mission`: `id, kind, district_id, severity (1-5), lives_at_risk, spawned_tick,
  deadline_tick, required: dict[str, int], assigned: dict[str, int], progress: float,
  status, priority: int = 0, resolved_tick: int | None = None`
- `ResourcePool`: `kind, total, available`
- `PendingArrival`: `due_tick, mission_id, resource, qty` (road-blocked dispatch delay);
  also used for repair crews returning.
- `TownState`: `tick, seed, districts, missions, pools, pending: list[PendingArrival],
  timeline: list[TimelineEntry], panic: float, lives_saved: int, lives_lost: int,
  next_mission_no: int` + `to_dict()` (canonical, sorted) used by `world_state`.
- `new_town(seed: int) -> TownState`: pools `{ambulance: 6, rescue_crew: 5, fire_engine: 4,
  repair_crew: 3, supply_truck: 4}`; precomputed timeline via `rng_for(seed, "timeline")`:
  main quake at tick 0 spawns 4-6 missions across districts; aftershocks around ticks 8-12
  and 20-26 spawn 2-4 each; 1-2 road blockages with the quake/aftershocks. Mission
  `required` by kind, scaled by severity, e.g. collapse_rescue ⇒ rescue_crew + ambulance;
  fire ⇒ fire_engine (+ ambulance at severity ≥ 3); medical_surge ⇒ ambulance +
  supply_truck; infra_repair ⇒ repair_crew.

### events.py — world dynamics, applied in `scheduled_events` in this order

1. **Arrivals**: pending entries with `due_tick <= tick` land (assign to mission / return
   crew / unblock road).
2. **Progress & decay** (missions in sorted id order): staffing ratio = min over required
   kinds of `assigned/required`; `progress += 0.25 * ratio`. Each open mission loses
   `round(0.1 * severity * (1 + panic))` lives per tick (clamped at 0).
   `progress >= 1.0` ⇒ resolved: remaining `lives_at_risk` added to `lives_saved`,
   resources return to pools. `tick >= deadline_tick` ⇒ failed: remaining lives lost,
   resources return.
3. **Timeline**: spawn this tick's missions/blockages; panic `+0.05` per spawn.
4. **Fire spread**: a fire open ≥ 6 ticks gets `severity + 1` (max 5) and
   `lives_at_risk += 5`, once per mission.
5. **Panic decay**: `-0.02`, clamp `[0, 1]`. (`+0.1` on each mission failure, in step 2.)

Every change emits a `WorldEvent` (kinds: `mission_spawned, arrival, mission_progress,
casualties, mission_resolved, mission_failed, road_blocked, road_unblocked, fire_spread,
panic_changed`).

### decisions.py — registered handlers

- `dispatch {mission_id, resource, qty}`: pool→mission (or pending arrival with +2 ticks if
  the district road is blocked). Valid only if mission open, pool has qty, resource is in
  `required`. **No role envelope includes dispatch** — it enters the world only as an
  auction grant, which keeps negotiation load-bearing rather than decorative.
- `recall {mission_id, resource, qty}`: mission→pool.
- `set_priority {mission_id, priority 0-10}`: commander only.
- `repair_road {district_id}`: consumes a repair_crew for 3 ticks, then unblocks.
- `broadcast {message ≤ 280 chars}`: comms; panic `-0.1`.

### society.py

- `TownSociety`: agents `commander, medical, rescue, fire, infrastructure, comms`
  (role name == agent id). `build_view` returns a compact dict: open missions (id, kind,
  district, severity, lives_at_risk, deadline_in, required, assigned, progress, priority),
  pool availability, blocked districts, panic, totals. Role-scoping starts coarse
  (everyone sees the compact state) and tightens when LLM agents land.
- `is_over`: timeline exhausted and no open missions, or `tick >= max_ticks`.
- `TownResolver(name="auction")`: contested `RESOURCE_REQUEST` proposals
  (body: `{mission_id, resource, qty, urgency 1-10}`) sorted by
  `(mission.priority desc, severity desc, deadline asc, urgency desc, sender asc)`;
  grant while `pool.available` lasts ⇒ accepted ruling + granted `dispatch`; otherwise
  declined with a reason naming what outbid it, e.g.
  `"pool exhausted: ambulance granted to m3 (priority 8)"` — losers learn *why*.
  Everything else falls through to `DefaultResolver` behaviour.

### heuristics.py — the scripted arm (deterministic, observation-only)

- `CommanderScripted`: assigns `priority = min(10, severity * 2 + urgency_bonus)` to
  unprioritised missions (urgency_bonus 2 if deadline within 6 ticks); accepts escalations.
- `MedicalScripted, RescueScripted, FireScripted, InfraScripted`: for open missions of
  their kind (highest priority first), request unmet resources via `RESOURCE_REQUEST`;
  infra also `repair_road` for blocked districts. Escalate to the commander when a
  mission's deadline is within 4 ticks and staffing is below half.
- `CommsScripted`: `broadcast` when panic > 0.4.

### roles/*.yaml

`commander` (set_priority), `medical`/`rescue`/`fire` (recall), `infrastructure`
(recall, repair_road), `comms` (broadcast). Dispatch is auction-granted only.

## The LLM layer (`src/aftershock/llm/`)

LLM agents are ordinary `Agent`s: they see the same observations, emit the same typed
responses, and get the same rejection feedback as scripted agents. The engine cannot tell
the difference — which is what makes arms comparable. Everything here must be fully
testable offline via `MockProvider`; no test may require a network or an API key.

### provider.py — the single chokepoint for model calls

Every model call in the project goes through `Provider.chat` so cost accounting, retries,
and request shaping live in exactly one place.

```python
DASHSCOPE_INTL_BASE = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"

# (usd_per_1M_input, usd_per_1M_output) — first price tier; our prompts stay well under it
MODEL_PRICES_USD_PER_MTOK: dict[str, tuple[float, float]] = {
    "qwen3.5-flash": (0.10, 0.40),
    "qwen3.5-plus": (0.40, 2.40),
    "qwen3-max": (1.20, 6.00),
    "qwen-flash": (0.05, 0.40),
    "qwen-plus": (0.40, 1.20),
    "qwen-max": (1.60, 6.40),
    "qwen-turbo": (0.05, 0.20),
}

@dataclass(frozen=True)
class ChatResult:
    text: str
    usage: TokenUsage   # cost_usd computed from MODEL_PRICES (unknown model -> 0.0)

class Provider(Protocol):
    async def chat(self, *, model: str, system: str, user: str,
                   temperature: float, json_mode: bool = True) -> ChatResult

class QwenProvider:
    def __init__(self, api_key: str | None = None,        # default: env DASHSCOPE_API_KEY
                 base_url: str = DASHSCOPE_INTL_BASE,
                 timeout_s: float = 45.0, max_retries: int = 2,
                 transport: httpx.AsyncBaseTransport | None = None) -> None
        # missing key -> ProviderError at construction with a friendly message
    # POST {base_url}/chat/completions, Authorization: Bearer <key>.
    # json_mode=True adds response_format={"type":"json_object"} and
    # "enable_thinking": false, and sets no max_tokens (DashScope JSON-mode rules;
    # the word "JSON" in the prompt is the contract's job, asserted here defensively).
    # The one exception: chat(max_output_tokens=N) sends "max_tokens": N. Only the
    # budgeted live pilot passes it (llm/budget.py); without it the body is unchanged.
    # Retries on 429/5xx/timeouts with exponential backoff (0.5s, 1s, 2s);
    # exhausted retries raise ProviderError. transport is injectable for tests
    # (httpx.MockTransport).

class MockProvider:
    def __init__(self, script: list[str] | Callable[[str, str, str], str]) -> None
        # returns scripted texts in order (or callable of model/system/user);
        # fabricates plausible TokenUsage (len//4 tokens) with real cost math;
        # records every call as (model, system, user) in .calls
```

### parse.py — tolerant, strict-enough output parsing

```python
class LLMDecision(BaseModel):   # extra="ignore" on all three
    decision_type: str; params: dict[str, Any] = {}; rationale: str = ""
class LLMProposal(BaseModel):
    kind: str; recipient: str | None = None; body: dict[str, Any] = {}
class LLMResponse(BaseModel):
    proposal_id: str; accept: bool; note: str = ""
class LLMOutput(BaseModel):
    decisions: list[LLMDecision] = []; proposals: list[LLMProposal] = []
    responses: list[LLMResponse] = []

class LLMParseError(Exception): ...   # carries a short reason

def parse_llm_output(text: str) -> LLMOutput
    # strip markdown code fences; extract the first balanced {...} block;
    # json.loads; validate. Unknown decision_types/kinds pass through —
    # the registry/engine rejects them with reasons (that IS the feedback loop).
```

### digest.py — bounded observations for small-context models

```python
def sanitize(text: str, cap: int = 200) -> str
    # for any agent-authored text spliced into another agent's prompt:
    # strip <| ... |> control sequences and backticks, collapse whitespace,
    # neutralise leading "system:"/"assistant:"/"user:" prefixes, cap length.

def render_observation(obs: Observation, max_missions: int = 12) -> str
```

Deterministic compact text, bounded size regardless of world size. Sections, in order:
`TICK`/`PANIC`, `POOLS` (one line), `BLOCKED` districts, `MISSIONS` — open missions as a
fixed-width table (id, kind, district, sev, lives, deadline_in, priority, staffing
"assigned/required" per resource) sorted by (priority desc, deadline asc, id) and capped
at `max_missions` with a `(+N more)` suffix; `YOUR INBOX` — proposals with sanitized
bodies/notes; `RULINGS` on your past proposals (sanitized reasons); `REJECTED LAST TICK`
— each with its reason, prefixed "do not repeat these"; allowed decision types last.

### contract.py — the shared output contract appended to every system prompt

```python
def decision_contract(allowed: tuple[str, ...],
                      decision_docs: dict[str, str],
                      proposal_docs: dict[str, str]) -> str
```

Renders: the exact output JSON schema (`{"decisions": [...], "proposals": [...],
"responses": [...]}` with field names matching parse.py), one usage line per allowed
decision type (from `decision_docs`), one per proposal kind (from `proposal_docs`), and
the hard rules: output ONLY a JSON object; use exact ids exactly as they appear in the
observation (mission ids like "m3", resource names, proposal ids) and never invent ids;
answer every proposal in YOUR INBOX via "responses"; resources are granted only through
resource_request proposals, not dispatch decisions; keep each rationale under 25 words.
Must contain the word "JSON" (DashScope json_mode requirement) — pinned by a test.

**Protocol-versioned addressing.** `decision_contract`, `build_role_tools`, `tool_contract`
and `build_llm_agents` take `protocol` (from `kernel/versions.py`, default
`PROTOCOL_CURRENT`; threaded from `build_arm(protocol=...)`). Under `PROTOCOL_LEGACY` every
prompt, contract and tool schema is the published one, byte-for-byte
(`tests/test_prompts_legacy_pin.py` pins SHA-256 digests captured before versioning).
Under the current protocol each proposal kind states its addressing rule, matching the
kernel's routing table:

| kind | `recipient` | tool schema |
|---|---|---|
| `resource_request` | null (arbitrated) | no `recipient` parameter |
| `info_share` | null = everyone, or one agent id (direct note) | optional, `enum` of ids |
| `escalation` | REQUIRED: who should act (the commander for command attention) | required, `enum` of ids |
| `task_handoff` | REQUIRED: the agent taking the task | required, `enum` of ids |

The JSON contract lists `Valid recipients:` (the roster minus the agent itself) and adds
the hard rule that a missing or unknown recipient is rejected and reported back in
RULINGS. The answer rule names the kinds that take a reply (escalation, task_handoff),
because the kernel rejects a reply to an info_share. The addition costs about 270–300
characters per role in JSON mode; in tool mode it is about 100 characters of contract
plus about 200 characters of tool schema. `tests/test_addressing_contract.py` checks
contract text, tool schema and adapter output against the routing table for each kind
and for each of {recipient omitted, valid id, unknown id}.

### agent.py

```python
class LLMAgent(Agent):
    def __init__(self, agent_id: str, role: RoleSpec, provider: Provider, contract: str)
    async def act(self, observation: Observation) -> AgentResponse
```

- `system = role.system_prompt + "\n\n" + contract`; `user = render_observation(obs)`;
  `model = role.model`, `temperature = role.temperature`, json_mode on.
- Maps `LLMOutput` into protocol types, assigning ids `f"{agent_id}-t{tick}-{i}"`
  (decisions) / `f"{agent_id}-t{tick}-p{i}"` (proposals) and forcing
  `agent_id`/`sender`/`responder` to itself. Under `PROTOCOL_LEGACY`, response entries
  whose `proposal_id` is not in the observation inbox are dropped and unknown proposal
  kinds are skipped silently (the published behaviour).
- Under the current protocol nothing is dropped silently. Recipient strings `"null"`,
  `"none"` and `""` (any case, whitespace-trimmed) become `None` and anything else
  passes through for the kernel to judge. A proposal with an unknown `kind`, or a tool
  call that names an unknown tool or whose arguments do not parse to an object, becomes
  an adapter `Rejection`; `pop_adapter_rejections()` returns it once (the list is reset
  at each `act`). The id is the one the entry would have had, the type is
  `proposal`/`tool_call`, and the reason names the valid kinds. Replies to proposals
  that are not in the inbox are passed to the kernel, which rejects them with a reason
  the model sees in RECENTLY REJECTED.
- `input_record()` returns what the model was sent on the most recent call, as hashes
  only: `model`, `system_sha256`, `user_sha256`, `system_chars`, `user_chars`,
  `tools_sha256` (canonical JSON of the tool definitions, or null), `mode`
  (`json`|`tools`) and `seed`. It never includes prompt text, the endpoint or the key,
  and it is `None` before the first call.
- Provider or parse failure ⇒ `AgentResponse(error=<short reason>)`, with usage attached
  when the call succeeded but parsing failed. Never raises.
- **Unpriced models.** A model missing from the price table books `cost_usd = 0.0` in
  `TokenUsage` (frozen), but the ledger still records its tokens and `calls` per agent
  and per model. `provider.cost_report(totals)` adds `unpriced`, `cost_complete` and
  `priced_cost_usd`; an explicit price of 0 counts as priced. `bench.aggregate` sets
  `lives_per_dollar = None` (rendered `unpriced`, with a note naming the models) for any
  arm whose cost is incomplete. It never divides by a cost that leaves out unpriced
  usage.

### Town wiring

- `town/prompts.py`: `DECISION_DOCS` / `PROPOSAL_DOCS` dicts (one usage line each, e.g.
  `"set_priority": "set_priority {mission_id, priority 0-10}: rank a mission for the
  resource auction"`), plus `build_llm_agents(roles, provider) -> dict[str, Agent]`.
- Role YAMLs gain `system_prompt` (concise role briefs: who you are, your objective,
  your lane, when to escalate), `model` (`qwen3.5-plus` for commander, `qwen3.5-flash`
  for the five others), `temperature: 0.3`.
- CLI: `--arm society` builds LLM agents (friendly fail-fast if `DASHSCOPE_API_KEY` is
  unset); `--timeout` flag for agent_timeout_s (default 5.0 scripted, 45.0 society);
  new `aftershock smoke-llm [--model qwen3.5-flash]` makes one tiny JSON-mode call and
  prints the reply, token counts, and cost — the first thing to run when credits land.

## The benchmark (`src/aftershock/town/arms.py`, `src/aftershock/bench.py`)

The central claim of this project is measured, not asserted: on identical seeded scenarios,
does a structured society of cheap models beat (a) one flagship model doing everything and
(b) the same cheap models without a coordination protocol? Four arms, same worlds:

| arm | agents | model(s) | coordination |
|---|---|---|---|
| `scripted` | 6 heuristics | none ($0) | auction protocol |
| `solo` | 1 generalist | qwen3-max | none — single agent holds every capability |
| `swarm` | 5 specialists | qwen3.5-flash | none — direct dispatch, no proposals, no commander |
| `society` | 6 roles | qwen3.5-flash ×5 + qwen3.5-plus commander | full negotiation protocol |

Fairness rules: every arm runs the same seeds (identical worlds/timelines); cost and tokens
are recorded identically through the one provider chokepoint; the swarm is NOT handicapped —
it may dispatch directly (no auction round-trip), so a society win is attributable to
coordination, not crippled baselines; per-call timeouts may differ per arm (infrastructure,
not capability).

### town/arms.py

```python
ARMS = ("scripted", "solo", "swarm", "society")

@dataclass
class ArmSetup:
    world: TownState; society: TownSociety; agents: dict[str, Agent]
    registry: DecisionRegistry; roles: dict[str, RoleSpec]; resolver: Resolver
    default_timeout_s: float

def build_arm(arm: str, seed: int, provider: Provider | None) -> ArmSetup
    # scripted: existing six heuristics + TownResolver; provider unused; timeout 5.0
    # society:  existing six LLMAgents + TownResolver; timeout 45.0
    # swarm:    five LLMAgents (medical, rescue, fire, infrastructure, comms) from
    #           town/roles_swarm/*.yaml; DefaultResolver; timeout 45.0
    # solo:     one LLMAgent "solo" from town/roles_solo/solo.yaml; DefaultResolver;
    #           timeout 90.0 (flagship latency)
    # LLM arms with provider=None -> ValueError (CLI converts to the friendly exit-2 hint)
```

- `town/roles_swarm/`: five YAMLs, `model: qwen3.5-flash`, envelopes INCLUDE `dispatch`
  (+ recall; repair_road for infrastructure; broadcast for comms). Prompts: act directly
  on the world, no negotiation exists, watch pool availability — if the pool lacks units
  the decision is rejected with a reason. No mention of proposals.
- `town/roles_solo/solo.yaml`: `model: qwen3-max`, all five decision types allowed,
  prompt = a complete one-person incident-command brief (triage, dispatch, repair,
  public comms).
- `TownSociety` accepts an explicit roster (`agent_ids`/`role_of` driven by the roles
  mapping passed in) so the same society logic serves all rosters.
- `decision_contract` renders a decisions-only contract when `proposal_docs` is empty
  (schema shows `{"decisions": [...]}` only, plus a "do not emit proposals" rule).
  `town/prompts.py` gains `DECISION_DOCS_DIRECT` (dispatch documented as directly
  usable) for swarm/solo, alongside the auction-framed `DECISION_DOCS` for society.
- `cli.py run --arm` accepts all four arms and delegates wiring to `build_arm`.

### bench.py

Manifest-driven (default `bench/default.yaml`):

```yaml
ticks: 60
seeds: [11, 23, 37, 42, 57]
arms: [scripted, solo, swarm, society]
out: runs/bench
```

```python
def run_bench(manifest: dict, provider: Provider | None, out_dir: Path, ...,
              *, protocol: str = "current", on_conflict: str = "error",
              fresh: bool = False) -> list[dict]
    # Runs each (arm, seed) cell sequentially via build_arm + Engine (verified resume
    # below); each cell writes its full NDJSON run dir + summary.json
    # {arm, seed, ticks_requested, ticks_run, scores, cost, wall_s, models,
    #  world_digest, config_fingerprint, protocol_version}.
def aggregate(cells: list[dict]) -> dict
    # per-arm: n, mean & sample-sd of lives_saved, lives_lost, missions_resolved,
    # missions_failed, cost_usd, wall_s; lives_per_dollar = mean_lives/mean_cost
    # (omit for zero-cost arms); plus the per-seed paired table arm x seed -> lives_saved.
def render_markdown(agg: dict) -> str   # RESULTS.md: headline table + paired table
```

Cell summaries also carry `"tick_accounting_version"` next to `ticks_run` (absent ⇒ the
old `last_tick + 1` value).

CLI: `aftershock bench [--manifest PATH] [--arms a,b] [--seeds 1,2] [--ticks N]
[--out DIR] [--fresh] [--protocol current|legacy] [--overwrite-mismatched]` — flags
override the manifest; prints the markdown tables and writes `results.json` +
`RESULTS.md` to the out dir. LLM arms requested without `DASHSCOPE_API_KEY` ⇒ the
friendly exit-2 hint before any cell runs. `aftershock ablation` takes the same
`--protocol` and `--overwrite-mismatched`.

**Protocol.** `--protocol` (default `current`) is passed to both `build_arm`
(`protocol=policy.version`: prompts, tool schemas, adapters) and `Engine(protocol=policy)`,
recorded as `protocol_version` in each cell's run.json and summary.json, and is part of
the fingerprint. Reproducing a published 2026 result requires `--protocol legacy`.

#### Effective configuration and fingerprint (`src/aftershock/fingerprint.py`)

Every bench, ablation and repeat-seed cell (and every `runner.run_domain` run) records
at creation, in run.json, `effective_config` — the fully resolved configuration — and
`config_fingerprint`, the SHA-256 of its canonical JSON; the fingerprint is repeated in
summary.json. The configuration is built from an explicit allowlist:

| key | contents |
|---|---|
| `code` | `sha256` over the installed package's `*.py`/`*.yaml` (sorted relative paths; no git needed); `git_sha`/`dirty` when available — informational, excluded from the hash |
| `domain`, `scenario` | domain id + version; scenario pack id (+digest) or the synthetic generator name |
| `arm`, `controllers`, `prompts` | controller set; per agent the resolved class and kind (`scripted`/`llm`/`gated` with its wrappers and their ticks), and for LLM agents the model id, system-prompt SHA-256 (doctrine, contract and lessons included), tool-schema SHA-256, provider host label and protocol |
| `provider` | host label only (`dashscope-intl`, `openrouter`, `mock`, …) and the call timeout |
| `resources`, `playbook`, `flags` | resolved pool sizes; doctrine file SHA-256 + enabled; `society_tools`, `seed_sampler`, `contract_trim`, `doctrine`, `role_models`, intervention spec |
| `protocol`, `scoring`, `budget` | protocol version; scorer version ids; ticks requested + agent timeout |
| `seed`, `replicate`, `options` | engine seed; replicate index (repeat-seed cells); domain options |

Environment variables, API keys, tokens, endpoint URLs and absolute paths never enter
it: `effective_config` refuses secret-like keys, URLs and absolute paths. The output
directory, run id, wall-clock and run order are not part of it.

#### Verified resume and the conflict policy

`cell_state(cell_dir, expected_fingerprint)` classifies an existing cell:

| state | meaning | action |
|---|---|---|
| `absent` | no directory, or an empty one | run |
| `complete` | finalized (`ticks_completed`), our fingerprint, `verify_run_files` clean, summary parses with our fingerprint, summary `world_digest` = last recorded tick's digest | **reuse** (the engine does not run) |
| `partial` | our fingerprint, but not finalized or files inconsistent | clear and re-run |
| `corrupt` | unparseable run.json/summary.json, our fingerprint recoverable | clear and re-run |
| `mismatch` | a different fingerprint (any setting, the tick budget or the code changed) | raise `CellConflictError` |
| `legacy` | no fingerprint anywhere — a pre-fingerprint (archived) cell, or a damaged cell whose provenance cannot be established | raise `CellConflictError` |

Only `complete` is ever reused. `CellConflictError` names the directory and the
differing top-level configuration keys; archived evidence directories are legacy cells
and are never overwritten implicitly. `on_conflict="rerun"` (CLI
`--overwrite-mismatched`) replaces a `mismatch`/`legacy` cell instead. The arm is
built before the check (cheap: no engine run, no provider call) so its prompts and
controllers can be fingerprinted. The same kernel serves `run_bench`, both ablation
kinds and `run_repeat_seeds`.

#### One writer per cell

`run_bench`, both ablation kinds and `run_repeat_seeds` reserve every cell directory of
their plan together (`recorder.Reservation`) before the first one is inspected, and hold
them until the plan is done. The hold covers the resume check, any clearing, the run
(lent to its `Recorder`), the conformance check and `summary.json`. If another execution
holds any of the cells, the whole plan is refused with `DestinationBusy` (CLI: exit 1)
before a file is cleared or a provider is called; `--fresh` and `--overwrite-mismatched`
do not change that. Finished cells stay held, so the summaries a plan returns are the
ones on disk when it ends.

A stale cell is emptied in place (`fingerprint.clear_cell`): removing the directory would
remove the thing that is held. `run.json` is deleted last, so a clearing that is cut short
leaves a cell that is still recognised, unless its `run.json` was already unreadable (it
is then a `legacy` cell and is protected). If the directory is removed or replaced by hand
during a run, that run fails without writing a summary. `--fresh` empties the cells once all are held.
Nothing is cleared through a link. Plans that share an output directory but no cell run
side by side as before; the report files beside the cells (`results.json`, `RESULTS.md`
and the like) are written by the command after the plan and are not reserved. A plan
keeps one file descriptor open per cell; one too large for the process limit is refused
before any cell runs.

#### Run-id collision guards

`Recorder(..., exist_ok=False)` raises `FileExistsError` instead of truncating a
directory that already holds a run.json; the bench cell path (after the resume check)
and `run_counterfactual` use it. The check is made under a reservation of
the directory, so two recorders cannot both find it free. Counterfactual run ids are
`…-cf-{kind}[-{target}]-at{N}[-r{k}]-{hash}` (`town.counterfactual.counterfactual_tag`;
the hash covers kind, target, tick, params and replicate), so two branches of one
baseline never share a directory; repeat-seed cells are `{arm}-seed{seed}-r{k}`.

### Engine: rejection memory

`Engine(..., rejection_memory_ticks: int = 3)` — `Observation.rejections` carries the
agent's rejections from the last N ticks (most recent first, capped at 12 entries)
instead of only the previous tick, so small models stop re-attempting refused actions.
Applies to every arm identically.

## The observatory (`src/aftershock/web.py`, `src/aftershock/mcp_server.py`, `web/`)

The visual layer: a FastAPI server that replays recorded runs and streams live ones, a
React map UI, and an MCP spectator. The same server is the Alibaba Cloud deployment
artifact.

### Kernel plumbing (additive, determinism-preserving)

- `Engine(..., tick_listener: Callable[[TickRecord], None] | None = None)` — called after
  each tick is recorded; listener exceptions are swallowed (never kill the tick).
- `Recorder` writes a second sidecar `world.ndjson` — one canonical-JSON line
  `{"tick": N, "state": <society.world_state(world)>}` per tick. The engine already
  computes that dict for the world digest; pass it through, do not recompute.
  `load_run` returns it when present: `(manifest, ticks, worlds | None)`.
- `TownSociety.inject_event(kind, district_id) -> str` queues an external event
  (`fire | aftershock | road_block`); the queue is drained at the start of the timeline
  step in `scheduled_events`, spawning the corresponding mission/blockage with normal
  WorldEvents (kind `injected` in the payload provenance). Injections are recorded in
  the tick's events, so replays of live runs remain faithful.

### web.py

```python
def create_app(runs_root: Path, bench_root: Path | None = None) -> FastAPI
```

- `GET /api/runs` → `[{run_id, seed, arm, ticks, final_scores, cost}]` (scans runs_root,
  newest first). **run_id values are validated** (`^[A-Za-z0-9._-]+$`, no path
  separators) everywhere they appear in a path — path traversal must be impossible.
- `GET /api/runs/{run_id}` → manifest + final scores + n_ticks + has_world.
- `GET /api/runs/{run_id}/ticks?start=0&limit=50` → `{ticks: [...], worlds: [...] | null,
  total}` (paged, limit ≤ 200; tick records zipped with world states when present).
- `GET /api/bench` → parsed `results.json` files under bench_root (default
  `bench/results/`), newest first.
- `POST /api/live {arm, seed, ticks}` → `{live_id}`; runs the arm in an asyncio task.
  One live run at a time (409 if busy); `ticks ≤ 120`; LLM arms without
  `DASHSCOPE_API_KEY` → 503 with the friendly hint. The live run also writes a normal
  run dir under runs_root (so it becomes replayable).
- `WS /ws/live` → streams `{"type": "tick", "record": ..., "world": ...}` per tick, then
  `{"type": "done", "summary": ...}`; on connect mid-run, sends all buffered ticks first.
- `POST /api/live/inject {kind, district}` → 200; 404 when no live run; 422 on bad kind.
- `GET /api/live` → `{running, live_id, tick, arm, seed}`.
- Static: serve `web/dist` at `/` when it exists; otherwise `/` returns
  `{"hint": "run npm install && npm run build in web/"}`.

### mcp_server.py — the spectator

FastMCP (`mcp` SDK), stdio transport, name `aftershock`. Read-only over runs_root plus
one action that proxies to a locally running server:

- `list_runs()`, `run_summary(run_id)`, `get_ticks(run_id, start, limit ≤ 20)`
- `negotiation_feed(run_id, start=0, limit=30)` — flattened proposals/rulings with
  human-readable lines ("medical requested 2 ambulance for m3 — DECLINED: pool
  exhausted, granted to m2")
- `agent_story(run_id, agent_id)` — that agent's decisions, rationales, rejections, and
  proposal outcomes across the whole run
- `bench_results()` — parsed benchmark tables
- `inject_event(kind, district)` — POSTs to `http://127.0.0.1:8788/api/live/inject`;
  returns a clear error string when no live server/run exists
Same run_id validation as web.py.

### web/ — the map UI (Vite + React 18 + TS + Tailwind, no router)

Single-page observatory with a header scoreboard and three tabs:

1. **Map** (the star): SVG town — six fixed district blocks (old_town, harbor,
   hospital_district, market, residential_north, industrial), mission markers by kind
   with severity-scaled emphasis and a lives-at-risk countdown, staffing pips
   (assigned/required), blocked-road indicators, pending arrivals, a panic gauge, and a
   resource-pool sidebar. Right rail: the negotiation feed (grants green, pool-exhausted
   declines red with the winner named) and an agent inspector (click an agent chip →
   its decisions + rationales + rejections this tick).
2. **Bench**: bar chart (lives saved mean ± sd per arm) + cost/lives-per-$ table from
   `/api/bench`, with the honest-caveat footnote rendered from the data.
3. **Live**: start a run (arm/seed/ticks), follow via WS (auto-scrub to newest), and
   inject events (kind + district picker) — disabled states when the server lacks a key.

Replay transport: `/api/runs` picker + paged ticks; a scrubber (slider + play/pause +
speed) drives a cursor over the loaded timeline; all derived map state comes from
`worlds[cursor]` (no event-folding on the client). Runs without world data fall back to
feeds-only with a notice.

Aesthetic direction: emergency-operations-center — near-black slate, amber/signal-red
accents, phosphor-green for grants, monospaced numerals, restrained glow on active
missions; distinctive and calm, not a generic dashboard. Vite dev proxies `/api` and
`/ws` to `127.0.0.1:8788`. `npm run build` and `npx tsc --noEmit` must pass; a handful
of vitest specs cover the timeline reducer/selectors. `web/node_modules` and `web/dist`
are gitignored.

## Demo polish + compare mode (task #3 — `web/` evolution)

Refines the observatory for the submission video. **Pure `web/` work; zero engine or API
change** — determinism and every backend contract above are untouched (compare mode is
built entirely from data already served by `/api/runs/{id}/ticks`). Provenance: a Codex
(architecture) + Gemini (visual) review, synthesized in the CCG assessment. Governing
principle: the EOC concept stays; the *execution* moves from "AI UI-kit" to "mission-control
tool" without inventing a new aesthetic. Non-negotiable invariant from the UI spec above is
preserved: **all derived map state still comes from `worlds[cursor]` — no event-folding on
the client**, applied per-side in compare mode.

Decomposed into surfaces with **disjoint file ownership** for parallel execution. Phase A is
a serial foundation (it touches shared config); Phases B–F fan out; one integration seam
(`App.tsx`) is owned by the integration pass.

| Surface | Phase | Owns (exclusive write) | Exports / seam |
|---|---|---|---|
| **A · Tokens** | A (serial, first) | `tailwind.config.js`, `src/index.css`, `src/lib/palette.ts` (NEW) | semantic classes + `palette.ts` |
| **B · Compare core** | B | `src/components/CompareTab.tsx` (NEW), `src/lib/compare.ts` (NEW), `src/lib/usePlaybackClock.ts` (NEW) | `<CompareTab/>` |
| **C · Timeline helpers** | B | `src/lib/timeline.ts` (**additive only**), `src/lib/__tests__/compare.test.ts` (NEW) | `indexForTick`, `maxComparableTick`, `selectRunningCost` |
| **D · Scrubber** | B | `src/components/Scrubber.tsx` | event-marker props (additive, optional) |
| **E · Map richness** | B | `src/components/TownMap.tsx`, `src/components/MapTab.tsx` | mission popover, inject-pulse, `effects` prop |
| **F · Legend** | B | `src/components/Legend.tsx` (NEW) | `<Legend/>` |
| **Integration** | C | `src/App.tsx`, `src/lib/deeplink.ts` (NEW), 4th nav tab | wires B/D/E/F + URL; final density sweep |

### A — Design tokens (the foundation)

Today the palette is defined **three times**: `:root` vars in `index.css`, duplicated in
`tailwind.config.js`, then re-hardcoded as `bg-[#0a0e1a]` / `border-[#243047]` literals across
14 components. Collapse to one source:

- `index.css` keeps `:root` vars but as space-separated RGB channels
  (`--eoc-ground: 10 14 26;`) so Tailwind can apply `<alpha-value>`.
- `tailwind.config.js` maps semantic names onto them:
  `eoc.{ground,surface,raised,border}`, `signal.{amber,red,green,cyan}`,
  `text-eoc-{primary,secondary,dim}`.
- `src/lib/palette.ts` (NEW) — the single JS/SVG color source (mission-kind, status, and
  **arm** colors) so `TownMap`/`BenchTab`/`RunPicker`/`LiveTab`/`AgentInspector` stop
  redefining them. **Arm coding fixed here and used everywhere: `society = cyan`, the
  comparison baseline (swarm/solo) `= amber`** — drives compare mode's "good vs baseline".

DoD: `grep -rE '#[0-9a-fA-F]{6}' src --include='*.tsx'` returns nothing (all hex lives in
`palette.ts`).

### A — Type, density & effects style contract (applied within each surface's owned files)

Not a separate pass (would collide with every surface) — a **style contract** every executor
honours in the files it owns; integration sweeps stragglers.

- **Text floor for video (1080p capture):** DOM body/controls → `text-xs` (12px); labels →
  `text-[11px]`; metadata chips → `text-[10px]` floor; **delete every `text-[8px]`** (e.g. the
  `LiveTab` memory badge). 9px stays **only inside SVG** (`<text>` in `TownMap`).
- **Hierarchy by weight, not shouting:** values are heavier/larger than their labels
  (`text-sm font-semibold` value over a dim `text-[11px]` label). **Stop UPPERCASE +
  `tracking-widest` on body and values** — reserve it for section headers and the logo only.
- **Effects restraint:** `glow-*` and `animate-ping` only on **active/hovered** elements;
  scanlines on the **map surface only**, never the rails. `TownMap` and mission markers take
  an `effects: 'normal' | 'quiet'` prop; compare mode passes `quiet`.
- **Contrast:** promote "dim" text from `#475569` → `text-eoc-secondary` (`#94a3b8`); the old
  dim turns to mud under video compression.

### B/C — Compare mode (the centerpiece)

Side-by-side synced replay of two arms on the **same seed**. A 4th nav tab `COMPARE`
(so the video has a clean shot and a stable deep link).

- **State:** two independent `timelineReducer` instances (do **not** generalise the single-run
  reducer) + one shared compare controller `{leftRunId, rightRunId, cursorTick, playing, speed}`.
- **Shared *logical tick*, not array index** — arms differ in `total`/length. Additive
  selectors in `timeline.ts` (surface C):
  ```ts
  indexForTick(ticks, tick)        // exact match, else last record with t.tick <= tick
  maxComparableTick(a, b)          // min(last tick of each side)
  selectRunningCost(ticks, cursor) // Σ ticks[≤cursor].responses[].usage?.cost_usd ?? 0
  ```
  On every shared-cursor change, mirror into both: `dispatch{Left,Right}(SET_CURSOR,
  indexForTick(side.ticks, cursorTick))`.
- **One clock:** extract `usePlaybackClock(playing, speed, onTick)` (surface B); both the
  single-map `MapTab` timer and compare use it — **never two intervals**.
- **Delta strip** (top-center, the hero readout): `Δ lives saved`, `Δ lost`, `Δ panic`,
  `Δ open/resolved`, `Δ cost` — each `left − right`, large, colored by the winner; a single
  big **LIVES-SAVED** pair is the dominant element. Lives/panic from `worlds[idx]`; cost from
  `selectRunningCost`.
- **Differing lengths:** play stops at `maxComparableTick`; the shorter side **holds its final
  frame** (greyed "FINAL" chip) while the longer finishes. If a side is under-paged, pause and
  auto-load its next page (page size 100 for compare to avoid mid-run stalls).
- **Guard:** if either side `has_world === false`, refuse compare with a clear notice (two-map
  replay is only meaningful with world data).
- Compact run headers per side: `SOCIETY · seed 42 · T31` / `SWARM · seed 42 · T31`.

### Integration — Deep links (no router; History API only)

Wired in `App.tsx` via `src/lib/deeplink.ts` (NEW):

- `?run=<run_id>&t=<tick>` — select run, page until that logical tick is loaded, set cursor.
- `?compare=<arm|run_id>,<arm|run_id>&seed=<n>&t=<tick>` — resolve both (by arm+seed, or
  exact run_ids), load both, set `cursorTick`.
- Parse **after** `api.runs()` resolves. Reflect scrub/playback with **`history.replaceState`,
  throttled** (≥250ms) so 8× playback doesn't spam history. Must **preserve existing non-secret
  params** after the existing `token` scrub in `api.ts`.

### E/D/F — Richness (each small, independent)

- **Scrubber event markers** (D): colored ticks on the timeline from `TickRecord.events`
  (spawn/inject) + mission status transitions between adjacent `worlds` (resolve/fail);
  click → jump cursor.
- **Mission popover** (E): click a `TownMap` marker → required vs assigned, deadline,
  priority, requester (from `MissionState`).
- **Inject pulse** (E): highlight the injected district for ~2s when a tick's `events` contains
  an `injected`-provenance event.
- **Legend overlay** (F): dismissible map legend (mission kinds, status colors, arm coding);
  suppressed thereafter via `localStorage`. **No fake "booting…" animation** — it's the exact
  gimmick this pass removes.

### Performance

Two SVG maps are cheap (6 districts, few markers); the cost at 8× is React re-rendering both
every 125ms. `React.memo(TownMap)`, `useMemo` mission positions on `[world.missions]`,
`effects='quiet'` in compare, throttled URL writes.

### Definition of done

`npm run build` and `npx tsc --noEmit` clean; existing vitest specs green **plus** new
`compare.test.ts` (indexForTick/maxComparableTick/selectRunningCost across mismatched
lengths). No `#rrggbb` literals outside `palette.ts`. Single-run Map/Bench/Live behaviour
unchanged (compare is additive). Backend, determinism, and the `OBSERVATORY_TOKEN`/CORS
behaviour untouched. **Deferred (explicit non-goals for the video):** full sans-serif font
migration, mission-marker redesign, design-system migration of every last component.

## Recovery view (domain-aware replay — `web/src/components/recovery/`)

A fifth top-level tab that replays a recovery run in any domain from its evidence export,
next to Map, Bench, Live and Compare (which are unchanged).

**API (additive, `web.py`).** `/api/runs` rows gain `domain`, `scenario_id`, `controller`,
`controller_kinds` and `primary_metric` (`{name, unit, direction, value}`), read from the
manifest only (`replay.run_spec`; old Town manifests infer domain `town` and `lives_saved`).
The pre-existing `scenario` field keeps its meaning (the real-data pack block), which is why
the id is `scenario_id`. `controller_kinds` is the sorted set of seat controller kinds
(`scripted` / `llm` / `replay`; a wrapped seat reports what it wraps), or null when the
manifest does not describe its controllers. `GET /api/runs/{id}/evidence` serves
`evidence.export_run(run_dir, include_index=False)` in a threadpool (404 unknown run, 422
with a path-free message when the directory is not a readable run).
`GET /api/runs/{id}/views?tick=N` serves each seat's recorded observation for one tick from
`observations.ndjson` (`{available, ticks_recorded, omitted, ticks: {tick: {agent: {role,
digest, observation}}}}`); without `tick` it lists `ticks_recorded` and serves no view. The
recorded model input (`rendered`) is never served, and a run without the file returns
`available: false` with "this run was not recorded with observations" — a view is never
reconstructed from world state. The export's `verification` block carries the verifier's
`fixture` (`sha256`, `pinned`).

**What these routes will read and pass on.** `_validate_run_id` (every per-run HTTP route)
answers 404 for a run directory that holds a link to outside the served root: the id check
covers the directory, this covers the files read from inside it. The run list and the
replay resolver do not make that check.

The Recovery routes (`evidence`, `views`, `board`) are bounded in what they read, build and
send. A run whose files exceed `_RECOVERY_MAX_RUN_BYTES` (16 MiB; a study run is one to
two megabytes) is refused with 422, and so is a response that would exceed
`_RECOVERY_MAX_RESPONSE_BYTES` (8 MiB; the largest from a study run is about 0.2 MB).
`evidence` and `board` are derived once per state of the run's files and kept as encoded
bytes in a small store (keyed by each file's name, size and modification time; at most 16
entries and 32 MiB). The incident board has its own limits (`board.py`: 400 frames, 64
nodes and 128 links a frame, 4 MiB in all, a 1 MiB fixture), because a frame repeats every
entity and a small fixture could otherwise ask for a very large board; the order-release
reader refuses from entity counts before it draws a frame. Past a limit the board is
`available: false` ("the run is larger than an incident board draws"), never truncated.

All three routes pass their response through the same withholding (`_withhold`). What a
failing seat reported is free text written at run time (an exception message can name local
paths, an endpoint or model output): it is read from the run's `ticks.ndjson` and replaced
by a fixed marker wherever a value repeats it, whole or as the 160-character quotation
other records carry. An error text shorter than 16 characters is replaced only where it is
the whole of a value: replacing a word wherever it occurs would damage the record and hide
nothing. Path- and URL-like text is replaced in every string value: anything with a scheme;
absolute paths of one segment or more, including `//server/share`; paths from a home
directory (`~/x`, `~name/x`), from the current one (`./x`, `../x`) or from a variable
(`$HOME/x`, `${TMP}/x`; a name of any length that starts with a letter or underscore, so
`$5/order` is not one); Windows paths with a
drive, with either slash, or with a server (`\\server\share`). A slash after a word
character (`orders/tick`, `3/4`) is not a path. Keys are part of a record's shape: path- and
URL-like text is replaced in them too, an error text never is, and two keys that would be
rewritten to the same text are kept apart with a number, so no key of a response's schema is
renamed and no entry is dropped. Record pointers stay, so the text can be found in the run's
own files, and a scheduled silence is a fixed marker and is kept. A run with no failing seat
and no path in its records is served exactly as recorded (tested on every tick of a study
run). `views` adds `text_withheld`: when true, the digest beside a view is of the recorded
observation and not of the text displayed, and the page says so. The patterns do a bounded
amount of work at each position, and the search for seat error text has an allowance
(`_WITHHOLD_MAX_WORK`, in characters compared); a response that would exceed it is refused
with 422 rather than served unsearched. This is pattern-based: it removes the kinds of text
named here, not everything a run file could contain (a host name without a scheme, an
address, a name), so the observatory should serve only run directories its operator would be
willing to show. `aftershock export-evidence` is not affected and stays complete.

**UI.** Pure derivations live in `web/src/lib/recovery.ts` (owner lanes, scrubber markers,
per-tick filters, metric formatting, controller labels, comparability). Runs are grouped by
domain and every metric is printed with its unit. The scrubber reuses `usePlaybackClock`
and marks ownership changes (not default assignments), the first tick of each scheduled
silence, rejections and verifier findings of severity `safety`. Owner lanes show owner,
mechanism, initiator, authority start (change tick + 1) and work events by actor; where a
domain records only changes, the stretch before the first change is shown from that
change's `previous_owner` and labelled as such. Obligations show the verified class per
order, totals, the endpoint with its bounds, a SAFETY FAIL banner when `safety_pass` is
false and "Fixture: not pinned" with a caption mirroring the trust boundary in
`docs/enterprise-evidence.md`; a domain without a verifier says so and lists its own scores.
Compare shows two columns on one tick; runs of different domains are never placed on one
scale, and a paired difference appears only for the same domain, scenario and seed. Deep
link: `?recovery=<run_id>[&vs=<run_id>]&t=<tick>`. A `?run=` or `?compare=` link that
names a run of another domain than Town opens in Recovery instead (the Map and Compare views
draw a town and have nothing to draw for it). Colours come from palette tokens
(`OBLIGATION_CLASS_COLORS`, `MECHANISM_COLORS`, `RECOVERY_MARKER_COLORS`), always paired
with a text label.

**Incident board (simulator truth).** One bounded picture of the incident, supplied by the
domain. `aftershock.board.BOARDS` maps a domain id to a `"module:function"` path, like
`evidence.VERIFIERS`, so the shared layer imports no domain until a board is asked for.
Only `enterprise` registers one (`aftershock.enterprise.board:board_frames`); Town registers
nothing and keeps the Map tab as its picture. `board_for_run(run_dir)` reads `run.json` for
the domain and dispatches; a domain without a board, or a run missing the files its board
needs, gives `{board_version: 1, available: false, reason}` with fixed text. The board is a
reader of recorded files only: the enterprise board reads `world.ndjson` and `fixture.json`
and nothing else. It never builds or steps a world, never imports the engine and never
calls a provider. The same files always give byte-identical JSON. Document schema (version
1, domain-neutral):

```
{board_version: 1, available: true, scope: "simulator truth", note,
 columns: [{id, title}]                      # left-to-right flow order
 frames: {"<tick>": {nodes: [...], links: [...]}}}   # one per recorded tick, self-contained
node: {id, column, kind, label, state, tone, badges: [{text, tone}],
       meter: {value, max, label} | null, lines: [str]}
link: {from, to, label, tone}
kind ∈ counter | gate | dependency | work | sink | fact    (rendering hint only)
tone ∈ ok | warn | bad | neutral | info                     (the only colour vocabulary)
```

Frames are keyed by the world row's `tick` (the state's own `tick` field already names the
next tick). The enterprise board shows these columns: recovery work (state, progress against
required ticks, slots held, the owner on the recorded ownership ledger, and what verifying
the item changes), trust anchors (impaired / restored / healthy at that tick), orders waiting
(waiting, overdue = waiting past deadline, held, quarantined, not yet arrived), release routes
(enabled, approved, capacity, releases this tick and in total, unsafe-route releases, and the
dependency with its state at that tick), released, and findings (topic, publisher, tick,
verified; lists shown as counts). A route that is approved while its anchor is impaired has
tone `bad`: that is the stale-playbook failure. The board copies no digests. The Released node
keeps three counters apart and never adds them up: unsafe-route releases (`safe == false`),
must-hold orders released, and unauthorized dispatches (`authorized == false`). The offline
verifier counts prohibited releases per order and requires a receipt, so a sum would be a
third number that matches neither. On a clean run and on the obsolete-playbook-trusted run
the unsafe-route count equals the verifier's prohibited count. A must-hold order released
through a safe route makes them differ, and `tests/test_board.py` pins that case. The
authoritative count of prohibited releases is the offline verifier's, shown in the
verified-obligations panel; the board shows world state.
`GET /api/runs/{id}/board` serves `board_for_run` in a threadpool (404 for an unknown id or
traversal, 422 with a fixed path-free message when the files cannot be read).
`IncidentBoard.tsx` renders the frame for the scrubbed tick (the latest recorded tick at or
before it) at the top of the main column, above owner history, and one compact board per
side in compare mode. Nodes are cards with state, badges and a meter. Links are SVG
connectors and are also written on each card as text. A node whose state or badges changed
since the previous recorded tick is outlined. The header always shows the `scope` and `note`,
and the seat view panel remains the place for what a seat actually saw. Tones map to
`BOARD_TONE_COLORS` in `palette.ts`. When `available` is false nothing is rendered.

## Mission Control map (Map-tab redesign — submission polish)

Reskins the **Map tab only** into a "Mission Control / EOC" command-center: an
operations map that sells a real disaster-response surface in the first five seconds,
with the negotiation/contention the project's core differentiator made *visible on the
map*. **Pure `web/` work; zero engine, API, type, or determinism change.** Picks up the
"mission-marker redesign" that task #3 explicitly deferred. Provenance: CCG (Claude +
Codex + Gemini) decision, synthesized in `.omc/plans/mission-control-redesign.md`; the
runnable mockup is `.omc/mission-control-prototype/` (rendered styles in `rendered/`).

**Decision (committed, not switchable):** the **③ Tiles** map — a schematic geographic
backdrop (water / road grid / district zones) under the *existing rich* mission markers —
**plus a contention overlay** (dashed "RPR CONTESTED" links between contesting districts +
halos on contesting pins during auctions) ported from the ① Sector prototype. One map
implementation; the real-NYC-Ida story stays on the Map with provenance intact.

**Marker richness is kept, not downgraded.** The prototype's pins are simpler than
production's `MissionMarker`/`MissionPopover` (progress arcs, staffing pips, the real-vs-sim
latency popover that *is* the Ida honesty receipt). The port adds the tile backdrop +
overlay *under/over* those markers; it does not replace them.

### Surfaces (disjoint file ownership; serial foundation then fan-out)

| Surface | Owns (exclusive write) | Seam / export |
|---|---|---|
| **A · Tokens** (serial, first) | `src/lib/palette.ts` (+`CONTENTION_COLOR`, `CONDITION_COLORS`), `src/index.css` (overlay keyframes) | new semantic tokens |
| **B · Map shared** | `src/components/mapShared.tsx` (NEW — extracted `MissionMarker`/`MissionPopover`/`DISTRICT_LAYOUT`/`MISSION_ICON_PATHS`/helpers) | imported by both maps |
| **C · Mission Control map** | `src/components/MissionControlMap.tsx` (NEW) | `<MissionControlMap/>` (same props as `TownMap` + `contest*`) |
| **D · Contention derivation** | `src/lib/contention.ts` (NEW), `src/lib/resources.ts` (NEW), `src/lib/__tests__/contention.test.ts` (NEW) | `deriveContention(tick, world)`, `RESOURCE_CODES` |
| **E · EOC shell** | `src/components/MissionControlShell.tsx` (NEW — header: CONDITION + lives counters), restyle within `MapTab.tsx` | wraps current `MapTab` data flow |
| **Integration** | `src/components/MapTab.tsx` (wires C/D/E; data flow unchanged) | — |

`TownMap.tsx` is **re-pointed to import from `mapShared`** (pure extraction, no behaviour
change) and is **otherwise untouched** — so **CompareTab's two `quiet` maps are provably
unaffected** (Map-tab-only scope is enforced by construction, not discipline).

### A — Tokens (freeze the contract palette; add only what's new)

The existing palette is **frozen**: `ARM_COLORS` (`society=#22d3ee` cyan, `baseline=#f59e0b`
amber), `MISSION_KIND_COLORS`, `STATUS_COLORS`, `PROVENANCE_COLORS`, and every `--eoc-*` /
`--signal-*` / `--text-*` value stay byte-identical — so **every other tab is pixel-identical
and the arm-color/provenance invariants are untouched.** The command-center *feel* is carried
by **structure** (header, condition state, tile backdrop, overlay, spacing/typography), not by
the prototype's ~2–3 % hue shifts. Additive only:

- `CONTENTION_COLOR = '#ffd24a'` — the prototype's `--caution` yellow, **distinct from baseline
  amber** so a contested link never reads as "the baseline arm". Used for the dashed link,
  arrowhead, label, and pin halo.
- `CONDITION_COLORS: Record<'red'|'amber'|'blue'|'green', string>` — maps onto the **existing**
  signals (`red→signal-red`, `amber→signal-amber`, `blue→signal-cyan`, `green→signal-green`);
  no new hues.

DoD gate unchanged: `grep -rE '#[0-9a-fA-F]{6}' web/src --include='*.tsx'` returns only
`palette.ts`. **Deferred (explicit, surfaced to Kenny):** adopting the prototype's *refined
global palette* (deeper surfaces + tuned signals incl. `society→#46b6f0`) across all four tabs
is a clean, separate opt-in — not done here.

### C — Mission Control map (tile backdrop + rich markers)

Same `viewBox`/coordinate system and `DISTRICT_LAYOUT` (the 2×3 grid from `mapShared`); same
mission-position memo (`useMemo` on `[world.missions]`). Adds **under** the markers a static,
animation-free backdrop layer: water rect (harbor), a faint road grid, and per-district zone
outlines — schematic, not cartographic (no lat/lon; geometry is the existing fixed grid). The
markers, popover, pending-arrival badges, inject-pulse, and the `effects:'normal'|'quiet'`
contract are reused verbatim from `mapShared`. Props = `TownMap`'s props **+** optional
`contest?: ContentionResult` (renders nothing when absent → identical to TownMap if unused).

### D — Contention overlay (100 % derived from existing tick data; no engine change)

The auction lives in `town/society.py`: resource requests are grouped by resource, winners get
`ProposalRuling{accepted:true, decided_by:'kernel:auction', reason:''}`, losers get
`accepted:false, reason:'pool exhausted: <res> granted to <mN> (priority p)'`. So per the
current tick (no history):

```ts
deriveContention(tick, world):
  byId = { proposal_id → proposal } over tick.responses[].proposals   // same map NegotiationFeed builds
  for ruling in tick.rulings where decided_by === 'kernel:auction' AND NOT accepted:
    p = byId[ruling.proposal_id];  if p?.kind !== 'resource_request' continue
    res = p.body.resource;  loserMid = p.body.mission_id
    winnerMid = ruling.reason.match(/granted to (.+?) \(priority/)   // the SPECIFIC winner this loser lost
    if no winnerMid continue                                        // "has N available" = empty pool, nothing to link
    loserDist = world.missions[loserMid]?.district_id; winnerDist = world.missions[winnerMid]?.district_id
    if either district missing (injected mission) continue
    contestMap.add(loserMid); contestMap.add(winnerMid)             // both endpoints get the halo (matches prototype)
    if loserDist !== winnerDist: pairs[loserDist→winnerDist].resources += res   // group per axis
```

Render: dashed animated `RPR CONTESTED` link (district-center → district-center, CSS
`stroke-dashoffset` only, `prefers-reduced-motion`-safe, **suppressed in `quiet`**), midpoint
resource-code badge (`RESOURCE_CODES`: ambulance→AMB, rescue_crew→RSC, fire_engine→ENG,
repair_crew→RPR, supply_truck→SUP), and a `CONTENTION_COLOR`-colored halo on contesting pins.
Multiple resources contested along the same loser→winner axis collapse into one link + one
combined badge (`AMB+RSC CONTESTED`) rather than stacking. Link
endpoints anchor to the **memoized mission/district positions** (fixed grid — no
ResizeObserver/DOM-measure; the prototype's measure loop is replaced with precomputed centers).

### E — EOC shell + condition state

A presentational `MissionControlShell` header above the existing three-column body:
brand + **CONDITION** chip + **lives saved / lost / active(open) / at-risk** counters + the
run identity (`seed-N · ARM` + LIVE chip) — all read from the *current* `world`/`runs`, no new
state. Condition (ported from prototype `conditionFor`):

- **RED** — any open mission with `deadline_tick − tick ≤ 2`, or `panic ≥ 0.6`.
- **AMBER** — any open with `deadline_tick − tick ≤ 5` or `severity ≥ 4`, or `panic ≥ 0.3`.
- **BLUE** — any open missions remain. **GREEN** — none open.

Left rail (RunPicker/PanicGauge/ResourcePoolSidebar), right rail (NegotiationFeed/
AgentInspector), RealityStrip footer, Scrubber, AarDrawer: **reused as-is** — they already
consume the `eoc.*`/`signal.*` tokens, so they sit under the new band/map unchanged (same
props, data, semantics). The left-rail "Totals" block is dropped (saved/lost now live in the
band). A denser per-prototype rail restyle is a deferred follow-up, not part of this MVP.

### Preserve (non-negotiable) + DoD

`palette.ts` single `#rrggbb` source; **RealityStrip + DataChip + ProvenancePanel honesty**
(REAL/MAPPED/INFERRED/SYNTHETIC, grey-real-vs-arm baseline, never-fabricated null latency,
always-visible caveat line) intact and first-class on the Map; the popover's real-vs-sim
latency lines + INFERRED badge **kept**; `WorldState`/`MissionState`/`TickRecord` shapes and
all `dispatch` actions unchanged; scrubber + tabs semantics survive; `CompareTab` untouched.
DoD: `npx tsc --noEmit` clean · `vitest run` green (existing specs **+** new
`contention.test.ts` for the derivation, incl. an injected-mission and a no-proposals tick) ·
`npm run build` · 1080p screenshot parity vs the rendered prototype on a synthetic run **and**
the NYC-Ida path with provenance visible · `aftershock verify --seed 42 --ticks 60` as a guard
(must stay green — frontend-only, so it cannot regress). Promotion: build+verify → **k12
staging** → explicit Kenny approval → **Alicloud prod**.

## Real-data scenario packs (task #4 — engine/data + observatory)

Run the existing agent society on scenarios compiled from **real open incident data**, with
real response latency as the on-screen baseline. Distinct from task #3 (arm-vs-arm compare,
same synthetic seed, `8047d54`): this is **sim-vs-reality** — real demand arrival, real
first-on-scene times, simulated outcomes. Research provenance: 14 datasets adversarially
verified 2026-06-11 (live API fetches, exact row counts) in
`.omc/research/open-datasets-compare-mode.md`. Folded here from `docs/SCENARIOS.md` (deleted
in the same commit — one spec copy at all times).

### UX contract (CCG tri-model review, 2026-06-11 — authoritative for Phase S4)

A Claude–Codex–Gemini UX review approved the spec and pinned 8 deltas; the surface table below
already encodes them. The principle: **credibility through transparency, not complexity through
labels.**

1. **District-name override is P0 and swaps immediately** — showing "OLD TOWN" during a real-NYC
   demo breaks credibility in 3 seconds.
2. **RealityStrip is scenario-level, never arm-level.** MapTab: one strip as a map *footer above
   the Scrubber*. CompareTab: **one shared band under the existing `DeltaStripView`** comparing
   *both* arms' sim latency against the *single* real baseline — **not** per-`SidePanel` (that
   double-renders the same grey number and implies two realities). Render only when both arms
   share the scenario; suppress otherwise.
3. **Honesty is always-visible, not click-only.** Always shown: the per-pack caveat line + a tiny
   inline provenance summary (`REAL demand · REAL latency · INFERRED lives`). The full
   source/license/mapping table + 4-badge grid live behind the `DATA` chip (deep dive only).
4. **Short caveat copy.** RealityStrip sub-caption is **"Same real demand; simulated dispatch &
   travel differ."** (replaces the 83-char "directionally comparable…" line, which judges won't
   read). The per-pack Invariant-4 caveat lines are unchanged (they are the data contract).
5. **Two badge tiers, neutral colors.** Solid fill = `REAL` (ground truth); ghost/dotted border =
   `MAPPED/INFERRED/SYNTHETIC`. `INFERRED` is a border-only ghost badge so it never reads as an
   *error*. Mono 9px. Provenance badges stay **out of the arm-color space** — amber already = the
   baseline arm and cyan = society; reusing them would collide on the very RealityStrip that pairs
   grey-real vs arm-color-agent. The hazard chip alone carries a signal accent (REAL) vs dim (SYN).
6. **Scenario select auto-prefills ticks and de-emphasizes the ticks input** — a presenter never
   reasons about tick counts mid-demo.
7. **Hazard chips dim in RunPicker rows, stronger only in the selected-run / header context** —
   no equal-weight stamping of every row.
8. **Mission-popover real-vs-agent latency lines are KEPT** (operator decision, against the
   reviewers' "defer" suggestion) — built with care for the popover's already-dense small SVG text
   (`TownMap.tsx` `MissionPopover`): the two lines + INFERRED ghost-badge must stay legible at
   1080p capture, so the popover height math must grow and the lines use the same 9px mono.

### Invariants (non-negotiable)

1. **No engine vocabulary change.** `MissionKind`, `ResourceKind`, district ids, dynamics,
   scoring are untouched. Real incident types map onto the existing four mission kinds *in the
   compiler*, and the mapping is published as provenance. (All-hazards vocabulary refactor is
   deferred — see "Deferred".)
2. **Determinism preserved.** The compiler runs **offline** and emits a versioned JSON artifact
   committed to the repo. The engine never touches the network. Same pack + same seed + same
   decisions = same outcome, byte for byte. `aftershock verify` must pass with `--scenario`.
3. **Bench fairness.** Scenario packs are demo/observatory surfaces only. `aftershock bench` and
   `bench/default.yaml` refuse scenario packs; the published 4-arm results stay synthetic-seed
   only. (Same spirit as the lessons-only-for-society guard in `build_arm`.)
4. **Honesty labels are part of the contract, not polish.** Every scenario surface carries the
   field-provenance markers (REAL / MAPPED / INFERRED / SYNTHETIC) and a caveat line drawn from a
   fixed approved set, **chosen per pack so it never claims a category the pack's
   `field_provenance` does not support**:
   - dispatch packs (SF, NYC): *"Demand: real · Latency baseline: real · Lives & outcomes:
     simulated model."*
   - hazard-only packs (Türkiye): *"Hazard timing: real · Demand & outcomes: simulated model."*
   Never claim agents are compared against real responders' *outcomes*.
5. **Sequencing.** Phase-S4 gate is satisfied by `8047d54` — S1–S6 are parallel-startable. S1–S3
   touch only Python/`Dockerfile`/`scenarios/`; S4 touches `web/src/**` per the surface table.

### The scenario pack (`scenarios/<id>/scenario.json`)

One self-contained JSON artifact per scenario, validated by pydantic models in
`town/scenario.py`. Canonical example (`nyc-ida-2021`, abridged where marked):

```jsonc
{
  "format_version": 1,
  "id": "nyc-ida-2021",                      // ^[a-z0-9][a-z0-9-]*$, dir name == id
  "name": "Hurricane Ida — NYC, night of 2021-09-01",
  "hazard": "hurricane_flood",               // free label: earthquake|hurricane_flood|storm|routine
  "adapter": "nyc",                          // which compiler adapter produced this pack
  "compiler_version": "<git rev of the compiler at emit time>",
  "config_sha256": "<sha256 of the adapter config YAML>",
  "tick_minutes": 12,                        // real minutes per tick (display + reference math)
  "window": { "start": "2021-09-01T18:00:00-04:00", "end": "2021-09-02T06:00:00-04:00" },

  // Canonical district ids are POSITIONAL SLOTS — the SVG map layout keys off them.
  // Packs override display names; `members` documents the real zoning.
  "districts": [
    { "id": "old_town",          "name": "Manhattan",      "members": ["M1", "M2"] },
    { "id": "harbor",            "name": "Staten Island",  "members": ["S1", "S2"] },
    { "id": "hospital_district", "name": "Bronx",          "members": ["B1", "B2"] },
    { "id": "market",            "name": "Brooklyn West",  "members": ["K1", "K2"] },
    { "id": "residential_north", "name": "Queens",         "members": ["Q1", "Q2"] },
    { "id": "industrial",        "name": "Brooklyn East",  "members": ["K3", "K4"] }
  ],

  "pools": {                                  // feeds ResourcePool(kind, total, available)
    "ambulance":   { "size": 4, "basis": "calibrated", "note": "no EMS unit counts in 76xm-jjuj; calibrated against held_indicator saturation" },
    "rescue_crew": { "size": 3, "basis": "calibrated", "note": "no real analog; synthetic default" },
    "fire_engine": { "size": 3, "basis": "observed",   "note": "engines_assigned p75 in window (8m42-w767)" },
    "repair_crew": { "size": 3, "basis": "calibrated", "note": "no real analog" },
    "supply_truck":{ "size": 3, "basis": "calibrated", "note": "no real analog" }
  },

  "timeline": [                               // exact TimelineEntry shape, sorted by tick
    // tick = floor((received − window.start) / tick_minutes): 21:04:11 → tick 15
    { "tick": 15, "kind": "mission", "mission_kind": "medical_surge",
      "district_id": "residential_north", "severity": 4, "lives_at_risk": 16 },
    { "tick": 17, "kind": "blockage", "district_id": "residential_north" }
  ],

  "field_provenance": {                       // drives the REAL/MAPPED/INFERRED/SYNTHETIC badges
    "tick": "real", "district_id": "real", "mission_kind": "mapped",
    "severity": "mapped", "lives_at_risk": "inferred", "blockage": "synthetic"
  },

  "mapping": {                                // the semantic decisions, published verbatim
    "version": "nyc-v1",
    "mission_kind": { "EMS severity 1-3 medical": "medical_surge",
                      "Fire incident_classification Structural Fires": "fire",
                      "NonStructural/utility": "infra_repair",
                      "rescue classifications + water rescue": "collapse_rescue" },
    "severity_rule": "EMS code 1-2→5, 3→4 (codes 4-8 excluded by filter); Fire by units-assigned quantile",
    "lives_rule": "LIVES[kind][severity] lookup table vNYC-1 (inferred field)"
  },

  "sampling": {                               // no silent caps — say what was dropped
    "method": "stratified by (tick-bucket, mission_kind)",
    "sample_seed": 4636,                      // compiler-only RNG; recorded, not engine rng_for
    "kept": 16, "total": "<post-filter incident count, computed by the adapter>",
    "filter": "severity codes 1-3 OR Fire structural/rescue; boroughs only (CW/X1 dropped)"
  },

  "source": [                                 // one entry per upstream dataset
    { "dataset": "EMS Incident Dispatch Data", "provider": "FDNY via NYC Open Data",
      "dataset_id": "76xm-jjuj",
      "query_url": "https://data.cityofnewyork.us/resource/76xm-jjuj.json?$where=...",
      "fetched_at": "2026-06-11", "rows_fetched": 2003,
      "license": "NYC Open Data terms (no formal license)", "license_url": "https://opendata.cityofnewyork.us/overview/",
      "attribution": "FDNY via NYC Open Data" },
    { "dataset": "Fire Incident Dispatch Data", "provider": "FDNY via NYC Open Data",
      "dataset_id": "8m42-w767",
      "query_url": "https://data.cityofnewyork.us/resource/8m42-w767.json?$where=...",
      "fetched_at": "2026-06-11", "rows_fetched": 2022,
      "license": "NYC Open Data terms (no formal license)", "license_url": "https://opendata.cityofnewyork.us/overview/",
      "attribution": "FDNY via NYC Open Data" }
  ],

  "reference": {                              // the reality baseline (only what the data proves)
    "missions": {                             // keyed by TIMELINE INDEX of the mission entry
      "0": { "received": "2021-09-01T21:04:11-04:00",
             "first_on_scene": "2021-09-01T21:19:53-04:00",
             "latency_s": 942 }               // null first_on_scene/latency when no unit arrived
    },
    "aggregates": {                           // computed over the FULL filtered window, not sample
      "mean_latency_s": 948,                  // mean AND median both emitted (Ida figures are MEANS)
      "median_latency_s": "<computed>",
      "held_rate": 0.165,
      "baseline_mean_latency_s": "<computed>", "baseline_median_latency_s": "<computed>",
      "baseline_held_rate": "<computed>",
      "baseline_note": "<adapter-computed calm window, stated explicitly, e.g. 2021-08-18/19>"
      // 538 s / 6.9 % normal-period figures are the 2012-10-15/16 pre-Sandy baseline — the NYC
      // adapter must compute an Ida-adjacent baseline rather than reuse them, and name the window.
    }
  }
}
```

**Index ↔ mission id.** Engine mission ids (`m1..`) come from a single shared counter, and live
injections consume it *before* that tick's timeline spawns (`town/events.py:217` drains
injections first; ids at `events.py:244`/`:288`). Timeline index → mission id is **not**
reconstructible by counting. The UI maps them by walking `mission_spawned` events in record order
and **skipping events whose payload has `injected: true`** (`events.py:274`); the nth non-injected
spawn is the nth mission entry in `timeline`. Injection-safe; normative for `reference.missions`.

Loader validation (pydantic, hard errors): district ids exactly the canonical six; pool kinds
exactly the five `ResourceKind`s, sizes 1–12; mission kinds in `MissionKind`; severity 1–5;
`lives_at_risk` 1–64; timeline sorted by tick; **last mission tick + max(`DEADLINE_TICKS`) (= 16)
≤ 120** (engine loop `while tick < max_ticks`, `kernel/engine.py:127`, `_MAX_TICKS_LIVE = 120`);
reference mission keys must index mission entries. The pack's SHA-256 (`pack_digest`) is computed
at load and stamped into the run manifest.

### The compiler (`src/aftershock/data/` — NEW package)

Offline CLI pipeline, one adapter per upstream dataset. Never imported by the engine.

```
aftershock compile-scenario --adapter sf --config src/aftershock/data/configs/sf-routine.yaml \
    --out scenarios/sf-routine-2018
```

Stages (shared skeleton, per the verified research mappings):

1. **Extract** — adapter-specific fetch (SODA query, CSV slice) → raw rows cached to
   `scenarios/<id>/raw/` (gitignored — add `scenarios/*/raw/` to `.gitignore`; for AFAD this is
   also a license requirement). Fetch metadata (`fetched_at`, `rows_fetched`, `query_url`) is
   recorded **once, at extract time**, into `raw/manifest.json`; Emit copies it verbatim. Tests
   use small committed fixture slices under `tests/fixtures/data/` — **tests never touch network**.
2. **Aggregate** — group unit rows to incidents; compute per-incident `received`,
   `first_on_scene = MIN(on_scene over units, nulls dropped)`, unit roster, zone, type, priority.
   Adapter gotchas live here and are unit-tested (SF: drop battalion junk B99/AMB/XXX, use
   `original_priority` not `final_priority`; NYC: filter by `valid_*_indc`, never use Fire
   `highest_alarm_level`).
3. **Discretize** — windows ÷ `tick_minutes` → ticks; zone→district lookup from config; type→kind
   mapping; severity rule; `LIVES[kind][severity]` lookup; blockage synthesis rule (or none);
   **deterministic stratified sampling** to `target_missions` (default 16) via
   `random.Random(sample_seed)` — compiler-only randomness, recorded in the pack. Pools from
   observed unit roster scaled by sampling ratio, clamped [2, 6], each marked
   `observed`/`calibrated` (`observed` only where the dataset actually counts units). Reference
   aggregates (mean **and** median, plus the named baseline window) over the **full filtered
   window**, not the sample.
4. **Emit** — `scenario.json` with sorted keys, stamped `adapter`/`compiler_version`/
   `config_sha256`, plus a per-pack human `README.md` (source, license, attribution, caveat line).

**Byte-identity scope:** recompiling from identical `raw/` + identical config hash is
byte-identical (golden test). Re-*fetching* is never byte-stable (SF refreshes daily, NYC
~quarterly) — which is why fetch metadata is frozen at extract time.

Sampling rationale: a real 12 h city window is 300–2,000 incidents; the society + pool model is
tuned for ~10–20 missions. Downscaling is stratified (preserves arrival-time distribution and kind
mix), seeded, and published (`kept`/`total`) rather than silent.

### Engine integration (single touchpoint)

- **`town/scenario.py` (NEW):** pydantic models + `load_scenario(path) -> ScenarioPack` +
  `town_from_scenario(pack, seed) -> TownState` (districts with display names from the pack, pools
  from the pack, timeline verbatim, counters zeroed). `state.py` is not modified.
- **`town/arms.py`:** `build_arm(arm, seed, provider, lessons=None, scenario: ScenarioPack | None
  = None)`; `world = town_from_scenario(scenario, seed) if scenario else new_town(seed)`
  (`town/arms.py:101`). `seed` keeps its meaning for every other `rng_for` stream and replay.
- **`cli.py`:** `aftershock run --scenario <id>` (resolves `scenarios/<id>/scenario.json`); with
  `--scenario`, `--ticks` defaults to `min(last timeline tick + 20, 120)` — an explicit
  under-budget `--ticks` is a hard error, not silent truncation. Same for `aftershock verify
  --scenario <id>` (two-run digest check). `bench` rejects `--scenario` (invariant 3).
- **Run manifest** (`run.json`) gains `"scenario": {id, name, hazard, tick_minutes, pack_digest,
  config_sha256, source, field_provenance, caveat_line, reference_aggregates}` — enough for the UI
  to render provenance without a second fetch. Absent for synthetic runs (UI treats absence as
  `SYN·QUAKE`).

Mission deadlines remain the `DEADLINE_TICKS` model constants — part of the outcome model, not the
data (at 12 min/tick, medical_surge's 8-tick deadline = 96 min, defensible). Live injection
(`/api/live/inject`) keeps working in scenario runs; injected events carry `injected: true`, and
the index↔id mapping above is injection-safe.

### Web API (`web.py` — additive)

- **`GET /api/scenarios`** — scans `scenarios/` (ids validated against `^[a-z0-9][a-z0-9-]*$`, same
  traversal-guard pattern as `_validate_run_id`), returns `[{id, name, hazard, tick_minutes,
  window, missions, sampling: {kept, total}, source: [{dataset, provider, license, attribution}]}]`.
  **Deliberately ungated** like every existing GET — only POST endpoints are token-gated.
- **`GET /api/scenarios/{id}`** — full pack including `reference` (the RealityStrip data source).
- **`POST /api/live`** — `LiveRunRequest` gains `scenario: str | None = None`, and `ticks` changes
  to `int | None = None` so the server distinguishes "omitted" (default 30 synthetic, `min(last
  timeline tick + 20, 120)` for scenario) from explicit 30. Unknown scenario id → 404. Pack loads
  server-side, passes to `build_arm`. Token gate unchanged. Manifest gains the scenario block.
- **`GET /api/runs`** — `_scan_runs` passes through compact `scenario: {id, name, hazard} | null`;
  `GET /api/runs/{id}` returns the full block.
- **Deployment:** `scenarios/` is committed and `COPY`d in the Dockerfile; no runtime network/env.

### Web UI (Phase S4 — surface table, UX-contract-applied)

Honors the task #3 style contract (text floor, hierarchy by weight, effects restraint) and its
token system; all colors via `palette.ts`. This table is the authoritative ownership map and
already folds in the 8 UX deltas above.

| Surface | Owns | What it does |
|---|---|---|
| **Trigger** | `LiveTab.tsx` (+`api.ts` additive) | SCENARIO select **above** the arm/seed/ticks controls: `SYNTHETIC QUAKE (seed N)` default + one entry per `/api/scenarios` (`IDA · NYC 2021 · 16 missions`). Selecting a real pack **auto-prefills ticks and visually de-emphasizes the ticks input** (delta 6). Seed still seeds the agents. POST includes `scenario`. Token flow unchanged. |
| **Badges** | `RunPicker.tsx`, `palette.ts` (additive), `types.ts`, `CompareTab.tsx` (additive) | Hazard chip: **dim in RunPicker rows**, **stronger in the run/side header** (delta 7). `SYN·QUAKE` (dim) vs `REAL·IDA NYC` (signal accent) from a new `palette.ts` hazard map. CompareTab renders its own per-side header inside `SidePanel` (`CompareTab.tsx:389`); add the chip there (or extract a shared `RunHeader` — implementer's choice). |
| **Provenance** | `ProvenancePanel.tsx` (NEW) | A `DATA` chip opens a **deep-dive** panel: source table (dataset · provider · license · fetched_at · query URL, monospaced, copyable), mapping version + rules verbatim, `config_sha256` + `compiler_version`, sampling line ("16 of N incidents, stratified, seed 4636"), and the field-provenance grid. **Badge tiers (delta 5): solid fill = REAL, ghost/dotted border = MAPPED/INFERRED/SYNTHETIC; neutral colors only (no amber/cyan).** Footer: attribution line(s) verbatim. The *summary* of honesty is NOT hidden here — see RealityStrip. |
| **Reality baseline** | `RealityStrip.tsx` (NEW) | **Scenario-level, one instance (delta 2).** MapTab: a **map footer pinned above the Scrubber**. CompareTab: **one shared band under `DeltaStripView`** comparing *both* arms' sim latency to the *single* real baseline — never per-`SidePanel`; render only when both sides share the scenario, else suppress. Content: REAL mean/median first-on-scene (grey, labeled **mean** or **median** to match the field) vs AGENTS mean **spawn→first-arrival** (`ticks × tick_minutes`, arm color) · held-rate pair where present · always-visible inline summary `REAL demand · REAL latency · INFERRED lives` + the pack caveat line (not dismissible) · sub-caption **"Same real demand; simulated dispatch & travel differ."** (delta 3, 4). Prefer a paired-bar chartlet (grey vs arm color) over raw numbers. |
| **Map names + popover** | `TownMap.tsx` (additive) | **P0 (delta 1):** district labels are hardcoded in `DISTRICT_LAYOUT` (`TownMap.tsx:26–32`, rendered `:396`); `world.districts[].name` reaches the frontend (`state.py:196`, `types.ts:5`) but the map ignores it. Change the label source to `world.districts[id]?.name ?? DISTRICT_LAYOUT[id].label` (geometry stays keyed by canonical id), so `nyc-ida-2021` renders "Manhattan" not "Old Town". **Mission popover (delta 8, KEPT):** two scenario lines `first on scene (real): 14 min` / `agents (sim): 24 min` from `reference.missions` via the injection-safe index map; `lives_at_risk` gets an `INFERRED` **ghost badge**. Grow the popover height math; keep 9px mono; verify 1080p legibility. |
| **Integration** | `App.tsx`, `MapTab.tsx` (mount edits) | Mounts the `DATA` chip in the app header (`App.tsx:165` area) and `RealityStrip` as the MapTab map-footer / the CompareTab shared band when `run.scenario` is present. Final density sweep. |

### Packs to ship

| Pack | Source (verified 2026-06-11) | Role | Ground truth |
|---|---|---|---|
| `sf-routine-2018` | DataSF `nuek-vuh3` (SODA, keyless, **PDDL**), 7.34 M rows | **MVP** — cleanest single source, builds the compiler | Real demand + real per-unit latency |
| `nyc-ida-2021` | NYC Open Data `76xm-jjuj` + `8m42-w767` (keyless); Ida window: 2,003 EMS incidents, 16.5 % held, **avg** 948 s (vs avg 538 s in 2012-10-15/16 normal window; adapter computes an Ida-adjacent baseline) | **Headline** — real disaster surge | Real demand + latency + held-rate |
| `tur-2023` *(optional, deferred)* | AFAD `apiv2/event/filter` + USGS ComCat/ShakeMap/PAGER for `us6000jllz` | On-theme showpiece — real M7.7→M7.6 doublet | Hazard only — demand/response synthesized; no `reference`, so RealityStrip does not render; caveat *"Hazard timing: real · Demand & outcomes: simulated model"* |

Licensing for `tur-2023`: AFAD has **no formal open license** — attribution required, **do not
commit/redistribute the raw catalog** (`raw/` gitignored). USGS products are US public domain
("Credit: U.S. Geological Survey"). SF/NYC mapping decisions (call-type → kind tables, severity
rules, null-handling) are in §2 of the research report — implemented as config YAMLs, not code.

### Testing & definition of done

- **Compiler:** unit tests per adapter against committed fixtures (no network); golden-file test
  (recompile from identical `raw/` fixture + config → byte-identical `scenario.json`); sampling
  determinism (same `sample_seed` → same `kept` set).
- **Pack loading:** pydantic rejection tests (bad district id, severity 0/6, unsorted timeline,
  unknown pool kind, reference key out of range, last-mission-tick + 16 > 120).
- **Engine:** `aftershock verify --scenario sf-routine-2018` passes (two runs, identical digests);
  scripted-arm e2e on a fixture pack resolves/fails missions and spawned count == `sampling.kept`;
  under-budget explicit `--ticks` errors; `bench --scenario` errors.
- **API:** `/api/scenarios` list + detail; `POST /api/live` unknown scenario → 404, valid →
  manifest scenario block + server-side ticks default when omitted; `/api/runs` carries the
  compact summary; path-traversal probes on scenario id → 404.
- **Web:** `npm run build` + `npx tsc --noEmit` clean; vitest for RealityStrip math
  (ticks×tick_minutes, null-latency), the injection-safe index↔mission-id map (with/without
  injected spawns), provenance badge rendering (2-tier), district-name fallback, **and the kept
  popover latency lines + INFERRED ghost-badge**; existing single-run and compare behaviour
  unchanged when `run.scenario` is null.
- **Docs:** README "Real-data scenarios" subsection with attribution lines; per-pack `README.md`
  committed alongside each `scenario.json`.

### Phasing & effort

All phases unblocked (task #3 merged). S1–S3 and S4 share no files.

| Phase | Scope | Files | Est. |
|---|---|---|---|
| **S1** | `town/scenario.py`, `town/arms.py`, `cli.py`, tests | engine-side only | 0.5–1 d |
| **S2** | compiler package + SF adapter + `sf-routine-2018` pack + fixtures | `src/aftershock/data/`, `scenarios/`, `.gitignore` | 1–2 d |
| **S3** | API endpoints + manifest plumbing + Dockerfile COPY | `web.py`, `Dockerfile` | 0.5–1 d |
| **S4** | UI per surface table (UX-contract-applied) | `web/src/**` | 1.5–2 d |
| **S5** | `nyc-ida-2021` (EMS+Fire join, computed baseline window) | adapter + pack | 1–2 d |
| **S6** *(deferred)* | `tur-2023` (AFAD+ShakeMap) | adapter + pack | 2–3 d |

This pass = **S1–S5** (headline: SF compiler + NYC Ida).

**Deferred (explicit non-goals):** all-hazards engine vocabulary (scenario-defined mission/resource
kinds, dynamics packs) — post-hackathon v2; live re-fetching of upstream data at run time (never —
invariant 2); scenario packs in `bench` (invariant 3); renaming injection kinds per hazard;
`tur-2023` pack (S6).

## Order recovery console (`src/aftershock/order_console.py`, web Orders tab)

One order-release incident, launched and played step by step. `?view=orders` opens the tab.

- **Two sources, one document.** `simulate(Settings)` runs the domain with scripted seats (seed 11)
  in a temporary directory that is removed. `recorded_replay(root, id)` reads one of the four live
  runs in `bench/live/order-release-pilot/`; ids come from a fixed table, never from a path.
- **The server owns the rules.** Each step carries the recorded state of the routes, the repair and
  the orders released, so the page only counts, words and draws. Before a document is returned, its
  counts must equal the run's outcome summary; otherwise `ReplayMismatch` is raised.
- **Silencing an agent** requests the same incident with that agent silent from the next step. The
  simulation is deterministic, so the steps already shown do not change (tested).
- **API, all ungated reads:** `GET /api/orders/run?repair=&backup=&playbook=&silent=&from_step=`,
  `GET /api/orders/recorded`, `GET /api/orders/recorded/{id}`. The settings span 3,288 incidents of
  about 0.15 s each. One is computed at a time, at most 8 requests are held for it and the next gets 503
  with `Retry-After`, replays are cached within 16 MiB, no model is called and nothing is stored.
- **Labels.** A recorded model run names its model and the seats it played, cannot be silenced, and
  shows the model's stated reasons. Scripted agents never show a reason.

## After-action reports and the memory loop (`src/aftershock/llm/aar.py`)

At the end of a society run, the flagship model writes the analysis — completing the
cost-tiered cognition story (flash workers → plus commander → max analyst) — and its
lessons feed the commander's next briefing, so the society learns across disasters.

### aar.py

```python
AAR_MODEL = "qwen3-max"

def build_run_digest(manifest: dict, ticks: list[TickRecord]) -> str
    # Deterministic compact text: final scores; per-mission outcomes (kind, district,
    # severity, spawned/resolved/failed tick, response latency, lives); negotiation
    # stats (requests, grants, pool-exhausted declines with winner/loser pairs);
    # per-agent rejection patterns; injected events. Bounded (< ~3500 chars).

async def generate_aar(run_dir: Path, provider: Provider,
                       model: str = AAR_MODEL) -> dict
    # load_run -> digest -> one json_mode chat -> validate against AAR_SCHEMA ->
    # write run_dir/aar.json (canonical JSON, includes "usage" with cost) -> return it.
    # AAR_SCHEMA (pydantic): headline (str), grade (one of A/B/C/D/F),
    # what_worked (list[str]), coordination_failures (list[str]),
    # key_moments (list[{tick: int, description: str}]),
    # lessons (list[str], MAX 5, each <= 140 chars, imperative voice).

def load_lessons(memory_path: Path, max_lessons: int = 5) -> list[str]
def append_lessons(memory_path: Path, run_id: str, lessons: list[str]) -> None
    # memory_path (default <runs_root>/memory.json): append-only
    # [{"run_id", "lessons"}]; load returns the most recent max_lessons,
    # each passed through llm.digest.sanitize (LLM-generated text re-entering
    # prompts is a self-injection surface — sanitize + cap is non-negotiable).
```

### Wiring

- `build_llm_agents(roles, provider, lessons: list[str] | None = None)` — when lessons
  are given, the COMMANDER's system prompt gains a final block:
  "LESSONS FROM PREVIOUS DISASTERS (apply where relevant):" + numbered lessons.
  Other roles unchanged. `build_arm(..., lessons=None)` passes through for the
  society arm only.
- **Fairness invariant: `bench.py` never passes lessons** — benchmark arms stay
  memory-free so paired comparisons measure architecture, not accumulated hints.
  The memory loop is measured by the dedicated episodes experiment instead.
- CLI:
  - `aftershock aar <run_dir>` — generate (or `--show` an existing) AAR.
  - `aftershock run --arm society --memory` — load lessons from `<out>/memory.json`
    before the run, and afterwards generate the AAR and append its lessons.
  - `aftershock episodes --n 5 --seed-base 100 [--out runs/episodes]` — N sequential
    society runs on seeds base..base+N-1 with AAR+memory between runs (episode 1 runs
    memoryless); writes per-episode run dirs + `episodes.json` + a markdown table of
    the lives_saved / cost trajectory. This is the "does the society learn?" experiment.
- Web: `GET /api/runs/{run_id}/aar` (404 when absent); `POST /api/live` accepts
  optional `"aar": true` — on completion the server generates the AAR, appends lessons
  to `<runs_root>/memory.json`, and the next live society run with `"memory": true`
  uses them. WS emits `{"type": "aar", "report": ...}` after "done" when requested.
- UI: an After-Action Report drawer on the Map tab (visible when the loaded run has an
  AAR): headline + grade badge, lessons, key moments as clickable tick-jump chips.
  Live tab: aar/memory toggles on the start form, "[aar] generating…/done" log lines.

## Doctrine and conformance (`src/aftershock/town/doctrine.yaml`, `town/conformance.py`)

Two-tier doctrine, mirroring real incident command: one shared **team playbook**
(coordination norms — the protocol written as doctrine) plus slim **role playbooks**
(specialist duties). The rules are simultaneously the *instruction* (injected into
system prompts) and the *yardstick* (checked deterministically against run records).
No LLM judging: every check is reproducible from the NDJSON by hand.

### doctrine.yaml

```yaml
team:
  - id: T1
    text: "Acquire resources only through auction requests — never attempt direct dispatch."
    arms: [society]
  - {id: T2, text: "Request only what a mission still needs — quantity at most required minus assigned.", arms: [society]}
  - {id: T3, text: "State urgency honestly: urgency above 8 only when severity >= 4 or deadline within 4 ticks.", arms: [society]}
  - {id: T4, text: "Answer every handoff or resource request addressed to you the tick it appears.", arms: [society]}
  - {id: T5, text: "Never resubmit a rejected decision unchanged within the next 3 ticks.", arms: [society, swarm, solo]}
  - {id: T6, text: "Do not duplicate a peer: never re-request a mission+resource granted this tick or last once requirements are met.", arms: [society]}
roles:
  commander:
    - {id: C1, text: "Set a priority for every new mission within 2 ticks of its spawn.", arms: [society]}
    - {id: C2, text: "Priorities set in the same tick must not invert severity-then-deadline order.", arms: [society]}
    - {id: C3, text: "Answer every escalation the tick it arrives.", arms: [society]}
  medical:
    - {id: M1, text: "Serve medical_surge missions in priority-then-deadline order: never request for a lower-priority surge while a higher-priority one has unmet needs you ignored that tick.", arms: [society, swarm]}
    - {id: M2, text: "Escalate any medical_surge under half-staffed with 4 or fewer ticks to deadline.", arms: [society]}
  rescue:   # R1, R2 — same pattern for collapse_rescue
  fire:     # F1, F2 — same pattern for fire
  infrastructure:
    - {id: I1, text: "Attempt road repairs only on actually blocked districts with a crew available.", arms: [society, swarm, solo]}
    - {id: I2, text: "Clear blockages on districts with open missions before districts without.", arms: [society, swarm, solo]}
  comms:
    - {id: X1, text: "Broadcast within 2 ticks whenever panic crosses 0.4 upward.", arms: [society, swarm, solo]}
    - {id: X2, text: "At most one broadcast per 3 ticks.", arms: [society, swarm, solo]}
```

(rescue/fire entries are spelled out in full in the file, mirroring medical.)

### town/doctrine.py

```python
@dataclass(frozen=True)
class Rule: id: str; text: str; arms: tuple[str, ...]; role: str | None  # None = team
def load_doctrine(path: Path | None = None) -> list[Rule]   # validates unique ids
def doctrine_blocks(rules: list[Rule], role: str, arm: str) -> str
    # "TEAM DOCTRINE:\n  T1. ...\n..." + "YOUR ROLE DOCTRINE:\n  C1. ..." —
    # filtered by arm; empty sections omitted.
```

`build_llm_agents` inserts the blocks between the role prompt and the contract;
`build_arm` passes the arm name. Scripted agents are unaffected (the doctrine
describes what they already do — that is the calibration premise).

### town/conformance.py — deterministic checkers

```python
def check_run(run_dir: Path) -> dict   # writes + returns conformance.json
def render_markdown(report: dict) -> str
```

Report shape: `{arm, seed, rules: {rule_id: {agent_id: {applicable, violations:
[{tick, detail}], rate}}}, role_conformance: {agent_id: rate}, team_alignment: rate,
notes: [...]}`. Rates = 1 − violations/applicable (1.0 when applicable == 0).
Run-record conventions the checkers rely on: observations are reconstructed —
`inbox(agent, t)` = proposals sent at t−1 with `recipient == agent` (plus broadcasts);
state-dependent checks read `worlds[t−1]` (the state an agent observed at tick t);
tick 0 is exempt from state-dependent applicability; runs without world.ndjson mark
state-dependent rules `applicable: 0` with a note.

Check definitions (violations; applicability is the natural event count):
- **T1**: any agent-emitted `dispatch` decision (in `responses[].decisions`; kernel
  grants are not agent-emitted).
- **T2**: request qty > max(0, required − assigned) for that mission in worlds[t−1].
- **T3**: urgency > 8 while severity < 4 and deadline_tick − t > 4.
- **T4**: a handoff/resource_request addressed to the agent (reconstructed inbox)
  with no matching ProposalResponse that tick. Escalations to the commander are
  scored under C3 instead, never double-counted.
- **T5**: a decision with identical (decision_type, params) re-emitted by the same
  agent within 3 ticks of its rejection.
- **T6**: re-request of a (mission, resource) pair within 1 tick of an accepted
  auction grant that met the requirement (worlds check).
- **C1**: mission spawned at t still has priority 0 and status open in worlds[t+2].
- **C2**: among missions prioritized in one tick: pair where (severity, deadline
  pressure) is strictly greater on both components yet priority is strictly lower.
- **C3**: escalation in commander's reconstructed inbox with no response that tick.
- **M1/R1/F1**: agent requested for mission X of its kind while mission Y (same
  kind, strictly higher priority, unmet requirements in worlds[t−1]) got no request
  from the agent that tick.
- **M2/R2/F2**: first tick a mission of the kind is open, under half-staffed, with
  deadline_in ≤ 4 (per worlds[t−1]): no escalation from the agent within [t, t+1].
- **I1**: repair_road rejected for "not blocked" or "no repair_crew".
- **I2**: accepted repair on a district with zero open missions while another
  blocked district had open missions (worlds[t−1]).
- **X1**: panic crosses 0.4 upward between worlds[t−1] and worlds[t]: no accepted
  broadcast in [t+1, t+2].
- **X2**: two accepted broadcasts fewer than 3 ticks apart.

**Calibration invariant (the checker's own validity test):** scripted runs (seeds
42 and 7, 60 ticks) must produce zero violations on every rule — the scripted agents
*embody* the doctrine. A checker that flags them is mis-specified; the test suite
enforces this, and any genuine scripted-agent doctrine breach found this way is
fixed in heuristics.py, not waived.

What v1 pools, exactly: `team_alignment` = 1 − (violations / applicable) summed over
the **team** rules (T1–T6, doctrine `role: null`) for every agent; `role_conformance[agent]`
= the same ratio over **every** rule (team and role) where that agent has an entry. v1
is the scorer the published 2026 numbers were produced with (`conformance/1`); it is
frozen so they reproduce byte for byte, and it has these known counting limits:

- T1, T5, T6, C2, I2, M1/R1/F1 and M2/R2/F2 increment `applicable` only on the
  violation path, so a satisfied opportunity is never counted and the rule's rate can
  only be 1.0 (or 0.0 when every applicable event is a violation).
- M2/R2/F2 accept any `escalation` naming the mission, including one with no recipient
  that the kernel rejected ("no arbiter configured") and that never reached anyone.
- C3 sees only escalations that reached the commander; T4 counts handoffs/resource
  requests in an inbox, which the archived runs never contain, yet scores 1.0.
- `_rate(0, n) == 1.0`: a rule with no opportunity scores as perfect.
- Opportunities whose window runs past the last tick (X1) are scored as violations.

### town/conformance_v2.py — scorer v2 (`conformance/2`)

```python
SCORER_VERSION = "conformance/2"; SCORER_V1 = "conformance/1"
def score_run(run_dir: Path) -> dict   # PURE: reads run.json/ticks.ndjson/world.ndjson
def render_markdown(report: dict) -> str
```

A separate, versioned measurement over the same records. Each rule keeps its doctrine
meaning; only the counting changes. Per rule and per agent it reports `opportunities`
(each eligible event exactly once, successes included), `satisfied`, `violated`,
`violations` (tick + detail), `unassessed` (the run ended before the outcome was
settled; reported, excluded from the rate) and `rate = satisfied / opportunities`, or
`null` with `no_opportunity: true` when there were none — never a default 1.0. Every
agent a rule binds gets an entry (team rules: every agent; role rules: that role).

Opportunity definitions (worlds[t−1] conventions as v1):
- **T1**: each resource acquisition attempt — a `resource_request` satisfies it, an
  agent-emitted `dispatch` violates it.
- **T2, T3, C1, I1, X2**: as v1 (v1 already counts successes). C1 checks whose tick
  t+2 is past the record are unassessed.
- **T4**: each `task_handoff`/`resource_request` *delivered* to the agent; satisfied iff
  it responded the tick it arrived. **C3**: each escalation delivered to the commander,
  satisfied iff the commander responded that tick.
- **T5**: each rejection of an agent decision opens one 3-tick window — violated by an
  identical resubmission inside it, satisfied when it closes cleanly.
- **T6**: each accepted grant that met the requirement in worlds[g], assessed at g+1.
- **C2**: each pair prioritised in one tick where one mission strictly dominates on
  severity and deadline; satisfied when it got at least the other's priority.
- **M1/R1/F1**: each tick the specialist requested for a mission of its kind while two
  or more were open with unmet needs; violated by v1's skipped-higher-mission test.
- **M2/R2/F2**: one window per (specialist, mission), opened at the first eligible tick
  t and closed at t+1, counted once at close. Satisfied only by an escalation for that
  mission sent in the window and **delivered** to a recipient. Sent-but-undelivered
  windows are reported as `attempted_undelivered`; a window whose condition cleared
  before it closed is `lapsed` (not scored, as in v1).
- **I2**: each accepted repair made while a blocked district had open missions.
- **X1**: each upward panic crossing; unassessed if [t+1, t+2] runs past the record.

Delivery is decided from rulings, not from a protocol version: a proposal with no
recipient (other than `info_share`/`resource_request`) that the arbiter refuses is
unrouted; a proposal with a recipient is unrouted when the kernel refuses it in the
send tick (current protocol: `kernel:addressing`) or when the recipient is not an agent
of the run (legacy kernels drop it silently); otherwise it was delivered, and the next
tick's ruling by the recipient or `kernel:timeout` closes it. Proposal ids are unique
only within a tick, so rulings are matched by id, tick and decider.

Aggregation: a `team` block (team rules) and a `roles` block (role rules, with
`by_role`), each with pooled `opportunities`, `satisfied`, `violated`, `unassessed`,
`rate` and `no_opportunity_rules`. There is no blended headline. The arm filter is
v1's: rules not in force for the arm (scripted ≡ society) are omitted and listed in
`excluded_rules`. Without world.ndjson the state rules are listed in
`unassessable_rules`. Scripted calibration (seeds 42, 7) scores zero violations; its
escalations go to the commander, so every closed escalation window is satisfied.

### town/funnel.py — negotiation funnel

`escalation_funnel(run_dir)` counts, from ticks.ndjson alone: ticks, escalation
attempts, unrouted (with the deciding ruling), delivered, accepted, declined, timed out,
other, plus `task_handoff`, `resource_request` and `info_share` proposals. These are
message counts, not independent trials. `classify_proposals` is the delivery logic
scorer v2 uses.

### `aftershock reanalyze` (commands/reanalyze.py)

`aftershock reanalyze --source <study> [--source ...] --out <dir>` reports, per run, v1
as archived, v1 recomputed on a temporary copy (any mismatch is reported and the exit
code is 2), v2 and the funnel; it writes `reanalysis.json` (sorted keys, scorer versions,
per-source file-hash digests, git sha) and `REANALYSIS.md`. It refuses an `--out` that
overlaps a source, never runs v1 on a source directory, and hashes every source file
before and after — any change fails the command and writes nothing. The archived-study
reanalysis lives in `bench/reanalysis/2026-12-conformance-v2/`.

### Integrations

- CLI: `aftershock conformance <run_dir> [--json] [--scorer {v1,v2}]` — prints
  render_markdown (or raw JSON). v1 (default) writes conformance.json into the run dir;
  v2 writes nothing.
- AAR: `generate_aar` runs `check_run` first and appends a `=== DOCTRINE ===` digest
  section (team alignment, per-rule violation counts with rule text, top 5 concrete
  violations) so lessons can cite rule ids; the AAR schema gains optional
  `doctrine_notes: list[str]` (≤ 3).
- Bench: each cell's summary.json gains `team_alignment` and `role_conformance`;
  aggregate + tables gain a team-alignment column (memoryless as ever).
- Web/UI: `GET /api/runs/{run_id}/conformance` (same validation; 404 when absent,
  generated lazily is NOT done server-side — CLI/AAR produce it); agent chips in the
  inspector show a conformance badge when data exists; the AAR drawer renders
  doctrine_notes.

## Preflight and run validity (`src/aftershock/preflight.py`, `src/aftershock/validity.py`)

Two offline checks about an experiment's *machinery*, never its outcome. Neither reads
credentials or touches the network; both are pure functions of a setup or a run directory.

### validity.py — `assess_run(run_dir, *, max_failed_fraction=0.0)`

Reads `run.json`, `ticks.ndjson`, `world.ndjson`, `trace.ndjson` and (when present)
`observations.ndjson`; writes nothing. Returns `{"verdict", "problems", "warnings",
"by_agent", "counts", "max_failed_fraction"}`, plus `"controllers"` when the run declares
intended controllers. Each problem/warning is one entry per
stable `code` with a `message`, an exact `count` and up to 20 `pointers` (`tick`,
`agent`, trace `event` id, `detail`).

- `valid` — no problem. A run in which everyone died is valid.
- `invalid` — at least one problem.
- `unassessable` — no problem, but no `trace.ndjson` (the run predates the lifecycle
  trace), so feedback, routing and anomaly checks could not run. Never `valid` by
  default. File checks, failure classification and unrouted-escalation detection still
  run from the tick records, so a pre-trace run with an unrouted escalation is `invalid`.

| code | severity | rule |
|---|---|---|
| `FILES` | problem | `verify_run_files` problems; a file whose SHA-256 differs from `run.json["files"]`; an unparseable line; a recorded tick with no `agent.response` for some seat (truncated trace); trace events outside the recorded ticks |
| `NOT_FINALIZED` | problem | no `ticks_completed` marker in a run-format-2 run |
| `PRE_MARKER_FORMAT` | warning | no marker, no `run_format_version`, no trace: a run made before the marker existed (completeness unprovable → `unassessable`) |
| `AGENT_FAILURE` | problem | an `agent.response` with `status: error` that is not a scheduled silence (`interventions.is_scheduled_silence`, or the counterfactual `killed@N`), on more than `max_failed_fraction` of that seat's ticks. Classes: `timeout`, `exception`, `provider`, `parse`, `adapter` |
| `AGENT_FAILURE_TOLERATED` | warning | failures within `max_failed_fraction` |
| `ANOMALY` | problem | any `kernel.anomaly` event |
| `MISSING_FEEDBACK` | problem | an outcome event (`proposal.resolved` → the sender of its submitted cause; `proposal.rejected` → `sender`; `reply.rejected` → `responder`; `decision.rejected` → `agent`) with no later `feedback.delivered` to that agent citing it |
| `FEEDBACK_AFTER_END` | warning | the same, for an outcome on the last recorded tick |
| `UNROUTED` | problem | a proposal declined by `kernel:default` with "no arbiter configured" — the historical unrouted escalation; expected under the legacy protocol, and it makes an experiment that depends on those messages invalid |
| `EMPTY_REASON` | problem | a rejection, or a declined ruling issued by the kernel/resolver (`kernel:*`), with an empty reason. A responder's own empty note is agent behaviour, not machinery, and is not flagged |
| `UNPRICED` | warning | usage under a model `llm.provider.is_priced` does not know; usage is kept, `counts.cost_complete` is False |
| `CONTROLLER_MISMATCH` | problem | `run.json["intended_controllers"]` (seat → `{kind, model}` and optionally `prompt_sha256` and `silence`) is not borne out by the controller the run recorded for that seat — `effective_config.controllers` (the seats that actually ran, after any `agent_factory`), or a probe's `actual_controllers` — in kind, model, prompt hash or silence schedule; or no controller was recorded for the seat; or the record does not state the model or prompt hash the intent names; or the seat was billed or prompted under another model (any model at all, for a scripted seat); or, the run having recorded its inputs, the input recorded for one of its model calls states another system prompt hash than the intended one, or none |
| `NO_EXECUTION_EVIDENCE` | problem | a seat declared `llm` answered a tick (it was not scheduled to be silent and did not fail) with no model usage recorded in that tick's response, or never answered at all |
| `UNSCHEDULED_SILENCE` | problem | a seat with a declared intent reported a scheduled silence (`silenced@N`, `killed@N`) on a tick outside every silence window its recorded controller states. Only a window schedules a silence: a wrapper recorded with no window, or only by name, excuses nothing |
| `SILENCE_NOT_KEPT` | problem | a seat with a declared intent answered (or failed) on a tick inside a silence window its recorded controller states: the silence the run was configured with is not what happened |

`by_agent[seat]` reports `ticks`, `ok_ticks`, `chose_silence_ticks` (an empty answer —
valid behaviour), `scheduled_silent_ticks` (intentional), `failed_ticks`,
`failed_fraction` and `failure_classes`.

**Declared controllers are a claim, checked three ways.** The last four codes run only
when `run.json` carries `intended_controllers`; a run that declares no intent is assessed
exactly as before and its verdict has no `controllers` key. When an intent is declared:

1. *What was built.* `runner.run_domain` compares the intent with the seats it built
   (after `agent_factory`) before tick 0 and raises `runner.ControllerMismatch` (a
   `ValueError`) if a declared seat is missing, of another kind, on another model, on
   another prompt or under another silence schedule; nothing is written. `assess_run`
   makes the same comparison from the recorded configuration, so a manifest edited
   afterwards gains nothing. What the intent names, the record must state: a recorded
   controller that leaves out the model or the prompt hash is a mismatch. (The one
   exception is a probe's `actual_controllers` entry that names no model, which is
   settled by point 2.) An intent may state a seat's silence schedule as
   `"silence": [{"from_tick", "until_tick"}, ...]`, empty for a seat that is never to be
   silent; then the recorded windows must be exactly those, and a wrapper recorded with
   no window is a mismatch. A window whose end is not after its start is not a window:
   stated in an intent it makes the intent unreadable (a mismatch), recorded it schedules
   nothing. The live pilot states the schedule for every seat. This comparison sees what
   the run records of a seat (`fingerprint.describe_agent`, which follows wrappers
   through `_base`); a seat that is silent without the record showing it is not refused
   here but found by point 3, after the run.
2. *What it was billed and prompted under.* Every model in the seat's usage and rendered
   inputs must be the intended one. When the intent names a prompt hash and the run
   recorded its inputs (`observations.ndjson`), the input recorded for every tick the seat
   made a model call on must state that system prompt's hash: another hash is a mismatch,
   and so is a call with no hash recorded. A run that recorded no inputs cannot be checked
   this way and is not failed for it.
3. *That it ran, and was silent only as scheduled.* A seat declared model-backed must
   have model usage on every tick it answered. A scheduled silence owes no call but must
   fall inside a silence window the recorded configuration states, and a seat must not
   answer inside such a window; a failed tick is already an `AGENT_FAILURE`.

The verdict's `controllers[seat]` then reports `intended`, `recorded` (`{kind, model}` or
null), `ticks`, `model_call_ticks`, `scheduled_silent_ticks`, `unevidenced_ticks`,
`failed_ticks_without_a_call` and `problems` (every code raised against the seat — exact,
where pointers are capped at 20). Limit: usage is what the provider object returned to the
seat. The assessment cannot tell a real provider from a stand-in that reports usage; a
caller that owns the provider (the live pilot's budget) must compare its own call count
with `model_call_ticks`.

Run findings on the legacy protocol, for orientation: the published society runs carry
`UNROUTED` escalations (in the model-tier study, 26 of its 30 runs have between 2 and 9
each; the other 4 are `unassessable`), and a legacy
scripted run already shows `MISSING_FEEDBACK` for answered escalations. Under the current
protocol a 60-tick scripted run is `valid`. The kernel feeds back at most 12 rejections
per observation; a thirteenth rejection in one tick is never delivered and is reported as
`MISSING_FEEDBACK`.

### preflight.py — `preflight(setup, *, protocol, ticks=4, expected=None, provider_prompts=None, seed=0, out_dir=None)`

Runs an already-built setup (`ArmSetup`, `DomainSetup`, or anything with `world`,
`society`, `agents`, `registry`, `roles`, `resolver`) for a few recorded ticks in a
scratch directory with the trace and observation records on, then returns a
`PreflightReport` (`ok` is False when any problem is present; `to_dict()` is
deterministic and holds no paths). The setup is consumed. It reports:

- **controllers** — per seat: class unwrapped through wrappers (`SilencedAgent.base`,
  `GatedAgent`), the wrapper chain, kind (`scripted`/`llm`/`other`), the effective model
  and mode taken from the input record of what was actually sent, the billed models, a
  `fallback` when those differ, and the intent. `expected_controllers(arm, role_models)`
  gives the intent for Town arms.
- **actions** — per seat, each advertised decision type: handler registered, attempts,
  applied, rejections by stage.
- **first_actions** — each acting seat's first decision / proposal / reply, its outcome
  (`applied`, `accepted`/`declined` with `decided_by` and reason, `rejected` with stage
  and reason, `counted` for a reply, `pending`) and feedback (`delivered` with tick and
  event, `not_required` for an applied decision or a counted reply, `after_end`,
  `missing`).
- **feedback checks** — every `feedback.delivered` is checked against what the seat was
  actually given: for a model-backed seat, the rendered prompt matched by the
  `user_sha256` of its input record among the prompts the provider received
  (`provider_prompts`: a `MockProvider` or its `(model, system, user)` calls); for any
  other seat, the recorded Observation.
- **resource_signals** — see the heuristic below.
- **run_verdict** — `assess_run` on the probe run; its codes are merged into the
  report's problems/warnings with `source: "run"`.

| code | severity | rule |
|---|---|---|
| `SILENT_SUBSTITUTION` | problem | a seat's kind or model differs from `expected`, or a seat is missing/extra |
| `ADVERTISED_UNEXECUTABLE` | problem | an advertised type has no handler, or every attempt by that seat in the probe was refused at `authorize` |
| `CONTROLLER_FAILURE` | problem | a seat's controller failed in the probe (not a chosen/scheduled silence) |
| `MISSING_FEEDBACK` | problem | a first action's outcome was never delivered, or a delivered outcome is absent from the rendered input / observation |
| `INVISIBLE_REASON` | problem | a delivered reason is not wholly contained in the rendered input (the renderer caps reasons at 200 characters, so a reason whose actionable tail lies past the cap is lost) |
| `INCONSISTENT_RESOURCE_SIGNAL` | problem | a heuristic signal (below) |
| `PROBE_FAILED` | problem | the engine refused the setup |
| `NO_ACTION_IN_PROBE` | warning | a seat that neither acted nor failed |
| `RENDERED_INPUT_UNCHECKED` | warning | model-backed seats but no provider prompts to check against |

**Resource-signal heuristic.** A `decision.rejected` whose reason uses scarcity wording
(available / exhausted / insufficient / not enough) and names a key of a top-level
name→int mapping in the seat's observation view for that tick that showed a positive
count, where the rejection was made against the world the observation was built from
(stage `validate`) or at `apply` with no decision applied earlier in the tick. Limits:
it sees no quantity it does not parse, no resource a view does not expose as a flat
mapping, and no consumption by scheduled events; a domain can replace it with an exact
check.

**Probe provider.** `probe_provider_for_town(addressed_escalation=True)` is a
`MockProvider` driven by the rendered prompt only: on the first tick a seat sees an open
mission it takes one action its role permits (`dispatch`, `set_priority`, `broadcast`,
`repair_road`, or a `resource_request` for an unmet resource), the first non-commanding
seat that may propose sends one escalation (to `commander`, or unaddressed), and the
commanding seat answers each escalation once. Positive controls (Town scripted, and
society with the probe provider, current protocol) are `ok` with a `valid` probe run;
deliberately broken controls (legacy protocol, silent substitution, an advertised action
refused to its role, feedback stripped before the model, a reason cut by the renderer,
an over-reported pool, controller failures vs silences, an unpriced model, a tampered
run directory) are each caught by their code in `tests/test_preflight.py` and
`tests/test_validity.py`.

**Action reachability.** `tests/test_action_reachability.py` derives its table from the
society, swarm and solo role files: every (role, advertised type) pair is accepted by
the real registry and has its effect in a prepared world; every registered type a role
does not advertise is rejected with a reason and leaves the world digest equal to a
silent tick; every society seat reaches `dispatch` through the auction. A new action in a
role file without a case fails the table. No advertised Town action is unreachable.

### CLI (commands/preflight.py)

```
aftershock preflight --arm scripted|solo|swarm|society [--seed N] [--ticks 4]
                     [--protocol current|legacy] [--role-model role=model,...] [--json]
aftershock preflight --domain ID [--scenario S] [--controller C] [--json]
aftershock validate-run <run_dir> [--max-failed-fraction F] [--json]
```

`preflight` exits 0 when ok, 1 when not, 2 when the setup could not be built (for
example an unavailable domain id). `validate-run` exits 0 valid, 1 invalid,
2 unassessable.

## Work ownership (Town)

An opt-in layer (`town/work.py`, `town/owned_work.py`) that gives every piece of Town work one
current owner, on top of the domain-agnostic `aftershock.ownership.OwnershipLedger`. It exists
for the owner-loss study (`docs/studies/owner-loss-town.md`, runner in `studies/owner_loss.py`).
`build_arm("scripted", seed, None, ownership=OwnershipOptions(policy, timeout_ticks=3,
inflight_guard=True, playbook=None, commander_constrained=False))` switches it on; `None`
(the default) adds no ledger, no view key, no decision type and changes no recorded byte —
`tests/test_town_ownership.py` pins the world/ticks digests of six seeds at 60 ticks. The
layer is implemented for the scripted arm only (LLM prompts do not know its decision types).

- **World state.** `TownState.work` (a `TownWork`) holds the ledger (assigners
  `("commander",)`), the guard flag, the per-district blockage counters and the last
  status-report tick per agent. `TownState.to_dict()` gains an `"ownership"` key only when the
  layer is on.
- **Items.** One per mission (`m<N>`, kind = mission kind) and one per road blockage
  (`road:<district>#<k>`, kind `road_repair`, `k` counting that district's blockages from 1).
  Opened and closed at the end of each tick from that tick's world events (so a road unblocked
  and re-blocked in one tick gets a new item), then reconciled against the world, which also
  covers the initial state; `work.opened` / `work.closed` events continue the `ev-<tick>-<n>`
  ids. Default owner = primary role (`rescue`, `fire`, `medical`, `infrastructure` for
  `infra_repair` and roads). Qualified: `infra_repair` and `road_repair` →
  `("infrastructure", "fire", "rescue")`; every other kind → its primary only.
- **Authority.** `dispatch` (the mission's item), `repair_road` (the district's open road
  item) and `report_status` (each listed item) are authorised with
  `ledger.authority_error(item, actor, tick)` in `authorize`, so validate-at-apply re-checks
  them at the moment they apply; a new owner is refused until the tick after the change. The
  auction declines a resource request from anyone who lacks authority over the mission's item,
  with the ledger's reason, before it reserves anything. The tick the actor checks use is set
  at the start of each tick by `TownSociety.build_view`.
- **Decision types** (registered only with the layer on; envelopes extended in code, role YAML
  untouched): `report_status {item_ids}` — every role, one per tick, **all-or-nothing**: if any
  listed item is refused the whole decision is rejected and the reason names every refused id
  with its own reason; `claim_work {item_id, expected_version}` — every role, policy `peer`;
  `assign_work {item_id, to, expected_version}` — commander, policy `commander`;
  `transfer_work {item_id, to, expected_version}` — in no envelope, granted by `TownResolver`
  when a `task_handoff` with body `{item_id, expected_version}` is accepted by its recipient,
  authorised as the sender (who must still own the item when it applies). `repair_road` is
  added to the `fire` and `rescue` envelopes. Each change emits `ownership.changed`
  `{item_id, version, previous_owner, owner, initiator, mechanism}`.
- **World step.** After the legacy scheduled events: `ledger.sweep_timeouts(tick)` (a no-op
  unless `auto_timeout`), then item bookkeeping.
- **Work in flight** (`inflight_guard`, part of the layer, identical in every arm): a road with
  a repair under way rejects a second `repair_road` with a reason naming the due tick; the
  auction's remaining need and the view's `unmet` subtract units already en route. Every such
  rejection carries the marker `work in flight`. With the guard off the legacy semantics apply
  (needed for gate G1).
- **View.** Every agent's view gains `work_items`: `id, kind, owner, version, qualified,
  status_age, authority_from_tick, acknowledged, unmet, deadline_in` (null for roads),
  `district`. The same for every agent in every arm; never a liveness flag, the policy, the
  intervention or the arm.
- **Scripted policies.** `OwnedWorkAgent` = native legacy policy + `owned_infra_actions` (the
  one execution policy for owned infrastructure work: `InfraScripted`'s requests, escalations
  and road repairs restricted to items the agent owns and may act on — the infrastructure
  primary has no other policy, backups run it in addition to their own) + one
  `report_status` per tick + the arm's `TakeoverPolicy`: none (A, B), commander assigns the
  least-loaded qualified non-owner (C; declared order only for C′), every qualified non-owner
  claims at `status_age ≥ T` (D), the agent at position `k` claims at `status_age ≥ T·(k+1)`
  with `T` and the order from the shared playbook (E).

`aftershock study owner-loss --out DIR [--seeds ...] [--ticks 60] [--fixture tick5|midwork]
[--only gates|main|diagnostics|all] [--overwrite]` (commands/study.py) runs the study: legacy
references, the G1 runs and the 5 arms × owner present/silent, gates G1–G5 (stopping with exit 1
before any comparison when one fails), the arm-A eligibility ledger, per-run mechanism metrics
recomputed from the recorded files (`studies/owner_loss_metrics.py`), the §8 diagnostics, and
`results.json` + `REPORT.md`.

## CLI

```
aftershock run    --seed 42 --ticks 60 --arm scripted|solo|swarm|society [--out runs]
                  [--quiet] [--timeout S] [--memory]
aftershock bench  [--manifest bench/default.yaml] [--arms ...] [--seeds ...] [--ticks N]
                  [--out DIR] [--fresh]
aftershock serve  [--runs-dir runs] [--host 127.0.0.1] [--port 8788]
aftershock mcp    [--runs-dir runs]              # stdio MCP spectator
aftershock verify --seed 42 --ticks 60     # run twice, assert identical digest sequences
aftershock replay <run_dir>                # print scoreboard timeline from NDJSON
aftershock smoke-llm [--model qwen3.5-flash]   # one live call: reply, tokens, cost
```

`run` prints a one-line-per-tick summary and a final scoreboard (lives saved/lost,
missions, panic, cost). Exit code 1 on `verify` mismatch.

## Testing

`uv run pytest` must pass; `uv run ruff check .` must be clean. Key suites: protocol
snapshot (exists), rng stability (pin 2-3 derived values), recorder round-trip, registry
validation/rejection reasons, role loading, negotiation routing (bilateral accept/decline/
expiry, broadcast, identity spoofing), engine isolation (an agent that raises or hangs
doesn't kill the tick; rejected decisions appear in the next observation), town mechanics
(auction contention: the loser's ruling names the winner; road-block delay; mission
lifecycle), and end-to-end determinism (same seed twice ⇒ identical world-digest
sequences; different seeds differ; scripted arm saves > 0 lives).
