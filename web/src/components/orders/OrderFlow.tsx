import type { OrderReplay, OrderResult, OrderRoute } from '../../types'
import { ORDER_COLORS as C } from '../../lib/palette'
import { ROUTES, heldBy, releasedBy, routeStatus, tally } from '../../lib/orders'

const CIRCLE = 'M-5 0a5 5 0 1 0 10 0a5 5 0 1 0 -10 0'
const DIAMOND = 'M0 -6.2L6.2 0L0 6.2L-6.2 0Z'
const CROSS = 'M-4.4 -4.4L4.4 4.4M4.4 -4.4L-4.4 4.4'
const SQUARE = 'M-4.6 -4.6H4.6V4.6H-4.6Z'
const ROUTE_Y: Record<OrderRoute, number> = { primary: 24, secondary: 128, manual: 232 }
const ROUTE_TITLE: Record<OrderRoute, string> = {
  primary: 'Main route', secondary: 'Second route', manual: 'Manual route',
}
const SLOTS: Record<OrderRoute, number> = { primary: 4, secondary: 4, manual: 1 }
const BINS: { result: OrderResult; y: number; title: string; ink: string }[] = [
  { result: 'on_time', y: 22, title: 'Released on time', ink: C.action },
  { result: 'late', y: 128, title: 'Released late', ink: C.lateInk },
  { result: 'unsafe', y: 234, title: 'Released unsafely', ink: C.bad },
]
const LOOK: Record<OrderResult, { d: string; fill: string; line: string }> = {
  on_time: { d: CIRCLE, fill: C.good, line: C.good },
  late: { d: DIAMOND, fill: C.late, line: C.lateLine },
  unsafe: { d: CROSS, fill: 'none', line: C.bad },
}
const TONE = {
  open: { line: C.good, fill: C.panel, width: 4, dash: undefined },
  shut: { line: C.line, fill: C.shut, width: 1.5, dash: '4 5' },
  bad: { line: C.bad, fill: C.panel, width: 4, dash: undefined },
}

interface Dot { id: string; x: number; y: number; shown: boolean; d: string; fill: string; line: string }

/** Where every order's mark sits at `step`. Every order keeps its mark, so marks move. */
export function placeOrders(replay: OrderReplay, step: number): Dot[] {
  const out = releasedBy(replay, step)
  const held = heldBy(replay, step)
  const done = step === replay.horizon - 1
  const waitingLook = { d: CIRCLE, fill: C.panel, line: C.muted }
  let queue = 0
  const passing: Record<OrderRoute, number> = { primary: 0, secondary: 0, manual: 0 }
  const binned: Record<OrderResult, number> = { on_time: 0, late: 0, unsafe: 0 }
  return replay.orders.filter((o) => o.counted || o.must_hold).map((o) => {
    const r = out.get(o.order_id)
    const base = { id: o.order_id, shown: true }
    if (r) {
      if (r.at === step && !done) {
        const k = passing[r.route]++
        return { ...base, ...LOOK[r.result], x: 292 + k * 22, y: ROUTE_Y[r.route] + 62 }
      }
      const k = binned[r.result]++
      const top = BINS.find((b) => b.result === r.result)!.y + 24
      return { ...base, ...LOOK[r.result], x: 572 + (k % 14) * 14.5, y: top + Math.floor(k / 14) * 14.5 }
    }
    if (o.arrival > Math.max(step, 0)) return { ...base, ...waitingLook, shown: false, x: -10, y: 60 }
    if (held.has(o.order_id)) return { ...base, d: SQUARE, fill: C.ink, line: C.ink, x: 24, y: 304 }
    const k = queue++
    const at = { x: 196 - (k % 10) * 19, y: 56 + Math.floor(k / 10) * 19 }
    return o.deadline < step
      ? { ...base, ...at, d: DIAMOND, fill: C.panel, line: C.late }
      : { ...base, ...at, ...waitingLook }
  })
}

const statusOf = (replay: OrderReplay | null, step: number, route: OrderRoute) => replay
  ? routeStatus(replay, step, route)
  : { text: route === 'primary' ? 'Down' : 'Closed, not approved', tone: 'shut' as const }

export function OrderFlow({ replay, step }: { replay: OrderReplay | null; step: number }) {
  const n = replay ? tally(replay, step) : null
  const done = !!replay && step === replay.horizon - 1
  const held = !!replay && heldBy(replay, step).size > 0
  return (
    <div className="overflow-x-auto" tabIndex={0} role="group" aria-label="Order flow">
      <p className="sr-only" data-testid="flow-text">
        {ROUTES.map((r) => `${ROUTE_TITLE[r]}: ${statusOf(replay, step, r).text}. `)}
        {`${done ? 'Never released' : 'Waiting'} ${n?.waiting ?? 0}${n?.overdue ? `, ${n.overdue} past deadline` : ''}, `}
        {`on time ${n?.on_time ?? 0}, late ${n?.late ?? 0}, unsafe ${n?.unsafe ?? 0}.`}
        {held && ' One tampered order held back.'}
      </p>
      <svg
        viewBox="0 0 784 332"
        aria-hidden="true"
        className="block w-full h-auto"
        style={{ minWidth: 640, fontFamily: 'inherit' }}
      >
        <text x={14} y={22} fontSize={15} fontWeight={600} fill={C.ink}>{done ? 'Never released' : 'Orders waiting'}</text>
        <text x={206} y={22} textAnchor="end" fontSize={20} fontWeight={600} fill={C.ink} data-testid="count-waiting">{n?.waiting ?? 0}</text>
        <path d="M14 29H206" stroke={C.hair} />
        {!!n?.overdue && <text x={14} y={262} fontSize={13} fontWeight={600} fill={C.lateInk}>{n.overdue} past deadline</text>}
        {held && <text x={38} y={308} fontSize={13} fill={C.ink}>Tampered order, held back</text>}
        <path d="M214 66V274" stroke={C.line} strokeWidth={1.5} />
        {ROUTES.map((route) => {
          const y = ROUTE_Y[route]
          const status = statusOf(replay, step, route)
          const t = TONE[status.tone]
          return (
            <g key={route} data-testid={`route-${route}`}>
              <path d={`M214 ${y + 42}H272M500 ${y + 42}H552`} stroke={t.line} strokeWidth={t.width} strokeDasharray={t.dash} fill="none" />
              <rect x={272} y={y} width={228} height={84} rx={5} fill={t.fill} stroke={t.line} strokeWidth={2} />
              <text x={284} y={y + 22} fontSize={15} fontWeight={600} fill={C.ink}>{ROUTE_TITLE[route]}</text>
              <text x={284} y={y + 41} fontSize={13.5} fill={C.ink}>{status.text}</text>
              {Array.from({ length: SLOTS[route] }, (_, i) => (
                <circle key={i} cx={292 + i * 22} cy={y + 62} r={7.5} fill="none" stroke={C.edge} />
              ))}
            </g>
          )
        })}
        {BINS.map((b) => (
          <g key={b.result}>
            <text x={564} y={b.y} fontSize={15} fontWeight={600} fill={C.ink}>{b.title}</text>
            <text x={770} y={b.y} textAnchor="end" fontSize={20} fontWeight={600} fill={b.ink} data-testid={`count-${b.result}`}>{n?.[b.result] ?? 0}</text>
            <path d={`M564 ${b.y + 7}H770`} stroke={C.hair} />
          </g>
        ))}
        {replay && placeOrders(replay, step).map((o) => (
          <g
            key={o.id}
            className="transition-all duration-500 motion-reduce:transition-none"
            style={{ transform: `translate(${o.x}px,${o.y}px)`, opacity: o.shown ? 1 : 0 }}
          >
            <path d={o.d} fill={o.fill} stroke={o.line} strokeWidth={1.8} />
          </g>
        ))}
      </svg>
    </div>
  )
}
