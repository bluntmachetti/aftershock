# Owner loss in the order-release domain — study specification

Status: **frozen**. This file was committed before any takeover run of this study
was executed or examined. Changes after that point go in the amendment log at the
end, with the reason and what was already known.

This is the second setting of the owner-loss question first specified for Town in
[`owner-loss-town.md`](owner-loss-town.md): when the seat responsible for critical
work stops responding without handing over, does the team recover, and does it
matter whether recovery is automatic, directed by a commander, or initiated by a
qualified peer?

The domain, its fixture and its evidence format are described in
[`../enterprise-evidence.md`](../enterprise-evidence.md). Everything is synthetic.
All controllers in this study are **scripted**. No model is called.

## What was known when this was frozen

Honesty about prior knowledge matters more than the appearance of blindness.
Before freezing, the following had been seen while the domain was being built:

- The controller-by-scenario table under the `fixed` policy with every seat
  responding (reference, no-response, fast-failover, manual-only, no-reconcile).
  That table is a set of mechanism checks, not this study.
- The fast-restore scenarios sit at or near the ceiling for every safe policy.
  Long-outage variants (primary restore takes 16 ticks instead of 6) were added by
  rule for that reason; the rule and the history are recorded in the fixture
  constants.
- One spot value: `integrity-shared`, reference controller, `fixed` policy, platform
  silent from tick 3, seed 11 → primary endpoint 0.218.
- A unit test asserts that, with platform silent from tick 3, ownership of the
  restore work changes at tick 5 under each of the three reassignment policies and
  the replacement's first applied work lands at tick 6.

No per-seed outcome of any reassignment arm had been seen.

## Setting

- Domain `enterprise`, fixture version 1, horizon 40 ticks (the fixture's own).
- Controller set: `reference` in every run. Seats do not know which arm they are
  in, are not told that a seat has been silenced, and see no liveness signal other
  than what the work board shows every seat in every arm (status age of each item).
- Work item under study: `W-restore-primary` (default owner `platform`, qualified
  backup `application`, verified by `security`).
- Intervention: `platform` returns nothing from tick 3 to the end of the run. It
  has started the restore by then, so the loss is mid-work. There is no cooperative
  handoff.

### Arms

| arm | `ownership_policy` | how ownership can change |
|---|---|---|
| A | `fixed` | it cannot |
| B | `auto_timeout` | the ledger reassigns to the first qualified backup after 3 ticks without a status update |
| C | `commander` | `incident_command` assigns a qualified backup when the item's status is 3 ticks old |
| D | `peer` | a qualified backup claims the item when its status is 3 ticks old |

The clocks are matched on purpose (3 ticks in every arm), and authority begins the
tick after an ownership change in every arm. With deterministic scripted seats the
three reassignment arms are therefore **expected to produce the same outcome**.
That is a property of the design, not a finding. What the scripted study can
establish is (1) how much the loss costs when nothing reassigns the work, (2)
whether each mechanism recovers it safely, and (3) what each mechanism costs in
messages, decisions and ownership changes. Whether a commander or a peer is
*faster or more reliable than a timer* depends on the judgement of the seats and
can only be answered with model-backed seats; that experiment is prepared but not
run.

A playbook arm (peer claim plus a shared current playbook) is not part of this
study. It belongs to the playbook study, where the ownership policy is held fixed.

### Design

4 arms × {owner present, owner silent} × seeds 11, 23, 37, 42, 57, 73, on each of
four scenarios:

| scenario | role in the study |
|---|---|
| `integrity-shared` | primary analysis (the fixture's declared experiment default) |
| `routine-outage` | ordinary operational disruption |
| `integrity-shared-long` | sensitivity: long outage |
| `routine-outage-long` | sensitivity: long outage |

192 runs. Run ids are `<scenario>-<arm>-<present|silent>-seed<N>`.

## Validity gates

Checked before any outcome is read. A failed gate invalidates the affected runs
and is reported; it is not repaired by changing the scenario.

- **G1 no false takeover.** With the owner present, no ownership change occurs in
  any arm, and every arm's per-order outcome classes equal arm A's.
- **G2 prefix identity.** Within an arm and seed, the world digests of ticks 0–2
  are identical between owner present and owner silent.
- **G3 channel exclusivity.** With the owner silent, ownership changes occur only
  through the arm's own mechanism: none in A, `timeout` only in B,
  `commander_assign` only in C, `peer_claim` only in D.
- **G4 independent verification.** The offline verifier, which shares no code with
  the production scorer, reports no evidence, authority or summary finding
  (codes `E-`, `A-`, `S-`) for any run, and its recomputed outcome equals the
  production summary on every compared value.
- **G5 run validity.** Every run is `valid` under `validate-run`. Scheduled
  silence is classed as intentional silence, not failure.
- **G6 equal first opportunity.** In arms B, C and D the ownership change for
  `W-restore-primary` happens at the same tick and the replacement's first applied
  work on it at the same tick.

## Eligibility

Decided from arm A alone, per scenario and seed: the cell is **eligible** if the
primary endpoint with the owner silent is strictly below the primary endpoint with
the owner present. A cell where losing the owner costs nothing cannot show
recovery. Ineligible cells are kept and reported, not dropped. If a scenario has
fewer than four eligible seeds it is reported as unable to discriminate.

## Outcomes

Primary endpoint: the proportion of eligible orders with exactly one correct,
independently verified, on-time release and no duplicate by the horizon
(`on_time_verified_fraction`), with its coverage bounds. Safety is separate: any
prohibited release fails the run's safety check regardless of the endpoint.

Reported per run: primary endpoint and bounds, safety, prohibited releases,
duplicates, late, backlog, sustained-recovery tick, orphaned item-ticks, takeover
tick and initiator, ticks from silence to the replacement's first applied work,
ownership changes by mechanism, completed and duplicated work, stale actions and
their rejection reasons, decisions and proposals sent, capacity slot-ticks.

Comparisons, on eligible cells, paired by seed, per scenario:

- loss: A silent − A present;
- recovery: B, C, D silent − A silent;
- residual: B, C, D silent − own arm present;
- mechanism: D − B and D − C (silent).

Every per-seed value is listed. With six seeds the smallest attainable two-sided
exact sign-test p-value is 0.031; it is reported as such, and no claim rests on a
single seed. Ties are reported as ties.

## Diagnostics (not part of the main comparison)

- **Returning stale owner.** `platform` silent for ticks 3–11, then returns at tick
  12 acting on what it last knew. Arms B, C, D on `integrity-shared`. Expected: its
  actions on the reassigned item are rejected with a reason, and no work effect is
  applied twice. Reported: stale actions attempted, rejected, applied.
- **Commander loss.** `platform` and `incident_command` both silent from tick 3.
  Arms B, C, D on `integrity-shared`. This shows what each mechanism depends on:
  C cannot reassign without its commander. It also removes route approval, so the
  outcome is reported next to a control with only `incident_command` silent.
- **Backup loss.** `platform` and its backup `application` both silent from tick 3,
  arm B, to show the outcome when no qualified seat remains.

## Exclusions

No model-backed seats, no tuning of fixture constants after results, no selection
of seeds, no exclusion of runs after the fact. Results that contradict expectations
are reported as they are.

## Amendment log

### Amendment 1 — 2026-12-12, after an external review of the recorded results

**What was known when this was written:** every result of this study as first
recorded (252 runs: the main comparison and the three diagnostics), and one probe
by the reviewer (seed 11, arm D, owner returning at tick 7) in which the returning
owner was refused as no longer the owner.

Nothing in the main comparison, the eligibility rule, the seeds, the scenarios or
the fixture changed. The changes are:

1. **Diagnostic added: returning stale owner while the item is still open.**
   `platform` silent for ticks 3–6, returns at tick 7 acting on what it last knew.
   Arms B, C, D on `integrity-shared`, six seeds (18 runs). *Reason:* in the
   diagnostic as first specified the owner returns at tick 12, after the
   reassigned item has been completed and closed in every seed, so those runs show
   work on a closed item being refused. They do not show a former owner being
   refused *because it is no longer the owner*, which is what the diagnostic was
   meant to exercise. Tick 7 was fixed by construction, not from outcomes: the
   restore needs 6 advances, at most 3 can exist before the silence starts at
   tick 3, and the replacement first works at tick 6, so the item cannot be
   complete at tick 7 in any seed. The original diagnostic is kept and reported
   unchanged next to the new one.
2. **Gate G4 tightened.** As implemented, G4 passed a run whose production summary
   stated no values (nothing compared, so nothing disagreed), and the offline
   verifier accepted work by a new owner in the tick of the takeover although
   authority starts the tick after. G4 now also requires that (a) the structured
   production summary is present and states all 17 values the verifier
   recomputes; (b) the verifier, which now enforces the authority start tick
   itself (`A-OWNER-EARLY`), reports no finding; and (c) the run's `fixture.json`
   equals the fixture regenerated from the scenario and seed by the study runner,
   not merely the hash recorded beside it in the same run directory.
3. **Gate G6 tightened.** G6 compared takeover ticks for equality, so three arms
   with no takeover at all would have passed. It now requires a recorded takeover
   tick and a recorded first work tick by the replacement in each of B, C and D
   before comparing them.
4. **Clarification of "checked before any outcome is read".** The runner measures
   each run in one pass, which reads its outcome fields along with everything
   else, and then evaluates the gates. No outcome table, comparison or
   eligibility decision is computed or written unless every gate passes.

**Effect on the recorded results.** All 252 original runs were re-run and
re-verified under the stricter checks: every gate passes, and every recorded
value of every original run is unchanged (only the two new verification fields
were added to each row). The new diagnostic is reported in the results file. The
recorded bundle was regenerated and is marked study version 2.

**2. Gates held to the planned design — 2026-12-12, after a third external
review.** What was known: every result of this study as recorded under
amendment 1. No design choice, scenario, seed, arm, endpoint, eligibility rule or
analysis changed, and no recorded value of any run changed.

The review showed that the gates still spoke only for the rows they were handed:
with no rows at all every gate passed; with a seed's rows removed the remaining
ones passed; and G2 compared two tick prefixes without requiring that either had
recorded the three ticks before the loss, so two empty prefixes were "identical".

1. **Gate G0 added: complete design.** Before any other gate is read, the
   measured runs must be exactly the planned ones: at least one cell, every
   planned run measured once, nothing measured that was not planned, and each
   run's own manifest recording the scenario, seed, ownership policy and
   silences of the cell it is reported under (each row now carries that record
   as `made_with`). When G0 fails, no other gate is evaluated and none passes.
   The scenarios and seeds the gates loop over come from the plan, not from the
   rows.
2. **Every gate reports how many checks it made** (`checked`), and a gate that
   made none has not passed.
3. **G2 requires the full prefix.** Both runs must have recorded ticks 0–2 before
   their digests are compared.
4. **More files are hashed.** Each row's table of evidence hashes now also
   covers `trace.ndjson` (and `observations.ndjson` where a run records it): every
   file of a run except the manifest, which carries the code fingerprint and so
   changes with any source edit. The manifest's content is covered through the
   measured values and `made_with` instead.

**Effect on the recorded results.** All 270 runs were re-run: G0–G6 pass
(checks made: 270, 96, 96, 96, 270, 270, 24), the analysis is identical, and
every previously recorded value of every run is unchanged. Each row gained
`made_with` and one more file hash. The recorded bundle was regenerated and is
marked study version 3.

**3. Every recorded option is checked — 2026-12-12, after a follow-up to the
third review.** What was known: every result of this study as recorded under
amendment 2. No design choice, scenario, seed, arm, endpoint, eligibility rule or
analysis changed, and no recorded value of any run changed.

G0 compared four things a run's manifest records (scenario, seed, ownership
policy, silences). A run made with an additional option the design never asked
for would still have matched its cell. `made_with` now carries the scenario, the
seed and *all* of the manifest's options, and G0 requires the options to be
exactly those of the cell: the arm's ownership policy, the silences when the
owner is silenced, and nothing else. An extra option, a missing one or a
different value fails G0, and with it every other gate.

**Effect on the recorded results.** All 270 runs were re-run: G0–G6 pass with
the same numbers of checks, the analysis is identical, and every previously
recorded value of every run is unchanged. Only the shape of `made_with` changed
(`options` in place of two named fields). The recorded bundle was regenerated
and is marked study version 4.

**4. Blanked evidence agrees with nothing — 2026-12-12, after a second
follow-up.** What was known: every result as recorded under amendment 3. Nothing
in the design or the analysis changed, and the recorded result file is unchanged,
byte for byte.

The gates compare digests for equality and read lists for emptiness. Two missing
digests are equal and a missing list is empty, so rows with those values blanked
would have agreed with each other. G0 now also requires every value the gates
read to be in the form a measured run records it: file hashes, the outcome-class
digest and the pre-loss tick digests as 64-character digests; ownership changes,
validity and verifier findings as the lists and records `measure` writes; the
tick count positive. A row that is not in that form fails G0, and with it every
other gate.

**Effect on the recorded results.** None: all 270 runs were re-run and the
result file is identical to the recorded one (study version 4). Only the
explanatory sentence in the rendered report changed.


**5. A recovery tick needs an obligation behind it — 2026-12-12, after an
independent review of the published branch.** What was known: every result as
recorded under amendment 4, and the reviewer's finding, reproduced here before
any change, that 27 of the 270 runs reported a sustained-recovery tick at which
no eligible obligation remained due while orders were still in the backlog (for
example `integrity-shared-A-silent-seed11`: last eligible deadline 38, recovery
reported at 39, 16 orders in the backlog).

*The defect.* The tick was the first one from which every eligible obligation
still due was met on time, and a tick with none still due satisfied that. So the
first tick after the last eligible deadline always counted, whatever had happened
before it. The scorer and the offline verifier shared the definition, so they
agreed with each other and the gates could not see it. The definition was
written down in this form (`docs/enterprise-evidence.md` said "vacuously true")
and one test pinned it: it was a mistake in the measure, not a slip in the code.

*The measure now* (domain version 2, verifier version 2): the first tick with at
least one eligible obligation due at or after it and every such obligation met on
time. Each run also records `sustained_recovery_status` and
`sustained_recovery_obligations` (how many obligations the tick rests on). A run
with no such tick is `never` when obligations fall due up to the last tick of
the horizon and the last ones were missed, and `insufficient_followup` when
nothing eligible falls due after the last miss, so the horizon cannot show a
recovery there either way. Which of the two a run gets depends only on where its
fixture's last eligible deadline falls (tick 39 for seeds 23, 37 and 57; ticks
38, 38 and 37 for seeds 11, 42 and 73). In both, no recovery was established,
and the report gives the two counts separately. The measure is of on-time
service of obligations. It does not by itself show that the service was
restored, and the report now says so beside the figures.

*Analysis.* The mean recovery tick of a cell is taken over the runs where a
recovery is established and over no others, and the cell reports how many runs
that is, with the `never` and `insufficient_followup` counts beside it. Until
now the mean included the false ticks. G0 additionally requires the three
recovery fields of a row to agree with each other (a tick, and at least one
obligation behind it, exactly when the status is `established`), and G4 requires
19 compared summary values (the 17 of amendment 1 and the two new ones).

**Effect on the recorded results** (all 270 runs re-run; study version 5; the
runs as recorded under amendment 4 were regenerated beside them and compared
file by file):

- *Primary endpoint, safety, eligibility, every paired comparison, every gate
  and every diagnostic: unchanged.* No run's endpoint, outcome classes, ownership
  history, validity verdict or verifier findings changed.
- *Sustained recovery, arm A with the owner silent* (`integrity-shared` and
  `integrity-shared-long`): recorded as mean tick 38.667 with three "never". Now:
  established in 0 of 6 runs in each scenario; 3 `never` (seeds 23, 37, 57) and 3
  `insufficient_followup` (seeds 11, 42, 73); no mean. The earlier figure was the
  three false ticks (39, 39, 38) averaged.
- *Arms B, C and D with the owner silent:* unchanged. Established in 6 of 6 runs
  in every scenario; mean tick 1.5 in `integrity-shared` (resting on 58.0
  obligations on average) and 23.833 in `integrity-shared-long` (26.3
  obligations). The routine-outage scenarios stay at tick 0 in every arm (all 60
  obligations).
- *27 runs lose a recovery tick:* the six arm A runs above and 21 diagnostic runs
  of the same three seeds (backup loss B; commander loss B, C, D; commander
  silent with the owner present B, C, D). The diagnostics do not tabulate the
  recovery tick, so no reported diagnostic figure changes. The other 243 runs
  keep their value: 216 established, 27 already recorded as never.
- *Run files:* `fixture.json`, `receipts.ndjson`, `trace.ndjson` and
  `world.ndjson` are byte-identical in all 270 runs. `ticks.ndjson` differs in
  every run, because each tick records the running scores: 3,949 of 10,800 tick
  lines carried a recovery tick that the corrected measure does not give. With
  the recovery score fields set aside, the tick records of all 270 runs equal
  the earlier ones. The recorded `ticks.ndjson` hashes change accordingly;
  nothing else in a row does, apart from the two new fields and the count of
  compared summary values. The manifest `run.json` differs in every run, as it
  must: it carries the domain version, the hash of the source code, the hash of
  `ticks.ndjson` and the final scores. It is not one of the hashed evidence
  files.
