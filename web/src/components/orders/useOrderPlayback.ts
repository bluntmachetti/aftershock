import { useCallback, useEffect, useRef, useState } from 'react'
import type { OrderOutcome, OrderReplay, OrderSeat, OrderSettings } from '../../types'
import { api } from '../../lib/api'
import { DEFAULT_SETTINGS, describe, modelOf } from '../../lib/orders'

export const STEP_MS = 900
export const FAST_STEP_MS = 260
const HISTORY = 6

export interface PastRun { key: string; text: string; outcome: OrderOutcome; replay: OrderReplay }

/**
 * Launches incidents and plays them back.
 *
 * The server computes a whole incident at once; playing it is stepping through the
 * answer. Silencing an agent asks for the same incident with that agent silent from
 * the next step. The simulation is deterministic, so everything already on screen is
 * unchanged and playback carries on from where it was.
 */
export function useOrderPlayback(active = true) {
  const [settings, setSettings] = useState<OrderSettings>(DEFAULT_SETTINGS)
  const [replay, setReplay] = useState<OrderReplay | null>(null)
  const [step, setStep] = useState(-1)
  const [reached, setReached] = useState(-1)
  const [playing, setPlaying] = useState(false)
  const [fast, setFast] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [history, setHistory] = useState<PastRun[]>([])
  // Only the newest request may change the screen.
  const request = useRef(0)
  useEffect(() => () => { request.current++ }, [])

  const last = replay ? replay.horizon - 1 : 0
  const done = !!replay && step === last

  const show = useCallback((next: OrderReplay, at: number, seen: number, play: boolean) => {
    setReplay(next)
    setSettings(next.settings)
    setStep(at)
    setReached(seen)
    setPlaying(play)
  }, [])

  const load = useCallback(async (
    fetch: () => Promise<OrderReplay>, at: number, onFail: string,
  ) => {
    const mine = ++request.current
    setPlaying(false)
    setLoading(true)
    setError(null)
    try {
      const next = await fetch()
      if (mine === request.current) show(next, at, at, true)
    } catch {
      if (mine === request.current) setError(onFail)
    } finally {
      if (mine === request.current) setLoading(false)
    }
  }, [show])

  const launch = useCallback((s: OrderSettings) =>
    load(() => api.orderRun(s), 0, 'The incident could not be started. The server may be busy or stopped. Try again in a moment.'),
  [load])

  const openRecorded = useCallback((id: string) =>
    load(() => api.orderRecorded(id), 0, 'The recorded run could not be opened. Try again.'),
  [load])

  const silence = useCallback((seat: OrderSeat) => {
    if (!replay) return
    void load(
      () => api.orderRun({ ...replay.settings, silent: seat, from_step: Math.max(1, step + 1) }),
      step, 'The agent could not be silenced. Press Resume to carry on, or try again.')
  }, [load, replay, step])

  const choose = useCallback((patch: Partial<OrderSettings>) => {
    request.current++
    setLoading(false)
    setError(null)
    setPlaying(false)
    setReplay(null)
    setStep(-1)
    setReached(-1)
    setSettings((s) => ({ ...s, ...patch, silent: null, from_step: null }))
  }, [])

  const resume = useCallback((on: boolean) => {
    setError(null)
    setPlaying(on)
  }, [])

  const goTo = useCallback((to: number) => {
    setError(null)
    setPlaying(false)
    setStep(Math.max(0, Math.min(to, reached)))
  }, [reached])

  const skip = useCallback(() => {
    setError(null)
    setPlaying(false)
    setStep(last)
    setReached(last)
  }, [last])

  const reopen = useCallback((run: PastRun) => {
    request.current++
    setLoading(false)
    setError(null)
    show(run.replay, run.replay.horizon - 1, run.replay.horizon - 1, false)
  }, [show])

  // Playback waits while another tab is on screen, and carries on when this one is back.
  useEffect(() => {
    if (!playing || !active) return
    if (step >= last) {
      setPlaying(false)
      return
    }
    const timer = setTimeout(() => {
      setStep(step + 1)
      setReached((r) => Math.max(r, step + 1))
    }, fast ? FAST_STEP_MS : STEP_MS)
    return () => clearTimeout(timer)
  }, [playing, active, step, last, fast])

  // A finished incident joins the list of runs once.
  useEffect(() => {
    if (!done || !replay) return
    const model = modelOf(replay.models)
    const text = (model ? `${model}: ` : '') + describe(replay.settings)
    const key = `${replay.id ?? 'scripted'}|${text}`
    setHistory((h) => [
      { key, text, outcome: replay.outcome, replay }, ...h.filter((r) => r.key !== key),
    ].slice(0, HISTORY))
  }, [done, replay])

  return {
    settings, replay, step, reached, last, playing, fast, loading, error, history, done,
    launch, openRecorded, silence, choose, goTo, skip, reopen, resume, setFast,
  }
}
