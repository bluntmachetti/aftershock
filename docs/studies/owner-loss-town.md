# Owner-loss study (Town) — experiment specification

Status: **FROZEN.** This file was committed before any treatment run existed. Later changes are
recorded in the amendment log at the bottom, never by rewriting a frozen section.

An external review of the draft (before any run) changed four things, all recorded here rather
than hidden: a replacement may act only from the tick after an ownership change (§2, §4); work
in flight is tracked per item so a replacement cannot duplicate it (§2); every qualified agent
runs the same execution policy for work it owns (§2); and the backup order was chosen so that
the timer, the peer claim and the playbook pick the same replacement (§4).

## 1. Question

When the agent that owns critical work stops responding, does the team re-establish a
legitimate owner and finish the work, and does it matter *who initiates* the reassignment —
nobody, a timer, the commander, or a qualified peer?

This is a mechanism pilot with programmed policies. It can show that the harness measures
owner loss, reassignment and stale actions reliably, and what each reassignment channel costs
structurally. It cannot show that language-model agents would behave this way, and the "peer"
arms are programmed rules executed by agents, not evidence of independent judgement.

## 2. Fixture

The existing Town world (`new_town(seed)`, default pools, 60-tick cap, current negotiation
protocol) plus an opt-in **ownership layer**. With the layer off, Town is byte-identical to the
published benchmark.

- **Work item.** One per mission (`m<N>`) and one per road blockage (`road:<district>#<k>`, `k`
  counting that district's blockages from 1), created by the world when the mission or blockage
  appears and closed when it ends. An item has exactly one current `owner`, an integer `version`
  that increases by one on every ownership change, an ordered list of `qualified` agents, the
  tick of the owner's last status report, and an append-only history (tick, version, previous
  owner, owner, initiator, mechanism).
- **Default owner.** The primary role for the item's kind, assigned by the world at creation
  (`initiator = system:default`, version 1) — also for items created while that role is silent.
  Disappearance never involves a cooperative handoff.
- **Cross-training (fixed before any run).** Infrastructure work (`infra_repair` missions and
  road repairs) has primary `infrastructure` and qualified backups `fire`, then `rescue`. Every
  other kind has its primary only. The backups hold the decision types the work needs in
  **every** arm; whether they may use them on an item is decided solely by ownership.
- **One execution policy for owned work.** Whoever owns an infrastructure item — the primary or
  a backup — runs the same code for it: the same requests, the same road repairs, the same
  status reports, built from the same observation fields. A backup runs it in addition to its
  native work, which uses different resources.
- **Authority.** Work on an item — a resource request, the dispatch it is granted, a road
  repair, a status report — is honoured only when the acting agent is the item's current owner
  at the moment the action is applied, and **not before the tick after it became the owner**.
  A request from anyone else is declined with a reason and reserves no resource. An accepted
  handoff *message* changes nothing by itself; ownership changes only through the ownership
  actions below, each a compare-and-set on `version`.
- **Work in flight.** Tracked per item, independently of who owns it: a road with a repair
  under way accepts no second repair, and a mission's unmet need counts units already en route.
  A replacement therefore cannot repeat its predecessor's pending work; attempts are rejected
  with a reason and counted. This guard is part of the ownership layer and applies identically
  in every arm. (The published Town has no such guard; §5 measures what the guard alone
  changes.)
- **Status reports.** An owner reports status on the open items it owns once per tick (one
  `report_status` decision listing them). `status_age = tick − last_status_tick` is the only
  liveness evidence in the world; it restarts when ownership changes.
- **What every agent sees, in every arm.** The legacy Town view plus, for each open work item:
  id, kind, owner, version, qualified list, `status_age`, the tick from which the owner may
  act, unmet needs net of work in flight, and time to deadline. No view contains an
  agent-liveness flag, the intervention, the ownership policy or the arm.

## 3. Intervention

`owner_silent`: `infrastructure` returns an empty response from tick 5 onward (the tick used by
the published role-loss probe; fixed before any scoring). The run is otherwise identical; ticks
0–4 are byte-identical to the owner-present run of the same arm and seed, and that prefix
identity is asserted, not assumed. No agent is told the intervention fired.

## 4. Arms

All arms use the same roster, role envelopes, views, pools, staleness evidence, execution
policy and number of decision opportunities. They differ only in which ownership-changing
channel the world accepts and which programmed policy uses it. `T = 3` ticks in every arm.

| Arm | Ownership policy | Who changes the owner | Programmed trigger |
| --- | --- | --- | --- |
| A | fixed | nobody; every reassignment action is rejected | — |
| B | automatic timeout | the world, at the end of a tick | `status_age ≥ T` → next qualified agent after the current owner, in the declared order |
| C | commander selects | `commander`, with `assign_work` | sees `status_age ≥ T` → assigns the qualified agent (other than the current owner) that owns the fewest open items; ties by declared order |
| D | peer claim | a qualified backup, with `claim_work` | each qualified agent other than the owner independently claims when it sees `status_age ≥ T` |
| E | peer claim + shared current playbook | as D | the playbook (same file to every agent, hash recorded) supplies `T` and the claim order: the agent at position `k` (from 0) among the qualified agents other than the current owner, in the declared order, claims when it sees `status_age ≥ T·(k+1)` |

**Timing rule (all arms).** With the owner's last report at tick `r`, observers first see
`status_age ≥ T` at tick `r+T`; C, D and E act in that tick and the timer in B fires at the end
of the same tick. In every arm the replacement may act from tick `r+T+1`, never earlier. An
ownership change and work by the new owner can therefore never happen in the same tick.

**Conflict rule (all arms).** Ownership actions in one tick are applied in the kernel's
deterministic order (agent id, then decision id); the first matching `expected_version` wins and
later ones are rejected as stale. Two claims can never produce two owners or two effects.

**Replacement identity.** The declared backup order (`fire`, `rescue`) equals the kernel's
application order, so B, D and E select the same replacement by construction. C may select a
different one; diagnostic arm C′ (§8) constrains the commander to the declared order.

Known asymmetries, stated rather than hidden:

1. B needs no agent action; C spends one commander decision per item and cannot act if the
   commander is also gone; D spends one claim per backup per item and all but one are rejected;
   E spends one claim per item.
2. The first tick at which a replacement can work is equal across B–E **by construction**
   (timing rule). Equal latency is a design property of this scripted pilot, not a finding.
3. With equal timing, the same replacement and one execution policy, B, D and E are expected to
   produce the same world outcome and to differ only in who initiated the change and in
   rejected and total actions. If they differ in lives, that is a harness defect to explain,
   not an effect.
4. The replacement's own workload is unchanged by takeover because scripted policies have no
   attention limit. Takeover is costless here; it would not be for a model with a context budget.
5. E versus D isolates only what the playbook contains: the same threshold D uses plus a claim
   order. It cannot show that a playbook improves judgement.
6. Every new infrastructure item created while the primary is silent starts with the silent
   default owner and waits `T` ticks before it can be reassigned, in every arm B–E.

## 5. Design

5 arms × {owner present, owner silent} × seeds {11, 23, 37, 42, 57, 73} = 60 runs, 60-tick cap,
all scripted, no model calls. The independent unit is the seed; conditions are paired within
seed. Policies are deterministic, so there is no replicate variance and no inferential test is
claimed: all six per-seed values are reported. Six seeds are a pilot.

Reference runs, kept untouched: the legacy scripted control and the legacy
`infrastructure`-silent run for the same seeds (no ownership layer). Their lives-saved values
were already known when this file was frozen — they are the published role-loss probe. No run
with the ownership layer existed, and the layer itself was not yet implemented.

**Validity gates.** These are checked before arms B–E are examined. A failed gate is a harness
defect: the comparison is not reported until the defect is fixed and the fix is recorded in the
amendment log.

- G1 *Layer neutrality.* Ownership layer on, work-in-flight guard **off**, policy fixed: for
  every seed the recorded world state with the ownership block removed is byte-identical, tick
  by tick, to the legacy control (owner present) and to the legacy infrastructure-silent run
  (owner silent).
- G2 *No false takeover.* In every owner-present run of every arm, no ownership change occurs
  after an item's creation.
- G3 *Prefix identity.* For every arm and seed, ticks 0–4 of the owner-silent run equal the
  owner-present run.
- G4 *Channel exclusivity.* In each arm, every ownership change after creation was made through
  that arm's channel (A: none).
- G5 *Run validity.* Every run passes the run-validity check; the only non-responding agent is
  the scheduled one.

**Reported, not gated.** The effect of the work-in-flight guard on its own: arm A with the guard
on versus the legacy runs, per seed.

## 6. Eligibility (decided from arm A only, before treatment arms are examined)

A seed is **eligible** when (a) in A/owner-present the owner performs at least one effective
action on its items at or after tick 5 (a granted dispatch or a started road repair), and (b) in
A/owner-silent at least one of the owner's items is open with unmet needs for at least `T + 1`
ticks before it closes or the run ends, while a unit of the resource it needs is available —
so work exists and a replacement could have helped. Every seed stays in the ledger with its
eligibility and the reason; results are shown for all six seeds and for the eligible subset,
and coverage is reported.

If fewer than four seeds are eligible, a second, separately named fixture
`owner-loss-midwork` is added: the same arms, with the intervention tick set per seed to the
first tick `t ≥ 1` at whose start, in A/owner-present, an infrastructure item is open, has been
acknowledged by its owner (at least one status report) and still has unmet needs net of work in
flight. A seed with no such tick is ineligible for that fixture and stays in its ledger. The
tick-5 cases are kept and reported either way.

## 7. Outcomes

Primary: simulated lives saved at the 60-tick cap, per seed and arm, with paired differences
(owner silent − owner present within arm; each arm − A within owner-silent; D − B, D − C, E − D).
Recovery fraction `(arm_silent − A_silent) / (A_present − A_silent)` where the denominator is
positive.

Mechanism (per run): item-ticks in which an open item with unmet needs had an owner whose last
report was at least `T` ticks old; initiator and mechanism of every ownership change; ticks from
the intervention to the first ownership change and to the first effective action by a new
owner; work items completed; duplicated effects (must be zero) and rejected duplicate attempts;
actions rejected for lack of authority, split into stale authority (the agent used to own the
item) and never-owner; all rejection reasons; decisions, proposals, status reports and
ownership actions sent; resource-ticks used.

## 8. Diagnostic controls (not part of the 60-run comparison)

- **Matched replacement (C′):** arm C with the commander constrained to the declared order.
- **Peer action is causal:** arms D and E re-run with every `claim_work` removed from the
  agents' output before it reaches the kernel. No ownership change may occur. The same removal
  in arm B must leave its reassignments intact.
- **Equal first opportunity:** in B, C, D and E the first ownership change and the first
  effective action by the replacement fall on the same two ticks.
- **Cross-training is executable:** on identical observations, a backup that owns an
  infrastructure item emits the same infrastructure actions as the primary would.
- **Commander loss:** commander silent from tick 5, with and without the owner also silent,
  all arms. Expected: C cannot reassign while the commander is silent; the availability of
  reassignment in A, B, D and E is unchanged. Outcomes may move in every arm, because the
  commander also sets priorities and answers escalations; the commander-silent/owner-present
  runs measure that separately.
- **Returning stale owner:** owner silent for ticks 5–14, returning at tick 15 and acting once
  on the observation it last saw. Actions on items it no longer owns must be rejected with a
  reason and leave the world unchanged (stale authority). Actions on items it still owns — all
  of them in arm A — are judged like any other action; those that fail because the world moved
  on are counted separately (stale belief).
- **Protocol:** a cooperative handoff that is accepted, one that expires, one accepted for a
  sender that does not own the item, and two same-tick claims — each traced end to end.

## 9. Exclusions and reporting rules

No seed, arm or run is dropped. A run that the preflight or run-validity checks flag as invalid
is reported as invalid, separately from valid poor outcomes, and is re-run only after the cause is
fixed and recorded here. Negative and null results are reported as they are. No constant in
this file is changed after results exist.

## Amendment log

**1. A gate that checks nothing does not pass — 2026-12-12, after an external
review.** What was known: every result of this study as recorded. Nothing in the
design, the arms, the seeds, the intervention ticks, the outcomes or the analysis
changed, and the recorded result file is unchanged (the study still compares
equal to it, value for value).

Two edge cases of the gate code, neither reached by the recorded study, could be
reported as a pass:

1. With no seed that has an intervention, G3 (prefix identity) has nothing to
   compare and was reported as passed. It now fails with the note "no check was
   made", like every other gate with no checks: a design with no intervention has
   no treatment comparison to report.
2. A prefix of no ticks (an intervention at tick 0) compared two empty lists and
   passed. G3 now requires at least one tick before the intervention.

The recorded study has an intervention on every seed, at tick 5, so G3 made 30
checks there and is unaffected.
