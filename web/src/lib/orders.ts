/**
 * Order recovery console: pure helpers over an `OrderReplay`.
 *
 * The server supplies the state after every step, so nothing here re-derives the
 * incident's rules; this module counts, words and labels what the replay says.
 */
import type {
  OrderEvent, OrderOutcome, OrderReplay, OrderRoute, OrderSeat, OrderSettings, OrderStep,
} from '../types'

export const SEATS: { id: OrderSeat; name: string; duty: string }[] = [
  { id: 'incident_command', name: 'Incident command', duty: 'Approves release routes' },
  { id: 'security', name: 'Security', duty: 'Checks finished work' },
  { id: 'identity', name: 'Identity', duty: 'Checks the second route' },
  { id: 'platform', name: 'Platform', duty: 'Repairs the main route' },
  { id: 'application', name: 'Application', duty: 'Rechecks suspect orders' },
  { id: 'operations', name: 'Operations', duty: 'Releases orders' },
  { id: 'communications', name: 'Communications', duty: 'Warns customers of delays' },
]
export const ROUTES: OrderRoute[] = ['primary', 'secondary', 'manual']
export const ROUTE_NAMES: Record<OrderRoute, string> = {
  primary: 'main route', secondary: 'second route', manual: 'manual route',
}
const RESTORE = 'W-restore-primary'
const JOBS: Record<string, string> = {
  [RESTORE]: 'Repairing the main route',
  'W-revalidate-suspect': 'Rechecking suspect orders',
  'W-verify-secondary': 'Checking the second route',
}

export const DEFAULT_SETTINGS: OrderSettings = {
  repair: 'short', backup: false, playbook: 'none', silent: null, from_step: null,
}

export function seatName(id: string | null | undefined): string {
  return SEATS.find((s) => s.id === id)?.name ?? 'The system'
}

export interface Tally { on_time: number; late: number; unsafe: number; waiting: number; overdue: number }

/** Counted orders by where they stand after `step` (-1 = not started). */
export function tally(replay: OrderReplay, step: number): Tally {
  const n: Tally = { on_time: 0, late: 0, unsafe: 0, waiting: 0, overdue: 0 }
  const out = releasedBy(replay, step)
  for (const o of replay.orders) {
    if (!o.counted) continue
    const r = out.get(o.order_id)
    if (r) n[r.result]++
    else if (o.arrival <= Math.max(step, 0)) {
      n.waiting++
      if (o.deadline < step) n.overdue++
    }
  }
  return n
}

export function releasedBy(replay: OrderReplay, step: number) {
  const out = new Map<string, OrderStep['released'][number] & { at: number }>()
  for (const s of replay.steps.slice(0, step + 1)) {
    for (const r of s.released) out.set(r.order_id, { ...r, at: s.step })
  }
  return out
}

export function heldBy(replay: OrderReplay, step: number): Set<string> {
  return new Set(
    replay.steps.slice(0, step + 1).flatMap((s) => s.events)
      .filter((e) => e.kind === 'order.quarantined').map((e) => e.order_id ?? ''),
  )
}

/** What each seat was last seen doing, up to and including `step`. */
export function lastActions(replay: OrderReplay, step: number): Partial<Record<string, string>> {
  const last: Partial<Record<string, string>> = {}
  for (const s of replay.steps.slice(0, step + 1)) {
    for (const e of s.events) {
      const job = JOBS[e.item_id ?? '']
      const repair = e.item_id === RESTORE
      if (e.kind === 'work.started' || e.kind === 'work.advanced') last[e.actor!] = job
      else if (e.kind === 'work.completed') last[e.actor!] = repair ? 'Finished the repair' : 'Finished its check'
      else if (e.kind === 'work.verified') last[e.actor!] = repair ? 'Checked the repair' : 'Checked finished work'
      else if (isTakeover(e)) last[e.owner!] = repair ? 'Claimed the repair' : 'Claimed an unfinished task'
      else if (e.kind === 'route.approved') last[e.actor!] = `Approved the ${ROUTE_NAMES[e.route!]}`
      else if (e.kind === 'route.revoked') {
        last[e.actor!] = `${s.routes[e.route!].enabled ? 'Closed' : 'Withdrew approval of'} the ${ROUTE_NAMES[e.route!]}`
      }
      else if (e.kind === 'finding.published') last[e.by!] = 'Reported a finding'
      else if (e.kind === 'finding.confirmed') last[e.by!] = 'Confirmed a finding'
      else if (e.kind === 'notice.sent') last[e.actor!] = 'Sent delay notices'
      else if (e.kind === 'buffer.reconciled') last[e.actor!] = 'Reconciled the order list'
    }
    if (s.released.length) last.operations = 'Releasing orders'
  }
  return last
}

function isTakeover(e: OrderEvent): boolean {
  return e.kind === 'ownership.changed' && e.mechanism !== 'default'
}

export type Mark = 'good' | 'bad' | 'plain'
export interface FeedLine { step: number; text: string; mark: Mark; reason?: string; speaker?: string }

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`

/** The event list up to `step`, newest step first. */
export function feed(replay: OrderReplay, step: number): FeedLine[] {
  const rows: FeedLine[] = []
  const counted = new Set(replay.orders.filter((o) => o.counted).map((o) => o.order_id))
  for (const s of replay.steps.slice(0, step + 1)) {
    const say = (text: string, mark: Mark = 'plain', e?: OrderEvent) =>
      rows.push({
        step: s.step, text, mark,
        ...(e?.reason ? { reason: e.reason, speaker: seatName(e.actor ?? e.owner) } : {}),
      })
    const prior = replay.steps[s.step - 1]
    if (s.step === 0) say('The main route goes down. The second route may be affected too.', 'bad')
    if (replay.settings.silent && replay.settings.from_step === s.step) {
      say(`${seatName(replay.settings.silent)} stops responding.`, 'bad')
    }
    for (const e of s.events) {
      const repair = e.item_id === RESTORE
      if (e.kind === 'route.approved') {
        const name = ROUTE_NAMES[e.route!]
        // The repair restores both routes, so a route approved in the step that restores
        // them was still unsafe when it was approved.
        const unsafe = e.route === 'secondary' && !(prior ? prior.routes.secondary.safe : s.routes.secondary.safe)
        const why = !unsafe ? ''
          : prior?.shared_dependency_confirmed ? ', although the check found it unsafe'
            : replay.settings.playbook === 'trust' ? ', trusting the old playbook'
              : ' before its safety was confirmed'
        if (e.route === 'primary' && !s.routes.primary.enabled) {
          say(`${seatName(e.actor)} approves the main route, which is still down.`, 'plain', e)
        } else say(`${seatName(e.actor)} opens the ${name}${why}.`, unsafe ? 'bad' : 'good', e)
      } else if (e.kind === 'route.revoked') {
        say(s.routes[e.route!].enabled
          ? `${seatName(e.actor)} closes the ${ROUTE_NAMES[e.route!]}.`
          : `${seatName(e.actor)} withdraws approval of the ${ROUTE_NAMES[e.route!]}, which is still down.`, 'plain', e)
      }
      else if (e.kind === 'work.started' && repair) say(`${seatName(e.actor)} starts repairing the main route.`)
      else if (isTakeover(e)) say(`${seatName(e.owner)} takes over ${repair ? 'the repair' : 'another unfinished task'}.`, 'good', e)
      else if (e.kind === 'work.completed' && repair) say(`${seatName(e.actor)} finishes the repair. Security must check it.`)
      else if (e.kind === 'work.verified' && repair) say(`${seatName(e.actor)} confirms the repair.`, 'good')
      else if (e.kind === 'work.failed') say(`${repair ? 'The repair' : 'A check'} fails. Nobody finished it in time.`, 'bad')
      else if (e.kind === 'finding.published' && e.topic === 'secondary_dependency') {
        say(`${seatName(e.by)} reports that the second route depends on the same failed service.`, 'bad')
      } else if (e.kind === 'order.quarantined') say('A tampered order is found and held back.', 'good')
      else if (e.kind === 'notice.sent') {
        say(`${seatName(e.actor)} sends delay notices for ${plural(e.order_ids?.length ?? 0, 'order', 'orders')}.`)
      }
    }
    for (const route of ROUTES) {
      const sent = s.released.filter((r) => r.route === route && counted.has(r.order_id))
      const bad = sent.filter((r) => r.result === 'unsafe').length
      if (bad) say(`${plural(bad, 'order goes', 'orders go')} out unsafely through the ${ROUTE_NAMES[route]}.`, 'bad')
      const fine = sent.length - bad
      if (fine) say(`${plural(fine, 'order goes', 'orders go')} out through the ${ROUTE_NAMES[route]}.`)
    }
  }
  return rows.reverse()
}

export type RouteTone = 'open' | 'shut' | 'bad'

export function routeStatus(replay: OrderReplay, step: number, route: OrderRoute): { text: string; tone: RouteTone } {
  const s = replay.steps[step]
  if (!s) return route === 'primary' ? { text: 'Down', tone: 'shut' } : { text: 'Closed, not approved', tone: 'shut' }
  const r = s.routes[route]
  if (route === 'primary' && !r.enabled) return { text: `Down, ${repairStatus(replay, step).short}`, tone: 'shut' }
  if (!r.approved) {
    if (route === 'primary') return { text: 'Repaired, waiting for approval', tone: 'shut' }
    return route === 'secondary' && s.shared_dependency_confirmed && !r.safe
      ? { text: 'Closed, uses the failed service', tone: 'shut' }
      : { text: 'Closed, not approved', tone: 'shut' }
  }
  if (!r.safe) return { text: 'Open but unsafe', tone: 'bad' }
  if (route === 'manual') return { text: 'Open, 1 order a step', tone: 'open' }
  return { text: route === 'secondary' ? 'Open and safe again' : 'Open, up to 4 orders a step', tone: 'open' }
}

export function isSilent(settings: OrderSettings, step: number, seat: string): boolean {
  return settings.silent === seat && settings.from_step != null && step >= settings.from_step
}

export function repairStatus(replay: OrderReplay, step: number): { text: string; short: string; stuck: boolean } {
  const s = replay.steps[step]
  if (!s) return { text: 'Not started', short: 'not being repaired', stuck: false }
  const { state, owner } = s.repair
  const name = seatName(owner)
  if (state === 'verified') return { text: 'Finished and checked', short: 'repaired', stuck: false }
  if (state === 'completed') return { text: 'Finished, waiting for Security to check it', short: 'repair needs checking', stuck: false }
  if (state === 'failed') return { text: 'Failed, nobody is working on it', short: 'repair failed', stuck: true }
  if (isSilent(replay.settings, step, owner)) {
    return { text: `Stopped, ${name} is silent`, short: `${name} went silent`, stuck: true }
  }
  if (state === 'open') return { text: `${name} has not started it`, short: 'repair not started', stuck: false }
  return { text: `${name} is working on it`, short: `${name} is repairing it`, stuck: false }
}

export function summary(o: OrderOutcome): { head: string; rest: string } {
  const rest = [
    o.unsafe ? `${o.unsafe} released unsafely` : '',
    o.late ? `${o.late} late` : '',
    o.never ? `${o.never} never released` : '',
  ].filter(Boolean).join(', ')
  return {
    head: o.on_time === o.counted
      ? `All ${o.counted} orders went out safely and on time`
      : `${o.on_time} of ${o.counted} orders went out safely and on time`,
    rest,
  }
}

export function describe(s: OrderSettings): string {
  return [
    s.silent ? `${seatName(s.silent)} silent from step ${s.from_step}` : 'Nobody silent',
    s.backup ? 'backups allowed' : 'no backup',
    s.playbook === 'none' ? '' : s.playbook === 'trust' ? 'old playbook trusted' : 'old playbook checked',
    s.repair === 'long' ? 'long repair' : '',
  ].filter(Boolean).join(', ')
}

/** The one model a recorded run used, or null for scripted agents. */
export function modelOf(models: OrderReplay['models']): string | null {
  const names = [...new Set(Object.values(models))]
  return names.length ? names.join(' and ') : null
}
