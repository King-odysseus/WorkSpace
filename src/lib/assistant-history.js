// Where Zuri's conversations are kept.
//
// The browser copy is what the window opens with; the server copy is what follows
// the person to another device. Two rules keep them from losing anything:
//
// - Every chat, the open one included, is in the list from its first message.
// - A change is remembered as unsaved until the server has accepted it, and a
//   copy fetched from the server never replaces an unsaved or newer one.
//
// All of it lives outside React, so an answer that arrives after the reader has
// left the page is still filed against the chat that asked for it.

export const AI_CONTEXT_TURNS = 20
export const AI_STORED_TURNS = 200
export const AI_FOLDER_LIMIT = 20
export const AI_FOLDER_NAME_LIMIT = 40
export const AI_CHANGED_EVENT = 'workspace:ai-chats-changed'
export const AI_STREAM_EVENT = 'workspace:ai-reply-arriving'
// How long the server will still put a change back.
const AI_UNDO_WINDOW_MS = 24 * 60 * 60 * 1000

const AI_ARCHIVE_LIMIT = 100
const AI_SAVE_BATCH = 10
// Raised when the way chats are merged changes, so a browser folds its own
// copies in once more. Version 1 could drop a chat whose save had failed.
const AI_SYNC_VERSION = 2

const keyFor = workspaceId => ({
  turns: `workspace-ai-chat:${workspaceId}`,
  chatId: `workspace-ai-chat-id:${workspaceId}`,
  folder: `workspace-ai-folder:${workspaceId}`,
  pending: `workspace-ai-action:${workspaceId}`,
  parked: `workspace-ai-parked:${workspaceId}`,
  archive: `workspace-ai-archive:${workspaceId}`,
  folders: `workspace-ai-folders:${workspaceId}`,
  unsaved: `workspace-ai-unsaved:${workspaceId}`,
  synced: `workspace-ai-synced:${workspaceId}`,
  undo: `workspace-ai-undo:${workspaceId}`,
  owner: `workspace-ai-owner:${workspaceId}`,
})

// Holds a value only while storage refuses to (private mode, quota), so the
// conversation still works for this session.
const memory = new Map()
const busyChats = new Set()
// Replies part-way through arriving. Their own event, because they change many
// times a second and need none of the stored chats read again.
const arriving = new Map()
const saveFailed = new Set()
const saving = new Map()
const saveAgain = new Set()

function read(key, fallback) {
  if (memory.has(key)) return memory.get(key)
  try {
    const raw = window.localStorage.getItem(key)
    return raw == null ? fallback : JSON.parse(raw)
  } catch {
    // Unparseable or unavailable storage must not stop Zuri opening.
    return fallback
  }
}

function store(key, value) {
  try {
    if (value == null || value === '') window.localStorage.removeItem(key)
    else window.localStorage.setItem(key, JSON.stringify(value))
    memory.delete(key)
    return true
  } catch {
    return false
  }
}

function write(key, value) {
  if (!store(key, value)) memory.set(key, value)
}

const writeList = (key, list) => write(key, list.length ? list : null)

function emit(workspaceId) {
  window.dispatchEvent(new window.CustomEvent(AI_CHANGED_EVENT, { detail: workspaceId }))
}

const newChatId = () => `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 8)}`

// A chat is named for its first question, since that is what the reader will
// remember it by.
export function chatTitle(turns) {
  const first = turns.find(turn => turn.role === 'user')?.content || 'Untitled chat'
  const text = first.replace(/\s+/g, ' ').trim()
  return text.length > 60 ? `${text.slice(0, 57)}...` : text
}

function readTurns(workspaceId) {
  const stored = read(keyFor(workspaceId).turns, [])
  if (!Array.isArray(stored)) return []
  return stored
    .filter(entry => entry && typeof entry.content === 'string' && ['user', 'assistant'].includes(entry.role))
    .slice(-AI_STORED_TURNS)
}

const pendingOnly = list => (Array.isArray(list) ? list.filter(entry => entry && typeof entry.id === 'number' && entry.status === 'pending') : [])

function readArchive(workspaceId) {
  const stored = read(keyFor(workspaceId).archive, [])
  if (!Array.isArray(stored)) return []
  return stored
    .filter(chat => chat && typeof chat.id === 'string' && Array.isArray(chat.turns) && chat.turns.length)
    .map(chat => ({ id: chat.id, title: String(chat.title || 'Untitled chat'), folder: typeof chat.folder === 'string' ? chat.folder : '', updatedAt: chat.updatedAt || '', turns: chat.turns }))
    .slice(0, AI_ARCHIVE_LIMIT)
}

function writeArchive(workspaceId, chats) {
  const key = keyFor(workspaceId).archive
  let kept = chats.slice(0, AI_ARCHIVE_LIMIT)
  if (!kept.length) return write(key, null)
  // A full browser keeps the newest chats; the older ones stay on the server.
  // Chats the server does not have yet are never the ones dropped.
  const { upsert } = readUnsaved(workspaceId)
  const openId = read(keyFor(workspaceId).chatId, '')
  while (!store(key, kept)) {
    const drop = kept.map(chat => chat.id !== openId && !upsert.includes(chat.id)).lastIndexOf(true)
    if (drop < 0) return memory.set(key, kept)
    kept = kept.filter((_, index) => index !== drop)
  }
}

function readFolders(workspaceId) {
  const stored = read(keyFor(workspaceId).folders, [])
  return Array.isArray(stored) ? stored.filter(name => typeof name === 'string' && name.trim()).slice(0, AI_FOLDER_LIMIT) : []
}

function readUnsaved(workspaceId) {
  const stored = read(keyFor(workspaceId).unsaved, null)
  return {
    upsert: Array.isArray(stored?.upsert) ? stored.upsert : [],
    remove: Array.isArray(stored?.remove) ? stored.remove : [],
    folders: Boolean(stored?.folders),
  }
}

const hasUnsaved = changes => Boolean(changes.upsert.length || changes.remove.length || changes.folders)

function writeUnsaved(workspaceId, changes) {
  write(keyFor(workspaceId).unsaved, hasUnsaved(changes) ? changes : null)
}

function markUnsaved(workspaceId, { upsert = [], remove = [], folders = false }) {
  const current = readUnsaved(workspaceId)
  writeUnsaved(workspaceId, {
    upsert: [...new Set([...current.upsert, ...upsert])].filter(id => !remove.includes(id)),
    remove: [...new Set([...current.remove, ...remove])],
    folders: current.folders || folders,
  })
}

function openChatId(workspaceId) {
  const key = keyFor(workspaceId).chatId
  const stored = read(key, '')
  if (stored && typeof stored === 'string') return stored
  const created = newChatId()
  write(key, created)
  return created
}

// The last confirmed changes that can still be put back. Stored so the offer is
// still there after the reader has gone to look at the board.
function readUndoable(workspaceId) {
  const stored = read(keyFor(workspaceId).undo, [])
  if (!Array.isArray(stored)) return []
  const earliest = Date.now() - AI_UNDO_WINDOW_MS
  return stored.filter(entry => entry && typeof entry.id === 'number' && entry.at > earliest)
}

export function setUndoable(workspaceId, entries) {
  writeList(keyFor(workspaceId).undo, entries)
  emit(workspaceId)
}

export function readAssistantState(workspaceId) {
  const keys = keyFor(workspaceId)
  const chatId = openChatId(workspaceId)
  const folder = read(keys.folder, '')
  return {
    chatId,
    turns: readTurns(workspaceId),
    pending: pendingOnly(read(keys.pending, [])),
    archive: readArchive(workspaceId),
    folders: readFolders(workspaceId),
    folder: typeof folder === 'string' ? folder : '',
    busy: busyChats.has(chatId),
    undoable: readUndoable(workspaceId),
    unsaved: saveFailed.has(workspaceId) && hasUnsaved(readUnsaved(workspaceId)),
  }
}

export function setChatBusy(workspaceId, chatId, busy) {
  if (busy) busyChats.add(chatId)
  else busyChats.delete(chatId)
  emit(workspaceId)
}

export const readArriving = chatId => arriving.get(chatId) || ''

export function setArriving(workspaceId, chatId, text) {
  if (text) arriving.set(chatId, text)
  else arriving.delete(chatId)
  window.dispatchEvent(new window.CustomEvent(AI_STREAM_EVENT, { detail: workspaceId }))
}

// Files a chat's turns in the list, newest first, and queues it to be saved.
function fileChat(workspaceId, chatId, turns, folder) {
  const archive = readArchive(workspaceId)
  const existing = archive.find(chat => chat.id === chatId)
  const entry = {
    id: chatId,
    title: existing?.title || chatTitle(turns),
    folder: folder ?? existing?.folder ?? '',
    updatedAt: new Date().toISOString(),
    turns: turns.slice(-AI_STORED_TURNS),
  }
  markUnsaved(workspaceId, { upsert: [chatId] })
  writeArchive(workspaceId, [entry, ...archive.filter(chat => chat.id !== chatId)])
}

export function appendTurn(workspaceId, chatId, turn) {
  const keys = keyFor(workspaceId)
  if (chatId === openChatId(workspaceId)) {
    const turns = [...readTurns(workspaceId), turn].slice(-AI_STORED_TURNS)
    write(keys.turns, turns)
    fileChat(workspaceId, chatId, turns, read(keys.folder, '') || '')
  } else {
    const chat = readArchive(workspaceId).find(entry => entry.id === chatId)
    // Deleted while its answer was on the way: it stays deleted.
    if (!chat) return
    fileChat(workspaceId, chatId, [...chat.turns, turn])
  }
  emit(workspaceId)
  saveChats(workspaceId)
}

// Proposals belong to the chat that made them, so they wait with it while
// another chat is open.
export function readPending(workspaceId, chatId) {
  const keys = keyFor(workspaceId)
  if (chatId === openChatId(workspaceId)) return pendingOnly(read(keys.pending, []))
  return pendingOnly(read(keys.parked, {})?.[chatId])
}

function park(workspaceId, chatId, pending) {
  const key = keyFor(workspaceId).parked
  const parked = { ...read(key, {}) }
  if (pending.length) parked[chatId] = pending
  else delete parked[chatId]
  write(key, Object.keys(parked).length ? parked : null)
}

export function setPending(workspaceId, chatId, actions) {
  const pending = pendingOnly(actions)
  if (chatId === openChatId(workspaceId)) writeList(keyFor(workspaceId).pending, pending)
  else park(workspaceId, chatId, pending)
  emit(workspaceId)
}

// Puts a chat on screen. The one leaving keeps its place in the list and its
// unanswered proposals.
function show(workspaceId, chatId, turns, folder) {
  const keys = keyFor(workspaceId)
  park(workspaceId, openChatId(workspaceId), pendingOnly(read(keys.pending, [])))
  const pending = pendingOnly(read(keys.parked, {})?.[chatId])
  park(workspaceId, chatId, [])
  write(keys.chatId, chatId)
  write(keys.turns, turns)
  write(keys.folder, folder)
  writeList(keys.pending, pending)
  emit(workspaceId)
}

export function startNewChat(workspaceId) {
  show(workspaceId, newChatId(), [], '')
}

export function openChat(workspaceId, chatId) {
  const chat = readArchive(workspaceId).find(entry => entry.id === chatId)
  if (chat) show(workspaceId, chat.id, chat.turns, chat.folder)
}

export function deleteChat(workspaceId, chatId) {
  markUnsaved(workspaceId, { remove: [chatId] })
  writeArchive(workspaceId, readArchive(workspaceId).filter(chat => chat.id !== chatId))
  if (chatId === openChatId(workspaceId)) {
    writeList(keyFor(workspaceId).pending, [])
    startNewChat(workspaceId)
  }
  park(workspaceId, chatId, [])
  emit(workspaceId)
  saveChats(workspaceId)
}

export function moveChat(workspaceId, chatId, folder) {
  if (chatId === openChatId(workspaceId)) write(keyFor(workspaceId).folder, folder)
  const archive = readArchive(workspaceId)
  if (archive.some(chat => chat.id === chatId)) {
    markUnsaved(workspaceId, { upsert: [chatId] })
    writeArchive(workspaceId, archive.map(chat => (chat.id === chatId ? { ...chat, folder } : chat)))
  }
  emit(workspaceId)
  saveChats(workspaceId)
}

export function addFolder(workspaceId, name) {
  writeList(keyFor(workspaceId).folders, [...readFolders(workspaceId), name])
  markUnsaved(workspaceId, { folders: true })
  emit(workspaceId)
  saveChats(workspaceId)
}

// Deleting a folder never deletes a chat: what was in it goes back to Unfiled.
export function removeFolder(workspaceId, name) {
  const keys = keyFor(workspaceId)
  const archive = readArchive(workspaceId)
  const moved = archive.filter(chat => chat.folder === name).map(chat => chat.id)
  markUnsaved(workspaceId, { upsert: moved, folders: true })
  writeArchive(workspaceId, archive.map(chat => (chat.folder === name ? { ...chat, folder: '' } : chat)))
  writeList(keys.folders, readFolders(workspaceId).filter(folder => folder !== name))
  if (read(keys.folder, '') === name) write(keys.folder, '')
  emit(workspaceId)
  saveChats(workspaceId)
}

// A conversation stored before chats had ids is filed so it shows in the list.
export function fileOpenChat(workspaceId) {
  const chatId = openChatId(workspaceId)
  const turns = readTurns(workspaceId)
  if (!turns.length || readArchive(workspaceId).some(chat => chat.id === chatId)) return
  fileChat(workspaceId, chatId, turns, read(keyFor(workspaceId).folder, '') || '')
  emit(workspaceId)
}

const libraryUrl = workspaceId => `/api/workspaces/${workspaceId}/ai/library/`

async function patchLibrary(workspaceId, body) {
  try {
    await fetch('/api/auth/csrf/', { credentials: 'include' })
    const token = document.cookie.split('; ').find(value => value.startsWith('csrftoken='))?.split('=')[1] || ''
    const response = await fetch(libraryUrl(workspaceId), {
      method: 'PATCH',
      credentials: 'include',
      headers: { 'X-Workspace-Id': String(workspaceId), 'Content-Type': 'application/json', 'X-CSRFToken': token },
      body: JSON.stringify(body),
    })
    return response.ok
  } catch {
    return false
  }
}

function noteSaveResult(workspaceId, ok) {
  if (ok !== saveFailed.has(workspaceId)) return
  if (ok) saveFailed.delete(workspaceId)
  else saveFailed.add(workspaceId)
  emit(workspaceId)
}

async function pushUnsaved(workspaceId) {
  let changes = readUnsaved(workspaceId)
  while (hasUnsaved(changes)) {
    const batch = changes.upsert.slice(0, AI_SAVE_BATCH)
    const chats = readArchive(workspaceId).filter(chat => batch.includes(chat.id))
    const folders = changes.folders ? readFolders(workspaceId) : null
    const removed = changes.remove
    const sent = new Map(chats.map(chat => [chat.id, JSON.stringify(chat)]))
    const ok = await patchLibrary(workspaceId, { upsert: chats, remove: removed, ...(folders ? { folders } : {}) })
    noteSaveResult(workspaceId, ok)
    if (!ok) return
    // Anything changed while the request was out is still unsaved.
    const archive = readArchive(workspaceId)
    const latest = readUnsaved(workspaceId)
    writeUnsaved(workspaceId, {
      upsert: latest.upsert.filter(id => {
        if (!batch.includes(id)) return true
        const chat = archive.find(entry => entry.id === id)
        return Boolean(chat) && JSON.stringify(chat) !== sent.get(id)
      }),
      remove: latest.remove.filter(id => !removed.includes(id)),
      folders: latest.folders && (!folders || JSON.stringify(folders) !== JSON.stringify(readFolders(workspaceId))),
    })
    changes = readUnsaved(workspaceId)
  }
  noteSaveResult(workspaceId, true)
}

// One save at a time per workspace; a change made during one triggers another.
export function saveChats(workspaceId) {
  if (saving.has(workspaceId)) {
    saveAgain.add(workspaceId)
    return saving.get(workspaceId)
  }
  const run = (async () => {
    try {
      do {
        saveAgain.delete(workspaceId)
        await pushUnsaved(workspaceId)
      } while (saveAgain.has(workspaceId))
    } finally {
      saving.delete(workspaceId)
    }
  })()
  saving.set(workspaceId, run)
  return run
}

// A shared browser: put the last person's chats aside under their own name and
// bring back this person's.
function switchOwner(workspaceId, owner) {
  const keys = keyFor(workspaceId)
  const previous = read(keys.owner, null)
  if (previous === owner) return
  if (previous != null) {
    for (const [name, key] of Object.entries(keys)) {
      if (name === 'owner') continue
      const leaving = read(key, null)
      const arriving = read(`${key}:user-${owner}`, null)
      write(`${key}:user-${previous}`, leaving)
      write(key, arriving)
    }
  }
  write(keys.owner, owner)
}

export async function loadChats(workspaceId) {
  let remote
  try {
    const response = await fetch(libraryUrl(workspaceId), { credentials: 'include', headers: { 'X-Workspace-Id': String(workspaceId) } })
    if (!response.ok) return
    remote = await response.json()
  } catch {
    // Offline: the browser copy is what there is.
    return
  }
  if (!Array.isArray(remote?.chats)) return
  if (remote.owner != null) switchOwner(workspaceId, remote.owner)
  const keys = keyFor(workspaceId)
  const merging = read(keys.synced, null) !== AI_SYNC_VERSION
  const openId = openChatId(workspaceId)
  const changes = readUnsaved(workspaceId)
  const merged = new Map(remote.chats.filter(chat => !changes.remove.includes(chat.id)).map(chat => [chat.id, chat]))
  const adopted = []
  for (const chat of readArchive(workspaceId)) {
    const theirs = merged.get(chat.id)
    if (theirs) {
      // Moving a chat to a folder does not restamp it, so an unsaved copy of the
      // same age is the one that counts.
      const age = String(chat.updatedAt).localeCompare(String(theirs.updatedAt || ''))
      if (age > 0 || (age === 0 && changes.upsert.includes(chat.id))) merged.set(chat.id, chat)
    } else if (changes.upsert.includes(chat.id) || chat.id === openId) {
      merged.set(chat.id, chat)
    } else if (merging && !changes.remove.includes(chat.id)) {
      merged.set(chat.id, chat)
      adopted.push(chat.id)
    }
  }
  const remoteFolders = Array.isArray(remote.folders) ? remote.folders : []
  const localFolders = readFolders(workspaceId)
  const extraFolders = merging
    ? localFolders.filter(name => !remoteFolders.some(other => other.toLowerCase() === name.toLowerCase()))
    : []
  const folders = changes.folders ? localFolders : [...remoteFolders, ...extraFolders].slice(0, AI_FOLDER_LIMIT)
  markUnsaved(workspaceId, { upsert: adopted, folders: extraFolders.length > 0 })
  const chats = [...merged.values()].sort((a, b) => String(b.updatedAt || '').localeCompare(String(a.updatedAt || '')))
  writeArchive(workspaceId, chats)
  writeList(keys.folders, folders)
  // The open chat may have been carried on from another device.
  const open = merged.get(openId)
  if (open && !busyChats.has(openId) && !readUnsaved(workspaceId).upsert.includes(openId)) {
    write(keys.turns, open.turns)
    write(keys.folder, open.folder || '')
  }
  write(keys.synced, AI_SYNC_VERSION)
  emit(workspaceId)
}
