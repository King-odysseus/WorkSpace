"""What Zuri reads beyond the task list: task detail, calendar, follow-ups and the
reader's own planner. Everything goes through the privacy registry before it is
sent, and nothing here reaches past what the person asking can see in the app.
"""

from datetime import datetime, time, timedelta

from django.utils import timezone

from .models import CalendarEvent, FollowUp, PersonalTask, PlannerDayNote
from .team_day_views import FALLBACK_MINUTES

# This week and the three after it.
WORKLOAD_WEEKS = 4

# How much of the prompt the task list may take, in characters of JSON. About
# four characters make a token, so the usual allowance is some 60,000 tokens.
TASK_CHARS = 240_000
# Models whose whole context is small enough that the usual allowance would not fit.
SMALL_CONTEXT_TASK_CHARS = (('8k', 10_000), ('32k', 60_000))
DETAIL_CHARS = 240
MAX_SUBTASKS = 15
MAX_EVENTS = 80
MAX_FOLLOW_UPS = 80
MAX_PLANNER_ITEMS = 80


def task_budget(model):
    name = str(model or '').lower()
    return next((size for marker, size in SMALL_CONTEXT_TASK_CHARS if marker in name), TASK_CHARS)


def task_detail_fields(task, registry):
    """The parts of a task beyond its headline, only those that say something."""
    fields = {}
    if task.description.strip():
        fields['description'] = registry.mask(task.description.strip())[:DETAIL_CHARS]
    if task.start_date:
        fields['start_date'] = task.start_date.isoformat()
    if task.blocker_details.strip():
        fields['blocker'] = registry.mask(task.blocker_details.strip())[:DETAIL_CHARS]
    if task.recurrence and task.recurrence != 'none':
        fields['repeats'] = task.recurrence
    if task.estimate_minutes:
        fields['estimate_minutes'] = task.estimate_minutes
    assisting = [registry.user_id_to_placeholder.get(user.id) for user in task.supporters.all()]
    if assisting:
        fields['supporter_refs'] = [ref for ref in assisting if ref]
    everyone = [registry.user_id_to_placeholder.get(user.id) for user in task.assignee_users()]
    if len(everyone) > 1:
        fields['assignee_refs'] = [ref for ref in everyone if ref]
    subtasks = list(task.subtasks.all())[:MAX_SUBTASKS]
    if subtasks:
        fields['subtasks'] = [
            {
                'id': item.id,
                'title': registry.mask(item.title),
                'done': item.completed,
                **({'assignee_ref': registry.user_id_to_placeholder.get(item.assignee_id)} if item.assignee_id else {}),
            }
            for item in subtasks
        ]
    return fields


def member_workloads(tasks, today, memberships):
    """Hours due per person for this week and the next three, against their capacity.

    ``tasks`` are the open tasks the reader can see, with assignees and
    supporters prefetched. A task counts for everyone on it, assisting included,
    at its estimate or the same three hours the app assumes without one.
    """
    monday = today - timedelta(days=today.weekday())
    loads = {}
    for membership in memberships:
        capacity = round(membership.weekly_capacity_minutes / 60, 1)
        loads[membership.user_id] = {
            'weeks': [
                {'week_of': (monday + timedelta(weeks=index)).isoformat(), 'due_hours': 0, 'tasks': 0, 'capacity_hours': capacity}
                for index in range(WORKLOAD_WEEKS)
            ],
            'overdue_hours': 0,
            'undated_tasks': 0,
        }
    for task in tasks:
        hours = (task.estimate_minutes or FALLBACK_MINUTES) / 60
        people = {user.id for user in task.assignee_users()} | {user.id for user in task.supporters.all()}
        for user_id in people:
            load = loads.get(user_id)
            if load is None:
                continue
            if task.due_date is None:
                load['undated_tasks'] += 1
                continue
            if task.due_date < today:
                load['overdue_hours'] = round(load['overdue_hours'] + hours, 2)
            # Overdue work still has to be done, so it weighs on this week.
            index = max(0, (task.due_date - monday).days // 7)
            if index < WORKLOAD_WEEKS:
                week = load['weeks'][index]
                week['due_hours'] = round(week['due_hours'] + hours, 2)
                week['tasks'] += 1
    return loads


def calendar_rows(workspace_id, registry, today, zone):
    """Events from the past week onward, soonest first."""
    since = datetime.combine(today - timedelta(days=7), time.min, tzinfo=zone)
    events = CalendarEvent.objects.filter(workspace_id=workspace_id, end_at__gte=since).order_by('start_at', 'id')[:MAX_EVENTS]
    return [
        {
            'id': event.id,
            'title': registry.mask(event.title),
            'type': event.event_type,
            'start': timezone.localtime(event.start_at, zone).strftime('%Y-%m-%dT%H:%M'),
            'end': timezone.localtime(event.end_at, zone).strftime('%Y-%m-%dT%H:%M'),
        }
        for event in events
    ]


def follow_up_rows(workspace_id, registry):
    """Follow-ups still open."""
    open_ones = FollowUp.objects.filter(workspace_id=workspace_id, status='open').order_by('due_date', '-created_at')[:MAX_FOLLOW_UPS]
    return [
        {
            'id': item.id,
            'note': registry.mask(item.note),
            'due_date': item.due_date.isoformat() if item.due_date else None,
            'assignee_ref': registry.user_id_to_placeholder.get(item.assigned_to_id),
            'task_id': item.task_id,
        }
        for item in open_ones
    ]


def own_planner(workspace_id, actor, registry, today):
    """The private planner of the person asking, and nobody else's."""
    # Privacy here is a property of the query: owner=actor, with no other route.
    items = (
        PersonalTask.objects
        .filter(owner=actor, planner__workspace_id=workspace_id, is_done=False, archived_at__isnull=True)
        .select_related('planner')
        .order_by('due_date', 'position', 'id')[:MAX_PLANNER_ITEMS]
    )
    note = PlannerDayNote.objects.filter(owner=actor, workspace_id=workspace_id, date=today).first()
    return {
        'items': [
            {
                'id': item.id,
                'planner': registry.mask(item.planner.name),
                'title': registry.mask(item.title),
                'notes': registry.mask(item.notes)[:DETAIL_CHARS],
                'due_date': item.due_date.isoformat() if item.due_date else None,
                'progress_percent': item.progress_percent,
            }
            for item in items
        ],
        'day_plan_for_today': registry.mask(note.body)[:2000] if note else None,
    }
