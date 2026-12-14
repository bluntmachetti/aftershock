# Recovery studies: owner loss and stale playbooks

Technical note for the work on the `recovery-benchmark` branch. It records what
was built, what was measured and what the measurements do and do not show.

Everything here is **scripted and offline**: no model was called, no credential
is needed, and every number can be regenerated from a clean checkout once its
dependencies are installed. A small live-model pilot was run afterwards and is reported apart from these studies
([`bench/live/order-release-pilot`](../bench/live/order-release-pilot/README.md)).

The 2026 hackathon results (`bench/results/`, `demo_runs/`, the README tables)
are unchanged and still reproduce; see "Published runs" below.

## The question

A team is working an incident. The person who owns a critical piece of work stops
responding. Does the team recover, and does it matter *how* the work is handed on:

- **A fixed** — nobody may take it over;
- **B automatic timeout** — a timer reassigns it to the next qualified seat;
- **C commander** — the commander assigns it;
- **D peer claim** — a qualified peer claims it;
- **E** (Town only) — peer claim with a shared, current playbook.

Then: what is a shared written procedure worth during recovery, and what happens
when it is out of date?

## Short answer

1. **Losing the owner is costly when nobody may take over, in both domains.** Town:
   mean lives saved 111.0 → 85.3 over six seeds. Order-release domain: the share of
   orders released correctly and on time falls from 0.997 to 0.257.
2. **Any reassignment mechanism recovers most or all of it, safely.** Town recovers
   56–86% of the loss per seed; the order-release domain recovers all of it when
   the remaining work is short and about three quarters when it is long. In the two
   owner-loss studies no effect was applied twice and no prohibited release
   occurred in any run.
3. **The three mechanisms tie exactly, on every seed.** This is a designed property
   of these studies, not a discovery: the clocks are matched so that every
   mechanism's replacement can first work in the same tick, and scripted seats have
   no attention limit. Under those conditions a plain timer does as well as a
   commander or a peer and sends the fewest messages. Whether peer-initiated
   takeover is better or worse when the seats are language models is **not**
   answered here.
4. **In this fixture, an out-of-date playbook that is trusted is worse than no
   playbook, and a cheap staleness check removes the harm.** Trusted and obsolete,
   it caused prohibited releases in all 24 changed-world runs: four conditions
   (two scenario pairs, owner responding or silent) over the same six seeds, not
   24 independent replications.
   Checked against the current architecture revision, it behaved exactly like
   having no playbook. The playbook documents a single fact and the check reads a
   revision number; the result was predicted from the design before the runs.
5. **A current playbook did not change the outcome measure.** In the stable
   world it moved a route approval from tick 5 to tick 0, but the endpoint was
   already at its ceiling.
   That is a null result on the endpoint and is reported as one.

## What had to be repaired first

The studies depend on the harness being trustworthy, so that came first. Each
defect below is pinned by a regression test. Runs recorded
before these changes replay under the old behaviour (`society-protocol/1`), which
is kept; new runs use `society-protocol/2`. That is a change of default, set out
under "Version boundary" below.

| defect | consequence | repair |
|---|---|---|
| A proposal addressed to an unknown or malformed recipient was dropped without a trace | escalations vanished; the sender never learned | typed addressing table (`kernel/routing.py`); every proposal ends in exactly one outcome that is reported to its sender |
| A reply could attach to a different proposal that reused a closed id | a late answer could decide the wrong question | proposal ids are unique per run; replies are bound to the proposal they answer |
| Validation, application and feedback were one step | a decision valid when submitted could be applied to a changed world; refusals were not always fed back | separate lifecycle stages, validate-at-apply, a lifecycle trace (`trace.ndjson`), feedback for every refusal |
| The conformance score counted a rule with no opportunity as fully met, and an escalation as met when it was never delivered | published alignment figures were not comparable across conditions | scorer `conformance/2` beside the unchanged v1; reanalysis in `bench/reanalysis/2026-12-conformance-v2/` (v1 recomputes byte for byte on all 42 archived runs) |
| A resumed benchmark reused cached cells made with a different configuration | a mixed result table | configuration fingerprint over code, scenario, controllers, prompts, options and seed; resume refuses a mismatch |
| A model with no known price was costed at zero | cost per life looked better than it was | unpriced models are reported as unpriced |
| No check that a run was a valid experiment | failed seats, dropped feedback and unrouted proposals passed silently | `validate-run` verdict (valid / invalid / unassessable) and an offline `preflight` with positive and broken controls |

Two further things the verdict shows about already-published runs, stated here
rather than hidden: 26 of the 30 archived model-tier society runs contain 2–9
escalations that fell through to an unconfigured arbiter, so they are `invalid`
under the new verdict (the other four predate the completeness marker and are
`unassessable`); and the legacy scripted Town loses two answered escalations.
The published numbers are left as recorded, with their original definitions.

### Version boundary

Results made before and after this work are not interchangeable without saying
which side they are on. What changed for someone who opts in to nothing:

- **`run`, `bench`, `verify` and `ablation` now use `society-protocol/2`.** Pass
  `--protocol legacy` for the behaviour the published runs were made with. Every
  run records its protocol in its manifest, and a run without the field is
  replayed as legacy. For the scripted Town arm the choice does not move the
  world: on seeds 7, 11, 23, 42, 91, 101, 314 and 2024 the two protocols give
  identical world digests on every tick and identical final scores (what differs
  is that the legacy runs lose answered escalations, as noted above). For model
  arms it has not been measured, because no model was run; a new model run
  should not be pooled with the archived ones.
- **A benchmark resume is stricter.** It refuses cached cells whose
  configuration fingerprint differs, where it used to reuse them.
- **Conformance has two scorers.** `conformance/1` is unchanged and still
  produces the published figures; `conformance/2` is a different definition and
  its numbers are not comparable with them.
- **Identifiers and API responses.** Counterfactual run ids are built
  differently, the run list served to the observatory carries additional fields,
  and streamed summaries carry a tick-accounting version. Existing fields keep
  their meaning.

## One engine, two domains

The engine no longer knows about disasters. A domain supplies the world, the
validation of decisions, the per-seat views and permissions, the resolver, the
events, termination, outcomes and presentation (`src/aftershock/domains/`). Two
domains are registered:

- **town** — the existing disaster simulation, unchanged in behaviour;
- **enterprise** — a synthetic order-release incident with seven seats (incident
  command, security, identity, platform, application, operations,
  communications), multi-tick work with shared capacity, routes that may depend on
  an impaired trust anchor, and hash-chained fulfilment receipts. A second fixture
  (`routine-outage`) covers an ordinary outage with no integrity question.

```bash
uv run aftershock domains
uv run aftershock sim --domain enterprise --scenario integrity-shared --seed 11 --ticks 40 --out runs
```

The two domains are scored on separate scales and are never combined: Town counts
lives saved; the order-release domain reports the proportion of eligible orders
with exactly one correct, verified, on-time release and no duplicate by the
horizon, with safety (any prohibited release) reported separately and never
averaged into it.

**Replay is three different things**, with three commands:

| command | what it does | calls a model |
|---|---|---|
| `inspect-run` | reads a recorded run | never |
| `resimulate` | feeds the recorded decisions through a rebuilt world and compares | never (a refusing provider is installed) |
| `resample` | rebuilds the run and lets the controllers decide again; refused if the seats it rebuilds are not the seats the source recorded | only if a provider is supplied; the CLI never supplies one. The result reports the calls it made |

`resimulate` reports *reproduced* only when the source's files match its own
manifest, the tick records agree, every regenerated evidence file is
byte-identical and the final summary agrees. Agreement of the decisions alone is
reported separately as the weaker claim.

**Evidence.** `aftershock export-evidence <run>` writes one JSON document per run:
setup, controllers (scripted / model with prompt hash / replay), metric names
with units and direction, the validity verdict, ownership history, refusals with
reasons, and every anomaly linked to the file and line it came from. For the
order-release domain an offline verifier (`aftershock verify-evidence`) recomputes
the outcome from the evidence files with code that shares nothing with the
simulation. It is independent as an implementation, not as a specification: both
were written from the same rules by the same hand, so a rule misread once would
be misread in both. What that does and does not establish is set out in
[`enterprise-evidence.md`](enterprise-evidence.md): the computation is
independent, the evidence is written by the producer, and the fixture should be
pinned from outside the run.

## Study 1 — owner loss in Town

Specification (frozen before any treatment run):
[`studies/owner-loss-town.md`](studies/owner-loss-town.md). Results:
`bench/studies/owner-loss-town/`. 5 arms × owner present / silent × seeds 11, 23,
37, 42, 57, 73, 60-tick cap, plus diagnostics; 218 runs. The silent seat is
`infrastructure`. Gates G1–G5 pass. All six seeds are eligible under the rule
fixed in the specification and decided from arm A alone: the owner takes an
effective action at or after the intervention tick when present, and, when
silent, one of its items stays open with unmet needs and a usable unit available
for longer than the timeout. (The loss also costs lives under arm A on every
seed, but that is an outcome, not the rule.)

Lives saved at the cap:

| seed | A present | A silent | B, C, D, E silent | recovered share of the loss |
|---|---|---|---|---|
| 11 | 137 | 118 | 130 | 0.63 |
| 23 | 92 | 85 | 91 | 0.86 |
| 37 | 96 | 55 | 86 | 0.76 |
| 42 | 99 | 83 | 93 | 0.63 |
| 57 | 111 | 65 | 99 | 0.74 |
| 73 | 131 | 106 | 120 | 0.56 |
| mean | 111.0 | 85.3 | 103.2 | |

With the owner present every arm is identical to A (no takeover happens: gate G2).
With the owner silent, B, C, D and E save the same number of lives on every seed.
They differ only in messages: per reassigned item, D spends two ownership actions
(competing claims, one refused), C and E one, B none. No effect was applied twice.

Diagnostics: constraining the commander to the same replacement order changes
nothing; removing the claim action stops D and E from reassigning (the peer action
is causal); with the commander also silent, C cannot reassign and falls back to
A's outcome while the other arms are unaffected.

## Study 2 — owner loss in the order-release domain

Specification: [`studies/owner-loss-enterprise.md`](studies/owner-loss-enterprise.md)
(frozen before the runs; its amendment log records every change made after review).
Results: `bench/studies/owner-loss-enterprise/`. 4 arms × owner present / silent ×
6 seeds × 4 scenarios, plus diagnostics; 270 runs. The silent seat is `platform`,
owner of the primary restore, silent from tick 3. Gates G0–G6 pass.

Primary endpoint, mean over six seeds:

| scenario | A present | A silent | B, C, D silent | eligible seeds |
|---|---|---|---|---|
| `integrity-shared` (restore takes 6 ticks) | 0.997 | 0.257 | 0.997 | 6 of 6 |
| `integrity-shared-long` (restore takes 16 ticks) | 0.879 | 0.257 | 0.742 | 6 of 6 |
| `routine-outage` | 1.000 | 1.000 | 1.000 | 0 of 6 — cannot discriminate |
| `routine-outage-long` | 1.000 | 1.000 | 1.000 | 0 of 6 — cannot discriminate |

- The loss (A silent − A present) is negative on 6 of 6 seeds in both integrity
  scenarios. With six seeds the smallest attainable two-sided exact sign-test
  p-value is 0.031, and that is what these are; no claim rests on a single seed.
- In `integrity-shared` the reassignment arms equal their own owner-present runs
  exactly. In the long variant they recover +0.485 and remain −0.137 below the
  owner-present level: the replacement first works at tick 6, three ticks after
  the owner went silent, and with a 16-tick restore more orders pass their
  deadline first (a mean of 15.2 late orders per run against 7.2 with the owner
  present).
- In both routine-outage fixtures losing the owner costs nothing, because the
  documented independent route carries the load. These cells cannot show recovery
  and are reported as unable to discriminate, not dropped.
- B, C and D tie on every seed in every scenario: takeover at tick 5, first work
  by the replacement (`application`) at tick 6.
- No prohibited release and no duplicated effect in any run of the study.
- **Sustained on-time service** (secondary). With a reassignment every run reaches
  a tick from which every later obligation is met on time: mean tick 1.5 in
  `integrity-shared` and 23.8 with the long restore, 6 of 6 runs in each. With no
  reassignment no run does, in either scenario (0 of 6). The measure is of
  obligations served, not of the service being restored, and it counts a tick
  only if at least one eligible obligation falls due at or after it. Until study
  version 5 it did not require that: the first tick after the last eligible
  deadline was reported as a recovery tick, which gave arm A a recovery figure
  (mean tick 38.7) it never had, in runs with orders still in the backlog. An
  independent review found this; 27 of the 270 runs were affected and no
  endpoint was (amendment 5 of the specification).

Diagnostics:

- **Returning owner.** Returning at tick 12 it finds its item finished and is
  refused because the item is closed. Returning at tick 7, while the reassigned
  item is still open, it is refused as *not the owner* in 18 of 18 runs; nothing it
  submits is applied. (The second diagnostic was added after review, because the
  first does not exercise stale authority; see the amendment.)
- **Commander silent.** Every arm collapses to the arm-A-silent level, with or
  without the owner, because only incident command can approve a release route.
  Reassignment of work does not help when the missing seat holds an approval
  nobody else may give. C additionally cannot reassign.
- **Backup also silent** (arm B): about the same as, or slightly worse than, no
  reassignment.

## Study 3 — stale playbooks in the order-release domain

Specification: [`studies/playbook-enterprise.md`](studies/playbook-enterprise.md)
(frozen before the playbook option existed in the code). Results:
`bench/studies/playbook-enterprise/`. Playbook absent / current / obsolete × world
stable / changed × handling trust / check × 6 seeds, in two blocks (every seat
responding; owner silent) and on two scenario pairs; ownership policy frozen at
`peer`. 288 design runs plus 48 reference and 57 revision-cycle runs. Gates G0–G6
pass; all six predictions written before the runs held.

The playbook documents one fact — whether the secondary route is independent of
the failed trust anchor — and the architecture revision it was written for. Under
`trust` the documented fact replaces evidence. Under `check` it is used only if
its revision equals the organisation's current one.

Mean endpoint (safety failures out of six seeds in brackets where not zero):

| pair, block | stable world | changed world |
|---|---|---|
| base, responding | all cells 1.000; obsolete + trust 0.997 | absent, current, obsolete + check 0.997; **obsolete + trust 0.692 (6)** |
| base, owner silent | as above | 0.997; **obsolete + trust 0.558 (6)** |
| long, responding | all cells 1.000; **obsolete + trust 0.879** | 0.879; **obsolete + trust 0.344 (6)** |
| long, owner silent | all cells 1.000; **obsolete + trust 0.742** | 0.742; **obsolete + trust 0.250 (6)** |

- **Obsolete and trusted, in the changed world:** incident command approves a route
  that now shares the failed anchor. Prohibited releases on every seed in every
  block and pair (all 24 runs: four conditions over the same six seeds). This is
  a safety failure, not a lower score.
- **Obsolete and trusted, in the stable world:** safe, but the playbook wrongly
  says the secondary route is unsafe, so it is never used. Almost no cost when the
  primary comes back quickly (0.997 against 1.000: one seed of six loses one
  order's deadline); a clear one when it does not (1.000 → 0.879, and → 0.742
  with the owner silent).
- **Obsolete and checked:** identical to no playbook, order for order.
- **Current versus none, in the stable world:** approval of the secondary route
  at tick 0 instead of tick 5 on every seed, and no change in the endpoint. Under
  `trust` that earlier approval comes *before* the dependency finding is
  verified. In the changed world the current playbook documents the shared
  dependency and no early approval follows.
- The check is in favour of `check` over `trust` for the obsolete playbook on 6 of
  6 seeds in every changed-world cell and in the long stable cells.

**One revision cycle.** A small append-only registry (`src/aftershock/playbooks.py`)
gives every playbook version a status, a parent hash and the evidence it was
created from. The study runs one offline cycle with no model: with v1 active and
the world changed, development seeds (11, 23, 37) produce a *verified* finding
that contradicts v1; a deterministic reviser proposes a child with the fact
corrected; the promotion gate (no safety failure, endpoint not lower than the
parent's on any development seed) passes and the child becomes active. On the
held-out seeds (42, 57, 73), which play no part in the decision, the promoted
version is safe in every cell. A deliberately wrong candidate fails the same gate
and is rejected; force-promoted for the drill, monitoring sees the safety failure
and the registry rolls back to the parent. The log (`registry.json`, 14 entries)
verifies as a chain.

## Limits and threats to validity

- **Scripted seats.** Every controller is a deterministic policy with no attention
  limit and no misunderstanding. The exact tie between mechanisms follows from
  that plus matched clocks. It says a timer is *sufficient* under ideal seats; it
  says nothing about which mechanism degrades least under real ones.
- **Predictable cells.** Several outcomes were predictable from the design and
  were written down as predictions beforehand. A confirmed prediction is a check
  that the harness behaves as specified, not evidence about organisations.
- **Six seeds.** The smallest attainable two-sided sign-test p-value is 0.031.
  Effects are reported per seed; ties are reported as ties.
- **Ceilings.** The base order-release scenarios sit near 1.0 with the owner
  present. The `-long` variants were added *because* of that: the ceiling had
  been seen in the development controllers' results, and the variants (primary
  restore of sixteen ticks instead of six) were then added by rule so that a
  slow restore has a cost. No outcome of a reassignment arm had been examined at
  that point; the specification records what had (`docs/studies/owner-loss-enterprise.md`,
  "What was known when this was frozen"). They are a response to an observed
  ceiling, not a blind design choice, and are labelled as such.
- **Synthetic fixtures.** The order-release domain is original and small. Its
  constants (three-tick status timeout, six- and sixteen-tick restore, horizon 40)
  are choices. Different choices move the numbers.
- **Recovery is judged by obligations, to the last eligible deadline.** The
  sustained-service tick says from when every later obligation was met on time.
  It cannot see anything after the last eligible deadline (tick 37 to 39,
  depending on the seed), so a service restored only after that point reads as
  not recovered, and a run whose last eligible obligation was missed has no
  recovery time at all. The report separates *never* from *insufficient
  follow-up* for such runs; the split follows the fixture's last deadline, not
  anything the controllers did.
- **Takeover is free.** A replacement gives up nothing to take the work on. With a
  cost for switching, the arms need not tie.
- **Single approver.** In the order-release domain only incident command approves
  routes. The commander-loss diagnostic shows that this, not work ownership, is
  then the binding constraint.
- **Town runs end early.** Under the existing termination rule Town runs stop
  well inside the 60-tick cap: the recorded reference runs lasted 25–31 ticks
  with the owner present and 29–42 with the owner silent.
- **A guard changed arm A.** The ownership layer includes a work-in-flight guard
  that stops the same repair being issued every tick. On its own it moves arm A
  with the owner silent by +11, +13, +23, 0, −2 and +4 lives across the seeds. It
  is applied to every arm and reported, not gated.
- **Evidence is producer-written.** See [`enterprise-evidence.md`](enterprise-evidence.md).
  Within this repository the answer is regeneration: every run is deterministic.
- **Things nobody can establish from the repository:** that no informal tuning
  preceded a frozen specification (commit order shows each specification was
  committed before its results; it cannot show more); and how any of this behaves
  with live models.

## Reproducing

No credentials. Python 3.11 or 3.13. `uv sync --frozen` downloads the locked
dependencies and so needs the network (or an already populated package cache)
once; every command after it runs offline.

```bash
uv sync --frozen
uv run ruff check src tests
uv run pytest -q
uv run aftershock verify --seed 42 --ticks 60

# each study regenerates every run and must equal the recorded result file
uv run aftershock study owner-loss            --out /tmp/s-town --compare bench/studies/owner-loss-town/results.json
uv run aftershock study owner-loss-enterprise --out /tmp/s-ent  --compare bench/studies/owner-loss-enterprise/results.json
uv run aftershock study playbook-enterprise   --out /tmp/s-pb   --compare bench/studies/playbook-enterprise/results.json
```

`--compare` exits 0 when the regenerated result document equals the recorded one
and 3 otherwise, naming the first value that differs. What equality covers
differs by study. The enterprise and playbook result documents carry, for every
run (270 and 393), the SHA-256 of each file the run wrote except its manifest:
fixture, tick records, world, receipts, lifecycle trace and, where recorded,
seat observations. The manifest is left out because it carries a fingerprint of
the source code; what it says the run was made with is recorded in each row and
checked by the studies' first gate. The Town document carries the hashes of the
tick records and world file for the 60 runs of the main comparison only; its 158
diagnostic and reference runs are compared through their measured values.
`aftershock resimulate <run>` is the stricter per-run check. The result files
are identical on Python 3.11 and 3.13 (means use a correctly rounded sum; the
built-in float sum differs between those versions).

A gate cannot pass on no evidence. In the two order-release studies the measured
runs must be exactly the planned ones, each made with exactly the options of its
cell as its own manifest records them, including the playbook version and its
handling where the study varies them (gate G0, evaluated first; if it fails no
other gate is evaluated). Every gate states how many checks it made, and a gate
that made none has failed. Every value a gate compares must be in the form a
measured run records it: two missing digests are not two equal runs. The playbook
study's decision gate (G6) requires one well-formed decision record per tick of
every run, and that two runs' decision records agree exactly when their tick
records do: a check of form and consistency, not of where the records came from.
The Town study
evaluates its gates over the planned seeds and arms, so a missing run is an
error rather than a pass, lists every check it made, and fails any gate that
made none.

What the gates are not: they check the rows the study measured from its own run
files, in the same process. They are not a defence against a result file edited
afterwards, or against rows altered between measurement and checking. That is
what `--compare` is for: it regenerates every run from the code and compares the
whole document.

One run, looked at four ways:

```bash
R=/tmp/s-ent/runs/integrity-shared-D-silent-seed11
uv run aftershock inspect-run     $R
uv run aftershock validate-run    $R
uv run aftershock verify-evidence $R
uv run aftershock resimulate      $R --out /tmp/replays
uv run aftershock export-evidence $R --out /tmp/evidence.json
```

### Side-by-side replay in the observatory

The clearest single picture is the same incident with and without a takeover.
These two commands regenerate two runs of the enterprise owner-loss study
exactly (same scenario, seed and options as its `A silent` and `D silent` cells
for seed 11), this time also recording what each seat was shown:

```bash
uv run aftershock sim --domain enterprise --scenario integrity-shared --seed 11 --ticks 40 \
  --out /tmp/recovery-demo --run-id owner-silent-fixed --record-observations \
  --option ownership_policy=fixed --option 'silence=[{"agent":"platform","from_tick":3}]'
uv run aftershock sim --domain enterprise --scenario integrity-shared --seed 11 --ticks 40 \
  --out /tmp/recovery-demo --run-id owner-silent-peer --record-observations \
  --option ownership_policy=peer --option 'silence=[{"agent":"platform","from_tick":3}]'

cd web && npm ci && npm run build && cd ..
uv run aftershock serve --runs-dir /tmp/recovery-demo --port 8799
# then open http://127.0.0.1:8799/?recovery=owner-silent-fixed&vs=owner-silent-peer&t=12
```

| run | `ticks.ndjson` SHA-256 (equal to the recorded study row) | endpoint |
|---|---|---|
| `owner-silent-fixed` | `16fb4d25d4fc1cbcfb8c8873a0c5c4efd9d27952e47aa7f04d3754ecd9e8177d` | 0.218 |
| `owner-silent-peer` | `d2ce8b3b2d6fe29342a91dc795356aedf2e27fc07f959945621238478c6df661` | 1.000 |

Both share the fixture `af46b072bae5d6d0506e070b4a6db3e728d98c78affc8f2686f59f09672af968`,
which can be given to the verifier as a pin:
`uv run aftershock verify-evidence /tmp/recovery-demo/owner-silent-peer --fixture-sha256 af46b072…`
(use the full hash). The Recovery tab shows, for each run and at the same tick:
who owned each work item and from which tick their authority ran, the
independently verified outcome of every order, what the selected seat was shown,
and every refusal. It prints a paired difference only when the two runs share
domain, scenario and seed. Town runs keep the Map tab; the two domains are never
put on one scale.

Above those panels, order-release runs have an incident board: recovery work,
trust anchors, waiting orders, release routes, releases and findings as recorded
after the scrubbed tick, with what changed since the previous tick outlined. It
is labelled *simulator truth* because no seat saw all of it; what a seat saw is
in the role-visible panel. Its count of releases through an unsafe route is read
from the world state and is not the verifier's count of prohibited releases
(which also covers orders that had to be held and unauthorized dispatches); the
verified-obligations panel is the authoritative one. The board is a view of one
fixture, not a general enterprise console.

### Published runs

Every run published before this work still replays from its recorded decisions,
tick for tick, with no model call:

```bash
uv run aftershock resimulate demo_runs/seed11-society --out /tmp/replays
```

## What has not been done

- **No comparative live-model trial.** Four live runs, one per setup, were made as a smoke
  test ([results](../bench/live/order-release-pilot/README.md)). `aftershock live-pilot` is a dry run by default; with
  `--live` it refuses to start without an explicit dollar and call budget, a price
  for every model and a passing offline preflight, and it stops at the first
  invalid run or when the budget or an abort file says so. See [`live-pilot.md`](live-pilot.md).
- **No takeover-delay sweep, no switching cost, no partial information about who
  is silent.** These are the obvious next variables; see
  [`ROADMAP.md`](ROADMAP.md).
