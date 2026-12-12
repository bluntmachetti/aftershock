import type { RecoveryMarker, RecoveryMarkerKind } from '../../lib/recovery'
import { RECOVERY_MARKER_COLORS } from '../../lib/palette'

const SPEEDS = [0.5, 1, 2, 4, 8]

const MARKER_LABELS: Record<RecoveryMarkerKind, string> = {
  ownership: 'ownership change',
  silence: 'scheduled silence',
  rejection: 'rejection',
  safety: 'safety finding',
}

interface Props {
  tick: number
  maxTick: number
  playing: boolean
  speed: number
  markers: RecoveryMarker[]
  onTick: (tick: number) => void
  onTogglePlay: () => void
  onSpeed: (speed: number) => void
}

/** Tick scrubber for the Recovery view. The range input is keyboard-operable
 *  (arrows / Home / End); markers are focusable buttons with text labels, and
 *  "previous / next marker" buttons step between them without a pointer. */
export function RecoveryScrubber({
  tick, maxTick, playing, speed, markers, onTick, onTogglePlay, onSpeed,
}: Props) {
  const span = Math.max(1, maxTick)
  const prev = [...markers].reverse().find((m) => m.tick < tick)
  const next = markers.find((m) => m.tick > tick)
  const counts = markers.reduce<Record<string, number>>((acc, m) => {
    acc[m.kind] = (acc[m.kind] ?? 0) + 1
    return acc
  }, {})

  return (
    <div className="px-3 py-2 bg-eoc-surface border-b border-eoc-border" data-testid="recovery-scrubber">
      <div className="flex items-center gap-2">
        <button
          type="button"
          onClick={onTogglePlay}
          className="px-2 py-0.5 rounded bg-eoc-raised text-signal-amber text-xs font-mono"
          aria-label={playing ? 'Pause playback' : 'Play'}
        >
          {playing ? 'pause' : 'play'}
        </button>
        <button
          type="button"
          onClick={() => onSpeed(SPEEDS[(SPEEDS.indexOf(speed) + 1) % SPEEDS.length])}
          className="text-xs font-mono text-eoc-secondary w-8"
          aria-label="Cycle playback speed"
        >
          {speed}×
        </button>
        <button
          type="button"
          disabled={!prev}
          onClick={() => prev && onTick(prev.tick)}
          className="text-xs font-mono text-eoc-secondary disabled:opacity-40"
          aria-label="Previous marker"
        >
          ◀ marker
        </button>
        <div className="relative flex-1 flex items-center">
          <input
            type="range"
            min={0}
            max={maxTick}
            value={tick}
            onChange={(e) => onTick(parseInt(e.target.value, 10))}
            className="w-full h-1 accent-signal-amber cursor-pointer"
            aria-label="Recovery tick"
            aria-valuetext={`tick ${tick} of ${maxTick}`}
          />
          <div className="pointer-events-none absolute inset-x-0 top-0 bottom-0">
            {markers.map((m, i) => (
              <button
                key={`${m.tick}-${m.kind}-${i}`}
                type="button"
                onClick={() => onTick(m.tick)}
                title={`T${m.tick} · ${MARKER_LABELS[m.kind]} · ${m.label}`}
                aria-label={`Jump to tick ${m.tick}: ${MARKER_LABELS[m.kind]}, ${m.label}`}
                className="pointer-events-auto absolute top-1/2 w-1 h-3 -translate-x-1/2 -translate-y-1/2 rounded-sm opacity-80 hover:opacity-100"
                style={{ left: `${(m.tick / span) * 100}%`, backgroundColor: RECOVERY_MARKER_COLORS[m.kind] }}
              />
            ))}
          </div>
        </div>
        <button
          type="button"
          disabled={!next}
          onClick={() => next && onTick(next.tick)}
          className="text-xs font-mono text-eoc-secondary disabled:opacity-40"
          aria-label="Next marker"
        >
          marker ▶
        </button>
        <span className="text-xs font-mono tabular-nums text-eoc-secondary" aria-live="polite">
          T{tick} / {maxTick}
        </span>
      </div>
      <div className="mt-1 flex flex-wrap gap-3 text-[10px] font-mono text-eoc-secondary">
        {(Object.keys(MARKER_LABELS) as RecoveryMarkerKind[]).map((kind) => (
          <span key={kind} className="flex items-center gap-1">
            <span
              className="inline-block w-2 h-2 rounded-sm"
              style={{ backgroundColor: RECOVERY_MARKER_COLORS[kind] }}
              aria-hidden
            />
            {MARKER_LABELS[kind]} ({counts[kind] ?? 0})
          </span>
        ))}
      </div>
    </div>
  )
}
