import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import fixture from '../../__fixtures__/order-replays.json'
import type { OrderReplay } from '../../types'
import { OrderConsole } from '../orders/OrderConsole'
import { STEP_MS } from '../orders/useOrderPlayback'
import { api } from '../../lib/api'

vi.mock('../../lib/api', () => ({
  api: { orderRun: vi.fn(), orderRecorded: vi.fn(), orderRecordedList: vi.fn() },
}))
const runs = fixture as unknown as Record<'calm' | 'ownerLost' | 'trusted' | 'recorded', OrderReplay>
let view: ReturnType<typeof render>
const { id, settings, models, outcome } = runs.recorded

const flush = () => act(async () => { await Promise.resolve(); await Promise.resolve() })
const click = async (name: string | RegExp) => {
  fireEvent.click(screen.getByRole('button', { name }))
  await flush()
}
const advance = async (steps: number) => {
  for (let i = 0; i < steps; i++) await act(async () => { vi.advanceTimersByTime(STEP_MS) })
}
const step = () => screen.getByTestId('step').textContent

beforeEach(async () => {
  vi.useFakeTimers()
  vi.mocked(api.orderRun).mockReset().mockImplementation(async (s) =>
    s.silent ? runs.ownerLost : runs.calm)
  vi.mocked(api.orderRecorded).mockReset().mockResolvedValue(runs.recorded)
  vi.mocked(api.orderRecordedList).mockReset()
    .mockResolvedValue([{ id: id!, settings, models, outcome }])
  view = render(<OrderConsole />)
  await flush()
})
afterEach(() => { vi.useRealTimers() })

describe('OrderConsole', () => {
  it('starts, plays, pauses and resumes an incident', async () => {
    expect(step()).toBe('Ready to start')
    await click('Start incident')
    expect(step()).toBe('Step 0 of 39')
    await advance(2)
    expect(step()).toBe('Step 2 of 39')
    await click('Pause')
    await advance(3)
    expect(step()).toBe('Step 2 of 39, paused')
    await click('Resume')
    await advance(1)
    expect(step()).toBe('Step 3 of 39')
  })

  it('silences an agent from the next step and carries on', async () => {
    await click('Start incident')
    await advance(2)
    await click('Silence Platform')
    expect(api.orderRun).toHaveBeenLastCalledWith(
      expect.objectContaining({ silent: 'platform', from_step: 3, backup: false }))
    expect(step()).toBe('Step 2 of 39')
    await advance(1)
    expect(screen.getByTestId('seat-platform')).toHaveTextContent('Silent since step 3')
    expect(screen.getByRole('button', { name: 'Silence Security' })).toHaveAttribute('aria-disabled', 'true')
  })

  it('finishes with the result, a next step and an entry under Your runs', async () => {
    await click('Repair owner lost, no backup')
    await click('Skip to end')
    expect(screen.getByRole('status')).toHaveTextContent('12 of 55 orders went out safely and on time')
    expect(screen.getByTestId('count-late')).toHaveTextContent('27')
    expect(screen.getByRole('button', { name: /^Platform silent from step 3, no backup/ })).toBeInTheDocument()
    await click('Replay with a backup')
    expect(api.orderRun).toHaveBeenLastCalledWith(expect.objectContaining({ backup: true, silent: 'platform' }))
  })

  it('labels a recorded model run, gives its reasons and sets the scripted result beside it', async () => {
    await click('qwen3.5-plus, backup allowed')
    expect(screen.getByTestId('who-plays')).toHaveTextContent(
      'Recorded AI run: qwen3.5-plus played Incident command and Application. The other agents are scripted.')
    expect(screen.getByTestId('seat-application')).toHaveTextContent('AI model: qwen3.5-plus')
    expect(screen.getByTestId('seat-security')).not.toHaveTextContent('AI model')
    expect(screen.queryByRole('button', { name: /^Silence / })).toBeNull()
    await click('Skip to end')
    await flush()
    expect(screen.getByRole('status')).toHaveTextContent('32 released unsafely')
    expect(screen.getByTestId('scripted-result')).toHaveTextContent('Scripted agents in the same incident')
    expect(api.orderRun).toHaveBeenLastCalledWith(settings)
    expect(screen.getAllByText(/Its stated reason/).length).toBeGreaterThan(0)
  })

  it('says what to do when the server cannot be reached', async () => {
    vi.mocked(api.orderRun).mockRejectedValueOnce(new Error('500'))
    await click('Start incident')
    expect(screen.getByRole('alert')).toHaveTextContent('The server may be busy or stopped')
    await click('Start incident')
    expect(screen.queryByRole('alert')).toBeNull()
    expect(step()).toBe('Step 0 of 39')
  })

  it('ignores an answer that arrives after the settings changed', async () => {
    let answer: (r: OrderReplay) => void = () => {}
    vi.mocked(api.orderRun).mockReturnValueOnce(new Promise((r) => { answer = r }))
    await click('Start incident')
    fireEvent.click(screen.getByRole('radio', { name: '16 steps of work' }))
    await act(async () => { answer(runs.calm) })
    expect(step()).toBe('Ready to start')
  })

  it('keeps the incident when an agent cannot be silenced, and clears the error on resume', async () => {
    await click('Start incident')
    await advance(2)
    vi.mocked(api.orderRun).mockRejectedValueOnce(new Error('503'))
    await click('Silence Platform')
    expect(screen.getByRole('alert')).toHaveTextContent('could not be silenced')
    expect(step()).toBe('Step 2 of 39, paused')
    await click('Resume')
    expect(screen.queryByRole('alert')).toBeNull()
    await advance(1)
    expect(step()).toBe('Step 3 of 39')
  })

  it('reopens a finished run without asking the server again', async () => {
    await click('Repair owner lost, no backup')
    await click('Skip to end')
    fireEvent.click(screen.getByRole('radio', { name: 'A backup can take over' }))
    expect(step()).toBe('Ready to start')
    const calls = vi.mocked(api.orderRun).mock.calls.length
    await click(/^Platform silent from step 3, no backup/)
    expect(step()).toBe('Step 39 of 39')
    expect(screen.getByRole('status')).toHaveTextContent('12 of 55')
    expect(vi.mocked(api.orderRun).mock.calls.length).toBe(calls)
  })

  it('keeps keyboard focus on the button pressed while an answer is on its way', async () => {
    let answer: (r: OrderReplay) => void = () => {}
    vi.mocked(api.orderRun).mockReturnValueOnce(new Promise((r) => { answer = r }))
    const start = screen.getByRole('button', { name: 'Start incident' })
    start.focus()
    await click('Start incident')
    expect(start).toHaveFocus()
    expect(start).not.toBeDisabled()
    fireEvent.click(start) // ignored while loading
    expect(api.orderRun).toHaveBeenCalledTimes(1)
    await act(async () => { answer(runs.calm) })
    expect(start).toHaveFocus()
  })

  it('waits while another tab is on screen', async () => {
    await click('Start incident')
    await advance(1)
    view.rerender(<OrderConsole active={false} />)
    await advance(3)
    expect(step()).toBe('Step 1 of 39')
    view.rerender(<OrderConsole active />)
    await advance(1)
    expect(step()).toBe('Step 2 of 39')
  })

  it('gives the flow diagram in words', async () => {
    await click('Repair owner lost, no backup')
    await click('Skip to end')
    expect(screen.getByTestId('flow-text')).toHaveTextContent(
      /Main route: Down, repair failed\. .*Never released 16.*on time 12, late 27, unsafe 0\./)
  })

  it('asks again for the recorded runs on return to the tab when the first request failed', async () => {
    view.unmount()
    vi.mocked(api.orderRecordedList).mockRejectedValueOnce(new Error('503'))
    view = render(<OrderConsole />)
    await flush()
    expect(screen.queryByText('Watch AI models try it')).toBeNull()
    view.rerender(<OrderConsole active={false} />)
    view.rerender(<OrderConsole active />)
    await flush()
    expect(screen.getByText('Watch AI models try it')).toBeInTheDocument()
  })
})
