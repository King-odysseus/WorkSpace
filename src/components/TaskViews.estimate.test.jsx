import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { TaskDetailDrawer } from './TaskViews.jsx'
import { expectRequest, mockApi } from '../test/setup-tests.jsx'

const members = [
  { id: 1, first_name: 'Osemeke', last_name: '', email: 'o@example.com' },
  { id: 2, first_name: 'Anthony', last_name: '', email: 'a@example.com' },
]
const task = { id: 5, title: 'Confirm the date', status: 'todo', priority: 'normal', assignee_ids: [1], supporters: [2], estimate_minutes: 90, can_edit: true }

async function openTask(extra = {}) {
  const fetchMock = mockApi({
    '/api/tasks/5/comments/': { comments: [] },
    '/api/tasks/5/subtasks/': { subtasks: [] },
    '/api/tasks/5/attachments/': { attachments: [] },
    '/api/tasks/5/': { task: { ...task } },
    '/milestones/': { milestones: [] },
    '/tasks/?': { tasks: [] },
  })
  render(<TaskDetailDrawer task={{ ...task, ...extra }} workspaceId={4} members={members} canManageTasks onClose={vi.fn()} onTaskUpdated={vi.fn()} />)
  await screen.findByLabelText('Time estimate (hours)')
  return fetchMock
}

const save = async fetchMock => {
  fireEvent.click(screen.getByRole('button', { name: /Save changes/ }))
  await waitFor(() => expectRequest(fetchMock, '/api/tasks/5/', 'PATCH'))
  return JSON.parse(expectRequest(fetchMock, '/api/tasks/5/', 'PATCH')[1].body)
}

it('shows the time estimate and who is assisting', async () => {
  await openTask()

  expect(screen.getByLabelText('Time estimate (hours)')).toHaveValue(1.5)
  expect(screen.getByRole('button', { name: 'Choose assistants. Selected: Anthony' })).toBeInTheDocument()
})

it('saves a changed estimate and leaves untouched assistants alone', async () => {
  const fetchMock = await openTask()
  fireEvent.change(screen.getByLabelText('Time estimate (hours)'), { target: { value: '2.25' } })
  const sent = await save(fetchMock)

  expect(sent.estimate_minutes).toBe(135)
  expect(sent).not.toHaveProperty('supporter_ids')
})

it('clears an estimate and sends nothing about it when unchanged', async () => {
  const fetchMock = await openTask()
  fireEvent.change(screen.getByLabelText('Time estimate (hours)'), { target: { value: '' } })
  expect((await save(fetchMock)).estimate_minutes).toBeNull()
})
