import type {
  RunSummary,
  RunDetail,
  TicksResponse,
  BenchResult,
  LiveStatus,
  StatusInfo,
  DeterminismReport,
  AarReport,
  ConformanceReport,
  ScenarioSummary,
  ScenarioPack,
  EvidenceExport,
  ViewsResponse,
  IncidentBoard,
  OrderReplay,
  OrderRecordedEntry,
  OrderSettings,
} from '../types'

const TOKEN_KEY = 'observatory-token'

// Token for deployments that set OBSERVATORY_TOKEN on the server. Accepted once
// via ?token=... (then scrubbed from the address bar so it never shows in
// recordings), persisted to localStorage for the session's mutating calls.
function resolveToken(): string | null {
  const params = new URLSearchParams(window.location.search)
  const fromUrl = params.get('token')
  if (fromUrl) {
    localStorage.setItem(TOKEN_KEY, fromUrl)
    params.delete('token')
    const query = params.toString()
    window.history.replaceState(
      null,
      '',
      window.location.pathname + (query ? `?${query}` : ''),
    )
    return fromUrl
  }
  return localStorage.getItem(TOKEN_KEY)
}

function authHeaders(): Record<string, string> {
  const token = resolveToken()
  return token ? { 'X-Observatory-Token': token } : {}
}

// Consume ?token= eagerly at app load — not lazily on the first mutating call —
// so the secret never lingers in the address bar (or in a screen recording).
resolveToken()

// Read requests get a hard timeout so a slow/stalled endpoint surfaces an error the UI
// can render (and retry from) instead of hanging on "Loading…" forever — the failure
// mode a judge hit when an unbounded /api/runs scan stopped responding.
const GET_TIMEOUT_MS = 15000

async function get<T>(url: string, timeoutMs: number = GET_TIMEOUT_MS): Promise<T> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  try {
    const res = await fetch(url, { signal: controller.signal })
    if (!res.ok) {
      const text = await res.text().catch(() => '')
      throw new Error(`${res.status} ${res.statusText}: ${text}`)
    }
    return (await res.json()) as T
  } catch (e) {
    if (e instanceof DOMException && e.name === 'AbortError') {
      throw new Error(`Request to ${url} timed out after ${timeoutMs / 1000}s`)
    }
    throw e
  } finally {
    clearTimeout(timer)
  }
}

async function post<T>(url: string, body: unknown): Promise<T> {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify(body),
  })
  if (!res.ok) {
    const text = await res.text().catch(() => '')
    throw new Error(`${res.status} ${res.statusText}: ${text}`)
  }
  return res.json() as Promise<T>
}

export const api = {
  // Order recovery console. `orderRun` simulates scripted seats on the server (no model,
  // nothing stored); `orderRecorded*` serve the committed live-model pilot runs.
  orderRun: (s: OrderSettings): Promise<OrderReplay> => {
    const q = new URLSearchParams({ repair: s.repair, backup: String(s.backup), playbook: s.playbook })
    if (s.silent && s.from_step != null) {
      q.set('silent', s.silent)
      q.set('from_step', String(s.from_step))
    }
    return get(`/api/orders/run?${q}`)
  },
  orderRecordedList: (): Promise<OrderRecordedEntry[]> => get('/api/orders/recorded'),
  orderRecorded: (id: string): Promise<OrderReplay> =>
    get(`/api/orders/recorded/${encodeURIComponent(id)}`),

  runs: (): Promise<RunSummary[]> => get('/api/runs'),

  run: (runId: string): Promise<RunSummary> => get(`/api/runs/${runId}`),

  // Full run detail — the truthful /api/runs/{id} shape (manifest, n_ticks,
  // has_world, and the scenario manifest block or null). Use this when a
  // component needs the scenario block (provenance / RealityStrip); `run`
  // remains for the legacy summary-shaped reads.
  runDetail: (runId: string): Promise<RunDetail> => get(`/api/runs/${runId}`),

  ticks: (
    runId: string,
    start = 0,
    limit = 50,
  ): Promise<TicksResponse> =>
    get(`/api/runs/${runId}/ticks?start=${start}&limit=${limit}`),

  bench: (): Promise<BenchResult[]> => get('/api/bench'),

  // Scripted-engine determinism verify (re-run twice, identical digests).
  // Cached server-side after the first call. Scoped to the scripted arm ONLY.
  determinism: (): Promise<DeterminismReport> => get('/api/determinism'),

  liveStatus: (): Promise<LiveStatus> => get('/api/live'),

  // Voucher/key detection. `llm_key` false => solo/swarm/society live + branch
  // requests will 503; the UI degrades to a "voucher pending" chip rather than
  // firing the request. Ungated GET.
  status: (): Promise<StatusInfo> => get('/api/status'),

  // True when an operator token is configured (via ?token=… or stored). Gates the
  // mutating controls in the UI; the server still enforces the gate independently.
  hasToken: (): boolean => !!localStorage.getItem(TOKEN_KEY),

  aar: (runId: string): Promise<AarReport> => get(`/api/runs/${runId}/aar`),

  conformance: (runId: string): Promise<ConformanceReport> =>
    get(`/api/runs/${runId}/conformance`),

  // Recovery view: the run's evidence export (any domain) and what each seat was
  // shown, as recorded. `views` never reconstructs a view the run did not record;
  // without a tick it returns the list of recorded ticks and no view.
  evidence: (runId: string): Promise<EvidenceExport> =>
    get(`/api/runs/${encodeURIComponent(runId)}/evidence`),

  views: (runId: string, tick?: number): Promise<ViewsResponse> =>
    get(
      `/api/runs/${encodeURIComponent(runId)}/views` +
        (tick !== undefined ? `?tick=${tick}` : ''),
    ),

  // Recovery view: the incident board, simulator truth (one frame per recorded
  // tick). `available: false` for a domain that supplies no board.
  board: (runId: string): Promise<IncidentBoard> =>
    get(`/api/runs/${encodeURIComponent(runId)}/board`),

  // Scenario packs (task #4). Both GETs are ungated, like every other GET.
  getScenarios: (): Promise<ScenarioSummary[]> => get('/api/scenarios'),

  getScenario: (scenarioId: string): Promise<ScenarioPack> =>
    get(`/api/scenarios/${scenarioId}`),

  // `ticks` is optional so the server applies the scenario budget default
  // (min(last timeline tick + 20, 120)) when a scenario is selected and no
  // explicit tick count is given. Passing `scenario` builds the world from the
  // committed pack; omitting it preserves the synthetic behavior exactly.
  startLive: (
    arm: string,
    seed: number,
    ticks?: number,
    opts?: { aar?: boolean; memory?: boolean; scenario?: string },
  ): Promise<{ live_id: string }> =>
    post('/api/live', {
      arm,
      seed,
      ...(ticks !== undefined ? { ticks } : {}),
      ...(opts ?? {}),
    }),

  injectEvent: (kind: string, district: string): Promise<void> =>
    post('/api/live/inject', { kind, district }),

  // Cancel the in-progress live run (idempotent) so the operator can take manual
  // control — e.g. interrupt the auto-started scripted demo to start a real run.
  stopLive: (): Promise<{ ok: boolean; running: boolean }> =>
    post('/api/live/stop', {}),

  // Counterfactual branch: re-run a seed with one intervention at tick N, streaming
  // over the same /ws/live channel. The branch lands in runs/ under a distinct run_id
  // and is replayable by Compare against its baseline.
  counterfactual: (
    body: {
      arm: string
      seed: number
      ticks: number
      atTick: number
      kind: string
      target?: string
      params?: Record<string, unknown>
      baselineRunId?: string
      // The baseline's scenario id, so a scenario-pack branch rebuilds the same
      // world (omitted for synthetic baselines).
      scenario?: string | null
    },
  ): Promise<{ live_id: string; run_id: string }> =>
    post('/api/counterfactual', {
      arm: body.arm,
      seed: body.seed,
      ticks: body.ticks,
      at_tick: body.atTick,
      kind: body.kind,
      target: body.target ?? '',
      params: body.params ?? {},
      baseline_run_id: body.baselineRunId ?? null,
      ...(body.scenario ? { scenario: body.scenario } : {}),
    }),
}
