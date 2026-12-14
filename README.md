# Aftershock

[![Observatory](https://img.shields.io/badge/observatory-run%20locally-6b7280?style=flat-square&logo=react&logoColor=white)](#quickstart)
[![CI](https://img.shields.io/github/actions/workflow/status/bluntmachetti/aftershock/ci.yml?branch=main&style=flat-square&logo=githubactions&logoColor=white&label=CI)](https://github.com/bluntmachetti/aftershock/actions/workflows/ci.yml)
[![CodeQL](https://img.shields.io/github/actions/workflow/status/bluntmachetti/aftershock/codeql.yml?branch=main&style=flat-square&logo=github&label=CodeQL)](https://github.com/bluntmachetti/aftershock/actions/workflows/codeql.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](pyproject.toml)
[![Tests](https://img.shields.io/badge/tests-996%20passing-2ea043?style=flat-square&logo=pytest&logoColor=white)](tests)
[![Determinism](https://img.shields.io/badge/determinism-verified-2ea043?style=flat-square)](docs/DESIGN.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](LICENSE)

> **Project status (September 2026).** The Global AI Hackathon Series with Qwen Cloud has
> concluded; Aftershock was named a **Winner — Top 10 Honorable Mention Projects**
> ([Devpost entry](https://devpost.com/software/aftershock-em9cju), Agent Society track). The hosted
> observatory has been retired now that judging is over and `aftershock.redoubtlabs.dev` now
> serves the [Field Log](https://aftershock.redoubtlabs.dev/); the
> code, the benchmark results under [bench/results/](bench/results/), the proof bundle in
> [docs/EVIDENCE.md](docs/EVIDENCE.md) and the field notes are the durable record, and the
> observatory runs locally in two commands (see [Quickstart](#quickstart)). The project
> continues as a research harness: new experiments land in [docs/FIELD-NOTES.md](docs/FIELD-NOTES.md).

**A deterministic agent-society benchmark: a disaster-struck town run by a society of Qwen
agents that split tasks and negotiate scarce rescue resources. Six cheap qwen3.5-flash workers
under a qwen3.5-plus commander match a whole frontier of solo models — GPT-5, Gemini 3.1 Pro,
Claude Opus 4.8 — on lives saved, at up to ~14× better lives-per-dollar. Tested across 12 models
from 10 families: coordination, not model scale, closes the gap.**

> **Judges:** see [docs/EVIDENCE.md](docs/EVIDENCE.md) — a frozen, citable proof bundle where
> every number traces to a file. The 60-second read, the simulated-vs-real boundary, the
> paired-seed stats with honest significance calls, and the Qwen-track framing all live there.

A disaster hits a simulated city. Missions appear — flooded neighborhoods, a collapsed school
with people trapped, a hospital running on generator fuel. A society of AI agents with distinct
capabilities (incident commander, medical, fire & rescue, logistics, infrastructure, public
comms) must divide the work, negotiate over scarce resources, and save as many lives as possible
before deadlines expire. Synthetic disasters drive the benchmark; committed real-data scenario
packs let the observatory replay real incident demand while keeping outcomes explicitly simulated.

Aftershock is two things:

1. **A small agent-society kernel** — a deterministic tick engine, a typed decision registry
   with validation and rejection feedback, a typed negotiation protocol (resource requests,
   handoffs, escalations, info shares) with atomic per-tick resolution, roles-as-YAML, a
   per-tick token/cost ledger, and replayable NDJSON run records. Same seed + same decisions
   = same outcome, byte for byte.
2. **A benchmark** — identical seeded scenarios run four ways: scripted bots ($0 baseline),
   one big model doing everything, a flat swarm of small models, and a structured society of
   small models with a negotiation protocol. Scored on lives saved, response latency, and
   cost per run.

> **Research update (December 2026).** The harness now runs two domains on one engine and
> carries three fully scripted studies of team recovery, each with a specification committed
> before its runs: what happens when the owner of critical work goes silent, and what an
> out-of-date playbook does. Summary and limits in
> [Recovery studies](#recovery-studies-scripted-december-2026); full note in
> [docs/RECOVERY-STUDIES.md](docs/RECOVERY-STUDIES.md). No live model was run for these
> studies, and the hackathon results below are unchanged. Four live-model runs of the same incident,
> a smoke test, are in [bench/live/order-release-pilot](bench/live/order-release-pilot/README.md).

Built for the Global AI Hackathon Series with Qwen Cloud (Agent Society track), where it was
named a Winner — Top 10 Honorable Mention Projects.

## Current status

Aftershock is a working end-to-end prototype:

- Deterministic Python simulation kernel and four-arm benchmark: `scripted`, `solo`, `swarm`,
  `society`.
- Qwen-backed agent society using DashScope models, with token/cost accounting and after-action
  reporting.
- React observatory served by FastAPI — a "Mission Control / EOC" command map with a live
  **contention overlay** that draws the resource auction on the map (contested districts linked,
  losing/winning incidents flagged) plus a deadline/severity/panic-driven condition state,
  alongside run replay, live runs, benchmark comparison, scenario provenance, and real-vs-sim
  latency strips.
- MCP spectator server for browsing run records and injecting live events.
- Real-data scenario packs committed under `scenarios/`, including the headline NYC Hurricane Ida
  pack.
- Docker deployment with a Caddy HTTPS front door (see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)). The
  judge-facing public deployment was retired after the hackathon; the same stack runs on any box
  with Docker, or locally via `aftershock serve`.

A deployment requires an observatory token for mutating live-run endpoints; read-only surfaces
such as recorded runs and scenario metadata are public.

## Results (live benchmark, 2026-06-22)

Four arms, identical seeded worlds (5 paired seeds × 60-tick budget), real Qwen Cloud
calls. Full tables in
[bench/results/2026-06-22-4arm-refresh/](bench/results/2026-06-22-4arm-refresh/);
reproduce with `aftershock bench`. For the verified proof bundle with paired-stats
significance calls and source-file citations, see
[docs/EVIDENCE.md](docs/EVIDENCE.md).

*Note: the society arm runs in JSON-contract mode by default — the cost-optimal path these
numbers reflect. Native Qwen function calling (`tools`/`tool_choice`) is implemented and
benchmarked as an opt-in (`--society-tools`); see
[Native Qwen function calling](#native-qwen-function-calling-measured-ablation) below for the
measured cost tradeoff.*

| arm | coordination | models | lives saved (mean) | cost/run | lives per $ |
|---|---|---|---|---|---|
| **society** | negotiation protocol | flash ×5 + plus commander | 108.4 | $0.0353 | **3069** |
| solo | none (one agent) | qwen3-max | 95.6 | $0.0515 | 1855 |
| swarm | none (5 agents) | flash ×5 | 93.8 | $0.0132 | 7133* |
| scripted | negotiation protocol | heuristics ($0) | 106.8 | $0.00 | — |

Findings, all causal because every arm faces byte-identical worlds:

1. **Cost-efficiency: six cheap models coordinate to match expert heuristics and the
   flagship on lives, for far better lives-per-dollar.** A coordinated team of
   qwen3.5-flash workers under a qwen3.5-plus commander saves as many lives as well-tuned
   scripted heuristics (108.4 vs 106.8) and a single big model doing everything
   (108.4 vs 95.6 for solo qwen3-max), at ~$0.035/run — ~3,070 lives per dollar, over 50%
   better lives-per-$ than the solo flagship. (Cost has also fallen ~16% since the first
   benchmark: $0.042 → $0.035/run, 2,441 → 3,069 lives/$.)
2. **Written doctrine raises team conformance — now a credible result.** Turning the
   playbook on vs off lifts conformance by +0.125 (society ≥ doctrine-off on 6/6 seeds,
   sign-test p=0.031, 95% CI [0.088, 0.164]) at no lives cost. See
   [docs/EVIDENCE.md §S5](docs/EVIDENCE.md).
3. **Against the flat swarm, the society saves a small, directionally-consistent edge —
   suggestive, but not statistically significant.** Same five cheap models, with vs without
   the negotiation protocol, over 15 paired seeds: society wins 11/15 for a mean +8.9 lives,
   and the bootstrap 95% CI [+2.3, +15.4] **excludes 0**, but the sign-test (p=0.118) does
   not clear significance — so by the harness's own 3-tier rule (credible = CI-excludes-0
   AND sign-significant; suggestive = exactly one; noise = neither) this is **suggestive**:
   the CI excludes 0 but the sign test doesn't clear significance, so we do not headline a
   lives magnitude. An earlier n=5 estimate read ~+28 lives; firming to n=15 collapsed it
   (one seed had dominated the small sample). The harness catching its own ghost is the
   point — present the protocol-vs-swarm result as *suggestive, not significant.* The run
   records still show *why* the direction holds: the swarm wasted
   decisions racing for empty resource pools while the society resolved contention in the
   auction before acting. (*swarm's high lives-per-$ is efficiency at a worse outcome.)

Honest caveat: well-tuned scripted heuristics using the same protocol remain competitive
with all LLM arms on this scenario — the protocol, not raw model intelligence, carries
most of the outcome. That is the point of the project.

Everything we've learned about agent behavior along the way — including the negative
results — is logged with evidence in [docs/FIELD-NOTES.md](docs/FIELD-NOTES.md).

### Not just Qwen: a 12-model cross-family panel

The load-bearing critique of everything above is *"you only ever tested Qwen."* So we ran the
`solo` arm — one model runs the whole town — on **12 models from 10 families** (GPT-5,
Gemini 3.1 Pro, Claude Opus 4.8, Grok 4.3, DeepSeek V4 Pro/Flash, Kimi K2.7, GLM 5.2,
Qwen3-235B, Llama-3.3-70B, Mistral Large, and a Llama-3.1-8B floor), 10 paired seeds each, via a
family-agnostic OpenRouter provider path, against the same cheap all-flash Qwen **society**
(106.0 lives, $0.025/run, 4,272 lives/$). Full table:
[bench/results/2026-07-01-panelA-solo/](bench/results/2026-07-01-panelA-solo/RESULTS.md).

**No solo model beats the cheap coordinated society on lives.** The eight frontier models — US
*and* Chinese — only **tie** it (Δ ∈ [−4.4, +3.0], every paired sign-test p ≥ 0.29). Most pay
**3–14× more per run** for that tie (GPT-5, Gemini, Claude ≈ 12–14×); the one honest exception is
DeepSeek V4 Flash, which ties on lives *and* beats the society on cost. Below the frontier, solos
fall off and an 8B model collapses — a clean cross-family capability floor.

**The honest refinement this forced:** on Qwen-only data a big *Qwen* solo (qwen3-max) sat at the
swarm's anarchy floor, which made "coordination beats a big model" sound like a *lives* claim.
Cross-family it isn't — a genuine frontier solo reaches the outcome ceiling. The society's win is
on **cost-efficiency**, and *that* holds across all ten families. (The one honest dent:
DeepSeek V4 Flash ties on lives at 4× better cost-efficiency.) See
[docs/FIELD-NOTES.md §28](docs/FIELD-NOTES.md) and blog Log 011.

### Native Qwen function calling (measured ablation)

The society also speaks Qwen Cloud **native function calling** — per-role `tools`, `tool_choice`,
`parallel_tool_calls`, and a `no_op` idle tool — as an opt-in:
`aftershock run --arm society --society-tools` (or `aftershock bench --society-tools`). We
benchmarked it on the same 5 paired seeds
([bench/results/2026-06-13-tool-ablation/](bench/results/2026-06-13-tool-ablation/RESULTS.md)):

| society mode | lives saved (mean±sd) | missions failed | cost/run | latency/run | lives per $ |
|---|---|---|---|---|---|
| **JSON contracts (default)** | 103.2 ± 23.6 | 0.4 | **$0.042** | 120 s | **2441** |
| native function calling | 98.2 ± 23.2 | 0.8 | $0.083 | 297 s | 1188 |

Both rows are the two halves of one paired A/B from the 2026-06-13 snapshot; the JSON-contracts
default has since improved to **108.4 lives at $0.0353/run (3,069 lives/$)** on the refreshed
2026-06-22 benchmark above, which only widens the cost gap with native tool calling.

**Finding:** native tool calling held decision quality within noise (98.2 vs 103.2 lives —
well inside ±23 SD) but cost ~2× more and ran ~2.5× slower. The cause is structural, not
tuning: the ~1k-token tool schema is re-sent on *every* one of ~240 agent calls per run, and
trimming schemas/descriptions to the bone still only reaches ~$0.069/run — above the JSON path.
So Aftershock's cost-optimal default is JSON contracts, with function calling implemented,
benchmarked, and available behind `--society-tools`. Full write-up in
[docs/FIELD-NOTES.md](docs/FIELD-NOTES.md).

### Operating modes (opt-in)

The headline numbers above are the **cost-optimal default** (flash workers + a plus commander).
Two switches trade cost for other properties without changing the default:

- `--society-tools` — native Qwen function calling instead of JSON contracts (the ablation above).
- `--role-model infrastructure=qwen3.5-plus` — a **high-conformance mode**. The infrastructure
  agent is the one role flash won't reliably keep in-doctrine (it attempts road repairs with no
  crew / on un-blocked roads); a stronger model lifts its conformance 0.86 → 0.99 (and fixes the
  precondition rule flash ignores), at ~+33% cost/run for *no* change in lives. Off by default —
  flip it when discipline matters more than lives-per-$. ([FIELD-NOTES §19–20](docs/FIELD-NOTES.md).)

## Real-data scenarios (sim vs reality)

Beyond the synthetic benchmark, the society can run on scenarios compiled **offline from real
open incident data**, with that incident stream's real first-on-scene latency shown on screen as
the baseline. This is *sim-vs-reality*, not a claim about real outcomes: the demand arrival and
the response-latency baseline are real; lives saved and outcomes are a simulated model. Every
scenario surface carries `REAL / MAPPED / INFERRED / SYNTHETIC` provenance and a caveat line, and
the compiler runs offline so determinism is preserved (same pack + seed = byte-identical run).
Run one with `aftershock run --scenario nyc-ida-2021` and watch the observatory's reality strip.

The flagship real-data pack is **NYC Hurricane Ida, night of 2021-09-01**:

- Source data: FDNY EMS Incident Dispatch Data (`76xm-jjuj`) and Fire Incident Dispatch Data
  (`8m42-w767`) via NYC Open Data.
- Window: `2021-09-01T18:00:00-04:00` to `2021-09-02T06:00:00-04:00`.
- Real demand sample: 16 scenario missions stratified from 2,212 filtered EMS/fire incidents.
- Real surge signal: 2,003 EMS rows in the Ida window, ~16.5% held, 948 s mean first-on-scene.
- Calm comparison window: 2021-08-18 18:00 to 2021-08-19 06:00 EDT, 524 s mean first-on-scene,
  4.2% held.
- Honesty contract: demand and latency baseline are real; mission kinds/severity are mapped;
  lives at risk are inferred; blockages and outcomes are simulated.

Shipped packs (see each pack's `README.md` and `docs/DESIGN.md` §"Real-data scenario packs"):

- **`nyc-ida-2021`** — Hurricane Ida over NYC, night of 2021-09-01 (the real surge: ~16.5% of EMS
  calls held, ~948 s mean first-on-scene). Source: **FDNY EMS Incident Dispatch Data
  (`76xm-jjuj`) + Fire Incident Dispatch Data (`8m42-w767`) via NYC Open Data** — attribution:
  *FDNY via NYC Open Data* (NYC Open Data terms).
- **`sf-routine-2018`** — routine emergency demand, San Francisco. Source: **DataSF Fire
  Department and EMS Dispatched Calls for Service (`nuek-vuh3`)** — license: **PDDL (public
  domain)**; attribution: *DataSF*.

Scenario packs are demo/observatory surfaces only; the published 4-arm benchmark above stays
synthetic-seed (`aftershock bench` refuses `--scenario`).

## Recovery studies (scripted, December 2026)

Three studies, each with a specification committed before its runs, validity gates checked
before any outcome is tabulated, and a recorded result file that one offline command regenerates
and compares. **Every controller in them is a deterministic script; no model was called.** They
show what the mechanisms can do under ideal seats, not how language models behave.

| study | question | result |
|---|---|---|
| Owner loss, Town ([spec](docs/studies/owner-loss-town.md)) | The seat that owns critical repairs goes silent. Does handing its work on recover the loss? | Mean lives 111.0 → 85.3 with no takeover; 103.2 with any takeover (56–86% of the loss recovered per seed, 6 seeds) |
| Owner loss, order release ([spec](docs/studies/owner-loss-enterprise.md)) | Same question in a synthetic enterprise incident, outcome recomputed by an offline verifier | On-time verified releases 0.997 → 0.257 with no takeover; fully recovered when the remaining work is short, 0.742 vs 0.879 when it is long; a routine outage could not discriminate |
| Stale playbook ([spec](docs/studies/playbook-enterprise.md)) | Is an out-of-date shared procedure worse than none? | Trusted and obsolete: prohibited releases in all 24 changed-world runs (four conditions over the same six seeds). Checked against the current revision: identical to no playbook. A current playbook, in the stable world, brought one approval forward (tick 5 → 0) and left the outcome measure unchanged |

A fourth, later study changes the order in which waiting orders are released: those that can
still be on time go first, and none waits more than 4 ticks longer than before. On 400 unseen
seeds of one simulated outage, on-time releases rose by 3.6 points with the owner present and
9.6 with a peer takeover. The orders that were still late waited longer: total lateness roughly
doubled in the first case and rose by two thirds in the second. Its test plan was not committed
before the runs. [Report](bench/studies/order-release-rule/RESULTS.md).

Three things to keep in mind when reading the numbers in the table:

- **Timer, commander and peer takeover tie exactly on every seed.** That is designed in (matched
  clocks, scripted seats with no attention limit), and it means the simplest mechanism was
  sufficient here. It does not say which is best with real agents.
- **Negative and null results are kept:** two of four enterprise scenarios cannot show recovery
  at all, a current playbook buys nothing at the ceiling, and under the stricter validity check
  26 of the 30 archived model-tier society runs are invalid (2–9 unrouted escalations each; the
  other four predate the completeness marker and cannot be assessed). Their published numbers
  are left as recorded.
- **A live-model pilot has been run once per setup** (four runs, $0.16). Where takeover was
  allowed, the models took over the silent agent's repair. In all four runs they opened the unsafe
  release route before its check was reported, and kept or reopened it afterwards, so most orders
  went out unsafely. One run each shows behaviour, not which model is better:
  [results and limits](bench/live/order-release-pilot/README.md).

To launch and watch these incidents, run `uv run aftershock serve` and open `/?view=orders`. The
Orders tab runs the scripted incident on the server, lets you silence any agent part-way, and
replays the four recorded model runs.

```bash
uv run aftershock study owner-loss            --out /tmp/s-town --compare bench/studies/owner-loss-town/results.json
uv run aftershock study owner-loss-enterprise --out /tmp/s-ent  --compare bench/studies/owner-loss-enterprise/results.json
uv run aftershock study playbook-enterprise   --out /tmp/s-pb   --compare bench/studies/playbook-enterprise/results.json
```

Each exits 0 only if the regenerated result document equals the recorded one. Installing the
dependencies (`uv sync --frozen`) needs the network once; the studies themselves run offline.

**Version boundary.** The harness repairs changed a default: `run`, `bench`, `verify` and
`ablation` now use the repaired negotiation protocol (`society-protocol/2`). The hackathon results
above were made with the earlier one, which is kept: pass `--protocol legacy` to get it, and
do not pool new model runs with the archived ones. Published runs still replay unchanged.

Details, limits and the harness defects that had to be repaired first:
[docs/RECOVERY-STUDIES.md](docs/RECOVERY-STUDIES.md). What comes next: [docs/ROADMAP.md](docs/ROADMAP.md).

## Future work

The research roadmap that follows from the recovery studies is in
[docs/ROADMAP.md](docs/ROADMAP.md). The directions set out during the hackathon still stand:

Aftershock is meant to become a broader benchmark harness for agent societies, not just a single
disaster demo. Planned directions:

- **More real-data scenario packs:** add other cities, hazards, and operating conditions while
  preserving the same provenance contract (`REAL / MAPPED / INFERRED / SYNTHETIC`).
- **Architecture leaderboard:** compare society designs against solo and swarm baselines under
  paired deterministic seeds, with public run records and cost accounting.
- **Better memory loops:** turn after-action lessons into doctrine-grounded, action-space rules
  agents can actually use; naive free-text memory made outcomes worse in early experiments.
- **Human-in-the-loop operations:** expand the MCP spectator and live-injection tools so external
  users can stress-test the society during a run.
- **Community role packs:** make it easier to contribute new role definitions, doctrine files, and
  negotiation policies on top of the same kernel.
- **Richer real-data honesty:** add more baseline measurements where source data supports them,
  while keeping simulated outcomes clearly separated from real-world claims.

## Quickstart

```bash
uv sync
uv run aftershock run --seed 42 --ticks 60 --arm scripted
uv run aftershock verify --seed 42   # determinism self-check: two runs, identical digests
uv run pytest
```

Run the NYC Ida scenario locally:

```bash
uv run aftershock run --scenario nyc-ida-2021 --arm society --seed 4636
uv run aftershock serve --runs-dir runs --port 8788
```

For a local no-LLM smoke test, use `--arm scripted` instead of `--arm society`.

## License

MIT — see [LICENSE](LICENSE).
