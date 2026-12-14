/**
 * Recovery view — pure derivations over the evidence export.
 *
 * Everything here is a function of `EvidenceExport` (and a tick), so the React
 * components stay thin and this file carries the unit tests. Nothing here invents
 * data the export does not contain: a lane is built from recorded ownership
 * events, a marker from a recorded event/rejection/finding, and a metric keeps the
 * unit its domain declared. Metrics of different domains are never combined.
 */
import type {
  ControllerDescription,
  EvidenceAnomaly,
  EvidenceExport,
  EvidenceMetric,
  EvidenceOwnershipChange,
  EvidenceWorkEvent,
  RecordPointer,
  RunSummary,
} from '../types'

// ---- Owner lanes -------------------------------------------------------------

export interface OwnerSegment {
  owner: string | null
  /** First tick this owner holds the item (the change tick). */
  fromTick: number
  /** Last tick (inclusive) before the next change, or the run's last tick. */
  toTick: number
  change: EvidenceOwnershipChange
  /** The tick the new owner's authority starts: the change tick + 1. */
  authorityTick: number
  /** True for the stretch before the first recorded change, whose owner is known
   *  only from that change's `previous_owner` (no assignment event was recorded). */
  beforeFirstChange?: boolean
}

export interface OwnerLane {
  itemId: string
  segments: OwnerSegment[]
  work: EvidenceWorkEvent[]
}

/** One lane per work item: the owner over time and its work events, by actor.
 *  Items that appear only in work events (no ownership change recorded) get a
 *  lane with no segments. Lanes are sorted by item id; events by tick. */
export function ownerLanes(evidence: EvidenceExport): OwnerLane[] {
  const lastTick = Math.max(0, evidence.run.ticks_recorded - 1)
  const changes = new Map<string, EvidenceOwnershipChange[]>()
  for (const change of evidence.ownership) {
    if (!change.item_id) continue
    const list = changes.get(change.item_id) ?? []
    list.push(change)
    changes.set(change.item_id, list)
  }
  const work = new Map<string, EvidenceWorkEvent[]>()
  for (const event of evidence.work) {
    if (!event.item_id) continue
    const list = work.get(event.item_id) ?? []
    list.push(event)
    work.set(event.item_id, list)
  }
  const ids = [...new Set([...changes.keys(), ...work.keys()])].sort()
  return ids.map((itemId) => {
    const ordered = [...(changes.get(itemId) ?? [])].sort(
      (a, b) => a.tick - b.tick || (a.version ?? 0) - (b.version ?? 0),
    )
    const segments: OwnerSegment[] = ordered.map((change, i) => {
      const next = ordered[i + 1]
      return {
        owner: change.owner,
        fromTick: change.tick,
        toTick: next ? Math.max(change.tick, next.tick - 1) : Math.max(change.tick, lastTick),
        change,
        authorityTick: change.tick + 1,
      }
    })
    const events = [...(work.get(itemId) ?? [])].sort((a, b) => a.tick - b.tick)
    // Some domains record only changes, not the initial assignment. The first
    // change still names who held the item before it; show that stretch, from the
    // item's first work event (or tick 0), marked as known only from that record.
    const first = ordered[0]
    if (first && first.previous_owner && first.mechanism !== 'default') {
      const start = Math.min(first.tick, events[0]?.tick ?? 0)
      if (start < first.tick) {
        segments.unshift({
          owner: first.previous_owner,
          fromTick: start,
          toTick: first.tick - 1,
          change: first,
          authorityTick: start,
          beforeFirstChange: true,
        })
      }
    }
    return { itemId, segments, work: events }
  })
}

/** The owner of a lane at `tick` (the last change at or before it), or null. */
export function ownerAt(lane: OwnerLane, tick: number): string | null {
  let owner: string | null = null
  for (const seg of lane.segments) {
    if (seg.fromTick <= tick) owner = seg.owner
  }
  return owner
}

/** Lanes that show a recovery story: any change other than the initial default. */
export function hasTakeover(lane: OwnerLane): boolean {
  return lane.segments.some((s) => !s.beforeFirstChange && s.change.mechanism !== 'default')
}

// ---- Scrubber markers --------------------------------------------------------

export type RecoveryMarkerKind = 'ownership' | 'silence' | 'rejection' | 'safety'

export interface RecoveryMarker {
  tick: number
  kind: RecoveryMarkerKind
  label: string
}

function pointerTick(p: RecordPointer): number | null {
  if (typeof p.tick === 'number') return p.tick
  // A ticks.ndjson line is the tick's 1-based position (line = tick + 1).
  if (p.file === 'ticks.ndjson' && typeof p.line === 'number') return p.line - 1
  return null
}

/** Notable moments for the scrubber: ownership changes (not the initial default),
 *  the first tick of each scheduled silence, rejections, and safety findings
 *  from the verifier. One marker per (tick, kind, label). Sorted by tick. */
export function recoveryMarkers(evidence: EvidenceExport): RecoveryMarker[] {
  const out: RecoveryMarker[] = []
  const seen = new Set<string>()
  const push = (tick: number, kind: RecoveryMarkerKind, label: string) => {
    const key = `${tick}|${kind}|${label}`
    if (seen.has(key)) return
    seen.add(key)
    out.push({ tick, kind, label })
  }
  for (const c of evidence.ownership) {
    if (c.mechanism === 'default') continue
    push(c.tick, 'ownership', `${c.item_id}: ${c.previous_owner ?? '—'} → ${c.owner ?? '—'} (${c.mechanism})`)
  }
  const silent = new Map<string, number>()
  for (const e of [...evidence.agent_errors].sort((a, b) => a.tick - b.tick)) {
    if (!e.scheduled_silence) continue
    const prev = silent.get(e.agent)
    if (prev === undefined || e.tick > prev + 1) push(e.tick, 'silence', `${e.agent} silent`)
    silent.set(e.agent, e.tick)
  }
  for (const r of evidence.rejections.items) {
    push(r.tick, 'rejection', `${r.agent}: ${r.decision_type} refused`)
  }
  for (const f of evidence.verification?.findings ?? []) {
    // The verifier grades safety findings with severity "safety".
    if (f.severity !== 'safety') continue
    for (const p of f.evidence ?? []) {
      const tick = pointerTick(p)
      if (tick !== null) push(tick, 'safety', `${f.code}`)
    }
  }
  return out.sort((a, b) => a.tick - b.tick)
}

// ---- Per-tick filtering ------------------------------------------------------

export function rejectionsAt(evidence: EvidenceExport, tick: number) {
  return evidence.rejections.items.filter((r) => r.tick === tick)
}

export function agentErrorsAt(evidence: EvidenceExport, tick: number) {
  return evidence.agent_errors.filter((e) => e.tick === tick)
}

/** Anomalies already in evidence by `tick`: any whose records include a tick at or
 *  before it, plus run-level anomalies whose records carry no tick at all. */
export function anomaliesUpTo(evidence: EvidenceExport, tick: number): EvidenceAnomaly[] {
  return evidence.anomalies.filter((a) => {
    const ticks = a.records.map(pointerTick).filter((t): t is number => t !== null)
    return ticks.length === 0 || ticks.some((t) => t <= tick)
  })
}

/** "ticks.ndjson:5 · ev-00020" — a record pointer as a short readable string. */
export function formatPointer(p: RecordPointer): string {
  const id = p.event_id ?? p.id
  return `${p.file}:${p.line}${id ? ` · ${id}` : ''}`
}

// ---- Metrics -----------------------------------------------------------------

export function primaryMetric(evidence: EvidenceExport): EvidenceMetric | null {
  return evidence.metrics.find((m) => m.primary) ?? null
}

/** A metric value with its unit. Fractions also show a percentage. */
export function formatMetric(value: number | null | undefined, unit: string | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return `— ${unit ?? ''}`.trim()
  if (unit === 'fraction') return `${value.toFixed(3)} fraction (${(value * 100).toFixed(1)}%)`
  const shown = Number.isInteger(value) ? String(value) : value.toFixed(2)
  return unit ? `${shown} ${unit}` : shown
}

// ---- Controllers -------------------------------------------------------------

/** How a seat was controlled, as a plain label: scripted / llm (model) / replay. */
export function controllerLabel(desc: ControllerDescription | undefined): string {
  if (!desc) return 'not recorded'
  if (typeof desc.class === 'string' && desc.class.endsWith('.ReplayAgent')) return 'replay'
  const kind = (desc.controller_kind as string | undefined) ?? desc.kind ?? 'not recorded'
  if (kind === 'llm') {
    const models = desc.model ? [desc.model] : desc.models_seen_in_usage ?? []
    return models.length > 0 ? `llm (${models.join(', ')})` : 'llm (model not recorded)'
  }
  return kind
}

export function hasModelBackedSeat(evidence: EvidenceExport): boolean {
  return Object.values(evidence.controllers).some((d) => controllerLabel(d).startsWith('llm'))
}

/** Whether the seat is wrapped by a scheduled intervention (e.g. a silence). */
export function isGated(desc: ControllerDescription | undefined): boolean {
  return !!desc && desc.kind === 'gated'
}

// ---- Comparison --------------------------------------------------------------

export interface Comparability {
  sameDomain: boolean
  /** Same domain, scenario and seed: a paired difference is meaningful. */
  paired: boolean
  reason: string | null
}

/** Whether two runs may share a scale and whether a paired difference applies. */
export function comparability(
  a: Pick<RunSummary, 'domain' | 'scenario_id' | 'seed'>,
  b: Pick<RunSummary, 'domain' | 'scenario_id' | 'seed'>,
): Comparability {
  const sameDomain = !!a.domain && a.domain === b.domain
  if (!sameDomain) {
    return {
      sameDomain: false,
      paired: false,
      reason: `Different domains (${a.domain ?? 'unknown'} vs ${b.domain ?? 'unknown'}): their metrics are on different scales and are not comparable. Each panel keeps its own scale.`,
    }
  }
  const paired = a.scenario_id === b.scenario_id && a.seed === b.seed
  return {
    sameDomain: true,
    paired,
    reason: paired ? null : 'Same domain but a different scenario or seed: not a paired comparison, so no difference is shown.',
  }
}

/** Paired difference (b − a) of the primary metric, or null when not applicable. */
export function pairedDifference(
  a: EvidenceExport,
  b: EvidenceExport,
): { name: string; unit: string | null; delta: number } | null {
  const sa = a.run.setup
  const sb = b.run.setup
  if (sa.domain !== sb.domain || sa.scenario !== sb.scenario || sa.seed !== sb.seed) return null
  const ma = primaryMetric(a)
  const mb = primaryMetric(b)
  if (!ma || !mb || ma.name !== mb.name || ma.value === null || mb.value === null) return null
  return { name: ma.name, unit: ma.unit, delta: mb.value - ma.value }
}

/** Last recorded tick index of a run (ticks are 0-based). */
export function lastTick(evidence: EvidenceExport | null | undefined): number {
  return evidence ? Math.max(0, evidence.run.ticks_recorded - 1) : 0
}

/**
 * Town runs only. The Map and Compare tabs draw the town map, so a run from any
 * other domain has nothing to show there; it belongs to the Recovery tab. A row
 * with no recorded domain is a Town run written before domains existed.
 */
export function isTownRun(run: { domain?: string | null }): boolean {
  return (run.domain ?? 'town') === 'town'
}
