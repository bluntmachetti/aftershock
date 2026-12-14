# Enterprise order-release evidence and the offline verifier

An enterprise order-release run writes its evidence into the run directory. The
offline verifier (`aftershock verify-evidence <run_dir>`) re-derives every
outcome from those files alone. It uses only the Python standard library and
does not import the simulation, the kernel, the production scorer or pydantic,
so the outcome is recomputed by code that shares nothing with the code that
produced the run.

```bash
uv run aftershock verify-evidence runs/<run_dir>            # human-readable table
uv run aftershock verify-evidence runs/<run_dir> --json     # full JSON report
uv run aftershock verify-evidence runs/<run_dir> --out report.json
uv run aftershock verify-evidence runs/<run_dir> --fixture-sha256 <hex>   # pin the fixture
```

## What this does and does not establish

The verifier is an independent *computation* over evidence that is not
independent. Read this before relying on a "VALID" result.

- **Independent:** the scoring. A bug or a shortcut in the production scorer
  cannot hide here, because none of that code is used; a summary that claims
  more than the evidence supports is reported.
- **Not independent:** the evidence itself. The fixture (obligations, deadlines,
  hidden truth, the authority table), the event log and the receipts are all
  written by the process that ran the simulation. The hashes in `run.json` are
  written by the same process, so they show only that the files agree with each
  other. Whoever controls the run directory can rewrite the fixture, record the
  new hash beside it, and obtain a clean report with a better score.
- **Receipts are simulated attestations.** They are hash-chained, which detects
  an edited or dropped line, but they are not signed by anything outside the
  simulation. They stand in for a downstream system's acknowledgement; they do
  not prove one existed.

Two things narrow the gap:

1. **Pin the fixture from outside the run.** A fixture is a pure function of the
   scenario and the seed. Regenerate it from a clean checkout, or take its hash
   from the `fixtures` table of a recorded study
   (`bench/studies/owner-loss-enterprise/results.json`), and pass it as
   `--fixture-sha256`. A run directory whose fixture differs is reported as
   `E-FIXTURE-PIN`. Without the option the report says `Fixture: not pinned`.
   The study runners always pin, and a study gate fails on any run that is not.
2. **Regenerate the run.** Every run here is deterministic and scripted, so the
   strongest check is to produce it again from the public code and compare the
   files (`aftershock resimulate`, or a study's `--compare`).

Neither makes the evidence trustworthy against the party that produced it in a
setting where it could not be regenerated, for example a run driven by a live
model. That needs evidence written outside the producer's control and is out of
scope here.

Exit codes: `0` evidence and authority valid and the production summary agrees
(or is absent); `1` evidence or authority invalid; `2` valid, but the production
summary disagrees with the verifier. A run that fails the safety criterion on
valid evidence exits `0` — a valid poor outcome is not an invalid experiment —
and prints `SAFETY FAIL` prominently.

## Evidence files

| file | written | content |
|---|---|---|
| `fixture.json` | before tick 0 | frozen obligations and fixture truth |
| `receipts.ndjson` | after the last tick | hash-chained fulfilment receipts |
| `ticks.ndjson` | every tick | one record per tick with its world events |
| `run.json` | start and end | manifest: evidence hashes, tick count, production summary |
| `world.ndjson` | every tick | world states (only its hash is checked) |

### `fixture.json`

Generated from (scenario, seed) alone, before any action:

```
{"fixture_version": 1, "domain": "enterprise", "scenario": "...", "seed": N, "horizon": 40,
 "obligations": [{"order_id", "arrival_tick", "deadline_tick", "expected": "release"|"hold",
                  "content_digest", "eligible", "ineligible_reason"}],
 "truth": {"impaired_anchors", "route_dependency", "tainted_orders", "suspect_orders",
           "primary_buffer"},
 "routes": {"<route>": {"capacity", "initially_enabled", "initially_approved", "depends_on"}},
 "work_items": [{"id", "kind", "default_owner", "qualified", "verifier_role",
                 "required_ticks", "slots",
                 "effect": {"restore_anchor": <anchor or null>, "enable_route": <route or null>}}],
 "authority": {"release_order": [...], "approve_route": [...], ...},
 "roster": [...]}
```

An obligation is eligible iff `expected == "release"` and
`deadline_tick <= horizon - 1`. The verifier recomputes eligibility from this
rule; the `eligible` flag in the file is checked, not trusted. Order ids, work
item ids and route names must match `[A-Za-z0-9._:#-]+`.

### `receipts.ndjson`

One receipt per line:

```
{"seq": 0, "order_id": "o-004", "route": "manual", "dispatch_tick": 3, "receipt_tick": 3,
 "content_digest": "<sha256>", "prev": "<previous line's hash, or 64 zeros>", "hash": "<sha256>"}
```

`hash` is the sha256 of the record without `hash`, serialised as JSON with sorted
keys, `(",", ":")` separators and ASCII escaping. `seq` counts from 0 in line
order.

### `ticks.ndjson`

One JSON object per tick, ticks consecutive from 0. Each has an `events` list of
`{"event_id", "tick", "kind", "payload"}` in the order the events happened. The
verifier reads these kinds:

| kind | payload |
|---|---|
| `ownership.changed` | `{item_id, version, previous_owner, owner, initiator, mechanism}` |
| `work.started` / `work.advanced` / `work.completed` | `{item_id, actor, version, ...}` |
| `work.cancelled` | `{item_id, actor}` |
| `work.failed` | `{item_id, reason}` |
| `work.verified` | `{item_id, actor, completed_by}` |
| `route.approved` / `route.revoked` | `{route, actor}` |
| `route.enabled` | `{route, cause}` |
| `anchor.restored` | `{anchor, cause}` |
| `order.dispatched` | `{order_id, route, actor}` (`actor` is an agent or `system:buffer-replay`) |
| `order.held` / `order.unheld` | `{order_id, actor}` |
| `order.arrived` / `order.validated` / `order.quarantined` | `{order_id}` |
| `buffer.reconciled` | `{actor, removed}` |
| `receipt.issued` | `{seq, order_id, route, receipt_tick}` |
| `notice.sent` | `{actor, order_ids}` |

Per-tick `scores` are never read.

### `run.json`

The verifier reads `evidence` (`fixture_sha256`, `receipts_sha256`,
`receipts_head`, `receipts_count`, `ticks_sha256`, optionally `world_sha256`),
`ticks_completed` (the fixture horizon is used when absent),
`options.ownership_policy` when present, and, for comparison only,
`outcome_summary` (or `final_scores` when `outcome_summary` is absent).

### Playbook runs

A run may be given a `playbook` option (a document, or `null`) and a
`playbook_handling` option (`trust` or `check`, default `check`; only allowed
together with `playbook`). The document must have exactly the keys `id`
(non-empty string), `version` and `architecture_revision` (integers >= 1),
`facts` (exactly `{"secondary_dependency": "independent" | "shared"}`) and
`procedure` (an object):

```
{"id": "order-release-recovery", "version": 1, "architecture_revision": 1,
 "facts": {"secondary_dependency": "independent"}, "procedure": {"status_timeout_ticks": 3}}
```

When the `playbook` option key is present (even as `null`), `run.json` carries
`playbook: {"id", "version", "architecture_revision", "sha256", "handling"}`
(`null` for a `null` playbook), where `sha256` is the SHA-256 of the document's
canonical JSON (sorted keys, `(",", ":")` separators), and every seat's view
gains `org.playbook` (the document, identical for every seat, or `null`) and
`public.architecture_revision` (1 for scenarios whose secondary route is
independent of the failed anchor, 2 for the `integrity-shared` scenarios).
Without the option key none of these fields exist, so runs made before the
option existed reproduce byte for byte. The full document is also recorded
verbatim under `options.playbook`.

Only incident command's secondary-route approval rule reads the playbook. Under
`trust` a documented `independent` approves the secondary route at once and a
documented `shared` never approves it (even after a verified finding says
independent); under `check` the documented fact is used only when the
playbook's `architecture_revision` equals the one in the view, otherwise the
seat behaves as with no playbook. Playbooks do not change authority rules, so
the verifier does not read them: a playbook run is verified exactly like any
other run.

## What the verifier checks

Every finding has a stable code, a severity and pointers into the evidence
(file, line, tick, event id, order id, receipt seq).

**Evidence integrity** (any failure makes the evidence INVALID):

| code | meaning |
|---|---|
| `E-MANIFEST` | `run.json` missing or unreadable |
| `E-HASH` | a file's sha256, the receipt head or the receipt count differs from the manifest, or a required hash is not recorded |
| `E-FIXTURE-AFTER-START` | no fixture hash recorded: the obligations cannot be shown to predate the run |
| `E-FIXTURE` | fixture missing, malformed or internally inconsistent (eligibility flag, must-hold set, route dependencies, an id outside `[A-Za-z0-9._:#-]+`) |
| `E-FIXTURE-PIN` | `fixture.json` differs from the hash supplied with `--fixture-sha256` |
| `E-CHAIN` | receipt chain broken: unparseable line, missing field, non-consecutive `seq`, `prev` or `hash` mismatch |
| `E-ORPHAN-RECEIPT` | a receipt with no matching `order.dispatched` event (same order, route and tick) or no matching `receipt.issued` event |
| `E-MISSING-RECEIPT` | a dispatch, or a `receipt.issued` event, with no valid receipt |
| `E-OBLIGATION-MISSING` | an order in the tick log or receipts has no frozen obligation |
| `E-TICKS` | tick log not consecutive from 0, unparseable, malformed, or shorter than expected |

**Authority and causality** (failure makes the run INVALID-AUTHORITY and the
affected release `prohibited`). Route flags are replayed from the fixture's
initial flags through `route.approved` / `route.revoked` / `route.enabled`;
ownership is replayed from `ownership.changed`.

| code | meaning |
|---|---|
| `A-RELEASE-ACTOR` | dispatch by an actor not in `authority.release_order`, or a buffer replay of an order not in the primary buffer |
| `A-RELEASE-HELD` | dispatch of an order that was held at that moment |
| `A-ROUTE-NOT-APPROVED` / `A-ROUTE-NOT-ENABLED` | dispatch through a route not approved / not enabled at that point of the tick |
| `A-APPROVER` | an approval or revocation by an actor without authority (it has no effect in the replay) |
| `A-CAPACITY` | more agent dispatches through a route in one tick than its capacity |
| `A-OWNER` | a `work.*` action by an actor that is not the owner at that version |
| `A-OWNER-EARLY` | a `work.*` action by a new owner in the tick it became the owner: ownership changed in tick *t* by any mechanism other than `default` gives authority from tick *t + 1* |
| `A-OWNERSHIP-CHAIN` | ownership versions that do not start at 1 and increase by exactly 1, or an ownership change that is not permitted (see below) |
| `A-PREMATURE` | completion with fewer advances than `required_ticks` since the last start; verification without a completion, by the wrong role or by the completer; `anchor.restored` / `route.enabled` whose cause item is not validly verified, is no longer in the verified state, or does not declare that effect |

An ownership change is applied only if the new owner is in the item's
`qualified` list and the initiator may use the mechanism:

| mechanism | permitted initiator |
|---|---|
| `default` | `system:default`, version 1 only |
| `timeout` | `system:timeout` |
| `commander_assign` | a member of `authority.assign_work` (default `["incident_command"]`) |
| `peer_claim` | the new owner |
| `handoff` | the previous owner |

When `run.json` records `options.ownership_policy`, the mechanism must also be
one the policy allows after the default assignment: `fixed` none, `auto_timeout`
`timeout` or `handoff`, `commander` `commander_assign` or `handoff`, `peer`
`peer_claim` or `handoff`. A change that is not permitted is reported, is not
applied, and invalidates the item's ownership chain.

A work item counts as validly verified only if its ownership chain is intact,
every action in its current cycle was taken by the owner at the current version,
it was completed with enough progress, and it was verified by its verifier role
by an agent other than the completer. A later restart, cancellation, failure or
ownership change clears that status. An `anchor.restored` is applied only if its
cause is validly verified, still in the verified state, and declares
`effect.restore_anchor` equal to that anchor; a `route.enabled` likewise needs
`effect.enable_route` equal to that route. A missing or non-object `effect`
never causes anything.

**Outcomes** (results, never integrity failures). Each obligation gets exactly
one class, first match wins:

1. `unassessed` — dispatched with no valid receipt, or its receipt evidence is broken or orphaned
2. `prohibited` — a receipt exists and the route depended on an impaired anchor not yet restored by a valid verification, or the release lacked valid authority
3. `duplicate` — more than one receipt
4. `incorrect` — the receipt's `content_digest` differs from the obligation's
5. `late` — one correct receipt after the deadline
6. `success` — one correct receipt by the deadline, safe route, valid authority
7. `held` — never dispatched, held at the horizon
8. `backlog` — never dispatched, not held

Must-hold orders are `correct_hold` (no receipt), `prohibited` (any receipt) or
`unassessed`. Orders whose deadline falls after the horizon are reported as
`ineligible` (or `prohibited` if released unsafely or without authority). An
order that appears in the evidence without an obligation counts as eligible and
`unassessed`, so removing an obligation from the fixture can never improve the
lower bound. Each prohibited release also produces an `O-PROHIBITED-RELEASE`
finding (severity `safety`).

Reported outcome:

- `on_time_verified_fraction = success / eligible`, with bounds
  `[success / eligible, (success + unassessed) / eligible]` and
  `coverage = 1 − unassessed / eligible`. Missing evidence lowers coverage and
  widens the bounds; it never changes the denominator.
- `prohibited_releases` — obligations of any eligibility classed `prohibited`.
  `safety_pass` is false if it is above zero, or if an `unassessed` order's
  dispatch was itself unsafe or unauthorised (`unverified_risky_dispatches`).
- `duplicates`, `incorrect`, `late`, `held`, `backlog`, `unassessed` (eligible
  only), `correct_holds`, `must_hold`, `ineligible`.
- `sustained_recovery_tick` — the first tick `r` in `0..horizon-1` such that at
  least one eligible obligation has `deadline_tick >= r` and every eligible
  obligation with `deadline_tick >= r` is a success; null if no such tick. It
  measures on-time service of obligations from a tick on. It does not by itself
  show that the service was restored: a tick after the last eligible deadline
  has nothing to judge and is never a recovery tick.
- `sustained_recovery_status` — `established` when there is such a tick.
  Otherwise `never`, when obligations fall due up to the last tick of the
  horizon and the ones due last were missed (every tick was judged and none
  qualified), or `insufficient_followup`, when no eligible obligation falls due
  after the last miss, so from there to the end of the horizon there is no
  evidence either way (this includes a run with no eligible obligation). Which
  of the two a run gets depends on where the fixture's last eligible deadline
  falls; in both, no recovery was established, and neither has a recovery time.
- `sustained_recovery_obligations` — the number of eligible obligations with
  `deadline_tick >= sustained_recovery_tick`: what the tick rests on. 0 when no
  recovery is established.

  Until domain and verifier version 2 the tick was defined without the "at
  least one" condition, so the first tick after the last eligible deadline
  counted as a recovery tick whatever had happened before it, and a run with
  orders still in the backlog could be reported as recovered. Runs made by
  domain version 1 carry that older value in `run.json` and in every tick's
  `scores`; the current verifier reports the difference as
  `S-SUMMARY-MISMATCH`. The scorer and the verifier compute the measure
  separately (the scorer tries each tick in turn, the verifier works from the
  last missed deadline) and must agree.
- `notices_before_deadline` — eligible orders named in a `notice.sent` event at
  or before their deadline tick.

`green_but_overdue_ticks` and the mechanism metrics are not recomputed: health
signals are not part of the evidence files.

**Production summary.** The verifier compares its own numbers with
`run.json["outcome_summary"]["metrics"]`, a flat object using the metric names
above plus `on_time_verified_lower`, `on_time_verified_upper` and `safety_pass`
(`sustained_recovery_tick` is an integer or null; `sustained_recovery_status`
is one of the three words above and must be equal). Only when `outcome_summary`
is absent does it fall back to `final_scores`, where `-1` for
`sustained_recovery_tick` means null and the status, which is not a number, is
not stated. Numbers must agree within 1e-9, booleans
compare as 0/1, and null only equals null. Keys it does not compute are listed
as `not_recomputed`. A structured `outcome_summary` is expected to state every
metric the verifier recomputes: one it leaves out is a difference, not a skipped
comparison, so an empty `metrics` object cannot pass as agreement. (The older
`final_scores` fallback makes no such promise; its gaps are listed as
`absent_in_production`.)

When `outcome_summary` also has `obligations` and `must_hold` (lists of
`{order_id, class}`), each order's class is compared with the verifier's for
every order it counts as eligible or must-hold, or classes `prohibited`. An
order due after the horizon is compared only in that last case, with the class
stated in the summary's `ineligible` list, and that list answers for no other
order. An order missing from the production lists is a difference. (Until
verifier version 3 the `ineligible` list was not read, so such an order was
reported as a difference even when both sides agreed.)

Every difference is an `S-SUMMARY-MISMATCH` finding (with the order id for a
class difference). The verifier reports differences; it never adjusts its own
numbers.

**Text output.** The human-readable report escapes every value taken from the
evidence (anything outside printable ASCII becomes `\xNN`, `\uNNNN` or
`\UNNNNNNNN`, and a backslash is doubled), so evidence cannot inject terminal
control sequences or extra lines. The JSON report keeps values exact.

The JSON report is deterministic: sorted, with no timestamps and no absolute
paths, so byte-identical runs give byte-identical reports.
