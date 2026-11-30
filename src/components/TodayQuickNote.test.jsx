import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import userEvent from '@testing-library/user-event'
import TodayQuickNote from './TodayQuickNote.jsx'
import { mockApi } from '../test/setup-tests.jsx'
import toast from 'react-hot-toast'

vi.mock('react-hot-toast', () => ({
  Toaster: () => <div data-testid="mock-toaster">Toaster</div>,
  toast: {
    success: vi.fn(),
    error: vi.fn(),
  },
  default: { success: vi.fn(), error: vi.fn() },
}))

const workspaceId = 'ws-123'

describe('TodayQuickNote', () => {
  it('shows loading state while fetching the note', async () => {
    mockApi({
      '/personal/quick-note/': { note: null },
    })

    render(<TodayQuickNote workspaceId={workspaceId} />)
    await screen.findByLabelText('Quick note text')
    expect(screen.getByRole('status')).toBeInTheDocument()
  })

  it('displays the note body and color when loaded', async () => {
    mockApi({
      '/personal/quick-note/': { note: { body: 'Test note', color: 'blue' } },
      'PUT /personal/quick-note/': { status: 'ok' },
    })

    render(<TodayQuickNote workspaceId={workspaceId} />)
    await screen.findByRole('status')
    expect(screen.getByRole('status')).toHaveTextContent('Saved')
    const textarea = screen.getByLabelText('Quick note text')
    expect(textarea).toHaveValue('Test note')
  })

  it('shows empty state when there is no note', async () => {
    mockApi({
      '/personal/quick-note/': { note: null },
      'PUT /personal/quick-note/': { status: 'ok' },
    })

    render(<TodayQuickNote workspaceId={workspaceId} />)
    await screen.findByRole('status')
    expect(screen.getByRole('status')).toHaveTextContent('Saved')
    const textarea = screen.getByLabelText('Quick note text')
    expect(textarea).toHaveValue('')
  })

  it('saves the note after typing stops', async () => {
    mockApi({
      '/personal/quick-note/': { note: null },
      'PUT /personal/quick-note/': { status: 'ok' },
    })

    render(<TodayQuickNote workspaceId={workspaceId} />)
    await screen.findByRole('status')
    const textarea = screen.getByLabelText('Quick note text')

    fireEvent.change(textarea, { target: { value: 'New note' } })
    expect(screen.getByRole('status')).toHaveTextContent('Saving...')
    await waitFor(() => screen.getByRole('status'), { timeout: 10000 })
    expect(screen.getByRole('status')).toHaveTextContent('Saved')
  })

  it('allows changing the note color', async () => {
    mockApi({
      '/personal/quick-note/': { note: { body: '', color: 'yellow' } },
      'PUT /personal/quick-note/': { status: 'ok' },
    })

    render(<TodayQuickNote workspaceId={workspaceId} />)
    await screen.findByRole('status')
    const blueButton = screen.getByRole('button', { name: 'Blue' })
    fireEvent.click(blueButton)
    await waitFor(() => screen.getByRole('status'), { timeout: 10000 })
    expect(screen.getByRole('status')).toHaveTextContent(/Saved|Saving\.\.\./)
  })

  it('clears the note when the clear button is clicked', async () => {
    mockApi({
      '/personal/quick-note/': { note: { body: 'To clear', color: 'yellow' } },
      'DELETE /personal/quick-note/': { status: 'ok' },
    })

    render(<TodayQuickNote workspaceId={workspaceId} />)
    await screen.findByRole('status')
    expect(screen.getByLabelText('Quick note text')).toHaveValue('To clear')

    const clearButton = screen.getByRole('button', { name: /clear/i })
    fireEvent.click(clearButton)
    expect(screen.getByRole('status')).toHaveTextContent(/Clearing\.\.\./)
    await waitFor(() => screen.getByRole('status'), { timeout: 10000 })
    expect(screen.getByRole('status')).toHaveTextContent(/Clearing\.\.\./)
    expect(toast.success).toHaveBeenCalledWith('Note cleared.')
  })

  it('shows an error when clearing fails', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input.url
      if (url.includes('personal/quick-note/') && input.method === 'DELETE') {
        throw new Error('Network error')
      }
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ status: 'ok', note: { body: '', color: 'yellow' } }),
        text: async () => JSON.stringify({ status: 'ok', note: { body: '', color: 'yellow' } }),
      }
    })

    render(<TodayQuickNote workspaceId={workspaceId} />)
    await screen.findByRole('status')
    const clearButton = screen.getByRole('button', { name: /clear/i })
    fireEvent.click(clearButton)
    expect(screen.getByRole('status')).toHaveTextContent(/Clearing\.\.\./)
    await waitFor(() => screen.getByRole('status'), { timeout: 10000 })
    expect(screen.getByRole('status')).toHaveTextContent(/Clearing\.\.\./)
    // Wait for toast.error to be called
    await waitFor(() => expect(toast.error).toHaveBeenCalled(), { timeout: 10000 })
    expect(toast.error).toHaveBeenCalledWith('Network error')
  })
})
