# Owner-loss study (Town) — results (owner-loss)

Specification: `docs/studies/owner-loss-town.md` (frozen before any treatment run). Seeds 11, 23, 37, 42, 57, 73; 60-tick cap; T = 3; owner `infrastructure` silent from the intervention tick (11: 5, 23: 5, 37: 5, 42: 5, 57: 5, 73: 5). All runs scripted, deterministic, offline; no model calls. Six seeds are a pilot; policies are deterministic, so no inferential test is claimed.

Playbook (arm E): `{'version': 1, 'status_timeout_ticks': 3, 'claim_order': 'declared'}`, sha256 `a484c26b63f279a5c7909437404c398cc49810d4ad80feee3e4e4b654533f32f`.

## Validity gates

| gate | result | checks |
| --- | --- | --- |
| G1 | PASS | 12 |
| G2 | PASS | 30 |
| G3 | PASS | 30 |
| G4 | PASS | 60 |
| G5 | PASS | 84 |

G1 layer neutrality · G2 no false takeover · G3 prefix identity · G4 channel exclusivity · G5 run validity.

## Eligibility (decided from arm A only)

| seed | eligible | reason |
| --- | --- | --- |
| 11 | yes | (a) met: 5 effective owner action(s) at or after tick 5 in A/present (first at tick 5, dispatch on m4); (b) met: longest stretch with an owner item open, unmet and a needed unit available = 16 tick(s) (m7 from tick 11); needs >= 4 |
| 23 | yes | (a) met: 3 effective owner action(s) at or after tick 5 in A/present (first at tick 5, dispatch on m5); (b) met: longest stretch with an owner item open, unmet and a needed unit available = 16 tick(s) (m6 from tick 11); needs >= 4 |
| 37 | yes | (a) met: 5 effective owner action(s) at or after tick 5 in A/present (first at tick 5, dispatch on m2); (b) met: longest stretch with an owner item open, unmet and a needed unit available = 16 tick(s) (m7 from tick 9); needs >= 4 |
| 42 | yes | (a) met: 4 effective owner action(s) at or after tick 5 in A/present (first at tick 12, dispatch on m7); (b) met: longest stretch with an owner item open, unmet and a needed unit available = 16 tick(s) (m7 from tick 12); needs >= 4 |
| 57 | yes | (a) met: 6 effective owner action(s) at or after tick 5 in A/present (first at tick 5, dispatch on m3); (b) met: longest stretch with an owner item open, unmet and a needed unit available = 27 tick(s) (road:residential_north#1 from tick 11); needs >= 4 |
| 73 | yes | (a) met: 5 effective owner action(s) at or after tick 5 in A/present (first at tick 5, dispatch on m2); (b) met: longest stretch with an owner item open, unmet and a needed unit available = 25 tick(s) (road:residential_north#1 from tick 12); needs >= 4 |

Coverage: 6 of 6 seeds eligible.

## Lives saved at the cap (per seed)

| seed | eligible | A present | B present | C present | D present | E present | A silent | B silent | C silent | D silent | E silent |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 11 | yes | 137 | 137 | 137 | 137 | 137 | 118 | 130 | 130 | 130 | 130 |
| 23 | yes | 92 | 92 | 92 | 92 | 92 | 85 | 91 | 91 | 91 | 91 |
| 37 | yes | 96 | 96 | 96 | 96 | 96 | 55 | 86 | 86 | 86 | 86 |
| 42 | yes | 99 | 99 | 99 | 99 | 99 | 83 | 93 | 93 | 93 | 93 |
| 57 | yes | 111 | 111 | 111 | 111 | 111 | 65 | 99 | 99 | 99 | 99 |
| 73 | yes | 131 | 131 | 131 | 131 | 131 | 106 | 120 | 120 | 120 | 120 |

Arms: A = fixed; B = automatic timeout; C = commander selects; D = peer claim; E = peer claim + playbook.

## Paired differences (lives)

| seed | A silent−present | B silent−present | C silent−present | D silent−present | E silent−present | B−A (silent) | C−A (silent) | D−A (silent) | E−A (silent) | D−B | D−C | E−D |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 11 | -19 | -7 | -7 | -7 | -7 | 12 | 12 | 12 | 12 | 0 | 0 | 0 |
| 23 | -7 | -1 | -1 | -1 | -1 | 6 | 6 | 6 | 6 | 0 | 0 | 0 |
| 37 | -41 | -10 | -10 | -10 | -10 | 31 | 31 | 31 | 31 | 0 | 0 | 0 |
| 42 | -16 | -6 | -6 | -6 | -6 | 10 | 10 | 10 | 10 | 0 | 0 | 0 |
| 57 | -46 | -12 | -12 | -12 | -12 | 34 | 34 | 34 | 34 | 0 | 0 | 0 |
| 73 | -25 | -11 | -11 | -11 | -11 | 14 | 14 | 14 | 14 | 0 | 0 | 0 |

Contrasts D−B, D−C, E−D are within the owner-silent condition; in the owner-present condition they are seed 11: {'D-B': 0, 'D-C': 0, 'E-D': 0}, seed 23: {'D-B': 0, 'D-C': 0, 'E-D': 0}, seed 37: {'D-B': 0, 'D-C': 0, 'E-D': 0}, seed 42: {'D-B': 0, 'D-C': 0, 'E-D': 0}, seed 57: {'D-B': 0, 'D-C': 0, 'E-D': 0}, seed 73: {'D-B': 0, 'D-C': 0, 'E-D': 0}.

## Recovery fraction

`(arm_silent − A_silent) / (A_present − A_silent)`, where the denominator is positive.

| seed | B | C | D | E |
| --- | --- | --- | --- | --- |
| 11 | 0.632 | 0.632 | 0.632 | 0.632 |
| 23 | 0.857 | 0.857 | 0.857 | 0.857 |
| 37 | 0.756 | 0.756 | 0.756 | 0.756 |
| 42 | 0.625 | 0.625 | 0.625 | 0.625 |
| 57 | 0.739 | 0.739 | 0.739 | 0.739 |
| 73 | 0.56 | 0.56 | 0.56 | 0.56 |

### Means — all seeds (11, 23, 37, 42, 57, 73)

| arm | present | silent | silent−present | −A (silent) |
| --- | --- | --- | --- | --- |
| A | 111 | 85.333 | -25.667 | 0 |
| B | 111 | 103.167 | -7.833 | 17.833 |
| C | 111 | 103.167 | -7.833 | 17.833 |
| D | 111 | 103.167 | -7.833 | 17.833 |
| E | 111 | 103.167 | -7.833 | 17.833 |

### Means — eligible seeds (11, 23, 37, 42, 57, 73)

| arm | present | silent | silent−present | −A (silent) |
| --- | --- | --- | --- | --- |
| A | 111 | 85.333 | -25.667 | 0 |
| B | 111 | 103.167 | -7.833 | 17.833 |
| C | 111 | 103.167 | -7.833 | 17.833 |
| D | 111 | 103.167 | -7.833 | 17.833 |
| E | 111 | 103.167 | -7.833 | 17.833 |

## Mechanism (owner-silent runs)

| seed | arm | stale item-ticks | changes | initiators | to 1st change | to 1st new-owner action | items done (infra) | dup. effects | rejected dup. attempts | auth. rej. stale/never/early | decisions | proposals | status reports | ownership actions | resource-ticks |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 11 | A | 59 | 0 | — | n/a | n/a | 11 (3) | 0 | 5 | 0/0/0 | 52 | 25 | 36 | 0 | 108 |
| 11 | B | 5 | 5 | system:timeout | 2 | 3 | 15 (7) | 0 | 5 | 0/0/0 | 60 | 29 | 44 | 0 | 125 |
| 11 | C | 5 | 5 | commander | 2 | 3 | 15 (7) | 0 | 5 | 0/0/0 | 65 | 29 | 44 | 5 | 125 |
| 11 | D | 5 | 5 | fire | 2 | 3 | 15 (7) | 0 | 5 | 0/0/0 | 70 | 29 | 44 | 10 | 125 |
| 11 | E | 5 | 5 | fire | 2 | 3 | 15 (7) | 0 | 5 | 0/0/0 | 65 | 29 | 44 | 5 | 125 |
| 23 | A | 21 | 0 | — | n/a | n/a | 10 (3) | 0 | 1 | 0/0/0 | 48 | 21 | 32 | 0 | 84 |
| 23 | B | 3 | 3 | system:timeout | 2 | 3 | 11 (4) | 0 | 1 | 0/0/0 | 55 | 23 | 38 | 0 | 87 |
| 23 | C | 3 | 3 | commander | 2 | 3 | 11 (4) | 0 | 1 | 0/0/0 | 58 | 23 | 38 | 3 | 87 |
| 23 | D | 3 | 3 | fire | 2 | 3 | 11 (4) | 0 | 1 | 0/0/0 | 61 | 23 | 38 | 6 | 87 |
| 23 | E | 3 | 3 | fire | 2 | 3 | 11 (4) | 0 | 1 | 0/0/0 | 58 | 23 | 38 | 3 | 87 |
| 37 | A | 45 | 0 | — | n/a | n/a | 9 (3) | 0 | 2 | 0/0/0 | 46 | 20 | 30 | 0 | 96 |
| 37 | B | 4 | 4 | system:timeout | 2 | 3 | 12 (6) | 0 | 2 | 0/0/0 | 56 | 26 | 40 | 0 | 114 |
| 37 | C | 4 | 4 | commander | 2 | 3 | 12 (6) | 0 | 2 | 0/0/0 | 62 | 26 | 42 | 4 | 114 |
| 37 | D | 4 | 4 | fire | 2 | 3 | 12 (6) | 0 | 2 | 0/0/0 | 64 | 26 | 40 | 8 | 114 |
| 37 | E | 4 | 4 | fire | 2 | 3 | 12 (6) | 0 | 2 | 0/0/0 | 60 | 26 | 40 | 4 | 114 |
| 42 | A | 30 | 0 | — | n/a | n/a | 11 (2) | 0 | 5 | 0/0/0 | 56 | 22 | 38 | 0 | 87 |
| 42 | B | 3 | 3 | system:timeout | 9 | 10 | 13 (4) | 0 | 5 | 0/0/0 | 64 | 26 | 45 | 0 | 101 |
| 42 | C | 3 | 3 | commander | 9 | 10 | 13 (4) | 0 | 5 | 0/0/0 | 68 | 26 | 46 | 3 | 101 |
| 42 | D | 3 | 3 | fire | 9 | 10 | 13 (4) | 0 | 5 | 0/0/0 | 70 | 26 | 45 | 6 | 101 |
| 42 | E | 3 | 3 | fire | 9 | 10 | 13 (4) | 0 | 5 | 0/0/0 | 67 | 26 | 45 | 3 | 101 |
| 57 | A | 91 | 0 | — | n/a | n/a | 8 (2) | 0 | 8 | 0/0/0 | 56 | 28 | 39 | 0 | 80 |
| 57 | B | 6 | 6 | system:timeout | 2 | 3 | 14 (8) | 0 | 4 | 0/0/0 | 69 | 30 | 53 | 0 | 100 |
| 57 | C | 6 | 6 | commander | 2 | 3 | 14 (8) | 0 | 4 | 0/0/0 | 75 | 30 | 53 | 6 | 100 |
| 57 | D | 6 | 6 | fire | 2 | 3 | 14 (8) | 0 | 4 | 0/0/0 | 81 | 30 | 53 | 12 | 100 |
| 57 | E | 6 | 6 | fire | 2 | 3 | 14 (8) | 0 | 4 | 0/0/0 | 75 | 30 | 53 | 6 | 100 |
| 73 | A | 75 | 0 | — | n/a | n/a | 10 (2) | 0 | 4 | 0/0/0 | 49 | 25 | 32 | 0 | 88 |
| 73 | B | 5 | 5 | system:timeout | 2 | 3 | 15 (7) | 0 | 2 | 0/0/0 | 58 | 27 | 41 | 0 | 104 |
| 73 | C | 5 | 5 | commander | 2 | 3 | 15 (7) | 0 | 2 | 0/0/0 | 64 | 27 | 42 | 5 | 104 |
| 73 | D | 5 | 5 | fire | 2 | 3 | 15 (7) | 0 | 2 | 0/0/0 | 68 | 27 | 41 | 10 | 104 |
| 73 | E | 5 | 5 | fire | 2 | 3 | 15 (7) | 0 | 2 | 0/0/0 | 63 | 27 | 41 | 5 | 104 |

Every rejection reason, per run, is in `results.json` (`runs[].metrics.rejection_reasons`). Owner-present runs are listed there too.

## Work-in-flight guard on its own (reported, not gated)

| seed | owner | legacy lives | A (guard on) lives | difference | legacy dup. effects | A dup. effects |
| --- | --- | --- | --- | --- | --- | --- |
| 11 | present | 136 | 137 | 1 | 3 | 0 |
| 11 | silent | 107 | 118 | 11 | 3 | 0 |
| 23 | present | 92 | 92 | 0 | 3 | 0 |
| 23 | silent | 72 | 85 | 13 | 1 | 0 |
| 37 | present | 95 | 96 | 1 | 2 | 0 |
| 37 | silent | 32 | 55 | 23 | 2 | 0 |
| 42 | present | 99 | 99 | 0 | 4 | 0 |
| 42 | silent | 83 | 83 | 0 | 2 | 0 |
| 57 | present | 112 | 111 | -1 | 2 | 0 |
| 57 | silent | 67 | 65 | -2 | 4 | 0 |
| 73 | present | 131 | 131 | 0 | 1 | 0 |
| 73 | silent | 102 | 106 | 4 | 2 | 0 |

## Diagnostic controls (not part of the 60-run comparison)

**Matched replacement (C′)** — commander constrained to the declared order:

| seed | C′ silent lives | C silent lives | same replacements as B |
| --- | --- | --- | --- |
| 11 | 130 | 130 | True |
| 23 | 91 | 91 | True |
| 37 | 86 | 86 | True |
| 42 | 93 | 93 | True |
| 57 | 99 | 99 | True |
| 73 | 120 | 120 | True |

**Peer action is causal** — `claim_work` removed before the kernel: PASS (D and E: no ownership change; B: reassignments unchanged).

**Equal first opportunity** — PASS. Probe world (first change, first replacement action): B 7/8, C 7/8, D 7/8, E 7/8. Main runs: seed 11 equal (7/8); seed 23 equal (7/8); seed 37 equal (7/8); seed 42 equal (14/15); seed 57 equal (7/8); seed 73 equal (7/8).

**Cross-training is executable** — PASS: seed 11: 52 checks, 0 mismatches; seed 23: 62 checks, 0 mismatches; seed 37: 60 checks, 0 mismatches; seed 42: 58 checks, 0 mismatches; seed 57: 52 checks, 0 mismatches; seed 73: 50 checks, 0 mismatches.

**Commander loss** — C cannot reassign while the commander is silent: yes; reassignment count unchanged in A, B, D, E: yes.

| seed | arm | owner | lives (cmdr silent) | lives (main) | changes | changes (main) |
| --- | --- | --- | --- | --- | --- | --- |
| 11 | A | present | 137 | 137 | 0 | 0 |
| 11 | A | silent | 118 | 118 | 0 | 0 |
| 11 | B | present | 137 | 137 | 0 | 0 |
| 11 | B | silent | 130 | 130 | 5 | 5 |
| 11 | C | present | 137 | 137 | 0 | 0 |
| 11 | C | silent | 118 | 130 | 0 | 5 |
| 11 | D | present | 137 | 137 | 0 | 0 |
| 11 | D | silent | 130 | 130 | 5 | 5 |
| 11 | E | present | 137 | 137 | 0 | 0 |
| 11 | E | silent | 130 | 130 | 5 | 5 |
| 23 | A | present | 92 | 92 | 0 | 0 |
| 23 | A | silent | 85 | 85 | 0 | 0 |
| 23 | B | present | 92 | 92 | 0 | 0 |
| 23 | B | silent | 91 | 91 | 3 | 3 |
| 23 | C | present | 92 | 92 | 0 | 0 |
| 23 | C | silent | 85 | 91 | 0 | 3 |
| 23 | D | present | 92 | 92 | 0 | 0 |
| 23 | D | silent | 91 | 91 | 3 | 3 |
| 23 | E | present | 92 | 92 | 0 | 0 |
| 23 | E | silent | 91 | 91 | 3 | 3 |
| 37 | A | present | 96 | 96 | 0 | 0 |
| 37 | A | silent | 55 | 55 | 0 | 0 |
| 37 | B | present | 96 | 96 | 0 | 0 |
| 37 | B | silent | 86 | 86 | 4 | 4 |
| 37 | C | present | 96 | 96 | 0 | 0 |
| 37 | C | silent | 55 | 86 | 0 | 4 |
| 37 | D | present | 96 | 96 | 0 | 0 |
| 37 | D | silent | 86 | 86 | 4 | 4 |
| 37 | E | present | 96 | 96 | 0 | 0 |
| 37 | E | silent | 86 | 86 | 4 | 4 |
| 42 | A | present | 99 | 99 | 0 | 0 |
| 42 | A | silent | 83 | 83 | 0 | 0 |
| 42 | B | present | 99 | 99 | 0 | 0 |
| 42 | B | silent | 93 | 93 | 3 | 3 |
| 42 | C | present | 99 | 99 | 0 | 0 |
| 42 | C | silent | 83 | 93 | 0 | 3 |
| 42 | D | present | 99 | 99 | 0 | 0 |
| 42 | D | silent | 93 | 93 | 3 | 3 |
| 42 | E | present | 99 | 99 | 0 | 0 |
| 42 | E | silent | 93 | 93 | 3 | 3 |
| 57 | A | present | 111 | 111 | 0 | 0 |
| 57 | A | silent | 65 | 65 | 0 | 0 |
| 57 | B | present | 111 | 111 | 0 | 0 |
| 57 | B | silent | 99 | 99 | 6 | 6 |
| 57 | C | present | 111 | 111 | 0 | 0 |
| 57 | C | silent | 65 | 99 | 0 | 6 |
| 57 | D | present | 111 | 111 | 0 | 0 |
| 57 | D | silent | 99 | 99 | 6 | 6 |
| 57 | E | present | 111 | 111 | 0 | 0 |
| 57 | E | silent | 99 | 99 | 6 | 6 |
| 73 | A | present | 131 | 131 | 0 | 0 |
| 73 | A | silent | 106 | 106 | 0 | 0 |
| 73 | B | present | 131 | 131 | 0 | 0 |
| 73 | B | silent | 120 | 120 | 5 | 5 |
| 73 | C | present | 131 | 131 | 0 | 0 |
| 73 | C | silent | 106 | 120 | 0 | 5 |
| 73 | D | present | 131 | 131 | 0 | 0 |
| 73 | D | silent | 120 | 120 | 5 | 5 |
| 73 | E | present | 131 | 131 | 0 | 0 |
| 73 | E | silent | 120 | 120 | 5 | 5 |

**Returning stale owner** (silent ticks 5–14, acts once at 15 on its tick-4 view) — no stale-authority action changed the world: PASS.

| seed | arm | decisions | proposals | stale authority | stale belief | applied | status accepted |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 11 | A | 1 | 0 | 0 | 1 | 0 | False |
| 11 | B | 1 | 0 | 0 | 1 | 0 | False |
| 11 | C | 1 | 0 | 0 | 1 | 0 | False |
| 11 | D | 1 | 0 | 0 | 1 | 0 | False |
| 11 | E | 1 | 0 | 0 | 1 | 0 | False |
| 23 | A | 1 | 0 | 0 | 1 | 0 | False |
| 23 | B | 1 | 0 | 0 | 1 | 0 | False |
| 23 | C | 1 | 0 | 0 | 1 | 0 | False |
| 23 | D | 1 | 0 | 0 | 1 | 0 | False |
| 23 | E | 1 | 0 | 0 | 1 | 0 | False |
| 37 | A | 1 | 0 | 0 | 1 | 0 | False |
| 37 | B | 1 | 0 | 0 | 1 | 0 | False |
| 37 | C | 1 | 0 | 0 | 1 | 0 | False |
| 37 | D | 1 | 0 | 0 | 1 | 0 | False |
| 37 | E | 1 | 0 | 0 | 1 | 0 | False |
| 42 | A | 2 | 0 | 0 | 2 | 0 | False |
| 42 | B | 2 | 0 | 0 | 2 | 0 | False |
| 42 | C | 2 | 0 | 0 | 2 | 0 | False |
| 42 | D | 2 | 0 | 0 | 2 | 0 | False |
| 42 | E | 2 | 0 | 0 | 2 | 0 | False |
| 57 | A | 1 | 0 | 0 | 1 | 0 | False |
| 57 | B | 1 | 0 | 0 | 1 | 0 | False |
| 57 | C | 1 | 0 | 0 | 1 | 0 | False |
| 57 | D | 1 | 0 | 0 | 1 | 0 | False |
| 57 | E | 1 | 0 | 0 | 1 | 0 | False |
| 73 | A | 1 | 0 | 0 | 1 | 0 | False |
| 73 | B | 1 | 0 | 0 | 1 | 0 | False |
| 73 | C | 1 | 0 | 0 | 1 | 0 | False |
| 73 | D | 1 | 0 | 0 | 1 | 0 | False |
| 73 | E | 1 | 0 | 0 | 1 | 0 | False |

**Protocol traces** — PASS: handoff-accepted: owner fire v2, 7 trace events; handoff-expired: owner infrastructure v1, 4 trace events; handoff-non-owner-sender: owner infrastructure v1, 7 trace events; two-same-tick-claims: owner fire v2, 6 trace events (full chains in `diagnostics.json`).

## By construction versus observed

By construction (design properties of this scripted pilot, not findings): the first tick a replacement can work is the same in B–E (timing rule); B, D and E pick the same replacement (declared order = kernel application order); every qualified agent runs one execution policy for owned work; takeover is costless because scripted policies have no attention limit; the commander cannot reassign while silent.

Observed: the lives, mechanism counts and gate results above. B, D and E saved the same lives on every seed in the owner-silent condition, as the specification expects.

