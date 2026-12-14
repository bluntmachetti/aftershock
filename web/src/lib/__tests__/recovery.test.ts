import { describe, it, expect } from 'vitest'
import fixture from '../../__fixtures__/recovery-evidence.json'
import type { EvidenceExport } from '../../types'
import {
  anomaliesUpTo,
  comparability,
  controllerLabel,
  formatMetric,
  formatPointer,
  hasModelBackedSeat,
  isTownRun,
  ownerAt,
  ownerLanes,
  pairedDifference,
  recoveryMarkers,
  rejectionsAt,
} from '../recovery'
import { buildReflectedUrl, parseDeepLink } from '../deeplink'
import type { RunSummary } from '../../types'

const evidence = fixture as unknown as EvidenceExport

function variant(overrides: Partial<EvidenceExport['run']['setup']>, value: number): EvidenceExport {
  return {
    ...evidence,
    run: { ...evidence.run, setup: { ...evidence.run.setup, ...overrides } },
    metrics: evidence.metrics.map((m) => (m.primary ? { ...m, value } : m)),
  }
}

describe('ownerLanes', () => {
  const lanes = ownerLanes(evidence)

  it('builds one lane per work item with segments from ownership events', () => {
    expect(lanes.map((l) => l.itemId)).toEqual(['W-alpha', 'W-beta'])
    const alpha = lanes[0]
    expect(alpha.segments.map((s) => [s.owner, s.fromTick, s.toTick])).toEqual([
      ['seat-a', 0, 2],
      ['seat-b', 3, 5],
    ])
  })

  it('records mechanism, initiator and that authority starts the tick after the change', () => {
    const takeover = lanes[0].segments[1]
    expect(takeover.change.mechanism).toBe('peer_claim')
    expect(takeover.change.initiator).toBe('seat-b')
    expect(takeover.authorityTick).toBe(4)
  })

  it('attaches work events by actor and answers the owner at a tick', () => {
    expect(lanes[0].work.map((w) => [w.tick, w.kind, w.actor])).toEqual([
      [0, 'work.started', 'seat-a'],
      [4, 'work.advanced', 'seat-b'],
      [5, 'work.completed', 'seat-b'],
    ])
    expect(ownerAt(lanes[0], 2)).toBe('seat-a')
    expect(ownerAt(lanes[0], 3)).toBe('seat-b')
    expect(ownerAt(lanes[1], 5)).toBe('seat-b')
  })
})

describe('ownerLanes without a recorded initial assignment', () => {
  it('shows the stretch before the first change from its previous_owner, marked as such', () => {
    const changesOnly: EvidenceExport = {
      ...evidence,
      ownership: evidence.ownership.filter((c) => c.mechanism !== 'default'),
    }
    const alpha = ownerLanes(changesOnly).find((l) => l.itemId === 'W-alpha')!
    expect(alpha.segments.map((s) => [s.owner, s.fromTick, s.toTick, !!s.beforeFirstChange])).toEqual([
      ['seat-a', 0, 2, true],
      ['seat-b', 3, 5, false],
    ])
    expect(ownerAt(alpha, 1)).toBe('seat-a')
  })
})

describe('recoveryMarkers', () => {
  it('marks takeovers, silence onsets, rejections and safety findings — not default assignments', () => {
    const markers = recoveryMarkers(evidence)
    expect(markers.map((m) => [m.tick, m.kind])).toEqual([
      [2, 'silence'],
      [3, 'ownership'],
      [3, 'rejection'],
      [4, 'safety'],
    ])
    expect(markers[1].label).toContain('peer_claim')
  })
})

describe('per-tick filtering', () => {
  it('returns rejections at the tick and anomalies already in evidence', () => {
    expect(rejectionsAt(evidence, 3)).toHaveLength(1)
    expect(rejectionsAt(evidence, 2)).toHaveLength(0)
    expect(anomaliesUpTo(evidence, 3)).toHaveLength(0)
    expect(anomaliesUpTo(evidence, 4)).toHaveLength(1)
  })

  it('formats a record pointer as file:line with its id', () => {
    expect(formatPointer({ file: 'ticks.ndjson', line: 4, event_id: 'ev-7' })).toBe('ticks.ndjson:4 · ev-7')
    expect(formatPointer({ file: 'trace.ndjson', line: 9 })).toBe('trace.ndjson:9')
  })
})

describe('metrics and controllers', () => {
  it('keeps the unit with every value and never prints NaN', () => {
    expect(formatMetric(0.5, 'fraction')).toBe('0.500 fraction (50.0%)')
    expect(formatMetric(130, 'simulated lives')).toBe('130 simulated lives')
    expect(formatMetric(null, 'simulated lives')).toBe('— simulated lives')
    expect(formatMetric(Number.NaN, 'fraction')).not.toContain('NaN')
  })

  it('labels seats scripted / llm (model) / replay', () => {
    expect(controllerLabel(evidence.controllers['seat-a'])).toBe('scripted')
    expect(controllerLabel({ kind: 'llm', model: 'qwen-x' })).toBe('llm (qwen-x)')
    expect(controllerLabel({ kind: 'llm', models_seen_in_usage: ['m1'] })).toBe('llm (m1)')
    expect(controllerLabel({ kind: 'scripted', class: 'aftershock.replay.ReplayAgent' })).toBe('replay')
    expect(controllerLabel(undefined)).toBe('not recorded')
    expect(hasModelBackedSeat(evidence)).toBe(false)
    expect(hasModelBackedSeat({ ...evidence, controllers: { x: { kind: 'llm', model: 'm' } } })).toBe(true)
  })
})

describe('comparison', () => {
  const ent = { domain: 'enterprise', scenario_id: 's', seed: 1 }

  it('refuses to put two domains on one scale', () => {
    const c = comparability(ent, { domain: 'town', scenario_id: 'synthetic', seed: 1 })
    expect(c.sameDomain).toBe(false)
    expect(c.paired).toBe(false)
    expect(c.reason).toMatch(/not comparable/)
  })

  it('pairs only same domain, scenario and seed', () => {
    expect(comparability(ent, { ...ent }).paired).toBe(true)
    expect(comparability(ent, { ...ent, seed: 2 }).paired).toBe(false)
  })

  it('computes the paired difference only for paired runs', () => {
    const better = variant({}, 0.75)
    expect(pairedDifference(evidence, better)).toEqual({
      name: 'on_time_verified_fraction', unit: 'fraction', delta: 0.25,
    })
    expect(pairedDifference(evidence, variant({ seed: 2 }, 0.75))).toBeNull()
    expect(pairedDifference(evidence, variant({ domain: 'town' }, 100))).toBeNull()
  })
})

describe('recovery deep link', () => {
  const runs = [{ run_id: 'A' }, { run_id: 'B' }] as RunSummary[]

  it('parses ?recovery=&vs=&t= against known runs', () => {
    expect(parseDeepLink('?recovery=A&vs=B&t=7', runs)).toEqual({
      kind: 'recovery', runId: 'A', compareRunId: 'B', tick: 7,
    })
    expect(parseDeepLink('?recovery=A&vs=nope', runs)).toEqual({
      kind: 'recovery', runId: 'A', compareRunId: null, tick: 0,
    })
    expect(parseDeepLink('?recovery=nope', runs)).toBeNull()
  })

  it('opens a run of another domain in Recovery, whichever link names it', () => {
    const mixed = [
      { run_id: 'T1', domain: 'town' }, { run_id: 'T2' },
      { run_id: 'E1', domain: 'enterprise' }, { run_id: 'E2', domain: 'enterprise' },
    ] as RunSummary[]
    // the Map and Compare views draw a town: Town runs keep their links
    expect(parseDeepLink('?run=T1&t=4', mixed)).toEqual({ kind: 'run', runId: 'T1', tick: 4 })
    expect(parseDeepLink('?run=T2', mixed)).toEqual({ kind: 'run', runId: 'T2', tick: 0 })
    expect(parseDeepLink('?compare=T1,T2&t=2', mixed)).toEqual({
      kind: 'compare', leftRunId: 'T1', rightRunId: 'T2', tick: 2,
    })
    // anything else has no town to draw
    expect(parseDeepLink('?run=E1&t=5', mixed)).toEqual({
      kind: 'recovery', runId: 'E1', compareRunId: null, tick: 5,
    })
    expect(parseDeepLink('?compare=E1,E2&t=3', mixed)).toEqual({
      kind: 'recovery', runId: 'E1', compareRunId: 'E2', tick: 3,
    })
    expect(parseDeepLink('?compare=T1,E2', mixed)).toEqual({
      kind: 'recovery', runId: 'T1', compareRunId: 'E2', tick: 0,
    })
  })

  it('reflects recovery state and preserves foreign params', () => {
    expect(buildReflectedUrl('/', '?x=1&run=Z', { kind: 'recovery', runId: 'A', compareRunId: 'B', tick: 3 }))
      .toBe('/?x=1&recovery=A&vs=B&t=3')
    expect(buildReflectedUrl('/', '?recovery=A&vs=B&t=3', { kind: 'run', runId: 'R', tick: 1 }))
      .toBe('/?run=R&t=1')
  })
})

describe('isTownRun', () => {
  it('keeps Town runs and runs recorded before domains existed', () => {
    expect(isTownRun({ domain: 'town' })).toBe(true)
    expect(isTownRun({ domain: null })).toBe(true)
    expect(isTownRun({})).toBe(true)
  })

  it('leaves other domains to the Recovery tab', () => {
    expect(isTownRun({ domain: 'enterprise' })).toBe(false)
  })
})
