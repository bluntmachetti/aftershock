import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { BoardFrame, BoardLink, BoardNode, BoardTone, IncidentBoard as Board } from '../../types'
import { api } from '../../lib/api'
import { BOARD_CHANGED_COLOR, BOARD_TONE_COLORS } from '../../lib/palette'

type AvailableBoard = Extract<Board, { available: true }>

interface Props {
  runId: string
  tick: number
  /** Compare mode: smaller cards without detail lines. */
  compact?: boolean
}

/** The recorded tick to show for scrub position `tick`: the latest recorded tick at
 *  or before it (the first recorded tick when the scrubber is before them all). */
export function frameTick(board: AvailableBoard, tick: number): number | null {
  const ticks = Object.keys(board.frames).map(Number).sort((x, y) => x - y)
  if (ticks.length === 0) return null
  let pick = ticks[0]
  for (const t of ticks) if (t <= tick) pick = t
  return pick
}

function previousTick(board: AvailableBoard, tick: number): number | null {
  const earlier = Object.keys(board.frames).map(Number).filter((t) => t < tick)
  return earlier.length ? Math.max(...earlier) : null
}

function signature(node: BoardNode): string {
  return JSON.stringify([node.state, node.badges.map((b) => [b.text, b.tone])])
}

/** Ids of nodes whose state or badges differ from the previous recorded tick.
 *  A node that did not exist before counts as changed. */
export function changedNodes(current: BoardFrame, previous: BoardFrame | null): Set<string> {
  if (!previous) return new Set()
  const before = new Map(previous.nodes.map((n) => [n.id, signature(n)]))
  return new Set(current.nodes.filter((n) => before.get(n.id) !== signature(n)).map((n) => n.id))
}

const tone = (t: BoardTone) => BOARD_TONE_COLORS[t] ?? BOARD_TONE_COLORS.neutral

function Meter({ value, max, label }: { value: number; max: number; label: string }) {
  const pct = max > 0 ? Math.max(0, Math.min(100, (value / max) * 100)) : 0
  return (
    <div className="mt-1" data-testid="board-meter">
      <div className="flex flex-wrap justify-between gap-x-1 text-[9px] text-eoc-secondary">
        <span>{label}</span>
        <span>{value}/{max}</span>
      </div>
      <div
        className="h-1 rounded bg-eoc-ground overflow-hidden"
        role="meter"
        aria-label={label}
        aria-valuenow={value}
        aria-valuemin={0}
        aria-valuemax={max}
      >
        <div className="h-full" style={{ width: `${pct}%`, background: BOARD_TONE_COLORS.info }} />
      </div>
    </div>
  )
}

function NodeCard({ node, changed, outgoing, labelOf, compact, cardRef }: {
  node: BoardNode
  changed: boolean
  outgoing: BoardLink[]
  labelOf: (id: string) => string
  compact: boolean
  cardRef: (el: HTMLDivElement | null) => void
}) {
  return (
    <div
      ref={cardRef}
      data-testid={`board-node-${node.id}`}
      data-changed={changed ? 'true' : 'false'}
      data-kind={node.kind}
      className="min-w-0 rounded border bg-eoc-raised px-1.5 py-1 transition-shadow duration-300"
      style={{
        borderColor: tone(node.tone),
        boxShadow: changed ? `0 0 0 2px ${BOARD_CHANGED_COLOR}` : undefined,
      }}
    >
      <div className="flex items-baseline justify-between gap-1">
        <span className={`text-eoc-primary ${compact ? 'break-all' : 'truncate'}`} title={node.label}>{node.label}</span>
        {changed && !compact && <span className="text-[9px]" style={{ color: BOARD_CHANGED_COLOR }}>changed</span>}
      </div>
      <div className="text-[10px]" style={{ color: tone(node.tone) }}>{node.state}</div>
      {node.badges.length > 0 && (
        <div className="mt-0.5 flex flex-wrap gap-0.5">
          {node.badges.map((b, i) => (
            <span
              key={i}
              className="max-w-full break-all rounded border px-1 text-[9px]"
              style={{ borderColor: tone(b.tone), color: tone(b.tone) }}
            >
              {b.text}
            </span>
          ))}
        </div>
      )}
      {node.meter && <Meter {...node.meter} />}
      {!compact && node.lines.length > 0 && (
        <ul className="mt-0.5 text-[9px] text-eoc-secondary">
          {node.lines.map((line, i) => <li key={i}>{line}</li>)}
        </ul>
      )}
      {!compact && outgoing.length > 0 && (
        <ul className="mt-0.5 text-[9px]" aria-label={`${node.label} links`}>
          {outgoing.map((l, i) => (
            <li key={i} style={{ color: tone(l.tone) }}>→ {l.label} {labelOf(l.to)}</li>
          ))}
        </ul>
      )}
    </div>
  )
}

interface Path { d: string; tone: BoardTone; key: string }

/** SVG connectors between measured cards. Rendered as an overlay; the textual
 *  "→ link" lines on each card carry the same information when space is tight. */
function useConnectors(
  container: React.RefObject<HTMLDivElement>,
  cards: React.MutableRefObject<Map<string, HTMLDivElement>>,
  links: BoardLink[],
): Path[] {
  const [paths, setPaths] = useState<Path[]>([])
  useLayoutEffect(() => {
    const root = container.current
    if (!root) return
    const measure = () => {
      const base = root.getBoundingClientRect()
      const out: Path[] = []
      links.forEach((l, i) => {
        const a = cards.current.get(l.from)?.getBoundingClientRect()
        const b = cards.current.get(l.to)?.getBoundingClientRect()
        if (!a || !b || a.width === 0 || b.width === 0) return
        const forward = a.left <= b.left
        const x1 = (forward ? a.right : a.left) - base.left
        const x2 = (forward ? b.left : b.right) - base.left
        const y1 = a.top + a.height / 2 - base.top
        const y2 = b.top + b.height / 2 - base.top
        const bend = Math.max(24, Math.abs(x2 - x1) / 2) * (forward ? 1 : -1)
        out.push({ d: `M${x1},${y1} C${x1 + bend},${y1} ${x2 - bend},${y2} ${x2},${y2}`,
                   tone: l.tone, key: `${l.from}>${l.to}#${i}` })
      })
      setPaths(out)
    }
    measure()
    if (typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(measure)
    observer.observe(root)
    return () => observer.disconnect()
  }, [container, cards, links])
  return paths
}

function BoardFrameView({ board, frame, changed, compact }: {
  board: AvailableBoard
  frame: BoardFrame
  changed: Set<string>
  compact: boolean
}) {
  const container = useRef<HTMLDivElement>(null)
  const cards = useRef(new Map<string, HTMLDivElement>())
  const paths = useConnectors(container, cards, frame.links)
  const labels = useMemo(() => new Map(frame.nodes.map((n) => [n.id, n.label])), [frame])
  const labelOf = (id: string) => labels.get(id) ?? id

  return (
    <div ref={container} className="relative">
      <svg className="pointer-events-none absolute inset-0 h-full w-full overflow-visible" aria-hidden="true">
        {paths.map((p) => (
          <path key={p.key} d={p.d} fill="none" stroke={tone(p.tone)} strokeOpacity={0.55} strokeWidth={1.25} />
        ))}
      </svg>
      <div
        className={`relative grid gap-y-1 ${compact ? 'gap-x-3' : 'gap-x-6'}`}
        style={{ gridTemplateColumns: `repeat(${board.columns.length}, minmax(0, 1fr))` }}
      >
        {board.columns.map((col) => (
          <div key={col.id} className="flex min-w-0 flex-col gap-1.5" data-testid={`board-column-${col.id}`}>
            <div className="text-[9px] uppercase tracking-widest text-eoc-secondary">{col.title}</div>
            {frame.nodes.filter((n) => n.column === col.id).map((n) => (
              <NodeCard
                key={n.id}
                node={n}
                changed={changed.has(n.id)}
                outgoing={frame.links.filter((l) => l.from === n.id)}
                labelOf={labelOf}
                compact={compact}
                cardRef={(el) => {
                  if (el) cards.current.set(n.id, el)
                  else cards.current.delete(n.id)
                }}
              />
            ))}
          </div>
        ))}
      </div>
    </div>
  )
}

/** The incident board for one run at the scrubbed tick: simulator truth, drawn from
 *  the domain-supplied board document. Renders nothing when the run's domain
 *  supplies no board. What a seat actually saw stays in the seat view panel. */
export function IncidentBoard({ runId, tick, compact = false }: Props) {
  const [board, setBoard] = useState<Board | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    setBoard(null)
    setError(null)
    Promise.resolve()
      .then(() => api.board(runId))
      .then((b) => { if (!cancelled) setBoard(b) })
      .catch((e: Error) => { if (!cancelled) setError(e.message) })
    return () => { cancelled = true }
  }, [runId])

  if (error) {
    return <p className="text-[11px] font-mono text-signal-red">Incident board unavailable: {error}</p>
  }
  if (!board || !board.available) return null
  const shown = frameTick(board, tick)
  if (shown === null) return null
  const frame = board.frames[String(shown)]
  const prior = previousTick(board, shown)
  const changed = changedNodes(frame, prior === null ? null : board.frames[String(prior)])

  return (
    <section
      className="rounded border border-eoc-border bg-eoc-surface p-2 text-[10px] font-mono"
      data-testid="incident-board"
      aria-label="Incident board, simulator truth"
    >
      <header className="mb-1.5">
        <div className="flex items-baseline gap-2">
          <span className="rounded border border-signal-amber px-1 text-[10px] uppercase tracking-widest text-signal-amber" data-testid="board-scope">
            {board.scope}
          </span>
          <span className="text-eoc-primary">Incident board · T{shown}</span>
          {prior !== null && <span className="text-eoc-secondary">changes since T{prior} outlined</span>}
        </div>
        <p className="text-eoc-secondary" data-testid="board-note">
          {board.note}{!compact && ' What a seat actually saw is in the role-visible evidence panel.'}
        </p>
      </header>
      <BoardFrameView board={board} frame={frame} changed={changed} compact={compact} />
    </section>
  )
}
