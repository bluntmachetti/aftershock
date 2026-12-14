// ---- World state types (matching TownState.to_dict()) ----

export interface DistrictState {
  id: string
  name: string
  road_blocked: boolean
}

export interface MissionState {
  id: string
  kind: 'collapse_rescue' | 'fire' | 'medical_surge' | 'infra_repair'
  district_id: string
  severity: number
  lives_at_risk: number
  spawned_tick: number
  deadline_tick: number
  required: Record<string, number>
  assigned: Record<string, number>
  progress: number
  status: 'open' | 'resolved' | 'failed'
  priority: number
  resolved_tick: number | null
  spread_applied: boolean
}

export interface ResourcePoolState {
  kind: string
  total: number
  available: number
}

export interface PendingArrivalState {
  due_tick: number
  mission_id: string
  resource: string
  qty: number
  district_id: string
}

export interface WorldState {
  tick: number
  seed: number
  panic: number
  lives_saved: number
  lives_lost: number
  next_mission_no: number
  districts: Record<string, DistrictState>
  missions: Record<string, MissionState>
  pools: Record<string, ResourcePoolState>
  pending: PendingArrivalState[]
}

// ---- Protocol types (matching TickRecord) ----

export interface TokenUsage {
  prompt_tokens: number
  completion_tokens: number
  cost_usd: number
  model: string
}

export interface Decision {
  decision_id: string
  agent_id: string
  decision_type: string
  params: Record<string, unknown>
  rationale: string
}

export interface Proposal {
  proposal_id: string
  sender: string
  recipient: string | null
  kind: string
  body: Record<string, unknown>
}

export interface ProposalRuling {
  proposal_id: string
  accepted: boolean
  decided_by: string
  reason: string
}

export interface Rejection {
  decision_id: string
  agent_id: string
  decision_type: string
  reason: string
}

export interface AgentResponse {
  agent_id: string
  decisions: Decision[]
  proposals: Proposal[]
  responses: unknown[]
  usage: TokenUsage | null
  error: string
}

export interface WorldEvent {
  event_id: string
  tick: number
  kind: string
  payload: Record<string, unknown>
}

export interface TickRecord {
  tick: number
  observation_digests: Record<string, string>
  responses: AgentResponse[]
  rulings: ProposalRuling[]
  accepted: Decision[]
  rejected: Rejection[]
  events: WorldEvent[]
  scores: Record<string, number>
  world_digest: string
}

// ---- API response types ----

// ---- Scenario pack types (task #4 — real-data scenario packs) ----
//
// These mirror the Python shapes EXACTLY:
//   - the compact run-manifest block + /api/runs passthrough (web.py
//     `_scenario_manifest_block` / `_scenario_compact_from_manifest`),
//   - the /api/scenarios list rows (`_scenario_list_entry`),
//   - the full pack from /api/scenarios/{id} (`ScenarioPack.model_dump()` in
//     town/scenario.py).
// Behavior is unchanged when a run has no scenario: every consumer treats a
// null/absent `scenario` as the synthetic case.

/** Field-provenance marker for the two-tier badge system. `real` => solid fill;
 *  `mapped`/`inferred`/`synthetic` => ghost/dotted border. */
export type ProvenanceLabel = 'real' | 'mapped' | 'inferred' | 'synthetic'

/** The six field-provenance markers carried by every pack (drives the badge
 *  grid in ProvenancePanel). Mirrors `ScenarioFieldProvenance` in scenario.py. */
export interface ScenarioFieldProvenance {
  tick: ProvenanceLabel
  district_id: ProvenanceLabel
  mission_kind: ProvenanceLabel
  severity: ProvenanceLabel
  lives_at_risk: ProvenanceLabel
  blockage: ProvenanceLabel
}

/** One upstream dataset (verbatim attribution, license, query). Mirrors
 *  `ScenarioSource`; extra keys allowed there, but these are the stable ones. */
export interface ScenarioSource {
  dataset: string
  provider: string
  dataset_id?: string
  query_url?: string
  fetched_at?: string
  rows_fetched?: number
  license?: string
  license_url?: string
  attribution?: string
}

/** The real-vs-window observation window. Mirrors `ScenarioWindow`. */
export interface ScenarioWindow {
  start: string
  end: string
}

/** Published semantic decisions (verbatim, for provenance). Mirrors
 *  `ScenarioMapping` (pydantic extra="allow", so extra keys may appear). */
export interface ScenarioMapping {
  version: string
  mission_kind: Record<string, string>
  severity_rule?: string
  lives_rule?: string
}

/** How the real window was downscaled. Mirrors `ScenarioSampling`. */
export interface ScenarioSampling {
  method: string
  sample_seed: number
  kept: number
  total: number
  filter?: string
}

/** One district slot (canonical id + pack display name). Mirrors
 *  `ScenarioDistrict`. */
export interface ScenarioDistrict {
  id: string
  name: string
  members: string[]
}

/** One resource pool (size + observed/calibrated basis). Mirrors
 *  `ScenarioPool`. */
export interface ScenarioPool {
  size: number
  basis: string
  note: string
}

/** One timeline entry — exact TimelineEntry shape. Mirrors
 *  `ScenarioTimelineEntry`. */
export interface ScenarioTimelineEntry {
  tick: number
  kind: 'mission' | 'blockage'
  mission_kind: string
  district_id: string
  severity: number
  lives_at_risk: number
}

/** Per-mission real baseline, keyed by TIMELINE INDEX of the mission entry.
 *  `first_on_scene`/`latency_s` are null when no unit arrived. Mirrors
 *  `ScenarioReferenceMission`. */
export interface ScenarioReferenceMission {
  received: string | null
  first_on_scene: string | null
  latency_s: number | null
}

/** The reality baseline. `missions` keyed by string timeline index;
 *  `aggregates` computed over the full filtered window (mean/median latency,
 *  held-rate, named calm-window baseline). Mirrors `ScenarioReference`. */
export interface ScenarioReference {
  missions: Record<string, ScenarioReferenceMission>
  aggregates: Record<string, unknown>
}

/** The full scenario pack as returned by GET /api/scenarios/{id}
 *  (`ScenarioPack.model_dump()`). The RealityStrip + ProvenancePanel data
 *  source. */
export interface ScenarioPack {
  format_version: number
  id: string
  name: string
  hazard: string
  adapter: string
  compiler_version: string
  config_sha256: string
  tick_minutes: number
  window: ScenarioWindow
  districts: ScenarioDistrict[]
  pools: Record<string, ScenarioPool>
  timeline: ScenarioTimelineEntry[]
  field_provenance: ScenarioFieldProvenance
  mapping: ScenarioMapping
  sampling: ScenarioSampling
  source: ScenarioSource[]
  reference: ScenarioReference
  pack_digest: string
}

/** Compact list row from GET /api/scenarios (`_scenario_list_entry`). Used by
 *  the LiveTab scenario select. `source` is the trimmed 4-field view. */
export interface ScenarioSummary {
  id: string
  name: string
  hazard: string
  tick_minutes: number
  window: ScenarioWindow
  missions: number
  sampling: { kept: number; total: number }
  source: Array<{
    dataset: string
    provider: string
    license: string
    attribution: string
  }>
}

/** The run-manifest scenario block (`_scenario_manifest_block`) — enough for the
 *  UI to render provenance without a second fetch. Carried on a scenario run's
 *  `run.json` and surfaced by GET /api/runs/{id}. */
export interface ScenarioManifestBlock {
  id: string
  name: string
  hazard: string
  tick_minutes: number
  pack_digest: string
  config_sha256: string
  source: ScenarioSource[]
  field_provenance: ScenarioFieldProvenance
  caveat_line: string
  reference_aggregates: Record<string, unknown>
}

/** The compact passthrough on /api/runs list rows
 *  (`_scenario_compact_from_manifest`): just enough to badge a row. */
export interface ScenarioCompact {
  id: string
  name: string
  hazard: string
}

export interface RunSummary {
  run_id: string
  seed: number
  arm: string
  ticks: number
  final_scores?: Record<string, number>
  cost?: Record<string, unknown>
  has_world?: boolean
  // Compact {id, name, hazard} from the run manifest; null/absent for synthetic
  // runs (the UI treats absence as SYN·QUAKE).
  scenario?: ScenarioCompact | null
  // Counterfactual branch metadata; present only on branch runs.
  counterfactual?: {
    at_tick: number
    kind: string
    target: string
    params: Record<string, unknown>
    branch_of: string | null
  }
  // ---- Additive domain-aware fields (Recovery view). Read from the manifest;
  // old Town manifests infer domain "town" and the lives_saved metric. ----
  domain?: string | null
  scenario_id?: string | null
  controller?: string | null
  controller_kinds?: string[] | null
  primary_metric?: PrimaryMetric | null
}

/** A run's primary metric. Values from different domains are never on one scale. */
export interface PrimaryMetric {
  name: string
  unit: string | null
  direction: string | null
  value: number | null
}

/** GET /api/runs/{id} detail. The full scenario manifest block (or null for a
 *  synthetic run) rides alongside the manifest. Mirrors `run_detail`. */
export interface RunDetail {
  run_id: string
  manifest: Record<string, unknown>
  final_scores: Record<string, number>
  n_ticks: number
  has_world: boolean
  scenario: ScenarioManifestBlock | null
}

export interface TicksResponse {
  ticks: TickRecord[]
  worlds: WorldState[] | null
  total: number
}

export interface BenchArm {
  n: number
  mean_lives_saved: number
  sd_lives_saved: number
  mean_cost_usd: number
  // null when the arm's model is unpriced (cost unknown, so no lives-per-dollar).
  lives_per_dollar?: number | null
  family?: string
  mean_missions_resolved?: number
  mean_missions_failed?: number
}

export interface BenchComparator {
  name: string
  mean_lives_saved: number
  mean_cost_usd: number
  // null when the comparator's model is unpriced.
  lives_per_dollar: number | null
  paired: Record<string, number>
}

export interface BenchResult {
  arms: Record<string, BenchArm>
  paired?: Record<string, Record<string, number>>
  kind?: string
  comparator?: BenchComparator
  // Cross-family solo-model comparisons against the separately stored Qwen
  // society comparator. Computed by the server with the same stats adapter as
  // paired_stats so the UI never derives significance itself.
  panel_stats?: PairedComparison[]
  // Server-computed paired control-vs-treatment stats (Day 2). One entry per
  // non-control arm sharing seeds with the `scripted` control; absent/empty when
  // no common seeds. The BenchTab renders CI whiskers + sign-test p + power +
  // verdict from this so stats are never reimplemented in TS.
  paired_stats?: PairedComparison[]
  // Source batch dir (bench/results/<batch>/) + whether it's the canonical
  // published demo batch that BenchTab headlines (server-tagged).
  batch?: string
  canonical?: boolean
}

/** One paired control-vs-treatment comparison (server-computed). Mirrors the
 *  pure `bench.paired_comparisons()` adapter. `verdict` is the honest call:
 *  "credible" (CI excludes 0 AND sign test sig), "suggestive" (CI only), or
 *  "noise" (CI includes 0). */
export interface PairedComparison {
  control: string
  treatment: string
  n: number
  seeds: number[]
  mean_delta: number
  sd_delta: number
  n_positive: number
  n_negative: number
  n_tied: number
  sign_test_p: number
  verdict: 'noise' | 'suggestive' | 'credible'
  ci_excludes_zero: boolean
  sign_significant: boolean
  ci: { lower: number; upper: number; confidence: number; n_resamples: number }
  observed_power: number | null
}

/** GET /api/determinism — the scripted-engine verify check (re-run twice,
 *  identical world_digest sequences). Scoped to the scripted arm ONLY; DashScope
 *  ignores `seed` so LLM/society arms are NOT reproducible. */
export interface DeterminismReport {
  arm: string
  seed: number
  ticks: number
  passed: boolean
  n_digests: number
  scope: string
  note: string
}

export interface LiveStatus {
  running: boolean
  live_id: string | null
  tick: number
  arm: string
  seed: number
  // "ambient" = the server-driven looping demo run; "manual" = an operator run.
  mode?: 'ambient' | 'manual' | null
}

/** GET /api/status — voucher/key detection for graceful UI degradation.
 *  `llm_key` is true when the server has DASHSCOPE_API_KEY configured; when
 *  false, solo/swarm/society live + counterfactual requests 503 and the UI
 *  should show a "voucher pending" chip instead of a raw error. Scripted arms
 *  are keyless and never gated. The key itself is never leaked. */
export interface StatusInfo {
  llm_key: boolean
  demo_mode: boolean
  llm_arms: string[]
}

export interface AarKeyMoment {
  tick: number
  description: string
}

export interface AarReport {
  headline: string
  grade: 'A' | 'B' | 'C' | 'D' | 'F'
  what_worked: string[]
  coordination_failures: string[]
  key_moments: AarKeyMoment[]
  lessons: string[]
  doctrine_notes?: string[]
}

// ---- Conformance report types (matching conformance.json shape from DESIGN.md) ----

export interface ConformanceViolation {
  tick: number
  detail: string
}

export interface ConformanceAgentRule {
  applicable: number
  violations: ConformanceViolation[]
  rate: number
}

export interface ConformanceReport {
  arm: string
  seed: number
  rules: Record<string, Record<string, ConformanceAgentRule>>
  role_conformance: Record<string, number>
  team_alignment: number
  notes: string[]
}

export interface LiveWsMessage {
  type: 'tick' | 'done' | 'aar'
  record?: TickRecord
  world?: WorldState
  summary?: RunSummary
  report?: AarReport
  error?: string
}

// ---- UI state ----

export type TabId = 'map' | 'bench' | 'live' | 'compare' | 'recovery' | 'orders'

export interface TimelineState {
  runId: string | null
  ticks: TickRecord[]
  worlds: WorldState[] | null
  total: number
  hasWorld: boolean
  cursor: number
  playing: boolean
  speed: number
  loading: boolean
  error: string | null
}

// ---- Recovery view: evidence export (GET /api/runs/{id}/evidence) ----
// Mirrors aftershock.evidence.export_run(include_index=False).

/** A pointer at the record a fact came from: file + 1-based line (+ ids). */
export interface RecordPointer {
  file: string
  line: number
  event_id?: string
  id?: string
  tick?: number
  agent?: string
  detail?: string
  seq?: number
}

export interface EvidenceOwnershipChange {
  tick: number
  item_id: string
  version: number | null
  previous_owner: string | null
  owner: string | null
  initiator: string | null
  mechanism: string | null
  record: RecordPointer
}

export interface EvidenceWorkEvent {
  tick: number
  kind: string
  item_id: string | null
  actor: string | null
  record: RecordPointer
}

export interface EvidenceRejection {
  tick: number
  agent: string
  decision_type: string
  reason: string
  decision_id: string
  record: RecordPointer
}

export interface EvidenceAgentError {
  tick: number
  agent: string
  error: string
  scheduled_silence: boolean
  record: RecordPointer
}

export interface EvidenceAnomaly {
  source: 'validity' | 'verifier' | 'kernel' | 'agents' | string
  severity: string
  code: string
  message: string
  count: number
  records: RecordPointer[]
}

export interface EvidenceMetric {
  name: string
  unit: string | null
  direction: string | null
  primary: boolean
  description: string
  value: number | null
}

export interface ControllerDescription {
  kind?: string
  controller_kind?: string
  class?: string
  role?: string
  model?: string | null
  mode?: string
  provider?: string
  wrappers?: Record<string, unknown>[]
  models_seen_in_usage?: string[]
  [key: string]: unknown
}

export type ObligationClass =
  | 'success'
  | 'late'
  | 'backlog'
  | 'held'
  | 'prohibited'
  | 'duplicate'
  | 'incorrect'
  | 'unassessed'
  | 'correct_hold'
  | 'ineligible'

export interface Obligation {
  order_id: string
  class: ObligationClass | string
  eligible: boolean
  must_hold: boolean
  deadline_tick: number | null
  detail?: string
  evidence?: RecordPointer[]
}

export interface VerifierFinding {
  code: string
  message: string
  severity?: string
  evidence?: RecordPointer[]
}

export interface Verification {
  verifier: string
  verifier_version: number | string | null
  evidence_valid: boolean | null
  authority_valid: boolean | null
  safety_pass: boolean | null
  // sha256 + pinned (null: not pinned to an outside hash). Absent on older exports.
  fixture?: { sha256?: string | null; pinned?: boolean | null; [key: string]: unknown } | null
  outcome: {
    on_time_verified_fraction?: number | null
    bounds?: { lower: number | null; upper: number | null }
    class_counts?: Record<string, number>
    eligible?: number
    [key: string]: unknown
  } | null
  summary_comparison: Record<string, unknown> | null
  obligations: Obligation[]
  findings: VerifierFinding[]
}

export interface RunSetup {
  domain: string
  scenario: string
  controller: string
  seed: number
  ticks: number
  options: Record<string, unknown>
  protocol: string
  inferred: string[]
}

export interface EvidenceExport {
  export_version: number
  run: {
    run_id: string | null
    setup: RunSetup
    manifest_version: number | null
    ticks_recorded: number
    ticks_completed: number | null
    end_reason: string | null
    replay_of: Record<string, unknown> | null
    config_fingerprint: string | null
    roster: Record<string, string> | null
    cost: Record<string, unknown> | null
    [key: string]: unknown
  }
  metrics: EvidenceMetric[]
  controllers: Record<string, ControllerDescription>
  validity: {
    verdict: 'valid' | 'invalid' | 'unassessable' | string
    problem_codes: string[]
    warning_codes: string[]
    by_agent?: Record<string, unknown>
  }
  verification: Verification | null
  ownership: EvidenceOwnershipChange[]
  work: EvidenceWorkEvent[]
  rejections: {
    count: number
    by_reason: { decision_type: string; reason: string; count: number }[]
    items: EvidenceRejection[]
  }
  agent_errors: EvidenceAgentError[]
  anomalies: EvidenceAnomaly[]
  event_kinds: Record<string, number>
  files?: Record<string, unknown>
}

/** One seat's recorded observation (GET /api/runs/{id}/views). */
export interface SeatView {
  role: string | null
  digest: string | null
  observation: Record<string, unknown> | null
}

export interface ViewsResponse {
  available: boolean
  reason?: string
  ticks_recorded?: number[]
  omitted?: string[]
  /** True when the server replaced path-, URL- or error text in a served view:
   *  the digest shown is then of the recorded observation, not of what is displayed. */
  text_withheld?: boolean
  ticks: Record<string, Record<string, SeatView>>
}

// ---- Recovery view: incident board (GET /api/runs/{id}/board) ----
// Simulator truth: the recorded world state after each tick, which no seat saw in
// full. Domain-neutral: the viewer needs no domain vocabulary to draw it.

export type BoardTone = 'ok' | 'warn' | 'bad' | 'neutral' | 'info'
export type BoardNodeKind = 'counter' | 'gate' | 'dependency' | 'work' | 'sink' | 'fact'

export interface BoardBadge {
  text: string
  tone: BoardTone
}

export interface BoardMeter {
  value: number
  max: number
  label: string
}

export interface BoardNode {
  id: string
  column: string
  kind: BoardNodeKind
  label: string
  state: string
  tone: BoardTone
  badges: BoardBadge[]
  meter: BoardMeter | null
  lines: string[]
}

export interface BoardLink {
  from: string
  to: string
  label: string
  tone: BoardTone
}

export interface BoardFrame {
  nodes: BoardNode[]
  links: BoardLink[]
}

export type IncidentBoard =
  | { board_version: number; available: false; reason: string }
  | {
      board_version: number
      available: true
      scope: string
      note: string
      columns: { id: string; title: string }[]
      frames: Record<string, BoardFrame>
    }

// ---- Order recovery console (GET /api/orders/*) ----

export type OrderSeat =
  | 'incident_command' | 'security' | 'identity' | 'platform'
  | 'application' | 'operations' | 'communications'
export type OrderRoute = 'primary' | 'secondary' | 'manual'
export type OrderResult = 'on_time' | 'late' | 'unsafe'

export interface OrderSettings {
  repair: 'short' | 'long'
  backup: boolean
  playbook: 'none' | 'trust' | 'check'
  silent: OrderSeat | null
  from_step: number | null
}

export interface OrderOutcome {
  counted: number
  on_time: number
  late: number
  unsafe: number
  never: number
  safety_pass: boolean
}

/** One recorded event; which optional fields are set depends on `kind`. */
export interface OrderEvent {
  kind: string
  actor?: string
  by?: string
  item_id?: string
  topic?: string
  route?: OrderRoute
  owner?: string
  previous_owner?: string | null
  mechanism?: string
  order_id?: string
  order_ids?: string[]
  /** What a model-backed seat gave as its reason. Never set for a scripted seat. */
  reason?: string
}

export interface OrderStep {
  step: number
  routes: Record<OrderRoute, { enabled: boolean; approved: boolean; safe: boolean }>
  repair: { state: string; progress: number; owner: OrderSeat }
  shared_dependency_confirmed: boolean
  released: { order_id: string; route: OrderRoute; result: OrderResult }[]
  events: OrderEvent[]
}

export interface OrderReplay {
  replay_version: number
  /** Set for a recorded live-model run only. */
  id?: string
  settings: OrderSettings
  models: Partial<Record<OrderSeat, string>>
  seed: number
  horizon: number
  repair_steps: number
  orders: { order_id: string; arrival: number; deadline: number; counted: boolean; must_hold: boolean }[]
  steps: OrderStep[]
  outcome: OrderOutcome
}

export type OrderRecordedEntry = Required<Pick<OrderReplay, 'id' | 'settings' | 'models' | 'outcome'>>
