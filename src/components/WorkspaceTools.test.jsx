import userEvent from '@testing-library/user-event'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { cleanup } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { AssistantFlyout, AssistantPage, FilesWorkspaceView, describeDocument } from './WorkspaceTools.jsx'
import { expectRequest, mockApi } from '../test/setup-tests.jsx'

// Zuri's window keeps only Close on its bar; every other action lives in the
// "Zuri options" menu. The full-page version still shows its own buttons, so a
// control is taken directly when it is on screen and from the menu when it is not.
const zuriControl = async name => {
  const direct = screen.queryByRole('button', { name })
  if (direct) return direct
  await userEvent.click(await screen.findByRole('button', { name: 'Zuri options' }))
  return screen.findByRole('menuitem', { name })
}


afterEach(() => {
  vi.useRealTimers()
  window.localStorage.clear()
})

const document = {
  id: 5,
  title: 'Launch brief',
  kind: 'document',
  content: { html: '<p>Draft copy</p>', text: 'Draft copy' },
  updated_at: '2026-09-12T10:00:00Z',
  created_by: 1,
  permission: 'edit',
}

const saveAttempts = fetchMock =>
  fetchMock.mock.calls.filter(
    ([url, init = {}]) =>
      String(url).includes('/documents/5/') && init.method === 'PATCH',
  )

it('opens the exact document named by a notification', async () => {
  const onHandled = vi.fn()
  mockApi({
    '/documents/5/comments/': { comments: [] },
    '/documents/5/shares/': { shares: [] },
    '/documents/': { documents: [{ ...document, id: 3, title: 'Another file' }, document] },
    '/files/': { files: [] },
    '/members/': { members: [] },
  })

  render(
    <FilesWorkspaceView
      workspaceId={4}
      currentUserId={1}
      notificationDocumentId={5}
      onNotificationDocumentHandled={onHandled}
    />,
  )

  expect(await screen.findByDisplayValue('Launch brief')).toBeInTheDocument()
  await waitFor(() => expect(onHandled).toHaveBeenCalledTimes(1))
})

it('exposes an accessible name for the file search field', async () => {
  mockApi({
    '/documents/': { documents: [] },
    '/files/': { files: [] },
    '/members/': { members: [] },
  })

  render(<FilesWorkspaceView workspaceId={4} currentUserId={1} />)

  expect(await screen.findByRole('textbox', { name: 'Search files' })).toBeInTheDocument()
})

it('tries a failed autosave once instead of retrying on a loop', async () => {
  // A failed save leaves the document dirty, which re-ran the autosave effect,
  // and every run scheduled the next one, so the endpoint was hammered about
  // once a second forever while the edits never landed.
  const fetchMock = mockApi({
    '/documents/5/comments/': { comments: [] },
    '/documents/5/shares/': { shares: [] },
    '/documents/5/': { status: 500, body: { error: 'Saving is unavailable.' } },
    '/documents/': { documents: [document] },
    '/files/': { files: [] },
    '/members/': { members: [] },
  })

  render(<FilesWorkspaceView workspaceId={4} currentUserId={1} />)
  fireEvent.click(await screen.findByRole('button', { name: /Launch brief/ }))
  const title = await screen.findByDisplayValue('Launch brief')

  vi.useFakeTimers()
  fireEvent.change(title, { target: { value: 'Launch brief v2' } })
  await act(async () => { await vi.advanceTimersByTimeAsync(30000) })

  expect(saveAttempts(fetchMock)).toHaveLength(1)
  expect(screen.getByText('Saving is unavailable.')).toBeInTheDocument()
})

it('saves again once the content changes after a failure', async () => {
  const fetchMock = mockApi({
    '/documents/5/comments/': { comments: [] },
    '/documents/5/shares/': { shares: [] },
    '/documents/5/': { status: 500, body: { error: 'Saving is unavailable.' } },
    '/documents/': { documents: [document] },
    '/files/': { files: [] },
    '/members/': { members: [] },
  })

  render(<FilesWorkspaceView workspaceId={4} currentUserId={1} />)
  fireEvent.click(await screen.findByRole('button', { name: /Launch brief/ }))
  const title = await screen.findByDisplayValue('Launch brief')

  vi.useFakeTimers()
  fireEvent.change(title, { target: { value: 'Launch brief v2' } })
  await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
  expect(saveAttempts(fetchMock)).toHaveLength(1)

  fireEvent.change(title, { target: { value: 'Launch brief v3' } })
  await act(async () => { await vi.advanceTimersByTimeAsync(5000) })

  expect(saveAttempts(fetchMock)).toHaveLength(2)
})

it('minimizes the assistant without hiding its launcher', async () => {
  mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
  })
  const onClose = vi.fn()
  const onMinimize = vi.fn()

  render(
    <AssistantFlyout
      workspaceId={4}
      onClose={onClose}
      onMinimize={onMinimize}
    />,
  )

  fireEvent.click(await zuriControl('Minimize Zuri'))

  expect(onMinimize).toHaveBeenCalledTimes(1)
  expect(onClose).not.toHaveBeenCalled()
  expect(screen.queryByRole('button', { name: 'Hide Zuri button' })).not.toBeInTheDocument()
})

it('presents the assistant as opposing chat bubbles and exposes window controls', async () => {
  mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
    '/api/workspaces/4/ai/chat/': { answer: 'The workspace is on track.' },
  })
  const onClose = vi.fn()
  const onMinimize = vi.fn()

  render(
    <AssistantFlyout
      workspaceId={4}
      onClose={onClose}
      onMinimize={onMinimize}
    />,
  )

  expect(await screen.findByRole('button', { name: 'Zuri options' })).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Close Zuri' })).toBeInTheDocument()
  const dialog = screen.getByRole('dialog')
  expect(dialog).not.toHaveClass('top-1/2', 'left-1/2', '-translate-x-1/2', '-translate-y-1/2')
  expect(dialog.parentElement).toHaveAttribute('data-slot', 'dialog-dock-layer')

  const input = await screen.findByLabelText('Message to Zuri')
  fireEvent.change(input, { target: { value: 'How are we doing?' } })
  fireEvent.submit(input.closest('form'))

  expect(await screen.findByText('The workspace is on track.')).toBeInTheDocument()
  expect(screen.getByText('How are we doing?').closest('.ai-chat-row')).toHaveClass('is-user')
  expect(screen.getByText('The workspace is on track.').closest('.ai-chat-row')).toHaveClass('is-assistant')

  fireEvent.click(screen.getByRole('button', { name: 'Close Zuri' }))
  expect(onClose).toHaveBeenCalled()
  expect(onMinimize).not.toHaveBeenCalled()
})

it('keeps new assistant messages inside the transcript scroller', async () => {
  mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
    '/api/workspaces/4/ai/chat/': { answer: 'The latest workspace update is ready.' },
  })

  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)

  const transcript = await screen.findByRole('log', { name: 'Zuri conversation' })
  Object.defineProperty(transcript, 'scrollHeight', { configurable: true, value: 720 })
  const input = screen.getByLabelText('Message to Zuri')
  fireEvent.change(input, { target: { value: 'What changed?' } })
  fireEvent.submit(input.closest('form'))

  expect(await screen.findByText('The latest workspace update is ready.')).toBeInTheDocument()
  await waitFor(() => expect(transcript.scrollTop).toBe(720))
})

it('shows a workspace action for confirmation before reporting success', async () => {
  const fetchMock = mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
    '/api/workspaces/4/ai/chat/': {
      answer: 'I prepared that action for your confirmation.',
      pending_actions: [{
        id: 7,
        kind: 'task.create',
        summary: 'Create task "Launch notes"',
        status: 'pending',
      }],
    },
    '/api/workspaces/4/ai/actions/7/': {
      action: {
        id: 7,
        kind: 'task.create',
        summary: 'Create task "Launch notes"',
        status: 'executed',
      },
    },
  })

  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)
  const input = await screen.findByLabelText('Message to Zuri')
  fireEvent.change(input, { target: { value: 'Create a task called Launch notes.' } })
  fireEvent.submit(input.closest('form'))

  expect(await screen.findByText('Create task "Launch notes"')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: /Confirm/ }))

  expect(await screen.findByText('Done. Create task "Launch notes"')).toBeInTheDocument()
  expectRequest(fetchMock, '/api/workspaces/4/ai/actions/7/', 'POST')
})

it('describes what happened to an attached document, including what was withheld', () => {
  expect(describeDocument(null)).toBe('')
  expect(describeDocument({ name: 'report.pdf', ok: true })).toBe('Read report.pdf.')
  expect(describeDocument({ name: 'report.pdf', ok: true, redacted: { EMAIL: 1 } })).toBe(
    'Read report.pdf. 1 piece of personal data replaced with placeholders.',
  )
  expect(
    describeDocument({ name: 'report.pdf', ok: true, redacted: { EMAIL: 2, PHONE: 1 }, truncated: true }),
  ).toBe('Read report.pdf. 3 pieces of personal data replaced with placeholders, and only the first part was read because the file is very long.')
  expect(describeDocument({ name: 'scan.pdf', ok: false, reason: 'That PDF has no text layer.' })).toBe(
    'scan.pdf: That PDF has no text layer.',
  )
})

it('says an image goes as a picture and shows what is attached', async () => {
  const fetchMock = mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
    '/api/workspaces/4/files/': {
      file: { id: 9, original_name: 'dashboard.png', url: '/api/workspace-files/9/download/' },
    },
    '/api/workspaces/4/ai/chat/': {
      answer: 'It is a chart.',
      document: { name: 'dashboard.png', ok: true, image: true },
    },
  })

  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)

  const picker = await screen.findByLabelText('Attach a document for Zuri to read')
  fireEvent.change(picker, { target: { files: [new File(['x'], 'dashboard.png', { type: 'image/png' })] } })

  // The chip previews the picture, and the notice says what will happen to it -
  // an image cannot be redacted the way document text is.
  const chip = (await screen.findByText('dashboard.png')).closest('.ai-chat-attachment')
  expect(chip.querySelector('.ai-chat-attachment-thumb')).not.toBeNull()
  expect(screen.getByText(/sent to the AI provider as a picture, and is not redacted/)).toBeInTheDocument()

  const input = screen.getByLabelText('Message to Zuri')
  fireEvent.change(input, { target: { value: 'What does this show?' } })
  fireEvent.submit(input.closest('form'))

  expect(await screen.findByText('Sent dashboard.png to Zuri as an image.')).toBeInTheDocument()
  // The turn keeps the picture it was sent with, so the transcript shows it.
  const turn = (await screen.findByText('What does this show?')).closest('.ai-chat-turn')
  expect(turn.querySelector('.ai-chat-thumb')).not.toBeNull()
  expectRequest(fetchMock, '/api/workspaces/4/ai/chat/', 'POST')
})

it('leaves a document attachment described the way it always was', async () => {
  mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
    '/api/workspaces/4/files/': {
      file: { id: 9, original_name: 'contacts.txt', url: '/api/workspace-files/9/download/' },
    },
    '/api/workspaces/4/ai/chat/': {
      answer: 'Two names.',
      document: { name: 'contacts.txt', ok: true, redacted: { EMAIL: 1 }, truncated: false },
    },
  })

  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)

  const picker = await screen.findByLabelText('Attach a document for Zuri to read')
  fireEvent.change(picker, { target: { files: [new File(['x'], 'contacts.txt', { type: 'text/plain' })] } })

  expect(await screen.findByText('contacts.txt')).toBeInTheDocument()
  // No picture notice, no preview: this one is redacted as text.
  expect(screen.queryByText(/sent to the AI provider as a picture/)).not.toBeInTheDocument()
  expect(screen.queryByRole('img')).not.toBeInTheDocument()

  const input = screen.getByLabelText('Message to Zuri')
  fireEvent.submit(input.closest('form'))

  expect(await screen.findByText('Read contacts.txt. 1 piece of personal data replaced with placeholders.')).toBeInTheDocument()
  // The sent message still shows that a file went with it, as a named chip.
  const turn = (await screen.findByText('Summarise contacts.txt')).closest('.ai-chat-turn')
  expect(turn.querySelector('.ai-chat-sent-file')).toHaveTextContent('contacts.txt')
})

it('warns on a delete proposal and names the button for what it does', async () => {
  const fetchMock = mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
    '/api/workspaces/4/ai/chat/': {
      answer: 'This removes the task for good.',
      pending_actions: [{ id: 31, kind: 'task.delete', summary: 'Permanently delete task "Old". This cannot be undone.', status: 'pending' }],
    },
    '/api/workspaces/4/ai/actions/31/': { action: { id: 31, kind: 'task.delete', summary: 'Permanently delete task "Old".', status: 'executed' } },
  })

  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)

  const input = await screen.findByLabelText('Message to Zuri')
  fireEvent.change(input, { target: { value: 'Delete Old' } })
  fireEvent.submit(input.closest('form'))

  expect(await screen.findByText('Permanent delete - please confirm')).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: /^Confirm$/ })).not.toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: /Delete permanently/ }))
  await waitFor(() => expectRequest(fetchMock, '/api/workspaces/4/ai/actions/31/', 'POST'))
})

it('sends an attached file with the question and reports what Zuri made of it', async () => {
  const fetchMock = mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
    '/api/workspaces/4/files/': { file: { id: 9, original_name: 'quarterly.pdf' } },
    '/api/workspaces/4/ai/chat/': {
      answer: 'Revenue rose 4%.',
      document: { name: 'quarterly.pdf', ok: true, redacted: { EMAIL: 2 }, truncated: false },
    },
  })

  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)

  const picker = await screen.findByLabelText('Attach a document for Zuri to read')
  const input = screen.getByLabelText('Message to Zuri')
  expect(picker.closest('.ai-chat-input-shell')).toBe(input.closest('.ai-chat-input-shell'))
  expect(input.closest('.ai-chat-input-shell')).not.toBeNull()
  fireEvent.change(picker, { target: { files: [new File(['x'], 'quarterly.pdf', { type: 'application/pdf' })] } })

  // The chip confirms the upload landed before the user commits to sending.
  expect(await screen.findByText('quarterly.pdf')).toBeInTheDocument()

  // A file on its own is a complete request, so the send button is live with an
  // empty box and the question is filled in for the model.
  expect(screen.getByRole('button', { name: 'Send message' })).toBeEnabled()
  fireEvent.submit(input.closest('form'))

  expect(
    await screen.findByText('Read quarterly.pdf. 2 pieces of personal data replaced with placeholders.'),
  ).toBeInTheDocument()
  expect(await screen.findByText('Revenue rose 4%.')).toBeInTheDocument()
  expect(await screen.findByText('Summarise quarterly.pdf')).toBeInTheDocument()

  const [, init] = expectRequest(fetchMock, '/api/workspaces/4/ai/chat/', 'POST')
  expect(JSON.parse(init.body)).toMatchObject({ message: 'Summarise quarterly.pdf', file_id: 9 })
  // Cleared once the turn succeeds, so the next question is not about the file.
  expect(screen.queryByRole('button', { name: 'Remove quarterly.pdf' })).not.toBeInTheDocument()
})

it('keeps the attachment when the turn fails so it can be retried', async () => {
  mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
    '/api/workspaces/4/files/': { file: { id: 9, original_name: 'quarterly.pdf' } },
    '/api/workspaces/4/ai/chat/': { status: 503, body: { error: 'Zuri is unavailable.' } },
  })

  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)

  const picker = await screen.findByLabelText('Attach a document for Zuri to read')
  fireEvent.change(picker, { target: { files: [new File(['x'], 'quarterly.pdf', { type: 'application/pdf' })] } })
  expect(await screen.findByText('quarterly.pdf')).toBeInTheDocument()

  const input = screen.getByLabelText('Message to Zuri')
  fireEvent.submit(input.closest('form'))

  expect(await screen.findByRole('alert')).toHaveTextContent('Zuri is unavailable.')
  expect(screen.getAllByText('quarterly.pdf').length).toBeGreaterThan(0)
})

it('confirms a proposed list in one step and accounts for every entry', async () => {
  const fetchMock = mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
    '/api/workspaces/4/ai/chat/': {
      answer: 'I prepared three tasks for your confirmation.',
      pending_actions: [
        { id: 7, kind: 'task.create', summary: 'Create task "Write the brief"', status: 'pending' },
        { id: 8, kind: 'task.create', summary: 'Create task "Book the venue"', status: 'pending' },
        { id: 9, kind: 'task.create', summary: 'Create task "Send the invites"', status: 'pending' },
      ],
    },
    '/api/workspaces/4/ai/actions/batch/': { results: [
      { id: 7, ok: true, action: { id: 7, summary: 'Create task "Write the brief"', status: 'executed' } },
      { id: 8, ok: true, action: { id: 8, summary: 'Create task "Book the venue"', status: 'executed' } },
      { id: 9, ok: true, action: { id: 9, summary: 'Create task "Send the invites"', status: 'executed' } },
    ] },
  })

  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} onMinimize={vi.fn()} />)
  const input = await screen.findByLabelText('Message to Zuri')
  fireEvent.change(input, { target: { value: 'Add my three launch tasks.' } })
  fireEvent.submit(input.closest('form'))

  // The whole list is offered at once rather than one entry per round trip.
  expect(await screen.findByText('Create task "Write the brief"')).toBeInTheDocument()
  expect(screen.getByText('3 proposed actions')).toBeInTheDocument()
  expect(window.localStorage.getItem('workspace-ai-action:4')).toContain('Send the invites')

  fireEvent.click(screen.getByRole('button', { name: /Confirm all/ }))

  expect(await screen.findByText(/Done\. 3 actions:/)).toBeInTheDocument()
  expect(screen.getByText(/Write the brief/)).toBeInTheDocument()
  const [, decided] = expectRequest(fetchMock, '/api/workspaces/4/ai/actions/batch/', 'POST')
  expect(JSON.parse(decided.body)).toEqual({ decision: 'confirm', ids: [7, 8, 9] })

  await waitFor(() => expect(screen.queryByText('3 proposed actions')).not.toBeInTheDocument())
  expect(window.localStorage.getItem('workspace-ai-action:4')).toBeNull()
})

it('keeps the entries that failed out of the cleared list and reports them', async () => {
  mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
    '/api/workspaces/4/ai/chat/': {
      answer: 'I prepared two tasks for your confirmation.',
      pending_actions: [
        { id: 7, kind: 'task.create', summary: 'Create task "Keep this one"', status: 'pending' },
        { id: 8, kind: 'task.create', summary: 'Create task "Rejected one"', status: 'pending' },
      ],
    },
    '/api/workspaces/4/ai/actions/batch/': { results: [
      { id: 7, ok: true, action: { id: 7, summary: 'Create task "Keep this one"', status: 'executed' } },
      { id: 8, ok: false, error: 'You do not have permission to create tasks.' },
    ] },
  })

  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} onMinimize={vi.fn()} />)
  const input = await screen.findByLabelText('Message to Zuri')
  fireEvent.change(input, { target: { value: 'Add two tasks.' } })
  fireEvent.submit(input.closest('form'))

  expect(await screen.findByText('Create task "Keep this one"')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: /Confirm all/ }))

  expect(await screen.findByText(/Done\. 1 of 2 actions:/)).toBeInTheDocument()
  expect(await screen.findByRole('alert')).toHaveTextContent('You do not have permission to create tasks.')
})

it('renders Zuri\'s markdown as text rather than showing the markers', async () => {
  mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
  })
  window.localStorage.setItem('workspace-ai-chat:4', JSON.stringify([
    { role: 'assistant', content: 'Two are overdue:\n\n### The project tasks\n1. **Design UI** — 18 Sep\n2. **create website UI** — 1 Oct' },
  ]))

  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} onMinimize={vi.fn()} />)

  const heading = await screen.findByRole('heading', { name: 'The project tasks' })
  expect(heading.tagName).toBe('H3')
  expect(screen.getByText('Design UI').tagName).toBe('STRONG')
  const bubble = screen.getByText('Two are overdue:').closest('.ai-chat-bubble')
  expect(bubble).toHaveClass('is-rich')
  // The markers themselves are gone from what the reader sees, and the two
  // lines became a real list.
  expect(bubble.textContent).not.toContain('**')
  expect(bubble.querySelector('ol')).not.toBeNull()
  expect(bubble.querySelectorAll('ol li')).toHaveLength(2)
})

it('leaves the reader\'s own turn as the text they typed', async () => {
  mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
  })
  window.localStorage.setItem('workspace-ai-chat:4', JSON.stringify([
    { role: 'user', content: 'Move **everything** in Daily Operation TIJHA back two weeks' },
  ]))

  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} onMinimize={vi.fn()} />)

  const bubble = (await screen.findByText(/Daily Operation TIJHA/)).closest('.ai-chat-bubble')
  expect(bubble.textContent).toBe('Move **everything** in Daily Operation TIJHA back two weeks')
  expect(bubble.querySelector('strong')).toBeNull()
})

it('offers the conversation a page of its own', async () => {
  mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
  })
  const onExpand = vi.fn()

  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} onMinimize={vi.fn()} onExpand={onExpand} />)

  fireEvent.click(await zuriControl('Expand Zuri'))

  expect(onExpand).toHaveBeenCalledTimes(1)
})

it('carries the same conversation onto the Zuri page', async () => {
  mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
  })
  window.localStorage.setItem('workspace-ai-chat:4', JSON.stringify([
    { role: 'user', content: 'What needs my attention?' },
    { role: 'assistant', content: '**Design UI** is overdue.' },
  ]))

  render(<AssistantPage workspaceId={4} />)

  expect(await screen.findByRole('heading', { name: 'Zuri' })).toBeInTheDocument()
  expect(screen.getByText('What needs my attention?')).toBeInTheDocument()
  expect(screen.getByText('Design UI').tagName).toBe('STRONG')
  // The page owns the composer, the same one the dock shows.
  const input = screen.getByLabelText('Message to Zuri')
  expect(input.closest('.ai-chat-composer')).not.toBeNull()
  expect((await zuriControl('Clear conversation')).hasAttribute('data-disabled')).toBe(false)
  await userEvent.keyboard('{Escape}')
})

it('stays open when the user clicks somewhere else in the app', async () => {
  // The dock is a non-modal Radix dialog, and non-modal still dismisses on any
  // outside interaction - so clicking a nav tab closed the assistant outright.
  mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
  })
  const onClose = vi.fn()

  render(
    <>
      <button type="button">My tasks</button>
      <AssistantFlyout workspaceId={4} onClose={onClose} onMinimize={vi.fn()} />
    </>,
  )
  await screen.findByRole('button', { name: 'Zuri options' })

  const navTab = screen.getByRole('button', { name: 'My tasks' })
  // A click outside is a pointerdown followed by a click; Radix listens for
  // both, and attaches its listener a tick after mount.
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
  fireEvent.pointerDown(navTab, { button: 0 })
  fireEvent.click(navTab)
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })

  expect(onClose).not.toHaveBeenCalled()
  expect(await screen.findByRole('button', { name: 'Zuri options' })).toBeInTheDocument()
})

it('still closes the assistant on Escape', async () => {
  mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
  })
  const onClose = vi.fn()

  render(<AssistantFlyout workspaceId={4} onClose={onClose} onMinimize={vi.fn()} />)
  await screen.findByRole('button', { name: 'Zuri options' })

  // Escape is read by Radix off the dialog's own document, which in this
  // environment is not the stub bound to the global `document`.
  fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' })

  await waitFor(() => expect(onClose).toHaveBeenCalled())
})

it('clears the stored transcript and any waiting proposal after a confirmation', async () => {
  mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
  })
  window.localStorage.setItem('workspace-ai-chat:4', JSON.stringify([
    { role: 'user', content: 'Create a task called Launch notes.' },
    { role: 'assistant', content: 'I prepared that action for your confirmation.' },
  ]))
  window.localStorage.setItem('workspace-ai-action:4', JSON.stringify([{
    id: 7,
    kind: 'task.create',
    summary: 'Create task "Launch notes"',
    status: 'pending',
  }]))

  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} onMinimize={vi.fn()} />)

  expect(await screen.findByText('Create a task called Launch notes.')).toBeInTheDocument()
  fireEvent.click(await zuriControl('Clear conversation'))

  // Nothing is wiped until the confirmation is answered.
  const clear = await screen.findByRole('button', { name: 'Clear' })
  expect(window.localStorage.getItem('workspace-ai-chat:4')).toContain('Launch notes')
  expect(screen.getByRole('button', { name: 'Keep' })).toBeInTheDocument()

  fireEvent.click(clear)

  await waitFor(() => expect(screen.queryByText('Create a task called Launch notes.')).not.toBeInTheDocument())
  expect(screen.queryByText('Create task "Launch notes"')).not.toBeInTheDocument()
  expect(screen.getByText('Start a conversation')).toBeInTheDocument()
  expect(window.localStorage.getItem('workspace-ai-chat:4')).toBe('[]')
  expect(window.localStorage.getItem('workspace-ai-action:4')).toBeNull()
  // With nothing left to clear, the control is inert rather than hidden.
  expect((await zuriControl('Clear conversation')).hasAttribute('data-disabled')).toBe(true)
  await userEvent.keyboard('{Escape}')
})

it('keeps the transcript when the clear confirmation is declined', async () => {
  mockApi({
    '/api/workspaces/4/ai/settings/': {
      settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] },
      providers: { openai: true },
    },
  })
  window.localStorage.setItem('workspace-ai-chat:4', JSON.stringify([
    { role: 'user', content: 'Create a task called Launch notes.' },
  ]))

  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} onMinimize={vi.fn()} />)

  expect(await screen.findByText('Create a task called Launch notes.')).toBeInTheDocument()
  fireEvent.click(await zuriControl('Clear conversation'))
  fireEvent.click(await screen.findByRole('button', { name: 'Keep' }))

  await waitFor(() => expect(screen.queryByRole('button', { name: 'Keep' })).not.toBeInTheDocument())
  expect(screen.getByText('Create a task called Launch notes.')).toBeInTheDocument()
  expect(window.localStorage.getItem('workspace-ai-chat:4')).toContain('Launch notes')
})

const uploadedFile = {
  id: 9,
  original_name: 'Quarterly review.pdf',
  mime_type: 'application/pdf',
  size: 2048,
  url: '/api/workspace-files/9/download/',
  uploaded_by: 'Nate Foster',
  created_at: '2026-09-12T10:00:00Z',
}

it('opens an uploaded file inside the app instead of a browser tab', async () => {
  // window.open left the app altogether - on mobile it hands the file to the
  // system browser - so there was nothing to press to come back.
  const openSpy = vi.spyOn(window, 'open').mockImplementation(() => null)
  mockApi({
    '/documents/': { documents: [] },
    '/files/': { files: [uploadedFile] },
    '/members/': { members: [] },
  })

  render(<FilesWorkspaceView workspaceId={4} currentUserId={1} />)
  fireEvent.click(await screen.findByRole('button', { name: /^Quarterly review/ }))

  expect(await screen.findByRole('dialog', { name: 'Preview of Quarterly review.pdf' })).toBeInTheDocument()
  expect(openSpy).not.toHaveBeenCalled()
  openSpy.mockRestore()
})

it('returns to the app from a document, not only to the file list', async () => {
  const onExit = vi.fn()
  mockApi({
    '/documents/5/comments/': { comments: [] },
    '/documents/5/shares/': { shares: [] },
    '/documents/': { documents: [document] },
    '/files/': { files: [] },
    '/members/': { members: [] },
  })

  render(<FilesWorkspaceView workspaceId={4} currentUserId={1} onExit={onExit} exitLabel="Back to Today" />)
  fireEvent.click(await screen.findByRole('button', { name: /^Launch brief/ }))
  await screen.findByDisplayValue('Launch brief')

  // The editor's own control still reaches the file list, so the way back to the
  // app has to be a second, separate control.
  expect(screen.getByRole('button', { name: 'All files' })).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Back to Today' }))

  expect(onExit).toHaveBeenCalledTimes(1)
})

const settingsOnly = { '/api/workspaces/4/ai/settings/': { settings: { ai_default_provider: 'openai', ai_enabled_providers: ['openai'] }, providers: { openai: true } } }

it('starts a new chat and keeps the old one in history', async () => {
  window.localStorage.setItem('workspace-ai-chat:4', JSON.stringify([
    { role: 'user', content: 'What is due Friday?' },
    { role: 'assistant', content: 'Two tasks.' },
  ]))
  mockApi(settingsOnly)
  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)

  expect(await screen.findByText('What is due Friday?')).toBeInTheDocument()
  fireEvent.click(await zuriControl('New chat'))
  expect(screen.queryByText('What is due Friday?')).not.toBeInTheDocument()
  expect(screen.getByText('Start a conversation')).toBeInTheDocument()

  fireEvent.click(await zuriControl('Chat history'))
  fireEvent.click(await screen.findByRole('button', { name: /^What is due Friday\?/ }))
  expect(await screen.findByText('Two tasks.')).toBeInTheDocument()
})

it('files past chats into folders and lists them by folder', async () => {
  window.localStorage.setItem('workspace-ai-chat:4', JSON.stringify([{ role: 'user', content: 'Plan the launch' }, { role: 'assistant', content: 'Here it is.' }]))
  mockApi(settingsOnly)
  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)

  await screen.findByText('Plan the launch')
  fireEvent.click(await zuriControl('Chat history'))
  fireEvent.change(screen.getByLabelText('New folder name'), { target: { value: 'Website project' } })
  fireEvent.click(screen.getByRole('button', { name: /Add folder/ }))
  // The chat on screen is filed under the folder, then a new chat archives it there.
  fireEvent.change(screen.getByLabelText("This chat's folder"), { target: { value: 'Website project' } })
  fireEvent.click(screen.getByRole('button', { name: 'Back to chat' }))
  fireEvent.click(await zuriControl('New chat'))
  fireEvent.click(await zuriControl('Chat history'))

  fireEvent.click(screen.getByRole('button', { name: 'Unfiled' }))
  expect(screen.getByText('No chats in this folder.')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Website project' }))
  expect(screen.getByText('Plan the launch')).toBeInTheDocument()
  expect(JSON.parse(window.localStorage.getItem('workspace-ai-archive:4'))[0].folder).toBe('Website project')

  // Deleting the folder keeps the chat, which goes back to Unfiled.
  fireEvent.click(screen.getByRole('button', { name: 'Delete folder Website project' }))
  fireEvent.click(screen.getByRole('button', { name: 'All' }))
  expect(screen.getByText('Plan the launch')).toBeInTheDocument()
  expect(JSON.parse(window.localStorage.getItem('workspace-ai-archive:4'))[0].folder).toBe('')
})

it('keeps the file attached for the next batch when Zuri offers one', async () => {
  const fetchMock = mockApi({
    ...settingsOnly,
    '/api/workspaces/4/files/': { file: { id: 9, original_name: 'plan.docx', url: '' } },
    '/api/workspaces/4/ai/chat/': { answer: 'Here are the first 50. 7 are left; reply "continue" for the next batch.', pending_actions: [], dropped: 0 },
  })
  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)

  fireEvent.change(await screen.findByLabelText('Attach a document for Zuri to read'), { target: { files: [new File(['x'], 'plan.docx')] } })
  expect(await screen.findByRole('button', { name: 'Remove plan.docx' })).toBeInTheDocument()
  const input = screen.getByLabelText('Message to Zuri')
  fireEvent.change(input, { target: { value: 'Pull all tasks' } })
  fireEvent.submit(input.closest('form'))

  await waitFor(() => expect(screen.getByLabelText('Message to Zuri')).toHaveValue('continue'))
  expect(screen.getByRole('button', { name: 'Remove plan.docx' })).toBeInTheDocument()
  expectRequest(fetchMock, '/api/workspaces/4/ai/chat/', 'POST')
})

it('merges this browser\'s chats into the server copy once, then lets the server win', async () => {
  window.localStorage.setItem('workspace-ai-archive:4', JSON.stringify([
    { id: 'local1', title: 'Old local chat', folder: '', updatedAt: '', turns: [{ role: 'user', content: 'from this browser' }] },
  ]))
  const fetchMock = mockApi({
    ...settingsOnly,
    '/api/workspaces/4/ai/library/': {
      chats: [{ id: 'srv1', title: 'Saved on another device', folder: '', updatedAt: '', turns: [{ role: 'user', content: 'from the server' }] }],
      folders: ['Website'],
    },
  })
  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)

  fireEvent.click(await zuriControl('Chat history'))
  expect(await screen.findByText('Saved on another device')).toBeInTheDocument()
  expect(screen.getByText('Old local chat')).toBeInTheDocument()
  // The merged set is written back, and the browser remembers it has synced.
  await waitFor(() => expectRequest(fetchMock, '/api/workspaces/4/ai/library/', 'PATCH'))
  expect(window.localStorage.getItem('workspace-ai-synced:4')).toBe('2')

  fireEvent.change(screen.getByLabelText('Search past chats'), { target: { value: 'from the server' } })
  expect(screen.getByText('Saved on another device')).toBeInTheDocument()
  expect(screen.queryByText('Old local chat')).not.toBeInTheDocument()
})

it('offers to undo a confirmed delete', async () => {
  const fetchMock = mockApi({
    ...settingsOnly,
    '/api/workspaces/4/ai/chat/': {
      answer: 'Removing it.',
      pending_actions: [{ id: 31, kind: 'task.delete', summary: 'Permanently delete task "Old".', status: 'pending' }],
    },
    '/api/workspaces/4/ai/actions/31/': { action: { id: 31, kind: 'task.delete', summary: 'Permanently delete task "Old".', status: 'executed', result: { restore: { title: 'Old' } } } },
  })
  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)

  const input = await screen.findByLabelText('Message to Zuri')
  fireEvent.change(input, { target: { value: 'Delete Old' } })
  fireEvent.submit(input.closest('form'))
  fireEvent.click(await screen.findByRole('button', { name: /Delete permanently/ }))

  expect(await screen.findByText(/Deleted "Old"/)).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Undo' }))
  expect(await screen.findByText(/Restored 1 task/)).toBeInTheDocument()
  const undoCall = fetchMock.mock.calls.find(([url, init = {}]) => String(url).includes('/ai/actions/31/') && String(init.body || '').includes('undo'))
  expect(undoCall).toBeTruthy()
})

it('attaches a screenshot pasted into the Zuri message box so it is sent as a picture', async () => {
  const fetchMock = mockApi({
    ...settingsOnly,
    '/api/workspaces/4/files/': { file: { id: 9, original_name: 'Screenshot 2026-10-06 15.30.12.png', url: '/api/workspace-files/9/download/' } },
  })
  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)
  const box = await screen.findByLabelText('Message to Zuri')

  // Text on the clipboard is left to the browser.
  const textPaste = new Event('paste', { bubbles: true, cancelable: true })
  Object.defineProperty(textPaste, 'clipboardData', { value: { files: [] } })
  box.dispatchEvent(textPaste)
  expect(textPaste.defaultPrevented).toBe(false)

  const imagePaste = new Event('paste', { bubbles: true, cancelable: true })
  Object.defineProperty(imagePaste, 'clipboardData', { value: { files: [new File(['x'], 'image.png', { type: 'image/png' })] } })
  box.dispatchEvent(imagePaste)
  expect(imagePaste.defaultPrevented).toBe(true)

  expect(await screen.findByText(/sent to the AI provider as a picture, and is not redacted/)).toBeInTheDocument()
  const [, init] = expectRequest(fetchMock, '/api/workspaces/4/files/', 'POST')
  expect(init.body.get('file').name).toMatch(/^Screenshot \d{4}-\d{2}-\d{2} \d{2}\.\d{2}\.\d{2}\.png$/)
})

it('shows how much space uploads use and sorts files by name or size', async () => {
  mockApi({
    '/documents/': { documents: [] },
    '/files/': { files: [
      { id: 1, original_name: 'small.txt', size: 2048, created_at: '2026-11-01T10:00:00Z', uploaded_by: 'Nate' },
      { id: 2, original_name: 'big.pdf', size: 3 * 1048576, created_at: '2026-11-02T10:00:00Z', uploaded_by: 'Nate' },
      { id: 3, original_name: 'alpha.docx', size: 10240, created_at: '2026-11-03T10:00:00Z', uploaded_by: 'Nate' },
    ] },
    '/members/': { members: [] },
  })
  const { container } = render(<FilesWorkspaceView workspaceId={4} currentUserId={1} />)

  // 2 KB + 3 MB + 10 KB, in the unit a reader can use.
  expect(await screen.findByText('Uploads use 3.0 MB')).toBeInTheDocument()
  const names = () => [...container.querySelectorAll('.files-thumbnail-tile strong')].map(node => node.textContent)
  expect(names()).toEqual(['alpha.docx', 'big.pdf', 'small.txt'])

  fireEvent.change(screen.getByRole('combobox', { name: 'Sort files' }), { target: { value: 'size' } })
  expect(names()).toEqual(['big.pdf', 'alpha.docx', 'small.txt'])
  fireEvent.change(screen.getByRole('combobox', { name: 'Sort files' }), { target: { value: 'name' } })
  expect(names()).toEqual(['alpha.docx', 'big.pdf', 'small.txt'])
})

it('copies your message and Zuri\'s reply', async () => {
  const writeText = vi.fn().mockResolvedValue()
  vi.stubGlobal('navigator', { ...window.navigator, clipboard: { writeText } })
  mockApi(settingsOnly)
  window.localStorage.setItem('workspace-ai-chat:4', JSON.stringify([
    { role: 'user', content: 'List the buckets' },
    { role: 'assistant', content: '**General** and Publicity.' },
  ]))
  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)

  fireEvent.click(await screen.findByRole('button', { name: 'Copy your message' }))
  await waitFor(() => expect(writeText).toHaveBeenCalledWith('List the buckets'))
  fireEvent.click(screen.getByRole('button', { name: "Copy Zuri's reply" }))
  await waitFor(() => expect(writeText).toHaveBeenCalledWith('**General** and Publicity.'))
  expect(await screen.findAllByRole('button', { name: 'Copied' })).toHaveLength(2)
})

it('asks the app to reload once a change is confirmed', async () => {
  const changed = vi.fn()
  window.addEventListener('workspace:data-changed', changed)
  mockApi({
    ...settingsOnly,
    '/api/workspaces/4/ai/chat/': { answer: 'Ready.', pending_actions: [{ id: 7, kind: 'workstream.update', summary: 'Rename workstream "A" to "B"', status: 'pending' }] },
    '/api/workspaces/4/ai/actions/7/': { action: { id: 7, kind: 'workstream.update', summary: 'Rename workstream "A" to "B"', status: 'executed' } },
  })
  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)
  const input = await screen.findByLabelText('Message to Zuri')
  fireEvent.change(input, { target: { value: 'Rename A to B' } })
  fireEvent.submit(input.closest('form'))
  fireEvent.click(await screen.findByRole('button', { name: /^Confirm$/ }))

  await waitFor(() => expect(changed).toHaveBeenCalledTimes(1))
  window.removeEventListener('workspace:data-changed', changed)
})

const grouped = [
  { id: 1, kind: 'task.update', summary: 'Update task "One" (assignee: Greg)', status: 'pending', group: 'Greg' },
  { id: 2, kind: 'task.update', summary: 'Update task "Two" (assignee: Greg)', status: 'pending', group: 'Greg' },
  { id: 3, kind: 'task.update', summary: 'Update task "Three" (assignee: Dana)', status: 'pending', group: 'Dana' },
]

async function proposeToZuri(routes) {
  const fetchMock = mockApi({ ...settingsOnly, '/api/workspaces/4/ai/chat/': { answer: 'Ready.', pending_actions: grouped }, ...routes })
  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)
  const input = await screen.findByLabelText('Message to Zuri')
  fireEvent.change(input, { target: { value: 'Assign them' } })
  fireEvent.submit(input.closest('form'))
  await screen.findByText('3 proposed actions')
  return fetchMock
}

it('confirms only what is ticked and keeps the rest waiting', async () => {
  const fetchMock = await proposeToZuri({
    '/api/workspaces/4/ai/actions/3/': { action: { id: 3, kind: 'task.update', summary: grouped[2].summary, status: 'executed', result: { undo: {} } } },
  })

  // Unticking a person takes all of their changes out.
  fireEvent.click(screen.getByRole('checkbox', { name: 'Greg (2)' }))
  fireEvent.click(screen.getByRole('button', { name: /Confirm 1 selected/ }))

  expect(await screen.findByText(/Done\. Update task "Three"/)).toBeInTheDocument()
  expectRequest(fetchMock, '/api/workspaces/4/ai/actions/3/', 'POST')
  expect(screen.getByText('2 proposed actions')).toBeInTheDocument()
})

it('cannot confirm an empty selection', async () => {
  await proposeToZuri({})
  for (const name of ['Greg (2)', 'Dana (1)']) fireEvent.click(screen.getByRole('checkbox', { name }))

  expect(screen.getByRole('button', { name: /Confirm 0 selected/ })).toBeDisabled()
})

it('offers to undo confirmed edits, and still does after the window is reopened', async () => {
  const done = grouped.map(entry => ({ id: entry.id, ok: true, action: { ...entry, status: 'executed', result: { undo: {} } } }))
  const fetchMock = await proposeToZuri({ '/api/workspaces/4/ai/actions/batch/': { results: done } })
  fireEvent.click(screen.getByRole('button', { name: /Confirm all/ }))
  expect(await screen.findByText('3 changes applied. You can undo them for 24 hours.')).toBeInTheDocument()

  cleanup()
  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)
  fireEvent.click(await screen.findByRole('button', { name: 'Undo' }))

  expect(await screen.findByText(/Undone\. 3 changes:/)).toBeInTheDocument()
  expect(fetchMock.mock.calls.some(([, init = {}]) => String(init.body || '').includes('"decision":"undo"'))).toBe(true)
  expect(screen.queryByRole('button', { name: 'Undo' })).not.toBeInTheDocument()
})

// Answers the chat request with a stream the test writes to, line by line.
function streamingZuri() {
  const routes = mockApi(settingsOnly)
  const encoder = new TextEncoder()
  let controller
  const body = new ReadableStream({ start: opened => { controller = opened } })
  vi.stubGlobal('fetch', vi.fn((url, init) => (String(url).includes('/ai/chat/')
    ? Promise.resolve({ ok: true, status: 200, headers: { get: () => 'application/x-ndjson' }, body })
    : routes(url, init))))
  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)
  return {
    send: async event => { await act(async () => { controller.enqueue(encoder.encode(`${JSON.stringify(event)}\n`)) }) },
    end: async () => { await act(async () => { controller.close() }) },
    ask: async () => {
      const input = await screen.findByLabelText('Message to Zuri')
      fireEvent.change(input, { target: { value: 'Plan it' } })
      await act(async () => { fireEvent.submit(input.closest('form')) })
    },
  }
}

it('shows the reply as it is written, then files the finished one', async () => {
  const zuri = streamingZuri()
  await zuri.ask()
  await zuri.send({ type: 'delta', text: 'Here is **the' })
  await zuri.send({ type: 'delta', text: ' plan**' })

  expect(await screen.findByText('the plan')).toBeInTheDocument()
  expect(screen.getByText('Zuri is replying')).toBeInTheDocument()
  expect(screen.queryByText('Thinking...')).not.toBeInTheDocument()

  await zuri.send({ type: 'done', answer: 'Here is **the plan** in full.', pending_actions: [{ id: 5, kind: 'task.create', summary: 'Create task "A"', status: 'pending' }] })

  expect(await screen.findByText(/in full/)).toBeInTheDocument()
  expect(screen.queryByText('Zuri is replying')).not.toBeInTheDocument()
  expect(screen.getByText('Create task "A"')).toBeInTheDocument()
  expect(window.localStorage.getItem('workspace-ai-chat:4')).toContain('in full')
})

it('says so when the stream stops before Zuri has finished', async () => {
  const zuri = streamingZuri()
  await zuri.ask()
  await zuri.send({ type: 'delta', text: 'Half of an ans' })
  await zuri.end()

  expect(await screen.findByRole('alert')).toHaveTextContent('The connection dropped before Zuri finished.')
  expect(screen.queryByText('Half of an ans')).not.toBeInTheDocument()
})

it('shows an error that arrives in the stream', async () => {
  const zuri = streamingZuri()
  await zuri.ask()
  await zuri.send({ type: 'error', error: 'AI service unavailable.' })

  expect(await screen.findByRole('alert')).toHaveTextContent('AI service unavailable.')
})

it('searches the web only while the switch is on, and says what happened', async () => {
  const fetchMock = mockApi({
    ...settingsOnly,
    '/api/workspaces/4/ai/chat/': { answer: 'Found two.', web_search: { ok: true, sources: [{ title: 'A' }, { title: 'B' }] } },
  })
  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)
  const input = await screen.findByLabelText('Message to Zuri')
  const web = screen.getByRole('button', { name: 'Web search' })
  expect(web).toHaveAttribute('aria-pressed', 'false')
  // Everything for the message sits in one box, send included.
  expect(screen.getByRole('button', { name: 'Send message' }).closest('.ai-chat-input-shell')).toBe(input.closest('.ai-chat-input-shell'))

  fireEvent.click(web)
  expect(web).toHaveAttribute('aria-pressed', 'true')
  expect(screen.getByText(/Web search is on/)).toBeInTheDocument()
  fireEvent.change(input, { target: { value: 'Find venues' } })
  fireEvent.submit(input.closest('form'))

  expect(await screen.findByText('Searched the web: 2 sources.')).toBeInTheDocument()
  const [, sent] = expectRequest(fetchMock, '/api/workspaces/4/ai/chat/', 'POST')
  expect(JSON.parse(sent.body).web_search).toBe(true)
})

it('says why a web search did not work', async () => {
  mockApi({ ...settingsOnly, '/api/workspaces/4/ai/chat/': { answer: 'No results.', web_search: { ok: false, reason: 'Not enough credit.' } } })
  render(<AssistantFlyout workspaceId={4} onClose={vi.fn()} />)
  const input = await screen.findByLabelText('Message to Zuri')
  fireEvent.change(input, { target: { value: 'Find venues' } })
  fireEvent.submit(input.closest('form'))

  expect(await screen.findByText('Web search did not work: Not enough credit.')).toBeInTheDocument()
})
