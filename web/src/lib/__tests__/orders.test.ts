import { describe, it, expect } from 'vitest'
import fixture from '../../__fixtures__/order-replays.json'
import type { OrderReplay } from '../../types'
import { feed, lastActions, modelOf, repairStatus, routeStatus, summary, tally } from '../orders'
import { buildReflectedUrl, isOrdersLink } from '../deeplink'

// Real documents from the server: three scripted incidents and one recorded model run.
const runs = fixture as unknown as Record<'calm' | 'ownerLost' | 'trusted' | 'recorded', OrderReplay>

describe('order replay helpers', () => {
  it.each(Object.entries(runs))('%s: the final count equals the stated outcome', (_name, run) => {
    const n = tally(run, run.horizon - 1)
    expect([n.on_time, n.late, n.unsafe, n.waiting]).toEqual(
      [run.outcome.on_time, run.outcome.late, run.outcome.unsafe, run.outcome.never])
  })

  it('counts every arrived order exactly once at every step', () => {
    for (const run of Object.values(runs)) {
      for (let t = 0; t < run.horizon; t++) {
        const n = tally(run, t)
        const arrived = run.orders.filter((o) => o.counted && o.arrival <= t).length
        expect(n.on_time + n.late + n.unsafe + n.waiting).toBe(arrived)
      }
    }
  })

  it('says the owner went silent and the repair stopped', () => {
    expect(feed(runs.ownerLost, 3).some((l) => l.text === 'Platform stops responding.')).toBe(true)
    expect(feed(runs.ownerLost, 2).some((l) => /stops responding/.test(l.text))).toBe(false)
    expect(repairStatus(runs.ownerLost, 4)).toMatchObject({ text: 'Stopped, Platform is silent', stuck: true })
    expect(repairStatus(runs.ownerLost, 39).text).toBe('Failed, nobody is working on it')
    expect(repairStatus(runs.calm, 39).text).toBe('Finished and checked')
  })

  it('marks the second route unsafe when the old playbook is trusted', () => {
    const opened = feed(runs.trusted, 39).filter((l) => /opens the second route/.test(l.text))
    expect(opened[opened.length - 1]).toMatchObject({ mark: 'bad', text: 'Incident command opens the second route, trusting the old playbook.' })
    expect(opened[opened.length - 1].reason).toBeUndefined()
  })

  it("quotes a model's reason and says what was known when it acted", () => {
    const opened = feed(runs.recorded, 39).filter((l) => /opens the second route/.test(l.text)).reverse()
    expect(opened[0].text).toBe('Incident command opens the second route before its safety was confirmed.')
    expect(opened[0].reason).toMatch(/dependency check is in progress/)
    expect(opened[1].text).toMatch(/although the check found it unsafe/)
    expect(routeStatus(runs.recorded, 3, 'secondary')).toEqual({ text: 'Open but unsafe', tone: 'bad' })
    // Its approval of the main route was withdrawn at step 14, before the route ever opened.
    expect(feed(runs.recorded, 14).map((l) => l.text)).toContain(
      'Incident command withdraws approval of the main route, which is still down.')
    expect(lastActions(runs.recorded, 14).incident_command).toBe('Withdrew approval of the main route')
    expect(feed(runs.recorded, 39).some((l) => /approves the main route, which is still down/.test(l.text))).toBe(true)
  })

  it('reports actions by the agent that took them', () => {
    expect(lastActions(runs.recorded, 6).application).toBe('Claimed the repair')
    expect(modelOf(runs.recorded.models)).toBe('qwen3.5-plus')
    expect(modelOf(runs.calm.models)).toBeNull()
  })

  it('summarises an outcome', () => {
    expect(summary(runs.calm.outcome)).toEqual({ head: 'All 55 orders went out safely and on time', rest: '' })
    expect(summary(runs.ownerLost.outcome).rest).toBe('27 late, 16 never released')
  })
})

describe('order console link', () => {
  it('round-trips and gives way to another view', () => {
    expect(isOrdersLink('?view=orders')).toBe(true)
    expect(isOrdersLink('?run=a')).toBe(false)
    expect(buildReflectedUrl('/', '?run=a&t=3&x=1', { kind: 'orders' })).toBe('/?x=1&view=orders')
    expect(buildReflectedUrl('/', '?view=orders', { kind: 'run', runId: 'a', tick: 2 })).toBe('/?run=a&t=2')
  })
})
