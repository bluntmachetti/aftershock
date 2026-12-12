import { useState } from 'react'
import type { EvidenceExport } from '../../types'
import {
  agentErrorsAt,
  anomaliesUpTo,
  controllerLabel,
  formatMetric,
  formatPointer,
  hasModelBackedSeat,
  hasTakeover,
  isGated,
  ownerAt,
  ownerLanes,
  primaryMetric,
  rejectionsAt,
} from '../../lib/recovery'
import {
  MECHANISM_COLORS,
  OBLIGATION_CLASS_COLORS,
  OWNER_LANE_COLOR,
  SAFETY_FAIL_COLOR,
  STATUS_COLORS,
  FALLBACK_COLOR,
} from '../../lib/palette'

const MECHANISM_LABELS: Record<string, string> = {
  default: 'default assignment',
  timeout: 'timeout reassignment',
  commander_assign: 'commander assignment',
  peer_claim: 'peer claim',
  handoff: 'handoff',
}

function mechanismLabel(m: string | null): string {
  return m ? MECHANISM_LABELS[m] ?? m : 'unknown'
}

function workLabel(kind: string): string {
  return kind.startsWith('work.') ? kind.slice(5) : kind
}

export function Section({ title, children, testId }: {
  title: string
  children: React.ReactNode
  testId?: string
}) {
  return (
    <section className="rounded border border-eoc-border bg-eoc-surface p-3" data-testid={testId}>
      <h3 className="text-[10px] font-mono uppercase tracking-widest text-eoc-secondary mb-2">{title}</h3>
      {children}
    </section>
  )
}

// ---- Validity + controllers strip ----------------------------------------------

const VERDICT_COLOR: Record<string, string> = {
  valid: STATUS_COLORS.resolved,
  invalid: STATUS_COLORS.failed,
  unassessable: STATUS_COLORS.open,
}

export function ValidityStrip({ evidence }: { evidence: EvidenceExport }) {
  const { validity, controllers, run } = evidence
  const seats = Object.keys(controllers).sort()
  const modelBacked = hasModelBackedSeat(evidence)
  return (
    <div className="flex flex-col gap-1.5 text-[11px] font-mono" data-testid="validity-strip">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-eoc-secondary uppercase tracking-wider text-[10px]">validity</span>
        <span
          className="px-1.5 py-0.5 rounded border uppercase font-semibold"
          style={{ color: VERDICT_COLOR[validity.verdict] ?? FALLBACK_COLOR, borderColor: VERDICT_COLOR[validity.verdict] ?? FALLBACK_COLOR }}
        >
          {validity.verdict}
        </span>
        {validity.problem_codes.map((c) => (
          <span key={`p-${c}`} className="text-signal-red">problem: {c}</span>
        ))}
        {validity.warning_codes.map((c) => (
          <span key={`w-${c}`} className="text-signal-amber">warning: {c}</span>
        ))}
        {run.replay_of && <span className="text-signal-cyan">replay of a recorded run</span>}
      </div>
      {modelBacked && (
        <div className="text-signal-amber" role="note">
          Model-backed seats: this run's decisions came from a model and cannot be regenerated from the code alone.
        </div>
      )}
      <div className="flex flex-wrap gap-x-3 gap-y-0.5">
        {seats.map((seat) => (
          <span key={seat} className="text-eoc-primary">
            {seat}: <span className="text-eoc-secondary">{controllerLabel(controllers[seat])}</span>
            {isGated(controllers[seat]) && <span className="text-eoc-secondary"> · gated by an intervention</span>}
          </span>
        ))}
      </div>
      {run.setup.inferred.length > 0 && (
        <div className="text-eoc-secondary">
          Older run: {run.setup.inferred.join(', ')} not stated in its manifest (historical defaults shown).
        </div>
      )}
    </div>
  )
}

// ---- Owner history -------------------------------------------------------------

export function OwnerHistory({ evidence, tick, compact = false }: {
  evidence: EvidenceExport
  tick: number
  compact?: boolean
}) {
  const lanes = ownerLanes(evidence)
  const [onlyChanged, setOnlyChanged] = useState(lanes.length > 6)
  const shown = onlyChanged ? lanes.filter(hasTakeover) : lanes
  const n = Math.max(1, evidence.run.ticks_recorded)
  if (lanes.length === 0) {
    return <p className="text-[11px] text-eoc-secondary">This run recorded no work-item ownership.</p>
  }
  return (
    <div className="flex flex-col gap-2" data-testid="owner-history">
      <label className="flex items-center gap-1.5 text-[10px] font-mono text-eoc-secondary">
        <input type="checkbox" checked={onlyChanged} onChange={(e) => setOnlyChanged(e.target.checked)} />
        only items whose owner changed ({lanes.filter(hasTakeover).length} of {lanes.length})
      </label>
      {shown.map((lane) => (
        <div key={lane.itemId} role="group" aria-label={`Work item ${lane.itemId}`} className="text-[11px] font-mono">
          <div className="flex justify-between">
            <span className="text-eoc-primary">{lane.itemId}</span>
            <span className="text-eoc-secondary">owner at T{tick}: <span className="text-eoc-primary">{ownerAt(lane, tick) ?? '—'}</span></span>
          </div>
          <div className="relative h-5 mt-0.5 rounded bg-eoc-ground">
            {lane.segments.map((seg, i) => (
              <div
                key={i}
                className="absolute top-0 bottom-0 overflow-hidden whitespace-nowrap border-l-2 px-1 text-[10px] leading-5 text-eoc-primary"
                style={{
                  left: `${(seg.fromTick / n) * 100}%`,
                  width: `${((seg.toTick - seg.fromTick + 1) / n) * 100}%`,
                  backgroundColor: `${OWNER_LANE_COLOR}66`,
                  borderColor: seg.beforeFirstChange
                    ? FALLBACK_COLOR
                    : MECHANISM_COLORS[seg.change.mechanism ?? ''] ?? FALLBACK_COLOR,
                }}
                title={seg.beforeFirstChange
                  ? `${seg.owner ?? '—'} until T${seg.toTick} (from the T${seg.change.tick} change record)`
                  : `${seg.owner ?? '—'} from T${seg.fromTick} (${mechanismLabel(seg.change.mechanism)}, authority from T${seg.authorityTick})`}
              >
                {seg.owner ?? '—'}
              </div>
            ))}
            <div
              className="absolute top-0 bottom-0 w-px bg-signal-amber"
              style={{ left: `${((tick + 0.5) / n) * 100}%` }}
              aria-hidden
            />
          </div>
          <ul className="mt-0.5 text-[10px] text-eoc-secondary">
            {lane.segments.map((seg, i) => seg.beforeFirstChange ? (
              <li key={i}>
                T{seg.fromTick}–T{seg.toTick} held by {seg.owner} (known from the T{seg.change.tick} change record; no assignment event recorded)
              </li>
            ) : (
              <li key={i} className={seg.fromTick > tick ? 'opacity-50' : ''}>
                T{seg.fromTick} {seg.change.previous_owner ?? '—'} → {seg.owner ?? '—'} ·{' '}
                <span style={{ color: MECHANISM_COLORS[seg.change.mechanism ?? ''] ?? FALLBACK_COLOR }}>
                  {mechanismLabel(seg.change.mechanism)}
                </span>{' '}
                · by {seg.change.initiator ?? '—'} · authority from T{seg.authorityTick}
                {!compact && <> · {formatPointer(seg.change.record)}</>}
              </li>
            ))}
            {!compact && lane.work.map((w, i) => (
              <li key={`w${i}`} className={w.tick > tick ? 'opacity-50' : ''}>
                T{w.tick} {workLabel(w.kind)} · {w.actor ?? 'system'}
              </li>
            ))}
          </ul>
        </div>
      ))}
    </div>
  )
}

// ---- Obligations / domain scores -------------------------------------------------

const FIXTURE_CAPTION =
  'The verifier recomputes the outcome independently, but the evidence it reads ' +
  "(obligations, deadlines, authority, events, receipts) is written by the process that ran the " +
  "simulation. Unpinned, obligations are read from this run's own fixture.json; pin it with an " +
  'independently obtained hash, or regenerate the run, to narrow that gap.'

function fixtureLine(pinned: boolean | null | undefined): string {
  if (pinned === true) return 'Fixture: matches the supplied hash'
  if (pinned === false) return 'Fixture: differs from the supplied hash'
  return 'Fixture: not pinned'
}

export function OutcomeSummary({ evidence }: { evidence: EvidenceExport }) {
  const primary = primaryMetric(evidence)
  const v = evidence.verification
  return (
    <div className="flex flex-col gap-1 text-[11px] font-mono" data-testid="outcome-summary">
      {v?.safety_pass === false && <SafetyBanner />}
      <div>
        <span className="text-eoc-secondary">{primary?.name ?? 'primary metric'}: </span>
        <span className="text-eoc-primary">{formatMetric(primary?.value, primary?.unit)}</span>
      </div>
      {v?.outcome?.class_counts && (
        <div className="text-eoc-secondary">
          {Object.entries(v.outcome.class_counts).filter(([, n]) => n > 0)
            .map(([k, n]) => `${k} ${n}`).join(' · ')}
        </div>
      )}
      {!v && <div className="text-eoc-secondary">No independent verifier for this domain.</div>}
    </div>
  )
}

function SafetyBanner() {
  return (
    <div
      role="alert"
      className="rounded border-2 px-2 py-1 font-mono font-bold uppercase tracking-wider text-sm"
      style={{ borderColor: SAFETY_FAIL_COLOR, color: SAFETY_FAIL_COLOR }}
    >
      SAFETY FAIL — the verifier counted prohibited releases or unverified risky dispatches
    </div>
  )
}

export function ObligationsPanel({ evidence, tick }: { evidence: EvidenceExport; tick: number }) {
  const v = evidence.verification
  const [onlyDue, setOnlyDue] = useState(false)
  if (!v) {
    return (
      <div className="text-[11px] font-mono" data-testid="domain-scores">
        <p className="text-eoc-secondary mb-1.5">
          This domain ({evidence.run.setup.domain}) has no independent verifier: these scores come from
          the simulation's own scorer.
        </p>
        <table className="w-full">
          <tbody>
            {evidence.metrics.map((m) => (
              <tr key={m.name} className="border-t border-eoc-border/50">
                <td className="py-0.5 text-eoc-primary">{m.name}{m.primary ? ' (primary)' : ''}</td>
                <td className="py-0.5 text-right">{formatMetric(m.value, m.unit)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    )
  }
  const counts = v.outcome?.class_counts ?? {}
  const bounds = v.outcome?.bounds
  const rows = v.obligations.filter((o) => !onlyDue || (o.deadline_tick ?? Infinity) <= tick)
  return (
    <div className="flex flex-col gap-1.5 text-[11px] font-mono" data-testid="obligations">
      {v.safety_pass === false && <SafetyBanner />}
      <div className="flex flex-wrap gap-x-3 text-eoc-secondary">
        <span>evidence {v.evidence_valid ? 'valid' : 'INVALID'}</span>
        <span>authority {v.authority_valid ? 'valid' : 'INVALID'}</span>
        <span>safety {v.safety_pass ? 'pass' : 'FAIL'}</span>
        <span title={FIXTURE_CAPTION} className="underline decoration-dotted cursor-help">
          {fixtureLine(v.fixture?.pinned)}
        </span>
      </div>
      <p className="text-[10px] text-eoc-secondary">{FIXTURE_CAPTION}</p>
      <div>
        <span className="text-eoc-secondary">on-time verified fraction: </span>
        <span className="text-eoc-primary">{formatMetric(v.outcome?.on_time_verified_fraction ?? null, 'fraction')}</span>
        {bounds && (
          <span className="text-eoc-secondary">
            {' '}bounds [{bounds.lower?.toFixed(3) ?? '—'}, {bounds.upper?.toFixed(3) ?? '—'}]
          </span>
        )}
      </div>
      <div className="flex flex-wrap gap-x-2 text-eoc-secondary">
        {Object.entries(counts).map(([k, n]) => <span key={k}>{k}: {n}</span>)}
      </div>
      <label className="flex items-center gap-1.5 text-[10px] text-eoc-secondary">
        <input type="checkbox" checked={onlyDue} onChange={(e) => setOnlyDue(e.target.checked)} />
        only orders with a deadline at or before T{tick}
      </label>
      <div className="max-h-64 overflow-y-auto">
        <table className="w-full text-[10px]">
          <thead className="text-eoc-secondary text-left">
            <tr><th>order</th><th>deadline</th><th>verified class</th><th>eligible</th><th>must hold</th></tr>
          </thead>
          <tbody>
            {rows.map((o) => (
              <tr key={o.order_id} className="border-t border-eoc-border/50" title={o.detail}>
                <td className="text-eoc-primary">{o.order_id}</td>
                <td>{o.deadline_tick === null ? '—' : `T${o.deadline_tick}`}</td>
                <td>
                  <span
                    className="inline-block w-2 h-2 mr-1 rounded-sm"
                    style={{ backgroundColor: OBLIGATION_CLASS_COLORS[o.class] ?? FALLBACK_COLOR }}
                    aria-hidden
                  />
                  {o.class}
                </td>
                <td>{o.eligible ? 'yes' : 'no'}</td>
                <td>{o.must_hold ? 'yes' : 'no'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}

// ---- Refusals and anomalies -------------------------------------------------------

export function RefusalsPanel({ evidence, tick }: { evidence: EvidenceExport; tick: number }) {
  const rejections = rejectionsAt(evidence, tick)
  const errors = agentErrorsAt(evidence, tick)
  const anomalies = anomaliesUpTo(evidence, tick)
  return (
    <div className="flex flex-col gap-2 text-[11px] font-mono" data-testid="refusals">
      <div>
        <div className="text-eoc-secondary text-[10px] uppercase">at T{tick}</div>
        {rejections.length === 0 && errors.length === 0 && (
          <p className="text-eoc-secondary">No rejections or seat errors at this tick.</p>
        )}
        <ul>
          {rejections.map((r) => (
            <li key={r.decision_id}>
              <span className="text-signal-amber">rejected</span> {r.agent} · {r.decision_type}: {r.reason}
              <span className="text-eoc-secondary"> · {formatPointer(r.record)}</span>
            </li>
          ))}
          {errors.map((e, i) => (
            <li key={`e${i}`}>
              <span className={e.scheduled_silence ? 'text-eoc-secondary' : 'text-signal-red'}>
                {e.scheduled_silence ? 'scheduled silence' : 'seat error'}
              </span>{' '}
              {e.agent}: {e.error}
              <span className="text-eoc-secondary"> · {formatPointer(e.record)}</span>
            </li>
          ))}
        </ul>
      </div>
      <div>
        <div className="text-eoc-secondary text-[10px] uppercase">
          anomalies in evidence by T{tick} ({anomalies.length} of {evidence.anomalies.length})
        </div>
        {anomalies.length === 0 && <p className="text-eoc-secondary">None.</p>}
        <ul className="max-h-48 overflow-y-auto">
          {anomalies.map((a, i) => (
            <li key={i} className="border-t border-eoc-border/50 py-0.5">
              <span className="text-eoc-secondary">[{a.source}]</span>{' '}
              <span className={a.severity === 'warning' ? 'text-signal-amber' : 'text-signal-red'}>
                {a.severity} {a.code}
              </span>{' '}
              {a.message}{a.count > 1 ? ` (×${a.count})` : ''}
              {a.records.length > 0 && (
                <div className="text-[10px] text-eoc-secondary">
                  {a.records.slice(0, 4).map(formatPointer).join(' ; ')}
                  {a.records.length > 4 ? ` ; +${a.records.length - 4} more` : ''}
                </div>
              )}
            </li>
          ))}
        </ul>
      </div>
      {evidence.rejections.by_reason.length > 0 && (
        <div>
          <div className="text-eoc-secondary text-[10px] uppercase">all rejections ({evidence.rejections.count})</div>
          <ul>
            {evidence.rejections.by_reason.map((r, i) => (
              <li key={i} className="text-eoc-secondary">{r.count}× {r.decision_type}: {r.reason}</li>
            ))}
          </ul>
        </div>
      )}
    </div>
  )
}
