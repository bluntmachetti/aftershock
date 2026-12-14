import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { EvidenceExport, RunSummary } from '../../types'
import type { ReflectedState } from '../../lib/deeplink'
import { api } from '../../lib/api'
import { usePlaybackClock } from '../../lib/usePlaybackClock'
import {
  comparability,
  formatMetric,
  lastTick,
  pairedDifference,
  recoveryMarkers,
} from '../../lib/recovery'
import { RecoveryScrubber } from './RecoveryScrubber'
import {
  ObligationsPanel,
  OutcomeSummary,
  OwnerHistory,
  RefusalsPanel,
  Section,
  ValidityStrip,
} from './RecoveryPanels'
import { SeatViewPanel } from './SeatViewPanel'
import { IncidentBoard } from './IncidentBoard'

type Loaded =
  | { status: 'loading' }
  | { status: 'ok'; data: EvidenceExport }
  | { status: 'error'; error: string }

interface Props {
  runs: RunSummary[]
  initialRunId?: string | null
  initialCompareId?: string | null
  initialTick?: number
  onStateChange?: (state: ReflectedState) => void
}

/** Default selection with no deep link: the first run of a domain with a verifier
 *  (it has the richest evidence), else the first listed run. */
function defaultRun(runs: RunSummary[]): string | null {
  return (runs.find((r) => r.domain === 'enterprise') ?? runs[0])?.run_id ?? null
}

function RunRow({ run, selected, compared, onSelect, onCompare }: {
  run: RunSummary
  selected: boolean
  compared: boolean
  onSelect: () => void
  onCompare: () => void
}) {
  const metric = run.primary_metric
  return (
    <li
      className={`rounded border px-2 py-1 text-[11px] font-mono ${
        selected ? 'border-signal-amber bg-eoc-raised' : compared ? 'border-signal-cyan' : 'border-eoc-border'
      }`}
    >
      <button type="button" onClick={onSelect} className="w-full text-left" aria-pressed={selected}>
        <div className="text-eoc-primary truncate">{run.run_id}</div>
        <div className="text-[10px] text-eoc-secondary">
          {run.scenario_id ?? '—'} · {run.controller ?? run.arm ?? '—'} · seed {run.seed}
          {run.controller_kinds ? ` · ${run.controller_kinds.join('/')}` : ''}
        </div>
        <div className="text-[10px] text-eoc-primary">
          {metric ? `${metric.name}: ${formatMetric(metric.value, metric.unit)}` : 'no primary metric'}
        </div>
      </button>
      <button
        type="button"
        onClick={onCompare}
        disabled={selected}
        className="mt-0.5 text-[10px] text-signal-cyan disabled:opacity-40"
        aria-pressed={compared}
        aria-label={`${compared ? 'Stop comparing with' : 'Compare with'} ${run.run_id}`}
      >
        {compared ? '× stop comparing' : '+ compare'}
      </button>
    </li>
  )
}

function RunHeader({ run, evidence }: { run: RunSummary | undefined; evidence: EvidenceExport }) {
  const s = evidence.run.setup
  return (
    <div className="text-[11px] font-mono">
      <div className="text-eoc-primary text-sm">{evidence.run.run_id ?? run?.run_id}</div>
      <div className="text-eoc-secondary">
        domain {s.domain} · scenario {s.scenario} · controller {s.controller} · seed {s.seed}
        {Object.keys(s.options).length > 0 && <> · options {JSON.stringify(s.options)}</>}
      </div>
    </div>
  )
}

function useEvidence(runId: string | null): Loaded | null {
  const [cache, setCache] = useState<Record<string, Loaded>>({})
  useEffect(() => {
    if (!runId || cache[runId]) return
    setCache((c) => ({ ...c, [runId]: { status: 'loading' } }))
    api.evidence(runId)
      .then((data) => setCache((c) => ({ ...c, [runId]: { status: 'ok', data } })))
      .catch((e: Error) => setCache((c) => ({ ...c, [runId]: { status: 'error', error: e.message } })))
  }, [runId, cache])
  return runId ? cache[runId] ?? { status: 'loading' } : null
}

function LoadState({ loaded }: { loaded: Loaded | null }) {
  if (!loaded || loaded.status === 'ok') return null
  if (loaded.status === 'loading') return <p className="p-3 text-xs font-mono text-eoc-secondary">Loading evidence…</p>
  return <p className="p-3 text-xs font-mono text-signal-red">Evidence unavailable: {loaded.error}</p>
}

export function RecoveryTab({ runs, initialRunId, initialCompareId, initialTick, onStateChange }: Props) {
  const [runId, setRunId] = useState<string | null>(initialRunId ?? null)
  const [compareId, setCompareId] = useState<string | null>(initialCompareId ?? null)
  const [tick, setTick] = useState(initialTick ?? 0)
  const [playing, setPlaying] = useState(false)
  const [speed, setSpeed] = useState(1)

  useEffect(() => {
    if (!runId && runs.length > 0) setRunId(defaultRun(runs))
  }, [runs, runId])

  const primary = useEvidence(runId)
  const second = useEvidence(compareId)
  const a = primary?.status === 'ok' ? primary.data : null
  const b = second?.status === 'ok' ? second.data : null
  const maxTick = Math.max(lastTick(a), compareId ? lastTick(b) : 0)

  useEffect(() => {
    if (runId) onStateChange?.({ kind: 'recovery', runId, compareRunId: compareId, tick })
  }, [runId, compareId, tick, onStateChange])

  const tickRef = useRef(tick)
  tickRef.current = tick
  const advance = useCallback(() => {
    if (tickRef.current >= maxTick) setPlaying(false)
    else setTick(tickRef.current + 1)
  }, [maxTick])
  usePlaybackClock(playing, speed, advance)

  const markers = useMemo(() => (a ? recoveryMarkers(a) : []), [a])
  const byId = useMemo(() => new Map(runs.map((r) => [r.run_id, r])), [runs])
  const groups = useMemo(() => {
    const out = new Map<string, RunSummary[]>()
    for (const r of runs) {
      const key = r.domain ?? 'unknown domain'
      out.set(key, [...(out.get(key) ?? []), r])
    }
    return [...out.entries()].sort(([x], [y]) => x.localeCompare(y))
  }, [runs])

  const runA = runId ? byId.get(runId) : undefined
  const runB = compareId ? byId.get(compareId) : undefined
  const cmp = runA && runB ? comparability(runA, runB) : null
  const diff = a && b && cmp?.paired ? pairedDifference(a, b) : null

  return (
    <div className="flex h-full overflow-hidden" data-testid="recovery-tab">
      <aside className="w-72 shrink-0 overflow-y-auto border-r border-eoc-border bg-eoc-surface p-2">
        <h2 className="text-[10px] font-mono uppercase tracking-widest text-eoc-secondary mb-1">Recovery runs</h2>
        {runs.length === 0 && <p className="text-xs font-mono text-eoc-secondary">No runs found.</p>}
        {groups.map(([domain, list]) => (
          <div key={domain} className="mb-2">
            <div className="text-[10px] font-mono uppercase text-signal-amber">domain: {domain}</div>
            <ul className="flex flex-col gap-1 mt-0.5">
              {list.map((r) => (
                <RunRow
                  key={r.run_id}
                  run={r}
                  selected={r.run_id === runId}
                  compared={r.run_id === compareId}
                  onSelect={() => {
                    setRunId(r.run_id)
                    if (compareId === r.run_id) setCompareId(null)
                  }}
                  onCompare={() => setCompareId(compareId === r.run_id ? null : r.run_id)}
                />
              ))}
            </ul>
          </div>
        ))}
      </aside>

      <div className="flex-1 flex flex-col overflow-hidden">
        <RecoveryScrubber
          tick={Math.min(tick, maxTick)}
          maxTick={maxTick}
          playing={playing}
          speed={speed}
          markers={markers}
          onTick={(t) => { setPlaying(false); setTick(Math.max(0, Math.min(maxTick, t))) }}
          onTogglePlay={() => setPlaying((p) => !p)}
          onSpeed={setSpeed}
        />
        <div className="flex-1 overflow-y-auto p-3">
          <LoadState loaded={primary} />
          {a && !compareId && (
            <div className="flex flex-col gap-3">
              <RunHeader run={runA} evidence={a} />
              <ValidityStrip evidence={a} />
              <IncidentBoard runId={runId as string} tick={Math.min(tick, lastTick(a))} />
              <div className="grid grid-cols-1 xl:grid-cols-2 gap-3">
                <Section title="Owner history" testId="section-owner">
                  <OwnerHistory evidence={a} tick={Math.min(tick, lastTick(a))} />
                </Section>
                <Section title={a.verification ? 'Verified obligations' : 'Domain scores'} testId="section-obligations">
                  <ObligationsPanel evidence={a} tick={Math.min(tick, lastTick(a))} />
                </Section>
                <Section title="Role-visible evidence" testId="section-views">
                  <SeatViewPanel
                    runId={runId as string}
                    seats={Object.keys(a.controllers).sort()}
                    tick={Math.min(tick, lastTick(a))}
                  />
                </Section>
                <Section title="Refusals and anomalies" testId="section-refusals">
                  <RefusalsPanel evidence={a} tick={Math.min(tick, lastTick(a))} />
                </Section>
              </div>
            </div>
          )}
          {compareId && (
            <div className="flex flex-col gap-2" data-testid="recovery-compare">
              {cmp?.reason && (
                <p role="note" className="rounded border border-signal-amber/50 px-2 py-1 text-[11px] font-mono text-signal-amber">
                  {cmp.reason}
                </p>
              )}
              {diff && (
                <p className="text-[11px] font-mono text-eoc-primary" data-testid="paired-difference">
                  Paired difference (right − left), same domain, scenario and seed: {diff.name}{' '}
                  {diff.delta >= 0 ? '+' : ''}{formatMetric(diff.delta, diff.unit)}
                </p>
              )}
              <div className="grid grid-cols-2 gap-3">
                {[
                  { loaded: primary, ev: a, run: runA, id: runId },
                  { loaded: second, ev: b, run: runB, id: compareId },
                ].map((side, i) => (
                  <div key={i} className="flex flex-col gap-2 min-w-0">
                    <LoadState loaded={side.loaded} />
                    {side.ev && (
                      <>
                        <RunHeader run={side.run} evidence={side.ev} />
                        <ValidityStrip evidence={side.ev} />
                        {side.id && (
                          <IncidentBoard runId={side.id} tick={Math.min(tick, lastTick(side.ev))} compact />
                        )}
                        <Section title="Outcome">
                          <OutcomeSummary evidence={side.ev} />
                        </Section>
                        <Section title="Owner history">
                          <OwnerHistory evidence={side.ev} tick={Math.min(tick, lastTick(side.ev))} compact />
                        </Section>
                      </>
                    )}
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
