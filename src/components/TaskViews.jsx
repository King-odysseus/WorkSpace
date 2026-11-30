import { AppSelect } from './ui/select.jsx'
import { Alert } from './ui/alert.jsx'
import { Skeleton, SkeletonGroup } from './ui/skeleton.jsx'
// The two ways a task is rendered: the compact card used across every board, and
// the detail drawer with comments, subtasks, attachments and dependencies.

import { useEffect, useRef, useState } from 'react'
import { Bell, Check, ChevronDown, X } from 'lucide-react'
import RemindMenu from './RemindMenu.jsx'
import { Button } from './ui/button.jsx'
import { DateField } from './workspace-ui.jsx'
import LinkedText from './LinkedText.jsx'
import MentionPicker from './MentionPicker.jsx'
import FilePreview from './FilePreview.jsx'
import { progressOptions } from './TaskProgressBar.jsx'
import { Popover, PopoverContent, PopoverTrigger } from './ui/popover.jsx'
import { getCsrfToken, isImageFileName, readJsonResponse, taskDueLabel, toDateKey } from '../lib/workspace-format.js'

function memberLabel(member) {
  return [member.first_name, member.last_name].filter(Boolean).join(' ') || member.email
}

function memberInitials(member) {
  const label = memberLabel(member)
  const parts = label.split(/[\s@._-]+/).filter(Boolean)
  return parts.slice(0, 2).map(part => part[0]).join('').toUpperCase() || '?'
}

// Order is meaningful rather than cosmetic: the first ticked member becomes the
// task's primary assignee, which is what the single-owner readers still use.
function AssigneePicker({ members = [], value = [], onChange, disabled = false, title = 'Assignees', hint = 'The first selected person is primary.', emptyLabel = 'Unassigned', markPrimary = true }) {
  const [open, setOpen] = useState(false)
  const ids = value.map(String)
  const selectedMembers = ids.map(id => members.find(member => String(member.id) === id)).filter(Boolean)
  const names = selectedMembers.map(memberLabel)
  const toggle = memberId => {
    const key = String(memberId)
    onChange(ids.includes(key) ? ids.filter(id => id !== key) : [...ids, key])
  }
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          className={`assignee-picker-trigger${open ? ' is-open' : ''}`}
          disabled={disabled}
          aria-label={names.length ? `Choose ${title.toLowerCase()}. Selected: ${names.join(', ')}` : `Choose ${title.toLowerCase()}`}
          title={names.length ? names.join(', ') : `Choose ${title.toLowerCase()}`}
        >
          <span className="assignee-picker-value">
            {selectedMembers.length ? selectedMembers.map((member, index) => (
              <span className={`assignee-picker-badge${markPrimary && index === 0 ? ' is-primary' : ''}`} key={member.id}>
                <span className="assignee-picker-avatar" aria-hidden="true">{memberInitials(member)}</span>
                <span className="assignee-picker-badge-name">{memberLabel(member)}</span>
              </span>
            )) : <span className="assignee-picker-placeholder">{emptyLabel}</span>}
          </span>
          <ChevronDown className="assignee-picker-chevron" size={16} aria-hidden="true" />
        </button>
      </PopoverTrigger>
      <PopoverContent className="assignee-picker-popover" align="start" side="bottom" sideOffset={6} collisionPadding={12} aria-label={`Choose ${title.toLowerCase()}`}>
        <div className="assignee-picker-heading">
          <div>
            <strong>{title}</strong>
            <span>{hint}</span>
          </div>
          <span className="assignee-picker-count" aria-label={`${ids.length} selected`}>{ids.length}</span>
        </div>
        <div className="assignee-picker-list" role="group" aria-label="Workspace members">
          {members.map(member => {
            const key = String(member.id)
            const selected = ids.includes(key)
            const label = memberLabel(member)
            return (
              <label className={`assignee-picker-row${selected ? ' is-selected' : ''}`} key={member.id}>
                <input type="checkbox" checked={selected} onChange={() => toggle(member.id)} disabled={disabled} />
                <span className="assignee-picker-avatar" aria-hidden="true">{memberInitials(member)}</span>
                <span className="assignee-picker-option-copy">
                  <strong>{label}</strong>
                  {member.email && member.email !== label && <small>{member.email}</small>}
                </span>
                {markPrimary && selected && ids[0] === key && <em>Primary</em>}
              </label>
            )
          })}
          {!members.length && <p className="drawer-muted">No members to assign.</p>}
        </div>
      </PopoverContent>
    </Popover>
  )
}

function TaskDetailDrawer({ task, workspaceId, members = [], projects = [], buckets = [], tasks = [], currentUserId, canManageTasks = false, canDeletePermanently = false, onClose, onDelete, onDeletePermanently, onTaskUpdated }) {
  const canEdit = task.can_edit ?? true
  // Milestones this task can belong to; only owners and managers may attach (the server decides).
  const [milestoneList, setMilestoneList] = useState([])
  useEffect(() => {
    if (!workspaceId) return undefined
    let cancelled = false
    ;(async () => {
      try {
        const response = await fetch('/api/workspaces/' + workspaceId + '/milestones/', { credentials: 'include' })
        const data = response.ok ? await response.json() : { milestones: [] }
        if (!cancelled) setMilestoneList(data.milestones || [])
      } catch { /* the milestone list is optional */ }
    })()
    return () => { cancelled = true }
  }, [workspaceId])
  const [comments, setComments] = useState([])
  const [subtasks, setSubtasks] = useState([])
  const [attachments, setAttachments] = useState([])
  // The attachment open in the in-app viewer. Attachments used to open in a new
  // browser tab, which took the reader out of the app with no way back.
  const [preview, setPreview] = useState(null)
  const [comment, setComment] = useState('')
  const [subtask, setSubtask] = useState('')
  const [labelInput, setLabelInput] = useState((task.labels || []).join(', '))
  const [taskFields, setTaskFields] = useState({ title: task.title, description: task.description || '', status: task.status === 'in progress' ? 'in_progress' : task.status, priority: task.priority || 'normal', due_date: task.due_date || '', recurrence: task.recurrence || 'none', assignee_ids: task.assignee_ids?.length ? [...task.assignee_ids] : (task.assignee_id ? [task.assignee_id] : []), project_id: task.project_id || '', bucket: task.bucket || 'Backlog', progress_percent: task.status === 'done' ? 100 : Number(task.progress_percent) || 0 })
  // Kept apart from the other fields: each is sent only when changed, so a task
  // opened from a view that did not carry them cannot have them wiped by a save.
  const startingMinutes = task.estimate_minutes || null
  const startingSupporters = (task.supporters || task.supporter_ids || []).map(Number)
  const [estimateHours, setEstimateHours] = useState(startingMinutes ? String(Number((startingMinutes / 60).toFixed(2))) : '')
  const [supporterIds, setSupporterIds] = useState(startingSupporters)
  const [dependencyTasks, setDependencyTasks] = useState(tasks)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const dialogRef = useRef(null)
  const memberLabel = member => [member.first_name, member.last_name].filter(Boolean).join(' ') || member.email
  const selectedAssignees = taskFields.assignee_ids.map(String).map(id => members.find(member => String(member.id) === id)).filter(Boolean)
  const assigneeLabel = selectedAssignees.length ? selectedAssignees.map(memberLabel).join(', ') : 'Unassigned'
  const projectLabel = projects.find(project => String(project.id) === String(taskFields.project_id))?.name || 'General'
  const dueLabel = taskFields.due_date ? taskDueLabel(taskFields.due_date, toDateKey(new Date())) : 'No due date'
  const request = async (path, options = {}) => {
    try {
      return await fetch(path, { ...options, credentials: 'include', headers: { ...(options.headers || {}), 'X-Workspace-Id': String(workspaceId) } })
    } catch {
      return new Response(JSON.stringify({ error: 'The task service is unavailable. Try again.' }), { status: 503, headers: { 'Content-Type': 'application/json' } })
    }
  }
  useEffect(() => {
    if (tasks.length || !workspaceId) {
      setDependencyTasks(tasks)
      return undefined
    }
    let current = true
    request(`/api/workspaces/${workspaceId}/tasks/?page_size=200&sort=title`)
      .then(async response => {
        const payload = await response.json()
        if (!response.ok) throw new Error(payload.error || 'Task dependencies could not be loaded.')
        if (current) setDependencyTasks(payload.tasks || [])
      })
      .catch(() => {
        if (current) setDependencyTasks([])
      })
    return () => { current = false }
  }, [task.id, tasks.length, workspaceId])
  useEffect(() => {
    Promise.all([request(`/api/tasks/${task.id}/comments/`), request(`/api/tasks/${task.id}/subtasks/`), request(`/api/tasks/${task.id}/attachments/`)]).then(async ([commentResponse, subtaskResponse, attachmentResponse]) => {
      if (!commentResponse.ok || !subtaskResponse.ok || !attachmentResponse.ok) throw new Error('Task details could not be loaded.')
      const [commentData, subtaskData, attachmentData] = await Promise.all([commentResponse.json(), subtaskResponse.json(), attachmentResponse.json()])
      setComments(commentData.comments)
      setSubtasks(subtaskData.subtasks)
      setAttachments(attachmentData.attachments)
    }).catch(loadError => setError(loadError.message)).finally(() => setLoading(false))
  }, [task.id, workspaceId])
  const updateTaskField = event => setTaskFields(current => ({ ...current, [event.target.name]: event.target.value }))
  // Status and percent complete describe the same fact, and the server refuses a
  // finished task below 100, so the two move together here instead of failing on save.
  const updateStatusField = event => {
    const status = event.target.value
    setTaskFields(current => ({
      ...current,
      status,
      progress_percent: status === 'done' ? 100 : current.status === 'done' && current.progress_percent === 100 ? 0 : current.progress_percent,
    }))
  }
  const updateProgressField = event => {
    const progress = Number(event.target.value)
    setTaskFields(current => ({
      ...current,
      progress_percent: progress,
      status: progress === 100 ? 'done' : current.status === 'done' ? 'in_progress' : current.status === 'todo' && progress > 0 ? 'in_progress' : current.status,
    }))
  }
  const saveTaskFields = async event => {
    event.preventDefault()
    setError('')
    setSaving(true)
    try {
      const leaderFields = ['assignee_ids', 'project_id']
      const payload = canManageTasks ? { ...taskFields } : Object.fromEntries(Object.entries(taskFields).filter(([field]) => !leaderFields.includes(field)))
      const minutes = Number(estimateHours) > 0 ? Math.round(Number(estimateHours) * 60) : null
      if (minutes !== startingMinutes) payload.estimate_minutes = minutes
      const chosen = supporterIds.map(Number)
      if (canManageTasks && [...chosen].sort().join() !== [...startingSupporters].sort().join()) payload.supporter_ids = chosen
      const response = await request(`/api/tasks/${task.id}/`, { method: 'PATCH', headers: { 'Content-Type': 'application/json', 'X-CSRFToken': await getCsrfToken() }, body: JSON.stringify(payload) })
      const data = await readJsonResponse(response, 'Task details could not be saved.')
      if (!response.ok) return setError(data.error || 'Task details could not be saved.')
      onTaskUpdated(data.task)
      window.dispatchEvent(new CustomEvent('workspace:notice', { detail: 'Task updated.' }))
      onClose()
    } catch (saveError) {
      setError(saveError.message || 'Task details could not be saved.')
    } finally {
      setSaving(false)
    }
  }
  const addComment = async event => {
    event.preventDefault()
    if (!comment.trim()) return
    setError('')
    const response = await request(`/api/tasks/${task.id}/comments/`, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRFToken': await getCsrfToken() }, body: JSON.stringify({ body: comment.trim() }) })
    const data = await response.json()
    if (!response.ok) return setError(data.error || 'Comment could not be added.')
    setComments(current => [...current, data.comment])
    setComment('')
  }
  const addSubtask = async event => {
    event.preventDefault()
    if (!subtask.trim()) return
    setError('')
    const response = await request(`/api/tasks/${task.id}/subtasks/`, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRFToken': await getCsrfToken() }, body: JSON.stringify({ title: subtask.trim() }) })
    const data = await response.json()
    if (!response.ok) return setError(data.error || 'Subtask could not be added.')
    setSubtasks(current => [...current, data.subtask])
    setSubtask('')
  }
  const toggleSubtask = async item => {
    setError('')
    const response = await request(`/api/subtasks/${item.id}/`, { method: 'PATCH', headers: { 'Content-Type': 'application/json', 'X-CSRFToken': await getCsrfToken() }, body: JSON.stringify({ completed: !item.completed }) })
    const data = await response.json()
    if (!response.ok) return setError(data.error || 'Subtask could not be updated.')
    setSubtasks(current => current.map(existing => existing.id === item.id ? data.subtask : existing))
  }
  const deleteSubtask = async item => {
    setError('')
    const response = await request(`/api/subtasks/${item.id}/`, { method: 'DELETE', headers: { 'X-CSRFToken': await getCsrfToken() } })
    const data = await response.json()
    if (!response.ok) return setError(data.error || 'Subtask could not be deleted.')
    setSubtasks(current => current.filter(existing => existing.id !== item.id))
  }
  const toggleDependency = async otherTaskId => {
    setError('')
    const currentIds = task.blocked_by_ids || []
    const nextIds = currentIds.includes(otherTaskId) ? currentIds.filter(id => id !== otherTaskId) : [...currentIds, otherTaskId]
    const response = await request(`/api/tasks/${task.id}/`, { method: 'PATCH', headers: { 'Content-Type': 'application/json', 'X-CSRFToken': await getCsrfToken() }, body: JSON.stringify({ blocked_by_ids: nextIds }) })
    const data = await response.json()
    if (!response.ok) return setError(data.error || 'Dependency could not be updated.')
    onTaskUpdated(data.task)
  }
  const saveLabels = async event => {
    event.preventDefault()
    setError('')
    const labels = [...new Set(labelInput.split(',').map(label => label.trim()).filter(Boolean))]
    const response = await request(`/api/tasks/${task.id}/`, { method: 'PATCH', headers: { 'Content-Type': 'application/json', 'X-CSRFToken': await getCsrfToken() }, body: JSON.stringify({ labels }) })
    const data = await response.json()
    if (!response.ok) return setError(data.error || 'Labels could not be saved.')
    setLabelInput((data.task.labels || []).join(', '))
    onTaskUpdated(data.task)
  }
  const uploadAttachment = async event => {
    const file = event.target.files?.[0]
    if (!file) return
    setError('')
    const formData = new FormData()
    formData.append('file', file)
    const response = await request(`/api/tasks/${task.id}/attachments/`, { method: 'POST', headers: { 'X-CSRFToken': await getCsrfToken() }, body: formData })
    const data = await response.json()
    if (!response.ok) return setError(data.error || 'Attachment could not be uploaded.')
    setAttachments(current => [data.attachment, ...current])
    event.target.value = ''
  }
  const deleteAttachment = async attachment => {
    setError('')
    const response = await request(`/api/attachments/${attachment.id}/`, { method: 'DELETE', headers: { 'X-CSRFToken': await getCsrfToken() } })
    if (!response.ok) return setError('Attachment could not be deleted.')
    setAttachments(current => current.filter(item => item.id !== attachment.id))
  }
  useEffect(() => {
    const previouslyFocused = document.activeElement
    const previousOverflow = document.body.style.overflow
    const dialog = dialogRef.current
    document.body.style.overflow = 'hidden'
    dialog?.focus()
    const onKeyDown = event => {
      if (event.key === 'Escape') {
        event.preventDefault()
        onClose()
        return
      }
      if (event.key !== 'Tab' || !dialog) return
      const focusable = [...dialog.querySelectorAll('button, input, textarea, select, [href], [tabindex]:not([tabindex="-1"])')]
        .filter(element => !element.disabled && element.getAttribute('aria-hidden') !== 'true')
      if (!focusable.length) return
      const first = focusable[0]
      const last = focusable[focusable.length - 1]
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault()
        last.focus()
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault()
        first.focus()
      }
    }
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('keydown', onKeyDown)
      document.body.style.overflow = previousOverflow
      if (previouslyFocused instanceof HTMLElement) previouslyFocused.focus()
    }
  }, [onClose])
    return (
      <div className="modal-backdrop task-dialog-backdrop" onMouseDown={onClose}>
        <section
          ref={dialogRef}
          className="task-dialog task-detail-dialog"
          role="dialog"
          aria-modal="true"
          aria-labelledby="task-detail-title"
          aria-describedby="task-detail-summary"
          tabIndex={-1}
          onMouseDown={event => event.stopPropagation()}
        >
          <div className="task-dialog-header">
            <div className="task-dialog-heading-copy">
              <p className="eyebrow">Edit task</p>
              <h2 id="task-detail-title">{taskFields.title || task.title}</h2>
              <p id="task-detail-summary">{assigneeLabel} | {projectLabel} | {dueLabel}</p>
              {workspaceId && <RemindMenu workspaceId={workspaceId} targetType="task" targetId={task.id}>
                <Button type="button" variant="outline" size="sm" className="remind-task-button mt-2 gap-2"><Bell size={14} aria-hidden="true" /> Remind me</Button>
              </RemindMenu>}
            </div>
            <button type="button" className="close-button task-dialog-close" onClick={onClose} aria-label="Close task details">
              <X size={18} />
            </button>
          </div>
          <div className="task-dialog-body">
            {error && <Alert tone="danger" compact>{error}</Alert>}
            {loading ? (
              <SkeletonGroup className="drawer-skeleton" label="Loading task details">
                <Skeleton variant="heading" />
                <Skeleton variant="line" />
                <Skeleton variant="line" />
                <Skeleton variant="row" />
                <Skeleton variant="row" />
                <Skeleton variant="text" style={{ width: '68%' }} />
              </SkeletonGroup>
            ) : (
              <>
                <form id="task-detail-form" className="drawer-task-form task-dialog-section task-detail-form" onSubmit={saveTaskFields}>
                  <div className="drawer-section-heading">
                    <h3>Task controls</h3>
                    <span>Saved to workspace</span>
                  </div>
                  <div className="modal-grid task-dialog-grid">
                    <label>
                      Status
                      <AppSelect name="status" value={taskFields.status} onChange={updateStatusField} disabled={!canEdit}>
                        <option value="todo">To do</option>
                        <option value="in_progress">In progress</option>
                        <option value="review">Review</option>
                        <option value="blocked">Blocked</option>
                        <option value="on_hold">On hold</option>
                        <option value="cancelled">Cancelled</option>
                        <option value="done">Done</option>
                      </AppSelect>
                    </label>
                    <label>
                      Priority
                      <AppSelect name="priority" value={taskFields.priority} onChange={updateTaskField} disabled={!canEdit}>
                        <option value="urgent">Urgent</option>
                        <option value="high">High</option>
                        <option value="normal">Normal</option>
                        <option value="low">Low</option>
                      </AppSelect>
                    </label>
                  </div>
                  <div className="modal-grid task-dialog-grid">
                    <label>
                      Percent complete
                      <AppSelect name="progress_percent" value={taskFields.progress_percent} onChange={updateProgressField} disabled={!canEdit}>
                        {progressOptions(taskFields.progress_percent).map(step => <option value={step} key={step}>{step}%</option>)}
                      </AppSelect>
                    </label>
                    <label>
                      Time estimate (hours)
                      <input type="number" min="0" max="1000" step="0.25" inputMode="decimal" value={estimateHours} onChange={event => setEstimateHours(event.target.value)} disabled={!canEdit} placeholder="Not estimated" />
                    </label>
                  </div>
                  <div className="modal-grid task-dialog-grid">
                    <DateField label="Due date" name="due_date" value={taskFields.due_date} onChange={updateTaskField} disabled={!canEdit} />
                    <label>
                      Repeat
                      <AppSelect name="recurrence" value={taskFields.recurrence} onChange={updateTaskField} disabled={!canEdit}>
                        <option value="none">Does not repeat</option>
                        <option value="daily">Daily</option>
                        <option value="weekly">Weekly</option>
                        <option value="monthly">Monthly</option>
                      </AppSelect>
                    </label>
                  </div>
                  <label>
                    Title
                    <input name="title" value={taskFields.title} onChange={updateTaskField} disabled={!canEdit} maxLength="200" />
                  </label>
                  <label>
                    Description
                    <textarea name="description" value={taskFields.description} onChange={updateTaskField} disabled={!canEdit} maxLength="4000" />
                  </label>
                  <div className="modal-grid task-dialog-grid">
                    <label>
                      Assign to
                      <AssigneePicker
                        members={members}
                        value={taskFields.assignee_ids}
                        onChange={assigneeIds => setTaskFields(current => ({ ...current, assignee_ids: assigneeIds }))}
                        disabled={!canManageTasks}
                      />
                    </label>
                    <label>
                      Project
                      <AppSelect name="project_id" value={taskFields.project_id} onChange={updateTaskField} disabled={!canManageTasks}>
                        <option value="">General</option>
                        {projects.map(project => <option key={project.id} value={project.id}>{project.name}</option>)}
                      </AppSelect>
                    </label>
                  </div>
                  <label>
                    Assistants
                    <AssigneePicker
                      members={members}
                      value={supporterIds}
                      onChange={setSupporterIds}
                      disabled={!canManageTasks}
                      title="Assistants"
                      hint="People helping with this task."
                      emptyLabel="No one assisting"
                      markPrimary={false}
                    />
                  </label>
                  <label>
                    Planner bucket
                    <AppSelect name="bucket" value={taskFields.bucket} onChange={updateTaskField} disabled={!canEdit}>
                      {(buckets.length ? buckets : [{ id: 'backlog', name: 'Backlog' }]).map(bucket => (
                        <option key={bucket.id} value={bucket.name}>{bucket.name}</option>
                      ))}
                    </AppSelect>
                  </label>
                </form>

                <section className="drawer-section task-dialog-section">
                  <div className="drawer-section-heading">
                    <h3>Labels</h3>
                    <span>Comma separated</span>
                  </div>
                  <form className="inline-form" onSubmit={saveLabels}>
                    <input
                      value={labelInput}
                      onChange={event => setLabelInput(event.target.value)}
                      placeholder="priority, client, risk"
                      aria-label="Task labels"
                      disabled={!canEdit}
                    />
                    <button className="secondary-button" disabled={!canEdit}>Save</button>
                  </form>
                </section>

                <section className="drawer-section task-dialog-section">
                  <div className="drawer-section-heading">
                    <h3>Attachments</h3>
                    <span>{attachments.length}</span>
                  </div>
                  {attachments.map(attachment => (
                    <div className="attachment-row" key={attachment.id}>
                      <button type="button" className="attachment-open" onClick={() => setPreview({ url: attachment.file_url, name: attachment.original_name })}>
                        {isImageFileName(attachment.original_name) && <img className="attachment-thumb" src={attachment.file_url} alt="" loading="lazy" />}
                        <span>{attachment.original_name}</span>
                      </button>
                      {canEdit && (
                        <button type="button" className="inline-delete" onClick={() => deleteAttachment(attachment)} aria-label={`Delete ${attachment.original_name}`}>
                          <X size={14} />
                        </button>
                      )}
                    </div>
                  ))}
                  <label className="attachment-upload">
                    <span>Upload file</span>
                    <input type="file" onChange={uploadAttachment} disabled={!canEdit} />
                  </label>
                </section>

                <section className="drawer-section task-dialog-section">
                  <div className="drawer-section-heading">
                    <h3>Subtasks</h3>
                    <span>{subtasks.filter(item => item.completed).length} of {subtasks.length}</span>
                  </div>
                  {subtasks.map(item => (
                    <div className="subtask-row" key={item.id}>
                      <label>
                        <input type="checkbox" checked={item.completed} onChange={() => toggleSubtask(item)} disabled={!canEdit} />
                        <span className={item.completed ? 'completed' : ''}>{item.title}</span>
                      </label>
                      {canEdit && (
                        <button type="button" className="inline-delete" onClick={() => deleteSubtask(item)} aria-label={`Delete subtask ${item.title}`}>
                          <X size={14} />
                        </button>
                      )}
                    </div>
                  ))}
                  <form className="inline-form" onSubmit={addSubtask}>
                    <input value={subtask} onChange={event => setSubtask(event.target.value)} placeholder="Add a subtask" aria-label="Add a subtask" disabled={!canEdit} />
                    <button className="secondary-button" disabled={!canEdit}>Add</button>
                  </form>
                </section>

                {(milestoneList.length > 0 || task.milestone_id) && <section className="drawer-section task-dialog-section">
                  <div className="drawer-section-heading"><h3>Milestone</h3></div>
                  <AppSelect value={task.milestone_id ? String(task.milestone_id) : ''} aria-label="Milestone" disabled={!canManageTasks} onChange={async event => {
                    setError('')
                    const response = await request('/api/tasks/' + task.id + '/milestone/', { method: 'PUT', headers: { 'Content-Type': 'application/json', 'X-CSRFToken': await getCsrfToken() }, body: JSON.stringify({ milestone_id: event.target.value ? Number(event.target.value) : null }) })
                    const data = await response.json()
                    if (!response.ok) return setError(data.error || 'The milestone could not be set.')
                    onTaskUpdated(data.task)
                  }}>
                    <option value="">No milestone</option>
                    {milestoneList.map(milestone => <option key={milestone.id} value={String(milestone.id)}>{milestone.title} ({milestone.due_date})</option>)}
                  </AppSelect>
                  {!canManageTasks && <p className="drawer-muted">Owners and managers attach tasks to milestones.</p>}
                </section>}

                <section className="drawer-section task-dialog-section">
                  <div className="drawer-section-heading">
                    <h3>Dependencies</h3>
                    <span>{(task.blocked_by_ids || []).length} blocking</span>
                  </div>
                  {task.is_blocked_by_dependency && (
                    <p className="drawer-muted dependency-warning">
                      Waiting on {(task.blocked_by_ids || []).length} unfinished task{(task.blocked_by_ids || []).length === 1 ? '' : 's'} below.
                    </p>
                  )}
                  <div className="dependency-list">
                    {dependencyTasks.filter(item => item.id !== task.id && item.state !== 'archived').map(item => (
                      <label className="dependency-row" key={item.id}>
                        <input type="checkbox" checked={(task.blocked_by_ids || []).includes(item.id)} onChange={() => toggleDependency(item.id)} disabled={!canEdit} />
                        <span className={item.status === 'done' ? 'completed' : ''}>{item.title}</span>
                      </label>
                    ))}
                    {!dependencyTasks.length && <p className="drawer-muted">No other tasks in this workspace yet.</p>}
                  </div>
                  {(task.blocking_ids || []).length > 0 && (
                    <p className="drawer-muted">
                      Blocks: {dependencyTasks.filter(item => (task.blocking_ids || []).includes(item.id)).map(item => item.title).join(', ')}
                    </p>
                  )}
                </section>

                <section className="drawer-section task-dialog-section">
                  <div className="drawer-section-heading">
                    <h3>Comments</h3>
                    <span>{comments.length}</span>
                  </div>
                  {comments.length ? comments.map(item => (
                    <article className="drawer-comment" key={item.id}>
                      <strong>{item.author_name}</strong>
                      <p><LinkedText text={item.body} /></p>
                    </article>
                  )) : <p className="drawer-muted">No comments yet.</p>}
                  <div className="checkin-detail-composer followup-detail-composer">
                    <form className="drawer-comment-form" onSubmit={addComment}>
                      <label htmlFor="task-comment">Add a comment</label>
                      <MentionPicker members={members} value={comment} onChange={setComment} currentUserId={currentUserId}>
                        {inputRef => <textarea ref={inputRef} id="task-comment" value={comment} onChange={event => setComment(event.target.value)} placeholder="Write an update for the team" aria-label="Write a task comment" />}
                      </MentionPicker>
                      <div className="checkin-detail-composer-action">
                        <button type="submit" className="primary-button">Post comment</button>
                      </div>
                    </form>
                  </div>
                </section>
              </>
            )}
          </div>
          <div className="task-dialog-footer flex-wrap">
            <div className="flex w-full items-center gap-2 sm:mr-auto sm:w-auto">
              {canManageTasks && onDelete && (
                <button
                  type="button"
                  className="secondary-button"
                  onClick={() => onDelete(task.id)}
                >
                  Archive
                </button>
              )}
              {canDeletePermanently && onDeletePermanently && (
                <button
                  type="button"
                  className="inline-flex h-[42px] items-center justify-center rounded-control border border-danger bg-danger/10 px-4 text-sm font-semibold text-danger transition-colors hover:bg-danger/15 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-danger/30 disabled:cursor-not-allowed disabled:opacity-50"
                  onClick={() => onDeletePermanently(task)}
                >
                  Delete permanently
                </button>
              )}
            </div>
            <div className="ml-auto flex w-full items-center justify-end gap-2 sm:w-auto">
              <button type="button" className="secondary-button" onClick={onClose}>
                {canEdit ? 'Cancel' : 'Close'}
              </button>
              {canEdit && (
                <button type="submit" form="task-detail-form" className="primary-button modal-submit" disabled={loading || saving}>
                  {saving ? 'Saving...' : 'Save changes'} <Check size={16} />
                </button>
              )}
            </div>
          </div>
        </section>
        {preview && <FilePreview file={preview} onClose={() => setPreview(null)} />}
      </div>
    )
}

export { AssigneePicker, TaskDetailDrawer }
