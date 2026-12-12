import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import fixture from '../../__fixtures__/incident-board.json'
import { IncidentBoard, changedNodes, frameTick } from '../recovery/IncidentBoard'
import { api } from '../../lib/api'
import type { IncidentBoard as Board } from '../../types'

vi.mock('../../lib/api', () => ({
  api: { board: vi.fn() },
}))

// Trimmed from a real order-release run (peer takeover of the restore item at T5).
const board = fixture as unknown as Extract<Board, { available: true }>

beforeEach(() => {
  vi.mocked(api.board).mockReset()
  vi.mocked(api.board).mockResolvedValue(board)
})

describe('IncidentBoard', () => {
  it('shows the simulator-truth scope and note above the frame', async () => {
    render(<IncidentBoard runId="fx" tick={5} />)
    expect(await screen.findByTestId('board-scope')).toHaveTextContent('simulator truth')
    expect(screen.getByTestId('board-note')).toHaveTextContent(board.note)
    expect(screen.getByTestId('board-note')).toHaveTextContent(/role-visible evidence/)
    expect(screen.getByText('Incident board · T5')).toBeInTheDocument()
  })

  it('renders nodes in their columns with state, badges and a meter', async () => {
    render(<IncidentBoard runId="fx" tick={5} />)
    const work = await screen.findByTestId('board-node-work:W-restore-primary')
    expect(within(screen.getByTestId('board-column-work')).getByTestId('board-node-work:W-restore-primary'))
      .toBe(work)
    expect(work).toHaveTextContent('in progress')
    expect(within(work).getByText('owner: application')).toBeInTheDocument()
    expect(within(work).getByText('peer_claim at t5')).toBeInTheDocument()
    const meter = within(work).getByRole('meter', { name: 'progress' })
    expect(meter).toHaveAttribute('aria-valuemax', '6')
    expect(within(work).getByText(/→ restores anchor-a/)).toBeInTheDocument()
    for (const col of board.columns) expect(screen.getByTestId(`board-column-${col.id}`)).toBeInTheDocument()
  })

  it('outlines the nodes that changed since the previous recorded tick', async () => {
    render(<IncidentBoard runId="fx" tick={5} />)
    const work = await screen.findByTestId('board-node-work:W-restore-primary')
    expect(work).toHaveAttribute('data-changed', 'true')
    expect(screen.getByTestId('board-node-anchor:anchor-a')).toHaveAttribute('data-changed', 'false')
    expect(screen.getByText('changes since T4 outlined')).toBeInTheDocument()
  })

  it('marks nothing as changed on the first recorded tick', async () => {
    render(<IncidentBoard runId="fx" tick={0} />)
    await screen.findByText('Incident board · T4')
    expect(document.querySelectorAll('[data-changed="true"]')).toHaveLength(0)
  })

  it('renders nothing when the domain supplies no board', async () => {
    vi.mocked(api.board).mockResolvedValue({
      board_version: 1, available: false, reason: 'this domain does not supply an incident board',
    })
    const { container } = render(<IncidentBoard runId="fx-town" tick={3} />)
    await waitFor(() => expect(api.board).toHaveBeenCalledWith('fx-town'))
    await new Promise((r) => setTimeout(r, 0))
    expect(container).toBeEmptyDOMElement()
  })

  it('picks the latest recorded frame at or before the scrubbed tick', () => {
    expect(frameTick(board, 0)).toBe(4)
    expect(frameTick(board, 5)).toBe(5)
    expect(frameTick(board, 99)).toBe(6)
    expect(changedNodes(board.frames['5'], null).size).toBe(0)
  })
})
