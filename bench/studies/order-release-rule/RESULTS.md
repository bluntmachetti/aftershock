# Which waiting order to release first

Scripted and offline; no model was called. Code: `src/aftershock/studies/release_order/`.

In the order-release domain the operations seat releases waiting orders by earliest
deadline. An order whose deadline has passed still has the earliest deadline, so in a
long outage it goes ahead of orders that could still be on time. The revised rule puts
orders that can still be on time first. A waiting limit holds every order to at most
4 ticks later than the original order would have released it.

## Result on 400 unseen seeds

| `integrity-shared-long` | owner present | owner silent, peer takes over |
|---|---|---|
| verdict (line: 3 points) | **pass** | **pass** |
| mean gain in on-time releases, points | **3.65** | **9.57** |
| one-sided 95% bounds of the mean | 3.36 and 3.95 | 9.15 and 10.00 |
| seeds better / equal / worse | 278 / 122 / 0 | 379 / 21 / 0 |
| on-time releases, of 23,944 eligible orders | 21,856 → 22,749 | 18,990 → 21,317 |
| late orders | 2,088 → 1,195 | 4,954 → 2,627 |
| **total ticks late** | 3,113 → **6,733** | 10,052 → **16,696** |
| **worst lateness, ticks** | 5 → **9** | 6 → **10** |

**The cost:** fewer orders are late, but those that are wait longer. Total lateness
roughly doubles with the owner present and rises by two thirds with a takeover.

In 75 of 800 comparisons (62 of 400 with the owner present, 13 of 400 with a takeover)
total lateness rose and no extra order was on time. Total lateness rose in 731 of 800 and
fell in none.

- **Safety:** no prohibited or duplicate release in any run.
- **Waiting limits:** none was missed. In each of the two scored conditions all 24,298 limits
  were met, and in the controls all 11,063. Where the owner is silent and nobody takes over,
  2,150 limits were met and 190 were still open when the run ended, so whether those would
  have been kept is not known. A further 1,289 orders there never got a limit, because the
  original order would not have released them during the run either.
- **On-time orders:** none was released late under the rule. That is a measurement, not a
  guarantee: under a waiting limit, an order forced out by its limit can displace one that
  is still on time, and small examples of this exist.
- **Controls** (`healthy`, `integrity-independent-long`, `routine-outage-long`; 60 seeds
  each): all 180 cells are byte-identical to the original's.
- **Owner silent, nobody takes over** (60 seeds; reported, not gated): mean gain 16.4
  points, better on all 60 seeds, but nine more eligible orders were left unfinished, one
  on each of nine seeds (1,247 → 1,256).

## What this does and does not show

- It holds for new random cases of the same simulated incidents. It says nothing about
  other kinds of incident, real operations or language models.
- The gain is measured against this repository's own scripted rule. Serving
  already-late orders last is a familiar scheduling idea, not a discovery.
- The scripted seat and the recorded studies are unchanged: they still use the original
  order. The rule exists only in this study.
- The 400 seeds are now public and used. They cannot serve as unseen cases again.

## How it was tested

1. **Known seeds.** The rule and five waiting limits were tried on the six seeds of the
   earlier studies (`known-seeds.json`). The original rule, run as data, reproduced the
   published file hashes in all 60 cells that have them, and fresh runs of the unmodified
   seat in all 72.
2. **Choice of the limit.** The limit of 4 was chosen from that trade-off, before any
   unseen seed was used:

   | mean gain on the six known seeds, points | 0 | 1 | 2 | **4** | none |
   |---|---|---|---|---|---|
   | owner present | 0 | 2.8 | 3.4 | **5.1** | 5.7 |
   | peer takes over | 0 | 7.7 | 10.8 | **12.5** | 15.6 |
   | worst lateness, present / takeover | 4 / 4 | 5 / 5 | 6 / 6 | **8 / 8** | 17 / 20 |

   Both gains came out smaller on the unseen seeds, and the worst lateness higher.
   The `planning` bounds in `known-seeds.json` project 400 seeds from six and ignore the
   uncertainty of the six-seed mean; do not read them as results.
3. **One scored run.** The runner refuses any other rule, limit, code or seed file. It was
   run once, at commit `8a36cd5`. A verdict per condition; nothing is pooled.
4. **Lifecycle** (`lifecycle.json`, known seeds): the rule was adopted through the
   gate; an invalid rule was refused and a harmful one rejected; the harmful one, forced
   in, was detected and rolled back. In this recorded lifecycle the promoted version was
   the rule alone, with the limit only in the evidence beside it. The code now promotes the
   rule and its limit as one hashed policy and refuses a rule without a limit, so a new
   lifecycle run writes other hashes than `lifecycle.json`.

Two things a reader cannot check from this repository:

- The test plan was fixed before the runs but was not committed here, unlike the
  specifications of the other studies. The seed files' hashes are in the code at
  `8a36cd5`, which was first pushed after the run.
- Two separate checkers agreed with the recorded result on all 1,040 pairs. They are not
  included.

During development the first known-seed run failed on one check, which counted the owner's
planned silence as a side effect. Commit `36153b5` corrected the check before the
trade-off was read. The check now requires seat errors to equal the original's.

## Files

| file | content |
|---|---|
| `results.json` | verdicts, bounds, controls and the reported condition |
| `cells.json` | one row per condition and seed: counts, lateness, extra wait, limits |
| `started.json` | what was fixed when the run started: code, rule, limit, seed files |
| `seeds/` | the two seed files, byte for byte; the controls use the first |
| `known-seeds.json` | the trade-off, parity checks and lifecycle without a limit |
| `lifecycle.json` | the lifecycle at the chosen limit |

The release tick of every order (`orders.json`, 5.7 MB) and the run directories (2.8 GB)
are not tracked. The SHA-256 of the scored run's `orders.json` is
`90b9359c60023dcef2c3c70f86eaf9da0f0fa64573250e603e86371f7e1d2f73`.

## Run it again

About 4 minutes and 2.8 GB, from a clean checkout after `uv sync --frozen`:

```bash
S=bench/studies/order-release-rule/seeds
uv run python -m aftershock.studies.release_order stage2 \
  --seeds $S/track-a-qualification.json 136cd01d7ec1e139cb0ea3647a3098502383fce7bf42cd2eba4c072836d75424 \
  --seeds $S/track-a-qualification-extension.json 355f8c9e6b52ccdf3df3b5976c131af12256d3f3d9973b491bd3f296f874483a \
  --code-sha256 0acbf1a539030810ed4afa1325981f98d8d48d60132cc2686d723408645e3a89 \
  --rule-sha256 5a18e8484864e40ca29513b276154d246eecea1c5694e95f8edd1c8432d9568d \
  --allowance 4 --out ~/order-release-rerun
cmp ~/order-release-rerun/cells.json bench/studies/order-release-rule/cells.json
```

`results.json` and `started.json` also record the git commit, so they differ in that field
at any other commit. Any later change to the package changes its code hash, and the runner
then refuses this command: check out `8a36cd5` for the code and take the seed files from here.
`tests/test_release_order_recorded.py` recomputes the verdicts from `cells.json`.
