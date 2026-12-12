import { useEffect, useState } from 'react'
import type { ViewsResponse } from '../../types'
import { api } from '../../lib/api'

interface Props {
  runId: string
  seats: string[]
  tick: number
}

/** What one seat was shown at the current tick, exactly as the run recorded it.
 *  When the run recorded no observations the server says so, and this panel shows
 *  that reason: it never rebuilds a view from world state. */
export function SeatViewPanel({ runId, seats, tick }: Props) {
  const [seat, setSeat] = useState<string>(seats[0] ?? '')
  const [views, setViews] = useState<ViewsResponse | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!seats.includes(seat)) setSeat(seats[0] ?? '')
  }, [seats, seat])

  useEffect(() => {
    let cancelled = false
    setError(null)
    api.views(runId, tick)
      .then((v) => { if (!cancelled) setViews(v) })
      .catch((e: Error) => { if (!cancelled) setError(e.message) })
    return () => { cancelled = true }
  }, [runId, tick])

  const recorded = views?.ticks[String(tick)]?.[seat]

  return (
    <div className="flex flex-col gap-1.5 text-[11px] font-mono" data-testid="seat-view">
      <label className="flex items-center gap-2 text-eoc-secondary">
        seat
        <select
          value={seat}
          onChange={(e) => setSeat(e.target.value)}
          className="bg-eoc-ground border border-eoc-border rounded px-1 py-0.5 text-eoc-primary"
          aria-label="Seat"
        >
          {seats.map((s) => <option key={s} value={s}>{s}</option>)}
        </select>
      </label>
      <div className="text-eoc-primary">What this seat was shown at T{tick}</div>
      {error && <p className="text-signal-red">{error}</p>}
      {views && !views.available && (
        <p className="text-eoc-secondary">Not available: {views.reason}.</p>
      )}
      {views?.available && !recorded && (
        <p className="text-eoc-secondary">No observation recorded for {seat} at T{tick}.</p>
      )}
      {recorded && (
        <>
          <p className="text-[10px] text-eoc-secondary">
            Recorded observation (role {recorded.role ?? '—'}, digest {recorded.digest?.slice(0, 12) ?? '—'}…).
            The text a model was sent is not served.
          </p>
          {views?.text_withheld && (
            <p className="text-[10px] text-eoc-secondary" data-testid="seat-view-withheld">
              Some text in this view (a path, an address or a seat&apos;s error) was withheld by
              the server; the digest is of the recorded observation, which is in the run&apos;s own
              files.
            </p>
          )}
          <pre className="max-h-80 overflow-auto rounded bg-eoc-ground p-2 text-[10px] text-eoc-primary whitespace-pre-wrap">
            {JSON.stringify(recorded.observation, null, 2)}
          </pre>
        </>
      )}
    </div>
  )
}
