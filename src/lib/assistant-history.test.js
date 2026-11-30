import { afterEach, expect, it, vi } from 'vitest'
import { mockApi } from '../test/setup-tests.jsx'
import {
  appendTurn, deleteChat, loadChats, moveChat, openChat, readAssistantState, saveChats, setPending, startNewChat,
} from './assistant-history.js'

afterEach(() => window.localStorage.clear())

const LIBRARY = '/api/workspaces/4/ai/library/'
const say = (content, role = 'user') => ({ role, content })
const ask = text => {
  const { chatId } = readAssistantState(4)
  appendTurn(4, chatId, say(text))
  return chatId
}
const patches = fetchMock => fetchMock.mock.calls
  .filter(([url, init = {}]) => url === LIBRARY && init.method === 'PATCH')
  .map(([, init]) => JSON.parse(init.body))

it('lists and saves the open chat from its first message', async () => {
  const fetchMock = mockApi({ [LIBRARY]: {} })
  const id = ask('Plan the week')
  await saveChats(4)

  expect(readAssistantState(4).archive.map(chat => chat.id)).toEqual([id])
  expect(patches(fetchMock).at(-1).upsert[0]).toMatchObject({ id, title: 'Plan the week' })
  expect(window.localStorage.getItem('workspace-ai-unsaved:4')).toBeNull()
})

it('keeps far more than twenty messages', () => {
  mockApi({ [LIBRARY]: {} })
  for (let index = 0; index < 60; index += 1) ask(`message ${index}`)

  expect(readAssistantState(4).turns).toHaveLength(60)
  expect(readAssistantState(4).archive[0].turns).toHaveLength(60)
})

it('says a chat is unsaved when the server refuses it, and keeps it', async () => {
  mockApi({ [LIBRARY]: { status: 500 } })
  const id = ask('Do not lose me')
  await saveChats(4)

  expect(readAssistantState(4).unsaved).toBe(true)

  // The next visit reads a server that never received it.
  mockApi({ [LIBRARY]: { owner: 1, chats: [], folders: [] } })
  startNewChat(4)
  await loadChats(4)
  expect(readAssistantState(4).archive.map(chat => chat.id)).toContain(id)

  const fetchMock = mockApi({ [LIBRARY]: {} })
  await saveChats(4)
  expect(patches(fetchMock).flatMap(body => body.upsert.map(chat => chat.id))).toContain(id)
  expect(readAssistantState(4).unsaved).toBe(false)
})

it('keeps an unsaved folder move over the server copy of the same age', async () => {
  mockApi({ [LIBRARY]: { status: 500 } })
  const id = ask('File me')
  const [chat] = readAssistantState(4).archive
  moveChat(4, id, 'Operations')
  await saveChats(4)

  mockApi({ [LIBRARY]: { owner: 1, chats: [{ ...chat, folder: '' }], folders: ['Operations'] } })
  await loadChats(4)

  expect(readAssistantState(4).archive[0].folder).toBe('Operations')
})

it('files a late answer against the chat that asked, not the one on screen', () => {
  mockApi({ [LIBRARY]: {} })
  const asking = ask('First question')
  startNewChat(4)
  ask('Second question')
  appendTurn(4, asking, say('First answer', 'assistant'))

  expect(readAssistantState(4).turns.map(turn => turn.content)).toEqual(['Second question'])
  openChat(4, asking)
  expect(readAssistantState(4).turns.map(turn => turn.content)).toEqual(['First question', 'First answer'])
})

it('does not bring a deleted chat back when its answer arrives', () => {
  mockApi({ [LIBRARY]: {} })
  const id = ask('Delete me')
  deleteChat(4, id)
  appendTurn(4, id, say('Too late', 'assistant'))

  expect(readAssistantState(4).archive).toEqual([])
})

it('keeps unanswered proposals with their chat while another is open', () => {
  mockApi({ [LIBRARY]: {} })
  const first = ask('Make a task')
  setPending(4, first, [{ id: 7, status: 'pending', summary: 'Create task "A"' }])
  startNewChat(4)
  expect(readAssistantState(4).pending).toEqual([])

  openChat(4, first)
  expect(readAssistantState(4).pending.map(entry => entry.id)).toEqual([7])
})

it('does not show one person the chats another left in the same browser', async () => {
  mockApi({ [LIBRARY]: { owner: 1, chats: [], folders: [] } })
  await loadChats(4)
  ask('Private to the first person')
  await saveChats(4)

  mockApi({ [LIBRARY]: { owner: 2, chats: [], folders: [] } })
  await loadChats(4)

  expect(readAssistantState(4).turns).toEqual([])
  expect(readAssistantState(4).archive).toEqual([])
})

it('still works when the browser refuses to store anything', () => {
  mockApi({ [LIBRARY]: {} })
  const refuse = vi.spyOn(window.localStorage, 'setItem').mockImplementation(() => { throw new Error('full') })
  const { chatId } = readAssistantState(9)
  appendTurn(9, chatId, say('Hello'))

  expect(readAssistantState(9).turns.map(turn => turn.content)).toEqual(['Hello'])
  refuse.mockRestore()
})
