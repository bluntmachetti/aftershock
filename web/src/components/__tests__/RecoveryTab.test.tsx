import { describe, it, expect, vi, beforeEach } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import fixture from '../../__fixtures__/recovery-evidence.json'
import boardFixture from '../../__fixtures__/incident-board.json'
import { RecoveryTab } from '../recovery/RecoveryTab'
import { api } from '../../lib/api'
import type { EvidenceExport, IncidentBoard, RunSummary, ViewsResponse } from '../../types'

vi.mock('../../lib/api', () => ({
  api: {
    evidence: vi.fn(),
    views: vi.fn(),
    board: vi.fn(),
  },
}))

const enterprise = fixture as unknown as EvidenceExport

// A Town-shaped export: no verifier, lives as the primary metric.
const town: EvidenceExport = {
  ...enterprise,
  run: {
    ...enterprise.run,
    run_id: 'fx-town',
    setup: { ...enterprise.run.setup, domain: 'town', scenario: 'synthetic', controller: 'scripted' },
  },
  metrics: [
    { name: 'lives_saved', unit: 'simulated lives', direction: 'higher', primary: true, description: '', value: 120 },
  ],
  verification: null,
  anomalies: [],
}

const peerTwin: EvidenceExport = {
  ...enterprise,
  run: { ...enterprise.run, run_id: 'fx-fixed-silent' },
  metrics: enterprise.metrics.map((m) => (m.primary ? { ...m, value: 0.25 } : m)),
}

function row(run_id: string, domain: string, scenario_id: string, value: number, unit: string, name: string): RunSummary {
  return {
    run_id, seed: 1, arm: 'scripted', ticks: 6, has_world: true, scenario: null,
    domain, scenario_id, controller: 'reference', controller_kinds: ['scripted'],
    primary_metric: { name, unit, direction: 'higher', value },
  }
}

const runs: RunSummary[] = [
  row('fx-peer-silent', 'enterprise', 'fx-scenario', 0.5, 'fraction', 'on_time_verified_fraction'),
  row('fx-fixed-silent', 'enterprise', 'fx-scenario', 0.25, 'fraction', 'on_time_verified_fraction'),
  row('fx-town', 'town', 'synthetic', 120, 'simulated lives', 'lives_saved'),
]

const views: ViewsResponse = {
  available: true,
  ticks_recorded: [0, 1, 2, 3, 4, 5],
  ticks: {
    '3': {
      'seat-a': { role: 'seat-a', digest: 'd'.repeat(64), observation: { tick: 3, view: { org: { queue: 'visible-to-a' } } } },
      'seat-b': { role: 'seat-b', digest: 'e'.repeat(64), observation: { tick: 3, view: { org: { queue: 'visible-to-b' } } } },
    },
  },
}

beforeEach(() => {
  vi.mocked(api.evidence).mockReset()
  vi.mocked(api.views).mockReset()
  vi.mocked(api.evidence).mockImplementation(async (id: string) => {
    if (id === 'fx-town') return town
    if (id === 'fx-fixed-silent') return peerTwin
    return enterprise
  })
  vi.mocked(api.views).mockResolvedValue(views)
  vi.mocked(api.board).mockReset()
  vi.mocked(api.board).mockImplementation(async (id: string): Promise<IncidentBoard> =>
    id === 'fx-town'
      ? { board_version: 1, available: false, reason: 'this domain does not supply an incident board' }
      : (boardFixture as unknown as IncidentBoard))
})

describe('RecoveryTab', () => {
  it('lists runs by domain with a unit-labelled primary metric', async () => {
    render(<RecoveryTab runs={runs} initialRunId="fx-peer-silent" />)
    expect(screen.getByText('domain: enterprise')).toBeInTheDocument()
    expect(screen.getByText('domain: town')).toBeInTheDocument()
    expect(screen.getByText(/lives_saved: 120 simulated lives/)).toBeInTheDocument()
    expect(screen.getAllByText(/0\.500 fraction \(50\.0%\)/).length).toBeGreaterThan(0)
  })

  it('shows owner history, the takeover and when authority starts', async () => {
    render(<RecoveryTab runs={runs} initialRunId="fx-peer-silent" initialTick={3} />)
    const owner = await screen.findByTestId('owner-history')
    const alpha = within(owner).getByRole('group', { name: 'Work item W-alpha' })
    expect(within(alpha).getByText(/owner at T3/)).toBeInTheDocument()
    expect(alpha.textContent).toContain('seat-a → seat-b')
    expect(alpha.textContent).toContain('peer claim')
    expect(alpha.textContent).toContain('by seat-b')
    expect(alpha.textContent).toContain('authority from T4')
    expect(alpha.textContent).toContain('advanced · seat-b')
  })

  it('shows the SAFETY FAIL banner, the obligation classes and that the fixture is not pinned', async () => {
    render(<RecoveryTab runs={runs} initialRunId="fx-peer-silent" />)
    const obligations = await screen.findByTestId('obligations')
    expect(within(obligations).getByRole('alert')).toHaveTextContent('SAFETY FAIL')
    expect(within(obligations).getByText('Fixture: not pinned')).toBeInTheDocument()
    expect(within(obligations).getByText('prohibited')).toBeInTheDocument()
    expect(within(obligations).getByText('late')).toBeInTheDocument()
    expect(obligations.textContent).toContain('bounds [0.500, 0.500]')
  })

  it('shows refusals with their record pointer at the tick', async () => {
    render(<RecoveryTab runs={runs} initialRunId="fx-peer-silent" initialTick={3} />)
    const refusals = await screen.findByTestId('refusals')
    expect(refusals.textContent).toContain('claim_work: stale ownership version')
    expect(refusals.textContent).toContain('ticks.ndjson:4')
    expect(refusals.textContent).toContain('scheduled silence')
  })

  it('shows what the chosen seat was shown, labelled as such', async () => {
    render(<RecoveryTab runs={runs} initialRunId="fx-peer-silent" initialTick={3} />)
    const panel = await screen.findByTestId('seat-view')
    await waitFor(() => expect(panel.textContent).toContain('visible-to-a'))
    expect(panel.textContent).toContain('What this seat was shown at T3')
    expect(panel.textContent).not.toMatch(/world state/i)
    fireEvent.change(within(panel).getByLabelText('Seat'), { target: { value: 'seat-b' } })
    expect(panel.textContent).toContain('visible-to-b')
    expect(api.views).toHaveBeenCalledWith('fx-peer-silent', 3)
  })

  it('says so when the server withheld text from a view', async () => {
    render(<RecoveryTab runs={runs} initialRunId="fx-peer-silent" initialTick={3} />)
    const panel = await screen.findByTestId('seat-view')
    await waitFor(() => expect(panel.textContent).toContain('visible-to-a'))
    expect(within(panel).queryByTestId('seat-view-withheld')).toBeNull()
    cleanup()
    vi.mocked(api.views).mockResolvedValue({ ...views, text_withheld: true })
    render(<RecoveryTab runs={runs} initialRunId="fx-peer-silent" initialTick={3} />)
    const note = await screen.findByTestId('seat-view-withheld')
    expect(note.textContent).toMatch(/withheld by the server/)
    expect(note.textContent).toMatch(/digest is of the recorded observation/)
  })

  it('says why a view is unavailable instead of guessing one', async () => {
    vi.mocked(api.views).mockResolvedValue({
      available: false, reason: 'this run was not recorded with observations', ticks: {},
    })
    render(<RecoveryTab runs={runs} initialRunId="fx-peer-silent" />)
    const panel = await screen.findByTestId('seat-view')
    await waitFor(() => expect(panel.textContent).toContain('not recorded with observations'))
  })

  it('states that a domain without a verifier has none', async () => {
    render(<RecoveryTab runs={runs} initialRunId="fx-town" />)
    const scores = await screen.findByTestId('domain-scores')
    expect(scores.textContent).toMatch(/has no independent verifier/)
    expect(scores.textContent).toContain('120 simulated lives')
  })

  it('puts the simulator-truth incident board above owner history', async () => {
    render(<RecoveryTab runs={runs} initialRunId="fx-peer-silent" initialTick={5} />)
    const board = await screen.findByTestId('incident-board')
    const owner = await screen.findByTestId('section-owner')
    expect(board.compareDocumentPosition(owner) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(within(board).getByTestId('board-scope')).toHaveTextContent('simulator truth')
    expect(api.board).toHaveBeenCalledWith('fx-peer-silent')
  })

  it('shows no incident board for a domain that supplies none', async () => {
    render(<RecoveryTab runs={runs} initialRunId="fx-town" />)
    await screen.findByTestId('domain-scores')
    await waitFor(() => expect(api.board).toHaveBeenCalledWith('fx-town'))
    expect(screen.queryByTestId('incident-board')).toBeNull()
  })

  it('shows one compact board per side at the same tick when comparing', async () => {
    render(<RecoveryTab runs={runs} initialRunId="fx-peer-silent" initialCompareId="fx-fixed-silent" initialTick={5} />)
    const compare = await screen.findByTestId('recovery-compare')
    await waitFor(() => expect(within(compare).getAllByTestId('incident-board')).toHaveLength(2))
    for (const b of within(compare).getAllByTestId('incident-board')) {
      expect(b.textContent).toContain('Incident board · T5')
    }
  })

  it('compares two runs of different domains in separate panels without a difference', async () => {
    render(<RecoveryTab runs={runs} initialRunId="fx-peer-silent" initialCompareId="fx-town" />)
    const compare = await screen.findByTestId('recovery-compare')
    await waitFor(() => expect(within(compare).getAllByTestId('outcome-summary')).toHaveLength(2))
    expect(compare.textContent).toMatch(/not comparable/)
    expect(within(compare).queryByTestId('paired-difference')).toBeNull()
  })

  it('shows a paired difference for the same domain, scenario and seed', async () => {
    render(<RecoveryTab runs={runs} initialRunId="fx-peer-silent" initialCompareId="fx-fixed-silent" />)
    const diff = await screen.findByTestId('paired-difference')
    expect(diff.textContent).toContain('on_time_verified_fraction')
    expect(diff.textContent).toContain('-0.250 fraction')
  })

  it('scrubs with the keyboard-operable range and reports the state for deep links', async () => {
    const onStateChange = vi.fn()
    render(<RecoveryTab runs={runs} initialRunId="fx-peer-silent" onStateChange={onStateChange} />)
    await screen.findByTestId('owner-history')
    fireEvent.change(screen.getByLabelText('Recovery tick'), { target: { value: '4' } })
    expect(onStateChange).toHaveBeenLastCalledWith({
      kind: 'recovery', runId: 'fx-peer-silent', compareRunId: null, tick: 4,
    })
    fireEvent.click(screen.getByRole('button', { name: 'Previous marker' }))
    expect(onStateChange).toHaveBeenLastCalledWith(expect.objectContaining({ tick: 3 }))
  })
})
