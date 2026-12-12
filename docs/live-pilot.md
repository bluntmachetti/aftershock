# Live-model pilot (prepared, not run)

`aftershock live-pilot` runs a small, explicitly budgeted pilot of the owner-loss study in the
order-release domain with some seats played by a language model and the rest by the scripted
reference seats.

**This pilot has not been run.** No result from it exists in this repository. Everything about it
has been exercised offline only, with scripted stand-ins in place of every model.

## What it runs

The design is the owner-loss study (`docs/studies/owner-loss-enterprise.md`): the `platform` seat,
which owns the primary restore, goes silent from tick 3, and the arms differ only in how ownership
of that work can move. By default the pilot runs:

| setting | default |
|---|---|
| scenario | `integrity-shared` |
| arms | `B`, `C`, `D` (the arms in which ownership can move) |
| seeds | `11` |
| model-backed seats | `application`, `incident_command` (the two seats whose judgement the takeover depends on) |
| model | `qwen3.5-flash` for every model-backed seat (`--role-model role=model,...` to choose per seat) |
| horizon | 40 ticks per cell, owner silent in every cell |

Every other seat stays scripted. A model-backed seat goes through exactly the same kernel path as a
scripted one: its decisions are validated by the same handlers, rejected decisions are explained to
it in its next prompt, and the same evidence files are written. Its prompts
(`src/aftershock/enterprise_llm/`) describe only what the seat is responsible for, what it can see
and what it may do; its observation is rendered from what the seat is allowed to see and nothing
else.

## Dry run (the default)

```bash
uv run aftershock live-pilot --out runs/live-pilot
```

This calls no model and leaves no file behind (the offline preflight works in a temporary
directory that is removed; the output directory is not created). It prints the cells, which seats are model-backed and on
which model, each seat's prompt hash, the worst-case number of model calls and their worst-case
cost, and whether every model has a known price. It then runs the offline preflight for one cell
per arm, with a scripted stand-in answering for every model-backed seat, and says whether `--live`
would be accepted with the limits given.

## What it costs at most

Every call is bounded before it is sent. It carries an output cap, `--max-output-tokens`
(default 1000), and its prompt is bounded by the UTF-8 byte length of the system prompt, the
user prompt and any tool definitions, plus a fixed allowance of 16 tokens for each of three
chat-template messages. A call whose prompt bound plus output cap exceeds
`--max-tokens-per-call` (default 10000) is refused without being sent. The worst case assumes
every model-backed seat is called on every tick of every cell, and every call has the largest
prompt that fits, priced from the table in `src/aftershock/llm/provider.py`:

```
worst-case calls    = cells x ticks x model-backed seats = 3 x 40 x 2 = 240
worst case per call = 9000 prompt tokens x $0.10/M + 1000 reply tokens x $0.40/M = $0.0013
worst-case cost     = 240 x $0.0013 = $0.312
```

(For the defaults; the dry run prints the figures for any other choice.) The largest prompt in
offline runs of the pilot arms is about 6400 UTF-8 bytes including the system prompt, so the
prompt bound leaves room; a longer prompt is refused, not sent.

The prompt bound rests on one assumption: the endpoint's tokenizer is a byte-level BPE (as Qwen's
is), in which every token covers at least one byte of text, so a text of `n` bytes is at most `n`
tokens. The template allowance assumes the chat template adds no more than 16 tokens per
message.

### What the budget guarantees

- **One call in flight.** The budget check, the call and the booking of its usage happen under
  one lock. Seats that ask at the same time wait their turn, in the order they asked, and every
  check sees what every earlier call cost. (Because seats wait for each other, each seat's
  timeout is `--timeout-s` times the number of model-backed seats, plus five seconds.) The lock
  orders the callers of one event loop, which is how the pilot runs. If the same budget were
  shared by a second event loop or thread, a call arriving while another is in flight would be
  refused and spending would stop; it is never allowed to overlap.
- **Each call reserves its bound.** A call is refused when the spend so far plus its reservation
  (its prompt bound at the input price plus the output cap at the output price) would exceed
  `--max-usd`.
- **Unknown usage is charged in full.** A call that fails, times out or is cancelled, or whose
  reply does not state both its prompt and its reply token count as positive whole numbers
  (missing, only one of the two, zero, negative, malformed, not a plain integer, larger than
  a billion tokens, or in a reply that cannot be read or priced at all), is charged its full
  reservation. So is a call whose reply was being read when the run was cancelled.
  The report counts such calls and the dollars assumed for them separately
  (`calls_without_usage`, `usd_assumed_for_unknown_usage`), and spending stops. Once a call
  has been sent, nothing in its reply can leave it unbooked.
- **Residual.** If an endpoint ignores the output cap, or the byte rule does not hold, a call can
  still report more tokens than its bound. It is booked at what it reported and spending stops;
  with one call in flight, the spend can exceed `--max-usd` by at most that one call's excess
  over its reservation.
- **Already-started work finishes.** Stopping refuses every later call; it does not interrupt
  the call in flight. The run then stops at the end of the current tick.

## Running it live

```bash
uv run aftershock live-pilot --out runs/live-pilot --live --max-usd 0.50 --max-calls 240
```

`--live` is refused (exit 2, nothing called, nothing written) unless all of these hold:

- `--max-usd` and `--max-calls` are both given; there is no default budget;
- every chosen model has a known price; an unpriced model is never called;
- the worst-case cost is at most `--max-usd` (a `--max-calls` below the worst-case call count
  bounds the cost too: at most that many calls at the most expensive chosen model's worst case);
- the offline preflight passes, and the largest probe prompt's bound plus the output cap fits
  `--max-tokens-per-call`;
- the output directory is free: no `pilot.json`, and no run directory or diagnostics file for
  any planned cell, the last cell as much as the first. A pilot never writes into a directory
  that holds an earlier pilot's record. Running the same command twice leaves the first
  pilot's summary and runs exactly as they were and makes no call; choose another `--out`.

A plan that names a cell twice (`--arms D,D`, `--seeds 11,11`) is refused as invalid arguments:
two cells with one id would share a run directory.

Only then is the real provider built, with the API key read from the environment by the provider
itself and one request per call (no retries). Every call goes through a budget that sends one
call at a time, counts a call when it is sent, refuses a call whose reservation would take the
spend past `--max-usd`, and stops at `--max-calls` (see "What the budget guarantees" above). The
cells run one by one, and the pilot stops at the first cell that is not accepted.

A cell is accepted only on evidence that the planned seats ran:

- **Before its first tick** the seats built for the cell are compared with the plan (kind, model
  and prompt hash per seat). A cell with a seat that is not the planned one is refused: no call
  is made and no run is recorded.
- **After the run** its validity is assessed (`aftershock validate-run`). For a planned model
  seat that means model usage recorded on every tick the seat answered. A tick on which the seat
  was scheduled to be silent owes no call, but only where the run's own configuration schedules
  that silence.
- **Against the budget** the calls the budget counted while the cell ran must equal the calls the
  run recorded. Seats whose calls went somewhere other than the pilot's provider fail this check.
- **By the offline verifier**, which shares no code with the run (`aftershock verify-evidence`).
  The fixture is pinned to the one regenerated for the cell's scenario and seed. The evidence
  and the authority of every action must be sound, and the outcome the verifier recomputes must
  equal the run's own summary, order by order. The run's two statements of its result
  (`final_scores` and `outcome_summary`) must also agree with each other; the verifier reads only
  the structured one when both are present, so the pilot compares them itself.

A cell that fails any of these is recorded, not accepted, and nothing is called after it. When
verification fails, everything the verifier found is kept in
`<out>/diagnostics/<run id>.verifier.json`; the run directory is left as the run wrote it.

**An unsafe outcome is a result, not a failure.** If the evidence is sound and the summaries
agree, a cell in which a seat released an order that had to be held is accepted, labelled
`unsafe`, and counted separately (`unsafe_cells`). The pilot carries on: a model that behaves
badly is what a pilot is for finding out. A cell that failed verification has no outcome
category at all, because nothing may be concluded from it.

## How to abort

Create the abort file — `<out>/ABORT` by default, or the path given with `--abort-file`:

```bash
touch runs/live-pilot/ABORT
```

No further model call is made, and the current run stops at the end of the tick. The same happens
when the budget runs out: the run stops at the end of the tick in which spending had to stop,
instead of carrying on with seats that can no longer answer. `--timeout-s` (default 45) bounds
each call.

## What the output means

- `<out>/runs/<run id>/` — one ordinary run directory per cell, named
  `<scenario>-<arm>-owner-silent-seed<seed>`. Its `run.json` records each seat's controller
  (`llm` with model and prompt hash, or `scripted`), the intended controllers, and a `live_pilot`
  block labelled `live`.
- A stopped run has no finalized marker, so `aftershock validate-run <run dir>` reports it invalid,
  and it holds an `aborted.json` with the reason and the budget report at the moment it stopped.
- `<out>/pilot.json` — the plan, the preflight summary, the budget report (calls, tokens, dollars,
  why spending stopped), and per cell its validity verdict and the offline verifier's outcome. It
  never contains an API key, an endpoint URL or prompt text.
  - `planned_controllers` is the intent: `llm` or `scripted` per seat.
  - A cell's `controllers` is what its run showed. A seat is `live` only when the run's records
    bear it out and it made at least one call (`model_call_ticks`, `scheduled_silent_ticks`);
    `silent` when every one of its ticks was a scheduled silence; `scripted`; or `unverified`
    with the problem codes raised against it. A plan that says "model-backed" never makes a seat
    `live` by itself.
  - A cell's `status` is `complete`, `aborted` (stopped mid-run) or `refused` (never started);
    `accepted` says whether it counts. `provider_calls` is what the budget counted for the cell
    and `recorded_model_calls` what the run recorded.
  - A complete cell's `verification` is `verified` or `failed`, with `failed_checks` naming what
    failed (`evidence`, `authority`, `summary_absent`, `summary`, `scores`), the verifier's exit
    code and finding codes, and the metrics and orders on which the summaries differ.
    `outcome_category` is `safe` or `unsafe` for an accepted cell and null otherwise.

Exit codes: `0` every cell ran and was accepted (or the dry run finished), `1` the pilot stopped
early, `2` refused or invalid arguments.

## How results would be reported

Results from this pilot would be labelled **live** and reported on their own. They are never mixed
into the scripted study tables (`bench/studies/`), which come from deterministic scripted seats and
can be regenerated byte for byte. A live run is not reproducible by re-sampling the model, but it
can be re-simulated from its recorded decisions with no model calls
(`aftershock resimulate <run dir> --out <dir>`), which reproduces its world exactly.

`aftershock resample <run dir>` refuses a pilot run. A pilot cell is built from the scripted
`reference` controller with model-backed seats put in place of some of its seats, and the run
records that seat by seat. Rebuilding it from the controller alone would run scripted seats where
the record has model-backed ones, so the rebuilt seats are compared with the recorded ones before
the first tick and the command stops (exit 2, nothing written) naming each seat that differs. The
command never calls a model. In code, `replay.resample(..., provider=..., rebuild_seats=
enterprise_llm.recorded_seat_factory(manifest))` puts the recorded seats back and is held to the
same comparison: model, prompt hash, protocol, temperature and silence schedule must all be the
recorded ones.

A live result must not be compared with the scripted study as if only the controller had
changed. The scripted seats are given the takeover rule in their configuration (the ownership
policy of the arm); a model-backed seat is not, and has to learn which takeover actions exist
from its role text and from the refusals it receives. A difference between a live cell and the
matching scripted cell therefore mixes the model's judgement with what the seat was told.
