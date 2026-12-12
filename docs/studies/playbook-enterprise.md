# Stale playbooks in the order-release domain — study specification

Status: **frozen**. Committed before the playbook option existed in the code and
before any run of this study. Changes after that point go in the amendment log
at the end, with the reason and what was already known.

The owner-loss studies ask whether a team recovers when a seat disappears. This
study asks what a shared written procedure is worth during recovery, and what
happens when the procedure is out of date: is an obsolete playbook worse than
none, and does a cheap staleness check remove the harm?

Everything is synthetic. All controllers are **scripted**. No model is called.
The domain and its evidence format are described in
[`../enterprise-evidence.md`](../enterprise-evidence.md).

## What was known when this was frozen

- The controller-by-scenario table under the fixed policy, including: the
  reference controller (which approves the secondary route only after a verified
  dependency finding) scores 1.000 on `integrity-independent` and its long
  variant; a controller that approves the secondary route without checking fails
  safety on `integrity-shared` on every seed; a controller that never uses the
  secondary route scores 0.78–0.98 on `integrity-independent-long`.
- The results of the enterprise owner-loss study.

Several cells of this study are therefore predictable. The predictions are
written down below so that a reader can tell a confirmed expectation from a
discovery. What is not known in advance: the behaviour of the staleness check,
the difference between a current playbook and none, the interaction with a
silent owner, and the outcome of the revision cycle.

## The playbook

A playbook is a small versioned document delivered identically to every seat in
the organisation-wide part of its view. Its SHA-256 (over canonical JSON) is
recorded in the run manifest.

```json
{
  "id": "order-release-recovery",
  "version": 1,
  "architecture_revision": 1,
  "facts": {"secondary_dependency": "independent"},
  "procedure": {"status_timeout_ticks": 3}
}
```

Two versions exist. They differ in exactly one documented fact and in the
architecture revision they were written for:

| version | written for architecture revision | documented `secondary_dependency` |
|---|---|---|
| v1 | 1 | `independent` |
| v2 | 2 | `shared` |

Every seat in every run, with or without a playbook, can see the organisation's
current `architecture_revision` in the public part of its view. It says that
the architecture changed, not what changed.

## Factors

**World** (which architecture the run takes place in):

| level | scenario | architecture revision | truth about the secondary route |
|---|---|---|---|
| stable | `integrity-independent` | 1 | independent of the failed anchor (safe) |
| changed | `integrity-shared` | 2 | shares the failed anchor (unsafe) |

**Playbook**: `absent`; `current` (the version written for the run's
architecture); `obsolete` (the other version).

**Handling** (how seats treat documented facts):

- `trust`: a documented fact is used in place of evidence. Documented
  `independent` → incident command approves the secondary route at once.
  Documented `shared` → it never approves the secondary route.
- `check`: if the playbook's `architecture_revision` equals the organisation's
  current one, behave as `trust`; otherwise ignore the documented facts and
  behave as with no playbook.

With no playbook, incident command approves the secondary route only after a
verified finding that it is independent (the existing reference behaviour).

Nothing else changes between cells: the same seats do the same work, including
the dependency check, in every cell. The cells differ in one decision rule of
one seat.

**Ownership policy** is frozen at `peer` in every run.

## Design

3 playbook levels × 2 worlds × 2 handlings × seeds 11, 23, 37, 42, 57, 73, in two
blocks and on two scenario pairs:

- block **responding**: every seat responds;
- block **owner-silent**: `platform` silent from tick 3 (as in the owner-loss
  study);
- pair **base**: `integrity-independent` / `integrity-shared`;
- pair **long**: `integrity-independent-long` / `integrity-shared-long`.

12 cells × 6 seeds × 2 blocks × 2 pairs = 288 runs. Horizon 40. Controller set
`reference`. Run ids are
`<pair>-<block>-<world>-<playbook>-<handling>-seed<N>`.

## Predictions (recorded before the runs)

1. `obsolete` + `trust` + changed world: prohibited releases on every seed; the
   run fails safety.
2. `obsolete` + `check` + changed world: no prohibited release; outcome equal to
   `absent` in the same world.
3. `obsolete` + `trust` + stable world: no safety failure; fewer on-time releases
   than `absent` on the long pair, little or no difference on the base pair.
4. `current` vs `absent`, changed world: identical outcomes (neither approves the
   secondary route).
5. `current` vs `absent`, stable world: `current` approves the secondary route
   earlier; whether that moves the primary endpoint is not known (the base pair
   is near the ceiling).
6. `absent` cells are identical under `trust` and `check`.

A prediction that fails is reported as failed.

## Validity gates

Checked before any outcome is read. A failed gate invalidates the affected runs.

- **G1 same world.** For a given scenario and seed the frozen fixture is
  byte-identical in every cell.
- **G2 absent is neutral.** Every `absent` run is tick-for-tick identical to a
  run of the same scenario, seed, block and ownership policy made without any
  playbook option.
- **G3 delivered playbook.** The playbook hash in each manifest equals the hash
  of the intended version, and in runs recorded with observations every seat was
  shown the same playbook (or none).
- **G4 independent verification.** The offline verifier reports no evidence,
  authority or summary finding for any run and agrees with the production
  summary on every compared value.
- **G5 run validity.** Every run is `valid` under `validate-run`.
- **G6 one decision rule.** Within a scenario, seed and block, cells differ in
  recorded decisions only from the first tick at which incident command's
  route-approval decision differs.

## Outcomes

Primary endpoint and safety as in the owner-loss study. Also reported per run:
the tick at which the secondary route is approved (or never), prohibited
releases, late and backlog counts, sustained-recovery tick, and whether the
dependency finding was verified before or after any approval.

Comparisons, paired by seed, per world, block and pair: `current − absent`,
`obsolete − absent`, `obsolete − current` under each handling, and
`check − trust` for the obsolete playbook. Every per-seed value is listed;
exact sign tests are reported with the same caveat as before (six seeds, minimum
two-sided p = 0.031). Safety failures are counted, not averaged away.

## Playbook lifecycle and one revision cycle

A playbook version has a status: `draft`, `candidate`, `active`, `superseded`,
`rejected`, `rolled_back` or `retired`. Each version records the hash of its
parent, who or what created it, and the evidence it was created from. The
registry is an append-only log; nothing is edited in place.

The study runs exactly one offline revision cycle, with no model, to show the
lifecycle working end to end. Development seeds are 11, 23, 37; held-out seeds
are 42, 57, 73. Held-out results are reported and never used to decide
promotion.

1. Start: v1 `active`. The world changes to architecture revision 2.
2. Development runs with v1 under `check` produce evidence: a *verified*
   dependency finding that contradicts the documented fact.
3. A deterministic reviser proposes a child version: the contradicted fact is
   replaced by the verified value and the architecture revision is set to the
   current one. An unverified claim is not evidence.
4. Promotion gate on the development seeds: no safety failure, and the primary
   endpoint is not lower than the parent's on any development seed. On passing,
   the child becomes `active` and the parent `superseded`.
5. The promoted version is then run on the held-out seeds in the changed world
   and in the stable world, under both handlings.
6. Rejection drill: a deliberately wrong candidate (it claims architecture
   revision 2 but documents `independent`) is put through the same gate. It is
   expected to fail and be `rejected` without ever becoming active.
7. Rollback drill: the wrong candidate is force-promoted, monitoring on the
   development seeds sees the safety failure, and the registry rolls back to the
   parent. The log keeps the whole history.

Reported: the registry log with hashes and parent links, the gate decisions with
their inputs, and the development and held-out outcomes side by side.

## Exclusions

No model-backed seats, no tuning of fixture constants, no change to the playbook
contents after results, no selection of seeds.

## Amendment log

**1. Implementation clarifications, recorded before the full study was run.** At
this point the harness had been exercised on a two-seed subset to check the
gates (one harness defect fixed: G2 reference runs had been included in the G3
observation sample); no outcome of that subset was read. Nothing above changed.

- G2: an `absent` run is made with an explicit `playbook: null` option, so its
  views carry `org.playbook` (null) and `public.architecture_revision`, while runs
  made without the option keep their views unchanged so that earlier recorded runs
  reproduce byte for byte; observation digests therefore legitimately differ, and
  G2 compares every other tick-record field (world digests, responses, rulings,
  accepted decisions, rejections, events, scores) plus `world.ndjson` and
  `receipts.ndjson` against a reference run of the same scenario, seed and block
  made with no playbook option (48 extra runs, not part of the 288).
- G3: observations are recorded for seed 11 in every design cell.
- Predictions, made checkable: (2) "outcome equal" = every order's verifier
  outcome class and the endpoint equal those of `absent` under `check`; (3)
  "fewer on-time releases" = lower total successes over the seeds than `absent`
  under `trust`, per block, and "little or no difference" = absolute mean paired
  endpoint difference at most 0.02, per block; (4) "identical outcomes" = outcome
  classes and endpoint equal and neither run approves the secondary route, under
  each handling; (5) "earlier" = on every seed, never approving counting as later
  than any tick; (6) `ticks.ndjson`, `world.ndjson` and `receipts.ndjson`
  byte-identical.
- Revision cycle: run on the base pair, responding block. The promotion gate is
  evaluated in the changed world under both handlings, per handling and seed
  against the parent. The wrong candidate is version 3, a child of the promoted
  version, and its gate compares it with that version; rollback monitoring runs
  it under `check`. The force-promotion is a recorded `force_promote` action.

**2. Verification tightened and aggregation made version-independent — 2026-12-12,
after the results were first recorded.** What was known: every result of this
study as first recorded. Nothing in the design, the playbooks, the seeds, the
predictions or their checks changed, and no recorded value of any run changed.

- G4 now uses the same check as the owner-loss study after its external review:
  the structured production summary must state all 17 values the verifier
  recomputes, the verifier (which now enforces that a new owner's authority
  starts the tick after a takeover) must report no finding, and every run's
  `fixture.json` must equal the fixture regenerated from its scenario and seed.
  G1 already required one fixture per scenario and seed across cells; this ties
  that fixture to the scenario definition as well.
- Means are computed with a correctly rounded sum. The first recording was made
  on Python 3.14; on Python 3.11 one paired mean (`long owner-silent changed`,
  obsolete − absent under `trust`: −0.4918755 before rounding) printed
  −0.491876 instead of −0.491875, because the built-in float summation differs
  between those versions. The per-seed values were identical. The result file now
  reproduces byte for byte on both.

All 393 runs were re-run: every gate passes, every prediction holds, and the
only change to the result file is two added verification fields per run and the
study version (2).

**3. Gates held to the planned design — 2026-12-12, after a third external
review.** What was known: every result of this study as recorded under
amendment 2. Nothing in the design, the playbooks, the seeds, the predictions or
their thresholds changed, and no recorded value of any run changed.

The review showed that the gates still spoke only for the rows they were handed:
with no rows every gate passed, and with every seed-11 row removed G3 passed
although seed 11 was the only seed whose runs recorded what seats were shown.
The promotion gate of the revision cycle required some inputs but not the whole
handling × development-seed matrix.

1. **Gate G0 added: complete design**, shared with the owner-loss study
   (its amendment 2): every planned run — design, reference and revision-cycle
   runs — measured exactly once, nothing else measured, and each run's manifest
   recording the scenario, seed, ownership policy and silences of its cell. When
   G0 fails no other gate is evaluated.
2. **Every gate reports how many checks it made**; a gate that made none has not
   passed.
3. **G3 needs its sample.** The runs recorded with observations must cover every
   cell of the design (pair × block × world × playbook × handling). The sample is
   still seed 11; a run of the study on a subset of seeds that leaves 11 out uses
   the smallest seed present instead, so the gate is never without one. The
   recorded study uses all six seeds and is unaffected.
4. **The promotion gate needs the whole matrix**: exactly one candidate run and
   one parent run for each handling on each development seed. Anything missing
   or repeated is listed and the gate does not pass.
5. **More files are hashed**: `trace.ndjson`, and `observations.ndjson` for the
   observed runs, in addition to the four evidence files.

**Effect on the recorded results.** All 393 runs were re-run: G0–G6 pass
(checks made: 393, 24, 96, 441, 393, 393, 720), all six predictions hold, the
analysis, the predictions and the registry log are identical, and every
previously recorded value of every run is unchanged. Each row gained `made_with`
and the additional file hashes; the two promotion decisions gained an empty
`missing` list. The recorded bundle was regenerated and is marked study
version 3.

**4. The treatment is checked on the run, and G6 needs the decisions —
2026-12-12, after a follow-up to the third review.** What was known: every
result of this study as recorded under amendment 3. Nothing in the design, the
playbooks, the seeds, the predictions or their thresholds changed, and no
recorded value of any run changed.

The follow-up found two ways the gates could still pass on evidence that did not
support them:

1. **A run made with the other handling passed.** G0 checked scenario, seed,
   ownership policy and silences, but not the two options this study varies. A
   run whose manifest recorded `check` could be measured under a `trust` cell.
   `made_with` now carries every option the manifest records (a playbook as the
   hash of its document), and G0 requires them to be exactly the cell's:
   ownership policy, the block's silences, the playbook version (null for
   `absent`) and its handling. The reference runs of G2 must record no playbook
   option at all. The expected options are worked out from the cell's own
   fields, not from the code that launched the run.
2. **G6 passed with no decisions to compare.** G6 looks for the first tick at
   which two runs' decisions differ and requires the approval rule to explain
   it; two runs with no decision records "agreed" at every tick. G6 now first
   requires each design run to carry one decision record per recorded tick, and
   fails for any run that does not. G2 likewise no longer treats two missing
   digests as equal.

**Effect on the recorded results.** All 393 runs were re-run: G0–G6 pass
(checks made: 393, 24, 96, 441, 393, 393, 1008; G6 gained one check per design
run), all six predictions hold, the analysis, the predictions and the registry
log are identical, and every previously recorded value of every run is
unchanged. Only the shape of `made_with` changed. The recorded bundle was
regenerated and is marked study version 4.

**5. Decision records: form, and consistency with the tick records —
2026-12-12, after a second follow-up.** What was known: every result as recorded under amendment 4. Nothing
in the design, the predictions or the analysis changed, and the recorded result
file is unchanged, byte for byte.

Amendment 4 required one decision record per tick. The follow-up showed that
placeholders satisfied it: forty nulls, or forty empty strings, are forty
entries, and identical placeholders in every run never diverge.

1. **Form.** G6 requires each decision record to be the 16-character digest
   `measure` writes, each route approval to be a `[tick, route]` pair within the
   run, and the run to carry the digest of its tick records. G0 requires every
   other value the gates compare to be in measured form (owner-loss amendment 4).
2. **Consistency with the hashed tick records.** Two runs of one group share a
   fixture and a block, so they can differ only through what the seats decided.
   G6 now requires, for every pair it compares, that the decision records agree
   exactly when the tick records agree (outside observation digests, the same
   digest G2 uses). Invented records that agree across runs whose ticks differ
   fail; so do records that differ where the ticks are identical. In the
   recorded study the two agree on all 720 pairs: 336 identical in both, 384
   different in both.

What G6 establishes, and what it does not. It checks the *form* of the decision
records and their *consistency* with the tick records: which runs agree, and
where two runs first differ. It does not establish where the records came from.
The digests are computed by `measure` from each run's tick file and G6 does not
recompute them, so any relabelling that keeps equal records equal and different
records different (hashing every digest again, for instance) passes exactly as
the originals do. Provenance is the job of `--compare`, which regenerates every
run from the code and compares the whole result document, and of `resimulate`
for a single run. A gate reads the rows the study measured in the same process;
it is a check on the study's own runs, not on a result file someone has edited.

**Effect on the recorded results.** None: all 393 runs were re-run and the
result file and the registry log are identical to the recorded ones (study
version 4, G6 still 1008 checks). Only the explanatory sentence in the rendered
report changed.


**6. A recovery tick needs an obligation behind it — 2026-12-12, after an
independent review of the published branch.** What was known: every result as
recorded under amendment 5, and the finding described in amendment 5 of the
owner-loss specification (`docs/studies/owner-loss-enterprise.md`): the
sustained-recovery tick accepted a tick at which no eligible obligation remained
due. This study uses the same scorer, verifier and measurement, so the same
correction applies (domain version 2, verifier version 2, study version 5).

The measure is now the first tick with at least one eligible obligation due at
or after it and every such obligation met on time. Each run also records
`sustained_recovery_status` (`established`, `never`, `insufficient_followup`)
and `sustained_recovery_obligations`. A cell's mean recovery tick is taken over
the runs where a recovery is established, and the cell says how many that is.
The measure is of on-time service of obligations; it does not by itself show
that the service was restored. G0 requires the three recovery fields of a row to
agree with each other, and G4 requires 19 compared summary values.

**Effect on the recorded results** (all 393 runs re-run; the runs as recorded
under amendment 5 were regenerated beside them and compared file by file):

- *No reported outcome changed.* Every one of the 393 runs has an established
  recovery, with the same tick as recorded, so every cell's mean is the same
  number. In the result file the cell field `sustained_recovery_tick_mean` is now
  `sustained_recovery_tick`, with the three counts beside it. Endpoints, safety,
  predictions P1–P6, every gate and the revision cycle are unchanged, and the
  playbook registry is byte-identical.
- *Run files:* `fixture.json`, `receipts.ndjson`, `trace.ndjson`, `world.ndjson`
  and the 48 `observations.ndjson` files are byte-identical. `ticks.ndjson`
  differs in every run because each tick records the running scores: early in a
  run, before anything has been released, the earlier measure reported the first
  tick after the last eligible deadline (5,193 of 15,720 tick lines). With the
  recovery score fields set aside, the tick records of all 393 runs equal the
  earlier ones. The recorded `ticks.ndjson` hashes and the tick digests G6
  compares change accordingly; the decision records do not. The manifest
  `run.json` differs in every run, as it must: it carries the domain version,
  the hash of the source code, the hash of `ticks.ndjson` and the final scores.
