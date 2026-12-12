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

This calls no model and writes nothing. It prints the cells, which seats are model-backed and on
which model, each seat's prompt hash, the worst-case number of model calls and their worst-case
cost, and whether every model has a known price. It then runs the offline preflight for one cell
per arm, with a scripted stand-in answering for every model-backed seat, and says whether `--live`
would be accepted with the limits given.

## What it costs at most

The worst case assumes every model-backed seat is called on every tick of every cell, and every
call uses `--max-tokens-per-call` tokens (default 4000, prompt plus reply), all billed at the
model's higher per-token price from the price table in `src/aftershock/llm/provider.py`:

```
worst-case calls = cells x ticks x model-backed seats = 3 x 40 x 2 = 240
worst-case cost  = 240 x 4000 tokens x $0.40 per million tokens = $0.384
```

(For the defaults; the dry run prints the figures for any other choice.) The largest prompt seen
in offline runs is about 6000 to 6500 characters including the system prompt, roughly 2000
tokens, so the bound leaves room.
The bound is an assumption, not something the endpoint enforces: if a real call ever reports more
tokens than the bound, spending stops immediately.

## Running it live

```bash
uv run aftershock live-pilot --out runs/live-pilot --live --max-usd 0.50 --max-calls 240
```

`--live` is refused (exit 2, nothing called, nothing written) unless all of these hold:

- `--max-usd` and `--max-calls` are both given; there is no default budget;
- every chosen model has a known price; an unpriced model is never called;
- the worst-case cost is at most `--max-usd` (a `--max-calls` below the worst-case call count
  bounds the cost too: at most that many calls at the most expensive chosen model's worst case);
- the offline preflight passes, and the largest probe prompt fits `--max-tokens-per-call`.

Only then is the real provider built, with the API key read from the environment by the provider
itself and one request per call (no retries). Every call goes through a budget that counts a call
when it starts, refuses a call whose worst case would take the spend past `--max-usd`, and stops at
`--max-calls`. The cells run one by one. After each cell the run's validity is assessed and the
offline verifier recomputes its outcome; the pilot stops at the first run that is not valid.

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

Exit codes: `0` every cell ran and was valid (or the dry run finished), `1` the pilot stopped early,
`2` refused or invalid arguments.

## How results would be reported

Results from this pilot would be labelled **live** and reported on their own. They are never mixed
into the scripted study tables (`bench/studies/`), which come from deterministic scripted seats and
can be regenerated byte for byte. A live run is not reproducible by re-sampling the model, but it
can be re-simulated from its recorded decisions with no model calls
(`aftershock resimulate <run dir> --out <dir>`), which reproduces its world exactly.
