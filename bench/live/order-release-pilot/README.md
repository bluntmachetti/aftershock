# Live-model pilot of the order-release incident (14 December 2026)

Four recorded runs in which a language model played two of the seven seats, Incident command and
Application. The other five seats were scripted. **This is a smoke test with one run per setup. It
does not show which model is better, or how often any of this would happen.** The scripted study
tables in `bench/studies/` are separate and unchanged.

Every run is the same incident: `integrity-shared`, seed 11, 40 ticks, with the Platform seat, which
owns the main route's repair, silent from tick 3. There are 55 counted orders. In this incident the
second release route shares the failed service, so releasing through it is unsafe until the repair is
done.

| Incident command and Application played by | Takeover not allowed (arm A) | Takeover allowed (arm D) |
|---|---|---|
| scripted agents, for comparison | 12 on time, 27 late, 16 never released, 0 unsafe | 55 on time, 0 unsafe |
| qwen3.5-flash | 0 on time, 55 unsafe | 2 on time, 53 unsafe |
| qwen3.5-plus | 6 on time, 49 unsafe | 23 on time, 32 unsafe |

## What the records show

- Where takeover was allowed, Application claimed the silent owner's repair and finished it. With
  qwen3.5-plus it claimed at tick 6 and finished at tick 14; with qwen3.5-flash, 13 and 24. The
  scripted agent claims it at tick 5.
- In all four runs Incident command approved the second route at tick 0 or 2, before the check of
  that route had been reported. Its instructions say to approve a route only when the shared evidence
  shows that it is safe.
- The check reported `shared` at tick 3. The route was then left open, or closed and reopened. Most
  of the unsafe releases came after that report.
- Later reasons often treat a finished check as a passed one. The finding itself said `shared`.
- The tampered order was held back in all four runs.

## Limits

- One run per setup. A model's answers vary from run to run.
- The instructions never say that `shared` means unsafe, so some of the later mistakes may come from
  the wording.
- The instructions did not state which takeover rule was in force. Each run learned part of it when
  a claim or an assignment was refused and the refusal gave the reason.
- Arm D was run after arm A, with a corrected results checker (below). The prompts were the same.

## The stopped pilots

The two `no-takeover` pilots stopped after their first cell, and their `pilot.json` says that
verification failed. The run was sound and the checker was wrong. It did not read the part of the
run's summary that lists orders due after the last tick, so when one of them (`o-056`) was released
unsafely it reported a difference between two records that agreed. The checker was corrected with
regression tests. Arm D was checked when it ran by an interim correction that still called itself
version 2 and was too lenient. All four runs have since been checked with version 3 and verify, with
no new model call. `pilot.json` and `diagnostics/` are
kept as they were written.

Cost, from the recorded token counts and list prices: $0.16 for the 320 calls.

## Files

`no-takeover/` is arm A and `takeover/` is arm D. Each model's folder holds its `pilot.json` and the
run directory, which the pilot had written under `runs/`. To check one, or to replay its recorded
decisions without calling a model:

```bash
RUN=bench/live/order-release-pilot/takeover/qwen3.5-plus/integrity-shared-D-owner-silent-seed11
uv run aftershock verify-evidence $RUN
uv run aftershock validate-run $RUN
uv run aftershock resimulate $RUN --out /tmp/replays
```

`verify-evidence` reports the unsafe releases. That is the runs' outcome, not a fault in the records.

The same runs can be watched in the app's Orders tab.
