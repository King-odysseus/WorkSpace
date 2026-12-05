import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { beforeEach, expect, it, vi } from 'vitest'
import { mockApi } from './test/setup-tests.jsx'

beforeEach(() => {
  vi.resetModules()
  window.localStorage.removeItem('workspace-last-page')
  window.history.replaceState(null, '', window.location.pathname)
})

const session = {
  user: {
    id: 7,
    email: 'nate@example.com',
    first_name: 'Nate',
    last_name: 'Foster',
    default_workspace_id: 1,
    workspaces: [{ id: 1, name: 'Northstar', role: 'owner', permissions: [] }],
  },
}

const activityCreatedAt = new Date(2026, 8, 14, 10, 44).toISOString()
const activityNotification = {
  id: 18,
  kind: 'deployment',
  title: 'Deployment finished',
  body: 'The production build is live.',
  target_type: 'workspace',
  target_id: '1',
  group_key: 'workspace:1',
  read: false,
  created_at: activityCreatedAt,
}

const readActivityNotification = {
  id: 21,
  kind: 'weekly_summary',
  title: 'Weekly summary ready',
  body: 'Your workspace report is available.',
  target_type: 'workspace',
  target_id: '1',
  group_key: 'workspace:1',
  read: true,
  created_at: new Date(2026, 8, 13, 9, 30).toISOString(),
}

const chatNotification = {
  id: 19,
  kind: 'direct_message',
  title: 'New direct message',
  body: 'Can you review this?',
  target_type: 'direct_conversation',
  target_id: '9',
  group_key: 'message:41',
  read: false,
  created_at: new Date(2026, 8, 14, 10, 45).toISOString(),
}

const channelNotification = {
  id: 20,
  kind: 'channel_message',
  title: 'New channel message',
  body: 'Launch updates are ready.',
  target_type: 'chat_channel',
  target_id: 'general',
  group_key: 'message:42',
  read: false,
  created_at: new Date(2026, 8, 14, 10, 46).toISOString(),
}

const mountApp = async () => {
  const fetchMock = mockApi({
    '/api/auth/me/': session,
    '/api/tasks/': { tasks: [], pagination: { has_next: false } },
    '/api/workspaces/1/notifications/?exclude_chat=1': {
      notifications: [activityNotification],
      unread_counts: { channel: 1, direct: 1, conversation: 2, activity: 1 },
    },
    '/api/workspaces/1/notifications/?only_conversation=1': {
      notifications: [channelNotification, chatNotification],
      unread_counts: { channel: 1, direct: 1, conversation: 2, activity: 1 },
    },
    '/api/workspaces/1/notifications/?page=': {
      notifications: [activityNotification, readActivityNotification],
      unread_counts: { channel: 1, direct: 1, conversation: 2, activity: 1 },
      summary: {
        unread_count: 1,
        weekly_total: 4,
        categories: { task_updates: 1, messages_mentions: 0, risks_members: 0 },
      },
      pagination: { page: 1, page_size: 7, total_items: 2, total_pages: 1, has_next: false, has_previous: false },
    },
    '/api/workspaces/1/notifications/': { updated: 'all' },
    '/api/workspaces/1/notification-preferences/': {
      preferences: {
        mentions: true,
        direct_messages: true,
        channel_messages: true,
        task_updates: true,
        calendar_reminders: true,
        notification_sound: true,
        notification_sound_name: 'chime',
        notification_volume: 70,
        manager_activity: true,
      },
    },
    '/api/notifications/summary/': { unread_count: 3, latest_unread_id: channelNotification.id },
    '/api/push/public-key/': { configured: false, public_key: '' },
  })
  document.title = 'WorkSpace'
  document.body.innerHTML = '<div id="root"></div>'
  await import('./main.jsx')
  return fetchMock
}

it('separates message alerts from workspace activity across the header and mobile nav', async () => {
  const fetchMock = await mountApp()

  const mobileNav = await screen.findByRole('navigation', { name: 'Primary' }, { timeout: 20000 })
  expect(within(mobileNav).getByRole('button', { name: /Chats/ })).toBeInTheDocument()
  expect(within(mobileNav).getByRole('button', { name: /Channels/ })).toBeInTheDocument()
  expect(within(mobileNav).queryByRole('button', { name: /Planner/ })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Open navigation' })).not.toBeInTheDocument()

  const darkModeButtons = screen.getAllByRole('button', { name: 'Switch to dark mode' })
  expect(darkModeButtons).toHaveLength(1)
  fireEvent.click(darkModeButtons[0])
  expect(document.documentElement).toHaveAttribute('data-theme', 'dark')
  fireEvent.click(screen.getAllByRole('button', { name: 'Switch to light mode' })[0])
  expect(document.documentElement).toHaveAttribute('data-theme', 'light')

  const messageButton = await screen.findByRole('button', { name: 'Open messages' }, { timeout: 20000 })
  expect(await within(messageButton).findByLabelText('2 unread messages')).toBeInTheDocument()

  // The panel lists channel and direct alerts together, newest first, and leaves
  // workspace activity to the bell.
  fireEvent.click(messageButton)
  const alertRows = await screen.findAllByRole(
    'button',
    { name: /^Open New (channel|direct) message$/ },
    { timeout: 20000 },
  )
  expect(alertRows).toHaveLength(2)
  expect(within(alertRows[0]).getByText('New channel message')).toBeInTheDocument()
  expect(within(alertRows[0]).getByText('Launch updates are ready.')).toBeInTheDocument()
  expect(within(alertRows[1]).getByText('New direct message')).toBeInTheDocument()
  expect(within(alertRows[1]).getByText('Can you review this?')).toBeInTheDocument()
  expect(screen.getByText('2 unread')).toBeInTheDocument()
  expect(screen.queryByText('Deployment finished')).not.toBeInTheDocument()
  fireEvent.click(messageButton)

  // The mobile TabBar opens the same Chats page as the sidebar.
  const chatsTab = within(mobileNav).getByRole('button', { name: /Chats/ })
  fireEvent.click(chatsTab)
  await waitFor(() => expect(chatsTab).toHaveAttribute('aria-current', 'page'))
  expect(screen.queryByRole('button', { name: 'Open New direct message' })).not.toBeInTheDocument()

  const bellButton = screen.getByRole('button', { name: 'Open workspace activity notifications' })
  expect(within(bellButton).getByLabelText('1 unread workspace notifications')).toBeInTheDocument()
  expect(fetchMock.mock.calls.some(([url]) => String(url).includes('/notifications/?exclude_chat=1&sort=newest'))).toBe(true)
  fireEvent.click(bellButton)

  const popoutRow = await screen.findByRole('button', { name: 'Open Deployment finished' }, { timeout: 20000 })
  expect(within(popoutRow).getByText('Deployment finished')).toHaveClass('text-xs')
  expect(within(popoutRow).getByText('The production build is live.')).toHaveClass('text-[11px]')
  const popoutTime = within(popoutRow).getByText('14-09-26 10:44')
  expect(popoutTime.tagName).toBe('TIME')
  expect(popoutTime).toHaveAttribute('dateTime', activityCreatedAt)
  expect(screen.queryByText('New direct message')).not.toBeInTheDocument()
  expect(screen.queryByText('New channel message')).not.toBeInTheDocument()

  fireEvent.click(screen.getByRole('button', { name: 'View all workspace activity' }))

  expect(fetchMock.mock.calls.some(([url]) => String(url).includes('/notifications/?page=1&exclude_chat=1&sort=newest'))).toBe(true)
  await screen.findByText('Everything that needs your attention, newest first.')
  await screen.findByText('1 unread · 4 total this week')
  expect(screen.getByRole('button', { name: /^All 2$/ })).toHaveAttribute('aria-pressed', 'true')
  expect(screen.getByRole('button', { name: /^Unread 1$/ })).toHaveAttribute('aria-pressed', 'false')
  expect(screen.getByRole('button', { name: /^Mentions 0$/ })).toBeInTheDocument()
  const historyRow = screen.getByText('Deployment finished').closest('button')
  expect(historyRow).toHaveClass('notification-history-row')
  expect(historyRow).toHaveClass('is-unread')
  expect(historyRow.closest('[data-slot="card"]')).toHaveClass('notification-history')
  expect(historyRow.querySelector('.notification-unread-dot')).toBeInTheDocument()
  expect(within(historyRow).getByText(/deployment/)).toBeInTheDocument()
  expect(historyRow.querySelector('time')).toHaveAttribute('dateTime', activityCreatedAt)
  const readHistoryRow = screen.getByText('Weekly summary ready').closest('button')
  expect(readHistoryRow).toHaveClass('is-read')
  expect(readHistoryRow.querySelector('.notification-unread-dot')).toHaveClass('is-hidden')
  expect(within(readHistoryRow).getByText(/weekly summary/)).toBeInTheDocument()
  expect(screen.getByText('need attention')).toBeInTheDocument()
  expect(screen.getByRole('switch', { name: 'Notification sound' })).toHaveAttribute('aria-checked', 'true')
  expect(screen.queryByText('New direct message')).not.toBeInTheDocument()
  expect(screen.queryByText('New channel message')).not.toBeInTheDocument()

  fireEvent.click(screen.getByRole('button', { name: 'Mark all read' }))
  await waitFor(() =>
    expect(within(bellButton).queryByLabelText('1 unread workspace notifications')).not.toBeInTheDocument(),
  )
  expect(document.title).toBe('WorkSpace')

  fireEvent.click(within(mobileNav).getByRole('button', { name: /Today/ }))
  await screen.findByRole('heading', { name: 'Today' })
  const mobileBell = screen.getByRole('button', { name: 'Open workspace activity' })
  fireEvent.click(mobileBell)
  const mobileViewAll = await screen.findByRole('button', { name: 'View all workspace activity' })
  const mobilePanel = mobileViewAll.closest('.workspace-popup-panel')
  expect(mobilePanel).toHaveClass('absolute', 'right-0', 'top-full')
  expect(mobilePanel.className).not.toContain('fixed')
  expect(mobilePanel.className).not.toContain('left-4')
  expect(mobilePanel.parentElement).toContainElement(mobileBell)

  fireEvent.click(mobileBell)
  await waitFor(() => expect(screen.queryByRole('button', { name: 'View all workspace activity' })).not.toBeInTheDocument())
  fireEvent.click(mobileBell)
  const reopenedViewAll = await screen.findByRole('button', { name: 'View all workspace activity' })

  // The activity sheet is mounted outside the header on phones. Its own
  // mousedown must not dismiss it before the View all click can run.
  fireEvent.mouseDown(reopenedViewAll)
  expect(reopenedViewAll).toBeInTheDocument()
  fireEvent.click(reopenedViewAll)
  await screen.findByText('Everything that needs your attention, newest first.')
}, 60000)

it('drops the header message count when a thread is opened from the alert panel', async () => {
  const fetchMock = await mountApp()
  // The server clears every alert for the thread on the read request, so the
  // list answers differently from then on, which is what the reload has to see.
  const passThrough = fetchMock.getMockImplementation()
  let channelRead = false
  const json = body => ({ ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => body, text: async () => JSON.stringify(body) })
  fetchMock.mockImplementation(async (input, init = {}) => {
    const url = typeof input === 'string' ? input : input.url
    if (init.method === 'PATCH' && url.includes('/api/workspaces/1/notifications/') && JSON.parse(init.body).target_type === 'chat_channel') channelRead = true
    if (url.includes('/chat-messages/') || url.includes('/files/') || url.includes('/documents/')) return json({ messages: [], files: [], documents: [] })
    // Both feeds carry the same workspace-wide totals, and the shell reads the
    // activity feed's first, so each has to report the thread as read.
    const readCounts = { channel: 0, direct: 1, conversation: 1, activity: 1 }
    if (channelRead && url.includes('/notifications/?only_conversation=1')) return json({ notifications: [chatNotification], unread_counts: readCounts })
    if (channelRead && url.includes('/notifications/?exclude_chat=1')) return json({ notifications: [activityNotification], unread_counts: readCounts })
    return passThrough(input, init)
  })

  const messageButton = await screen.findByRole('button', { name: 'Open messages' }, { timeout: 20000 })
  expect(await within(messageButton).findByLabelText('2 unread messages')).toBeInTheDocument()

  fireEvent.click(messageButton)
  fireEvent.click(await screen.findByRole('button', { name: 'Open New channel message' }, { timeout: 20000 }))

  await waitFor(() => {
    const header = screen.getByRole('button', { name: 'Open messages' })
    expect(within(header).getByLabelText('1 unread messages')).toBeInTheDocument()
    expect(within(header).queryByLabelText('2 unread messages')).not.toBeInTheDocument()
  }, { timeout: 20000 })
}, 60000)

it('does not let an older workspace refresh restore notifications after mark all read', async () => {
  const baseFetch = mockApi({
    '/api/auth/me/': session,
    '/api/tasks/': { tasks: [], pagination: { has_next: false } },
    '/api/notifications/summary/': { unread_count: 1, latest_unread_id: activityNotification.id },
    '/api/push/public-key/': { configured: false, public_key: '' },
  })
  const jsonResponse = body => ({
    ok: true,
    status: 200,
    headers: { get: name => (name.toLowerCase() === 'content-type' ? 'application/json' : null) },
    json: async () => body,
    text: async () => JSON.stringify(body),
  })
  let readStarted = false
  const staleNotificationRequests = []
  vi.stubGlobal('fetch', vi.fn((input, init = {}) => {
    const url = String(input)
    const method = String(init.method || 'GET').toUpperCase()
    if (url.includes('/api/workspaces/1/notifications/?') && method === 'GET') {
      if (!readStarted) {
        return new Promise(resolve => {
          staleNotificationRequests.push(() => resolve(baseFetch(input, init)))
        })
      }
      const readCounts = { channel: 1, direct: 1, conversation: 2, activity: 0 }
      return Promise.resolve(jsonResponse(
        url.includes('exclude_chat=1')
          ? { notifications: [{ ...activityNotification, read: true }], unread_counts: readCounts }
          : { notifications: [channelNotification, chatNotification], unread_counts: readCounts },
      ))
    }
    if (url.endsWith('/api/workspaces/1/notifications/') && method === 'PATCH') {
      readStarted = true
      return Promise.resolve(jsonResponse({ updated: 'all' }))
    }
    return baseFetch(input, init)
  }))

  document.title = 'WorkSpace'
  document.body.innerHTML = '<div id="root"></div>'
  await import('./main.jsx')

  const bellButton = await screen.findByRole(
    'button',
    { name: 'Open workspace activity notifications' },
    { timeout: 20000 },
  )
  fireEvent.click(bellButton)
  await waitFor(() => expect(staleNotificationRequests.length).toBeGreaterThanOrEqual(2), { timeout: 20000 })

  fireEvent.click(screen.getByRole('button', { name: 'Mark all read' }))
  const readRow = await screen.findByRole('button', { name: 'Open Deployment finished' }, { timeout: 20000 })
  expect(readRow).toHaveClass('is-read')
  expect(within(bellButton).queryByLabelText('1 unread workspace notifications')).not.toBeInTheDocument()

  await act(async () => {
    staleNotificationRequests.splice(0).forEach(resolve => resolve())
  })

  expect(readRow).toHaveClass('is-read')
  expect(within(bellButton).queryByLabelText('1 unread workspace notifications')).not.toBeInTheDocument()
}, 60000)
