import json
import re
import secrets
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path
from datetime import date, datetime, timedelta, timezone as datetime_timezone

from django.utils.dateparse import parse_datetime
from django.utils import timezone
from django.db import IntegrityError, transaction
from django.db.models import Case, Count, IntegerField, Max, Q, Sum, Value, When
from django.core.exceptions import ValidationError
from django.core.paginator import EmptyPage, Paginator
from django.contrib.auth.models import User
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_http_methods
from django.utils.text import slugify

from .models import AuditLog, CalendarEvent, ChannelReadState, ChatChannel, ChatMessageReaction, ChatMessageStar, CheckIn, CheckInComment, ChatMessage, DirectConversation, DirectConversationRead, DirectMessage, DirectMessageReaction, DirectMessageStar, FollowUp, FollowUpComment, LookupValue, Membership, NotificationDelivery, NotificationPreference, PERMISSION_KEYS, PlanBucket, Project, ProjectExpense, Reminder, ProjectResource, ProjectStakeholder, ProjectTemplate, PushSubscription, RiskIssue, SavedView, Task, TaskAssignee, TaskAttachment, TaskChangeHistory, TaskCodeRegistry, TaskComment, TaskSubtask, TaskSupporter, TaskTemplate, UserProfile, Workspace, WorkspaceDocument, WorkspaceFile, WorkspaceInvitation, WorkspaceNotification, WorkspaceWebhook, WorkShift, generate_invitation_token
from .webhooks import notify_workspace_webhooks
from .shifts import close_abandoned_shifts
from .board_access import (
    is_board_member, is_leader, task_board_member, task_is_visible, visible_buckets, visible_projects,
    visible_tasks, visible_workstreams,
)
from . import cloud_storage
from .cloud_downloads import cloud_download_redirect
from .file_responses import stored_file_response
from .mailer import send_invitation_email, send_reminder_email
from .push import send_push_to_user
from .notification_rules import REMINDER_EMAIL_KINDS, REMINDER_KINDS



def paginate_response(request, queryset):
    """Slice ``queryset`` by the ``page``/``page_size`` query params, matching the
    ``pagination`` block shape used by ``activity_list``. Returns ``(page, pagination)``;
    when the params are malformed, ``page`` is None and ``pagination`` is the 400
    response to return to the caller."""
    try:
        page_size = min(max(int(request.GET.get('page_size', 100)), 1), 500)
        page_number = max(int(request.GET.get('page', 1)), 1)
    except ValueError:
        return None, JsonResponse({'error': 'page and page_size must be integers.'}, status=400)
    paginator = Paginator(queryset, page_size)
    try:
        page = paginator.page(page_number)
    except EmptyPage:
        page = paginator.page(paginator.num_pages)
    return page, {
        'page': page.number,
        'page_size': page_size,
        'total_items': paginator.count,
        'total_pages': paginator.num_pages,
        'has_next': page.has_next(),
        'has_previous': page.has_previous(),
    }


def task_scope_summary(queryset, today):
    """Return Team summary counts without loading task rows into Python.

    Team needs workspace-wide totals and per-owner workload even though its
    task list is paginated. One grouped query keeps those numbers accurate
    without downloading every task for the client to count.
    """
    open_filter = ~Q(status__in=('done', 'cancelled'))
    # A week's load is what is due by Sunday, overdue included, and what is under
    # way. Counting every open task whenever it is due made everyone with a plan
    # for next month read as overloaded this week.
    week_end = today + timedelta(days=6 - today.weekday())
    this_week = open_filter & (Q(due_date__lte=week_end) | Q(status__in=('in_progress', 'review')))
    rows = list(
        queryset.order_by().values('assignee_id').annotate(
            total=Count('id'),
            open=Count('id', filter=open_filter),
            overdue=Count('id', filter=open_filter & Q(due_date__lt=today)),
            blocked=Count('id', filter=Q(status='blocked')),
            due_soon=Count(
                'id',
                filter=open_filter & Q(due_date__gte=today, due_date__lte=today + timedelta(days=3)),
            ),
            urgent=Count('id', filter=open_filter & Q(priority='urgent')),
            high=Count('id', filter=open_filter & Q(priority='high')),
            estimated_minutes=Sum(
                'estimate_minutes',
                filter=open_filter & Q(estimate_minutes__isnull=False),
                default=0,
            ),
            estimated_open=Count('id', filter=open_filter & Q(estimate_minutes__isnull=False)),
            week_open=Count('id', filter=this_week),
            week_estimated_minutes=Sum('estimate_minutes', filter=this_week & Q(estimate_minutes__isnull=False), default=0),
            week_estimated_open=Count('id', filter=this_week & Q(estimate_minutes__isnull=False)),
            unscheduled=Count('id', filter=open_filter & Q(due_date__isnull=True) & ~Q(status__in=('in_progress', 'review'))),
            completed=Count('id', filter=Q(status='done')),
            tracked=Count('id', filter=~Q(status='cancelled')),
        )
    )
    return {
        'counts': {
            'open': sum(row['open'] for row in rows),
            'blocked': sum(row['blocked'] for row in rows),
            'overdue': sum(row['overdue'] for row in rows),
            'unassigned': next((row['open'] for row in rows if row['assignee_id'] is None), 0),
        },
        'by_owner': rows,
    }


def user_workspace_ids(user):
    return user.workspace_memberships.values_list('workspace_id', flat=True)


def next_recurrence_date(due_date, recurrence):
    if due_date is None:
        return None
    if recurrence == 'daily':
        return due_date + timedelta(days=1)
    if recurrence == 'weekly':
        return due_date + timedelta(days=7)
    if recurrence == 'monthly':
        month = due_date.month % 12 + 1
        year = due_date.year + (1 if due_date.month == 12 else 0)
        day = min(due_date.day, [31, 29 if year % 4 == 0 else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1])
        return date(year, month, day)
    return None


ACTIVITY_NOTIFICATION_HANDLED_KINDS = frozenset({
    # These events already have a deliberate recipient list below. Any other
    # activity kind is workspace activity and reaches every other member.
    'task_created', 'task_permanently_deleted', 'task_archived', 'task_status',
    'task_title', 'task_priority', 'task_due_date', 'task_recurrence',
    'task_bucket', 'task_labels', 'task_project', 'task_assigned',
    'task_comment', 'task_attachment', 'task_attachment_deleted',
    'follow_up_created', 'follow_up_comment', 'follow_up_deleted',
    'follow_up_assigned', 'follow_up_status', 'follow_up_completed',
    'follow_up_due_date', 'follow_up_task',
    'calendar_created', 'calendar_updated', 'calendar_deleted',
    'check_in_submitted', 'check_in_comment', 'chat_message',
    'invitation_sent', 'invitation_resent', 'invitation_accepted',
    'invitation_declined', 'invitation_cancelled',
    'project_created', 'project_updated', 'project_deleted',
    'risk_created', 'risk_archived', 'risk_updated',
    'issue_created', 'issue_archived', 'issue_updated',
    'member_left', 'workspace_archived', 'workspace_restored',
})


def record_activity(workspace_id, actor, kind, message, related_user_ids=None, target_type='', target_id=''):
    from .models import ActivityEvent
    AuditLog.objects.create(workspace_id=workspace_id, actor=actor, action=kind, target_type='workspace', details={'message': message})
    event = ActivityEvent.objects.create(workspace_id=workspace_id, actor=actor, kind=kind, message=message)
    related_ids = {int(user_id) for user_id in (related_user_ids or []) if user_id}
    if related_ids:
        event.related_users.set(related_ids)
    if kind not in ACTIVITY_NOTIFICATION_HANDLED_KINDS:
        notify_workspace_members(
            workspace_id, actor, message,
            target_type=target_type, target_id=target_id,
        )
    return event


NOTIFICATION_KIND_PREFERENCE = {
    'mention': 'mentions',
    'direct_message': 'direct_messages',
    'channel_message': 'channel_messages',
    'task_assigned': 'task_updates',
    'task_status': 'task_updates',
    'task_comment': 'task_updates',
    'follow_up_assigned': 'task_updates',
    'follow_up_unassigned': 'task_updates',
    'follow_up_completed': 'task_updates',
    'follow_up_comment': 'task_updates',
    'task_attachment_deleted': 'task_updates',
    'document_comment_resolved': 'task_updates',
    'check_in_blocker': 'task_updates',
    'check_in_comment': 'task_updates',
    'check_in_submitted': 'task_updates',
    'risk_issue_assigned': 'task_updates',
    'document_shared': 'task_updates',
    'document_comment': 'task_updates',
    'invitation_response': 'manager_activity',
    'calendar_reminder': 'calendar_reminders',
    'reminder': 'task_updates',
    'memo': 'task_updates',
    'article_published': 'task_updates',
    'request': 'task_updates',
    'day_digest': 'task_updates',
    'leave': 'task_updates',
    'due_soon_reminder': 'task_updates',
    'overdue_reminder': 'task_updates',
    'blocked_alert': 'task_updates',
    'stale_update_reminder': 'task_updates',
    'workspace_digest': 'task_updates',
    # Screen-sharing requests and responses are workflow events, so they use
    # the existing operational preference rather than a dedicated category.
    'screen_share_request': 'task_updates',
    'screen_share_response': 'task_updates',
    'screen_share_cancelled': 'task_updates',
    'screen_capture_viewed': 'task_updates',
    'manager_activity': 'manager_activity',
    'workspace_activity': 'task_updates',
}


P16_MESSAGE_KINDS = frozenset({
    'mention', 'direct_message', 'channel_message',
})

P16_RISK_MEMBER_KINDS = frozenset({
    'risk_issue_assigned', 'membership_change', 'invitation_response', 'manager_activity',
})

# The notifications page groups the long tail of operational alerts under
# "Task updates". Keep this list explicit so adding a new kind cannot silently
# change the category through a subtraction rule.
P16_TASK_UPDATE_KINDS = frozenset({
    'task_assigned', 'task_status', 'task_comment', 'task_attachment',
    'task_attachment_deleted', 'task_created', 'task_permanently_deleted', 'article_published',
    'task_archived', 'task_title', 'task_priority', 'task_due_date',
    'task_recurrence', 'task_bucket', 'task_labels', 'task_project',
    'subtask_created', 'follow_up_assigned', 'follow_up_unassigned',
    'follow_up_completed', 'follow_up_comment', 'follow_up_created',
    'follow_up_deleted', 'follow_up_status', 'follow_up_due_date',
    'follow_up_task', 'calendar_created', 'calendar_updated',
    'calendar_deleted', 'calendar_reminder', 'reminder', 'memo', 'request', 'leave', 'day_digest', 'check_in_blocker',
    'check_in_comment', 'check_in_submitted', 'check_in_reminder',
    'check_in_summary', 'document_comment_resolved', 'document_shared',
    'document_comment', 'due_soon_reminder', 'overdue_reminder',
    'blocked_alert', 'stale_update_reminder', 'workspace_digest',
    'screen_share_request', 'screen_share_response', 'screen_share_cancelled',
    'screen_capture_viewed', 'workspace_activity', 'invitation_sent',
    'invitation_resent', 'invitation_accepted', 'invitation_declined',
    'invitation_cancelled',
})


def notification_deep_link(notification_id, target_type='', target_id='', message_id=''):
    """The app deep links by query string (see the ?view= handling in
    src/main.jsx). A push carries the notification and its target so tapping it
    lands on the record the notification is about rather than the default view.
    The service worker reads only ``url``; the app parses the rest. A chat alert
    also carries the message, so the thread opens on that message."""
    params = {'notification': str(notification_id)}
    if target_type:
        params['target_type'] = str(target_type)
    if target_id:
        params['target_id'] = str(target_id)
    if message_id:
        params['message_id'] = str(message_id)
    return f'/?{urlencode(params)}'


# While a batch of changes runs, the notifications it raises wait here.
_held_notifications = ContextVar('held_notifications', default=None)
BATCH_NOTIFICATION_NAMES = 5


@contextmanager
def one_notification_per_person(actor):
    """Send each person one notification for everything a batch changed for them.

    Confirming twenty assignments at once used to send their new owner twenty
    alerts. Webhooks still hear every event; only what people receive is folded.
    """
    held = []
    token = _held_notifications.set(held)
    try:
        yield
    finally:
        _held_notifications.reset(token)
        _send_held_notifications(actor, held)


def _send_held_notifications(actor, held):
    by_person = {}
    for item in held:
        by_person.setdefault((item['workspace_id'], item['recipient'].id), []).append(item)
    actor_name = actor.get_full_name() or actor.email or actor.username
    for items in by_person.values():
        if len(items) == 1:
            create_notification(**items[0], notify_webhooks=False)
            continue
        assigned = [item for item in items if item['kind'] == 'task_assigned']
        lead = (assigned or items)[0]
        if assigned:
            title = f'You were assigned {len(assigned)} tasks.' if len(assigned) > 1 else lead['title']
            names = [item['body'] for item in assigned]
        else:
            title = f'{actor_name} made {len(items)} changes.'
            names = [item['title'].split(': ', 1)[-1] for item in items]
        names = list(dict.fromkeys(name for name in names if name))
        body = '; '.join(names[:BATCH_NOTIFICATION_NAMES])
        if len(names) > BATCH_NOTIFICATION_NAMES:
            body = f'{body} and {len(names) - BATCH_NOTIFICATION_NAMES} more'
        create_notification(
            lead['workspace_id'], lead['recipient'], lead['kind'], title[:200], body[:500],
            target_type=lead['target_type'], target_id=lead['target_id'],
            immediate=any(item['immediate'] for item in items), notify_webhooks=False,
        )


def create_notification(workspace_id, recipient, kind, title, body='', target_type='', target_id='', group_key='', immediate=True, message_id=None, notify_webhooks=True):
    """``message_id`` marks an alert that is about one chat message, so opening it
    can land on that message inside the thread. It is stored in ``group_key`` as
    ``message:<id>``, the same slot-and-prefix convention notify_managers already
    uses for grouping, because WorkspaceNotification has no dedicated column for
    it. It is also carried in the push deep link, which a tap resolves without
    loading the notification row first."""
    from .models import WorkspaceNotification
    if message_id is not None and not group_key:
        group_key = f'message:{message_id}'
    preference_field = NOTIFICATION_KIND_PREFERENCE.get(kind)
    preference = NotificationPreference.objects.filter(workspace_id=workspace_id, user=recipient).first() if recipient is not None else None
    if preference_field:
        if preference is not None and not getattr(preference, preference_field):
            return None
    held = _held_notifications.get()
    if held is not None and recipient is not None:
        if notify_webhooks:
            notify_workspace_webhooks(workspace_id, kind, title, body, target_type=target_type, target_id=target_id)
        held.append({
            'workspace_id': workspace_id, 'recipient': recipient, 'kind': kind, 'title': title, 'body': body,
            'target_type': target_type, 'target_id': target_id, 'group_key': group_key,
            'immediate': immediate, 'message_id': message_id,
        })
        return None
    notification = WorkspaceNotification.objects.create(workspace_id=workspace_id, recipient=recipient, kind=kind, title=title, body=body, target_type=target_type, target_id=str(target_id) if target_id else '', group_key=group_key)
    if notify_webhooks:
        notify_workspace_webhooks(workspace_id, kind, title, body, target_type=target_type, target_id=target_id)
    external_muted = bool(preference and (preference.quiet_now() or (kind in REMINDER_KINDS and preference.reminder_snoozed())))
    if kind in REMINDER_EMAIL_KINDS and not external_muted:
        send_reminder_email(recipient, title, body)
    if immediate and not external_muted:
        send_push_to_user(
            recipient, title, body,
            url=notification_deep_link(notification.id, target_type, target_id, message_id or ''),
            sound=preference.notification_sound if preference else True,
            sound_name=preference.notification_sound_name if preference else 'chime',
            volume=preference.notification_volume if preference else 70,
            workspace_id=workspace_id,
        )
    return notification


def notify_invitee_in_app(invitation, actor):
    """Put an invitation in the bell of an invitee who already has an account.

    Notifications belong to a workspace the recipient is a member of, and the
    invitee is not yet a member of the inviting one, so the alert lands in the
    workspace they open by default. An invitee with no workspace yet is covered
    by the invitations screen they are routed to, and one with no account yet
    by the email link. A resend never stacks a second unread alert."""
    from .models import WorkspaceNotification
    invitee = User.objects.filter(email__iexact=invitation.email).first()
    if invitee is None:
        return None
    membership = (
        Membership.objects.filter(user=invitee, workspace__status='active')
        .select_related('workspace').order_by('id').first()
    )
    profile = getattr(invitee, 'profile', None)
    default_id = getattr(profile, 'default_workspace_id', None)
    if default_id:
        preferred = Membership.objects.filter(user=invitee, workspace_id=default_id, workspace__status='active').first()
        membership = preferred or membership
    if membership is None:
        return None
    if WorkspaceNotification.objects.filter(
        recipient=invitee, kind='workspace_invitation', target_id=str(invitation.id), read_at__isnull=True,
    ).exists():
        return None
    inviter_name = actor.get_full_name() or actor.email or actor.username
    return create_notification(
        membership.workspace_id, invitee, 'workspace_invitation',
        f'{inviter_name} invited you to join {invitation.workspace.name}',
        f'Join as a {invitation.role}. Open to review and accept.',
        target_type='workspace_invitation', target_id=invitation.id,
        notify_webhooks=False,
    )


def notify_managers(workspace_id, actor, verb, object_label, target_type='', target_id='', immediate=False, dedup_key=''):
    """Notify workspace owners and managers (never the actor) about a teammate's
    action on a shared record. The title is human-readable by construction
    (``<actor> <verb>: <object>``) and the body is the workspace name, so an
    entry stays legible in a long activity list without resolving foreign keys.
    When ``dedup_key`` is supplied the delivery is recorded in
    NotificationDelivery so a repeated call for the same event never notifies
    the same leader twice."""
    leaders = (
        Membership.objects
        .filter(workspace_id=workspace_id, role__in=['owner', 'manager'])
        .exclude(user_id=actor.id)
        .select_related('user')
    )
    actor_name = actor.get_full_name() or actor.email or actor.username
    workspace = Workspace.objects.filter(id=workspace_id).first()
    body = workspace.name if workspace else ''
    title = f'{actor_name} {verb}: {object_label}'
    group_key = f'{target_type}:{target_id}' if target_type and str(target_id) else ''
    for membership in leaders:
        recipient = membership.user
        if dedup_key:
            _, created = NotificationDelivery.objects.get_or_create(
                workspace_id=workspace_id,
                kind='manager_activity',
                dedup_key=f'{dedup_key}:{recipient.id}',
                defaults={
                    'recipient_id': recipient.id,
                    'target_type': target_type,
                    'target_id': str(target_id) if target_id else '',
                },
            )
            if not created:
                continue
        create_notification(
            workspace_id, recipient, 'manager_activity', title, body,
            target_type=target_type, target_id=target_id,
            group_key=group_key, immediate=immediate,
        )


def notify_workspace_members(workspace_id, actor, title, body='', target_type='', target_id='', kind='workspace_activity', immediate=False, exclude_user_ids=None):
    """Send one workspace notification to every member except the actor.

    Activity entries are visible to the team, but a row in the Activity feed is
    passive. This helper keeps shared workspace actions from being silent while
    still preserving targeted notification flows for task and follow-up events.
    """
    excluded_ids = {actor.id}
    excluded_ids.update(int(user_id) for user_id in (exclude_user_ids or []) if user_id)
    recipients = list(Membership.objects.filter(workspace_id=workspace_id).exclude(user_id__in=excluded_ids).select_related('user'))
    if not recipients:
        return
    workspace = Workspace.objects.filter(id=workspace_id).first()
    notification_body = body or (workspace.name if workspace else '')
    group_key = f'{target_type}:{target_id}' if target_type and str(target_id) else ''
    # One webhook delivery represents the workspace event; the per-member rows
    # are copies for the bell and must not enqueue duplicate webhook posts.
    notify_workspace_webhooks(workspace_id, kind, title, notification_body, target_type=target_type, target_id=target_id)
    for membership in recipients:
        create_notification(
            workspace_id, membership.user, kind, title, notification_body,
            target_type=target_type, target_id=target_id, group_key=group_key,
            immediate=immediate,
            notify_webhooks=False,
        )


def notify_project_change(workspace_id, actor, project, verb, object_label):
    """Tell the team when a project's plan or budget moves."""
    actor_name = actor.get_full_name() or actor.email or actor.username
    notify_workspace_members(
        workspace_id, actor, f'{actor_name} {verb}: {object_label} in {project.name}',
        target_type='project', target_id=project.id,
    )


def task_activity_user_ids(task, include_commenters=False):
    user_ids = set(task.supporters.values_list('id', flat=True))
    user_ids.update(task.assignees.values_list('id', flat=True))
    if task.assignee_id:
        user_ids.add(task.assignee_id)
    if task.supporter_id:
        user_ids.add(task.supporter_id)
    if include_commenters:
        user_ids.update(TaskComment.objects.filter(task=task).values_list('author_id', flat=True))
    return user_ids


def task_activity_recipients(task, actor):
    recipient_ids = task_activity_user_ids(task, include_commenters=True)
    recipient_ids.discard(actor.id)
    return User.objects.filter(id__in=recipient_ids)


def record_task_activity(task, actor, kind, message, include_commenters=False):
    return record_activity(
        task.workspace_id,
        actor,
        kind,
        message,
        related_user_ids=task_activity_user_ids(task, include_commenters=include_commenters),
        target_type='task',
        target_id=task.id,
    )


def follow_up_activity_user_ids(follow_up, include_commenters=False):
    user_ids = {follow_up.created_by_id}
    if follow_up.assigned_to_id:
        user_ids.add(follow_up.assigned_to_id)
    if follow_up.task_id:
        user_ids.update(task_activity_user_ids(follow_up.task, include_commenters=True))
    if include_commenters:
        user_ids.update(FollowUpComment.objects.filter(follow_up=follow_up).values_list('author_id', flat=True))
    return user_ids


def record_follow_up_activity(follow_up, actor, kind, message, include_commenters=False, extra_user_ids=None):
    related_user_ids = follow_up_activity_user_ids(follow_up, include_commenters=include_commenters)
    related_user_ids.update(extra_user_ids or [])
    return record_activity(
        follow_up.workspace_id,
        actor,
        kind,
        message,
        related_user_ids=related_user_ids,
        target_type='follow_up',
        target_id=follow_up.id,
    )


def notify_task_activity(task, actor, kind, title, body, immediate=False):
    for recipient in task_activity_recipients(task, actor):
        create_notification(task.workspace_id, recipient, kind, title, body, target_type='task', target_id=task.id, immediate=immediate)


def parse_task_labels(value):
    if value is None:
        return [], None
    if not isinstance(value, list) or len(value) > 8:
        return None, 'Labels must be a list containing at most 8 items.'
    labels = []
    for item in value:
        label = str(item).strip()
        if not label or len(label) > 40:
            return None, 'Each label must be between 1 and 40 characters.'
        if label.lower() not in {existing.lower() for existing in labels}:
            labels.append(label)
    return labels, None


def parse_reminder_minutes(value):
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return None, 'Reminder must be a whole number of minutes.'
    if minutes < 0 or minutes > 10080:
        return None, 'Reminder must be between 0 and 10080 minutes.'
    return minutes, None


def parse_bounded_text(value, field_name, max_length=4000):
    text = str(value or '').strip()
    if len(text) > max_length:
        return None, f'{field_name} must be {max_length} characters or fewer.'
    return text, None


def parse_iso_date(value, field_name, allow_null=True):
    if value in (None, '') and allow_null:
        return None, None
    try:
        return date.fromisoformat(str(value)), None
    except (TypeError, ValueError):
        return None, f'{field_name} must use YYYY-MM-DD format.'


def parse_estimate_minutes(value):
    """An estimate is a positive whole number of minutes, or absent.

    Zero and null both mean "not estimated" - a task that is expected to take no
    time is not a thing anyone plans for - so they are stored as null rather
    than as a 0 that would quietly drag every average down.
    """
    if value in (None, ''):
        return None, None
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return None, 'Estimate must be a whole number of minutes.'
    if minutes < 0:
        return None, 'Estimate must be a whole number of minutes.'
    return (minutes or None), None


def parse_int(value, field_name, allow_null=True):
    """Body values arrive as whatever JSON the caller sent, and a bare int()
    around one turns a string like 'abc' into an unhandled 500. Ids from request
    bodies come through here first so a malformed one is a 400."""
    if value in (None, ''):
        return None, None if allow_null else f'{field_name} must be an integer.'
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        return None, f'{field_name} must be an integer.'
    try:
        return int(value), None
    except (TypeError, ValueError):
        return None, f'{field_name} must be an integer.'


def parse_money_amount(value, field_name, allow_null=True):
    if value in (None, '') and allow_null:
        return None, None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None, f'{field_name} must be a number.'
    if amount < 0:
        return None, f'{field_name} cannot be negative.'
    if amount >= Decimal('10000000000'):
        return None, f'{field_name} is too large.'
    return amount, None


def validation_error_response(error):
    if hasattr(error, 'message_dict'):
        details = error.message_dict
        message = next(iter(details.values()))[0]
        return JsonResponse({'error': message, 'errors': details}, status=400)
    return JsonResponse({'error': '; '.join(error.messages)}, status=400)


def json_value(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if hasattr(value, 'pk'):
        return value.pk
    return value


def display_date(value, with_time=False):
    """A date the way the app writes it for people: DD-MM-YY, and the time
    after it when asked.

    For the text that reaches a person - activity lines, notification bodies,
    search result titles. Anything a client reads back or compares (as_dict
    payloads, dedup keys, filter values) stays ISO.
    """
    if not value:
        return ''
    if isinstance(value, datetime) and timezone.is_aware(value):
        value = timezone.localtime(value)
    formatted = value.strftime('%d-%m-%y')
    return f'{formatted} {value.strftime("%H:%M")}' if with_time else formatted


def task_snapshot(task, fields):
    return {field: json_value(getattr(task, field)) for field in fields}


def record_task_changes(task, actor, previous, fields):
    changes = []
    changed_fields = []
    for field in fields:
        old_value = previous.get(field)
        new_value = json_value(getattr(task, field))
        if old_value != new_value:
            changed_fields.append(field)
            changes.append(TaskChangeHistory(task=task, task_code=task.code, workspace_id=task.workspace_id, actor=actor, field=field, previous_value=old_value, new_value=new_value))
    if changes:
        TaskChangeHistory.objects.bulk_create(changes)
    return changed_fields


def reserve_task_code(workspace):
    locked = Workspace.objects.select_for_update().get(id=workspace.id)
    prefix = (slugify(locked.slug or locked.name).replace('-', '')[:8] or 'TASK').upper()
    number = locked.next_task_number
    while True:
        code = f'{prefix}-{number:06d}'
        if not TaskCodeRegistry.objects.filter(workspace=locked, code=code).exists():
            break
        number += 1
    locked.next_task_number = number + 1
    locked.save(update_fields=['next_task_number'])
    return code


def set_task_supporters(task, supporter_ids, actor):
    if supporter_ids is None:
        return None
    if not isinstance(supporter_ids, list):
        return JsonResponse({'error': 'supporter_ids must be a list.'}, status=400)
    try:
        ids = {int(value) for value in supporter_ids}
    except (TypeError, ValueError):
        return JsonResponse({'error': 'supporter_ids must contain valid user IDs.'}, status=400)
    valid_ids = set(Membership.objects.filter(workspace_id=task.workspace_id, user_id__in=ids).values_list('user_id', flat=True))
    if ids != valid_ids:
        return JsonResponse({'error': 'Every supporter must belong to the task workspace.'}, status=404)
    TaskSupporter.objects.filter(task=task).exclude(user_id__in=ids).delete()
    existing = set(TaskSupporter.objects.filter(task=task).values_list('user_id', flat=True))
    TaskSupporter.objects.bulk_create([TaskSupporter(task=task, user_id=user_id, added_by=actor) for user_id in ids - existing])
    return None


def set_task_assignees(task, assignee_ids, actor):
    """Replace the task's assignees and keep the primary in step.

    Order is meaningful: the first id becomes the primary and is mirrored onto
    ``Task.assignee`` for the readers that only ever wanted one owner.
    """
    if assignee_ids is None:
        return None
    if not isinstance(assignee_ids, list):
        return JsonResponse({'error': 'assignee_ids must be a list.'}, status=400)
    try:
        ids = list(dict.fromkeys(int(value) for value in assignee_ids))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'assignee_ids must contain valid user IDs.'}, status=400)
    valid_ids = set(Membership.objects.filter(workspace_id=task.workspace_id, user_id__in=ids).values_list('user_id', flat=True))
    if set(ids) != valid_ids:
        return JsonResponse({'error': 'Every assignee must belong to the task workspace.'}, status=404)
    TaskAssignee.objects.filter(task=task).exclude(user_id__in=ids).delete()
    existing = set(TaskAssignee.objects.filter(task=task).values_list('user_id', flat=True))
    TaskAssignee.objects.bulk_create([
        TaskAssignee(task=task, user_id=user_id, added_by=actor, position=position)
        for position, user_id in enumerate(ids) if user_id not in existing
    ])
    # Anyone left over kept their old position, so renumber the whole set; a
    # changed primary has to land at 0 or the denormalised field would drift.
    links = {link.user_id: link for link in TaskAssignee.objects.filter(task=task)}
    moved = []
    for position, user_id in enumerate(ids):
        link = links[user_id]
        if link.position != position:
            link.position = position
            moved.append(link)
    if moved:
        TaskAssignee.objects.bulk_update(moved, ['position'])
    primary_id = ids[0] if ids else None
    if task.assignee_id != primary_id:
        task.assignee_id = primary_id
        task.save(update_fields=['assignee'])
    return None


def set_task_blocked_by(task, blocked_by_ids):
    if blocked_by_ids is None:
        return None
    if not isinstance(blocked_by_ids, list):
        return JsonResponse({'error': 'blocked_by_ids must be a list.'}, status=400)
    try:
        ids = {int(value) for value in blocked_by_ids}
    except (TypeError, ValueError):
        return JsonResponse({'error': 'blocked_by_ids must contain valid task IDs.'}, status=400)
    if task.id in ids:
        return JsonResponse({'error': 'A task cannot depend on itself.'}, status=400)
    valid_ids = set(Task.objects.filter(id__in=ids, workspace_id=task.workspace_id).values_list('id', flat=True))
    if ids != valid_ids:
        return JsonResponse({'error': 'Every blocking task must belong to the same workspace.'}, status=404)
    if ids and Task.objects.filter(id__in=ids, blocked_by=task).exists():
        return JsonResponse({'error': 'That would create a circular dependency.'}, status=400)
    task.blocked_by.set(ids)
    return None


def deliver_due_calendar_reminders(workspace_id):
    now = timezone.now()
    horizon = now + timedelta(days=7)
    delivered_count = 0
    due_events = CalendarEvent.objects.filter(
        workspace_id=workspace_id,
        created_by__isnull=False,
        reminder_sent_at__isnull=True,
        start_at__gte=now,
        start_at__lte=horizon,
    )
    for event in due_events:
        reminder_at = event.start_at - timedelta(minutes=event.reminder_minutes)
        if reminder_at > now:
            continue
        with transaction.atomic():
            locked_event = CalendarEvent.objects.select_for_update().filter(id=event.id, reminder_sent_at__isnull=True).first()
            if locked_event is None:
                continue
            create_notification(
                workspace_id,
                locked_event.created_by,
                'calendar_reminder',
                f'Upcoming event: {locked_event.title}',
                f'Starts at {display_date(locked_event.start_at, with_time=True)}.',
                target_type='calendar_event',
                target_id=locked_event.id,
            )
            locked_event.reminder_sent_at = now
            locked_event.save(update_fields=['reminder_sent_at'])
            delivered_count += 1
    return delivered_count


REMINDER_NOTE_LIMIT = 200
REMINDER_PENDING_LIMIT = 100


def deliver_due_reminders(workspace_id, user):
    """Turn this member's reminders that have come due into notifications.

    Called whenever they read their notifications or reminders, so delivery
    needs no scheduler. Each reminder is claimed under a row lock first, so two
    overlapping requests deliver it once.
    """
    now = timezone.now()
    delivered = 0
    for reminder in Reminder.objects.filter(workspace_id=workspace_id, user=user, delivered_at__isnull=True, remind_at__lte=now):
        with transaction.atomic():
            locked = Reminder.objects.select_for_update().filter(id=reminder.id, delivered_at__isnull=True).first()
            if locked is None:
                continue
            target_type, target_id, message_id = 'task', locked.target_id, None
            if locked.target_type == 'chat_message':
                message = ChatMessage.objects.filter(id=locked.target_id, workspace_id=workspace_id).first()
                if message is not None:
                    target_type, target_id, message_id = 'chat_channel', message.channel, message.id
            elif locked.target_type == 'direct_message':
                message = DirectMessage.objects.filter(id=locked.target_id, conversation__workspace_id=workspace_id).first()
                if message is not None:
                    target_type, target_id, message_id = 'direct_conversation', message.conversation_id, message.id
            create_notification(
                workspace_id, user, 'reminder', f'Reminder: {locked.label}'[:200], locked.note,
                target_type=target_type, target_id=target_id, message_id=message_id, notify_webhooks=False,
            )
            locked.delivered_at = now
            locked.save(update_fields=['delivered_at'])
            delivered += 1
    return delivered


def reminder_target(request, workspace_id, membership, target_type, target_id):
    """The record a reminder points at and a label for it, or (None, '') when the
    member cannot see it."""
    if target_type == 'task':
        task = visible_tasks(Task.objects.filter(workspace_id=workspace_id, id=target_id), workspace_id, request.user, membership).first()
        if task is None:
            return None, ''
        return task, (f'{task.code} {task.title}' if task.code else task.title).strip()
    if target_type == 'chat_message':
        message = visible_chat_message(request, target_id)
        if message is None or message.workspace_id != workspace_id or message.deleted_at:
            return None, ''
        return message, f'#{message.channel}: {message.message[:80]}'
    if target_type == 'direct_message':
        message = visible_direct_message(request, target_id)
        if message is None or message.conversation.workspace_id != workspace_id or message.deleted_at:
            return None, ''
        return message, f'Direct message: {message.message[:80]}'
    return None, ''


@require_http_methods(['GET', 'POST'])
def reminder_list(request, workspace_id):
    membership, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    if request.method == 'GET':
        deliver_due_reminders(workspace_id, request.user)
        pending = Reminder.objects.filter(workspace_id=workspace_id, user=request.user, delivered_at__isnull=True)[:REMINDER_PENDING_LIMIT]
        return JsonResponse({'reminders': [reminder.as_dict() for reminder in pending]})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    target_type = str(payload.get('target_type', '')).strip()
    try:
        target_id = int(payload.get('target_id'))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'target_id must be a number.'}, status=400)
    remind_at, parse_error = parse_event_datetime(payload.get('remind_at'), 'remind_at')
    if parse_error:
        return parse_error
    if timezone.is_naive(remind_at):
        remind_at = timezone.make_aware(remind_at)
    if remind_at <= timezone.now():
        return JsonResponse({'error': 'Pick a time in the future.'}, status=400)
    note = str(payload.get('note', '')).strip()
    if len(note) > REMINDER_NOTE_LIMIT:
        return JsonResponse({'error': f'Note must be {REMINDER_NOTE_LIMIT} characters or fewer.'}, status=400)
    target, label = reminder_target(request, workspace_id, membership, target_type, target_id)
    if target is None:
        return JsonResponse({'error': 'That item was not found.'}, status=404)
    if Reminder.objects.filter(workspace_id=workspace_id, user=request.user, delivered_at__isnull=True).count() >= REMINDER_PENDING_LIMIT:
        return JsonResponse({'error': 'You have too many pending reminders.'}, status=400)
    reminder = Reminder.objects.create(workspace_id=workspace_id, user=request.user, target_type=target_type, target_id=target_id, label=label[:200], note=note, remind_at=remind_at)
    return JsonResponse({'reminder': reminder.as_dict()}, status=201)


@require_http_methods(['DELETE'])
def reminder_detail(request, workspace_id, reminder_id):
    _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    reminder = Reminder.objects.filter(id=reminder_id, workspace_id=workspace_id, user=request.user).first()
    if reminder is None:
        return JsonResponse({'error': 'Reminder was not found.'}, status=404)
    reminder.delete()
    return JsonResponse({'deleted': reminder_id})


def requested_workspace(request, user):
    workspace_id = request.headers.get('X-Workspace-Id')
    memberships = user_workspace_ids(user)
    if workspace_id:
        try:
            workspace_id = int(workspace_id)
        except ValueError:
            return None, JsonResponse({'error': 'Workspace ID must be an integer.'}, status=400)
        if workspace_id not in memberships:
            return None, JsonResponse({'error': 'You do not belong to this workspace.'}, status=403)
        return workspace_id, None
    first_workspace_id = memberships.first()
    if first_workspace_id is None:
        return None, JsonResponse({'error': 'Join a workspace before creating tasks.'}, status=400)
    return first_workspace_id, None


def require_authenticated(request):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    return None


def require_workspace_member(request, workspace_id):
    if not request.user.is_authenticated:
        return None, JsonResponse({'error': 'Authentication is required.'}, status=401)
    membership = Membership.objects.select_related('workspace', 'user').filter(workspace_id=workspace_id, user=request.user).first()
    if membership is None:
        return None, JsonResponse({'error': 'You do not belong to this workspace.'}, status=403)
    return membership, None


def require_workspace_leader(request, workspace_id):
    membership, error = require_workspace_member(request, workspace_id)
    if error:
        return None, error
    if membership.role not in {'owner', 'manager'}:
        return None, JsonResponse({'error': 'Owner or manager access is required.'}, status=403)
    return membership, None


def require_permission(request, workspace_id, permission_key):
    """Server-side gate for one of PERMISSION_KEYS. Owners always pass; managers
    pass unless the permission was explicitly revoked from their membership;
    members pass only for their fixed minimal defaults. UI-side hiding is not
    authorization - every granular-permission endpoint must call this."""
    membership, error = require_workspace_member(request, workspace_id)
    if error:
        return None, error
    if not membership.has_permission(permission_key):
        return None, JsonResponse({'error': 'You do not have permission to do this.'}, status=403)
    return membership, None


def task_has_assignee(task, user_id):
    """True when the user is on the task. Checks the denormalised primary first
    so the ordinary single-assignee case never touches the join table."""
    if task.assignee_id == user_id:
        return True
    return task.assignee_links.filter(user_id=user_id).exists()


def membership_for(user, workspace_id):
    return Membership.objects.filter(workspace_id=workspace_id, user=user).first()


def visible_task_or_none(user, task_id):
    """The task, if it exists in one of the person's workspaces and sits on a board they may see."""
    task = Task.objects.filter(id=task_id, workspace_id__in=user_workspace_ids(user)).first()
    if task is not None and not task_is_visible(task, user):
        return None
    return task


def require_task_editor(request, task):
    membership, error = require_workspace_member(request, task.workspace_id)
    if error:
        return error
    if not membership.has_permission('edit_team_tasks') and not task_board_member(task, request.user) and not task_has_assignee(task, request.user.id):
        return JsonResponse({'error': 'You can only edit subtasks on tasks assigned to you.'}, status=403)
    return None


def require_follow_up_editor(request, follow_up, fields):
    membership, error = require_workspace_member(request, follow_up.workspace_id)
    if error:
        return error
    if membership.role in {'owner', 'manager'}:
        return None
    if request.user.id not in {follow_up.created_by_id, follow_up.assigned_to_id}:
        return JsonResponse({'error': 'Only the follow-up creator, assignee, or a workspace leader can update it.'}, status=403)
    if request.user.id != follow_up.created_by_id and fields - {'status'}:
        return JsonResponse({'error': 'Assigned members can only update follow-up status.'}, status=403)
    return None


@require_http_methods(['GET'])
def health(request):
    return JsonResponse({'status': 'ok', 'service': 'workspace-api'})


@require_http_methods(['GET'])
def workspace_search(request, workspace_id):
    search_membership, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    query = request.GET.get('q', '').strip()
    if len(query) < 2:
        return JsonResponse({'results': []})
    if len(query) > 200:
        return JsonResponse({'error': 'q must be 200 characters or fewer.'}, status=400)
    # Optional narrowing: ?kind=chat_message,direct_message limits the result
    # types, ?channel= limits channel messages to one channel and ?since=YYYY-MM-DD
    # limits messages to those sent on or after that day. Choosing a single type
    # gives it a longer list, since the reader has already said what they want.
    kinds = {kind.strip() for kind in request.GET.get('kind', '').split(',') if kind.strip()}
    channel_filter = request.GET.get('channel', '').strip()
    since = None
    if request.GET.get('since'):
        try:
            since = date.fromisoformat(request.GET['since'])
        except ValueError:
            return JsonResponse({'error': 'since must use YYYY-MM-DD format.'}, status=400)
    limit_per_kind = 30 if len(kinds) == 1 else 8
    results = []

    tasks = visible_tasks(Task.objects.filter(workspace_id=workspace_id), workspace_id, request.user, search_membership).exclude(state='archived').filter(
        Q(title__icontains=query) | Q(description__icontains=query) | Q(code__icontains=query)
    ).order_by('-updated_at')[:limit_per_kind]
    for task in tasks:
        results.append({'kind': 'task', 'id': task.id, 'title': task.title, 'snippet': (task.description or '')[:160], 'target_type': 'task', 'target_id': task.id, 'meta': task.status})

    risks = RiskIssue.objects.filter(workspace_id=workspace_id).filter(archived_at__isnull=True).filter(
        Q(title__icontains=query) | Q(detail__icontains=query)
    ).order_by('-updated_at')[:limit_per_kind]
    for risk in risks:
        results.append({'kind': 'risk_issue', 'id': risk.id, 'title': risk.title, 'snippet': (risk.detail or '')[:160], 'target_type': 'risk_issue', 'target_id': risk.id, 'meta': risk.kind})

    comments = TaskComment.objects.filter(task__workspace_id=workspace_id).filter(body__icontains=query).select_related('task', 'author').order_by('-created_at')[:limit_per_kind]
    for comment in comments:
        results.append({'kind': 'task_comment', 'id': comment.id, 'title': comment.task.title, 'snippet': comment.body[:160], 'target_type': 'task', 'target_id': comment.task_id, 'meta': comment.author.get_full_name() or comment.author.email})

    allowed_channels = set(accessible_chat_channels(workspace_id, request.user).values_list('name', flat=True))
    messages = ChatMessage.objects.filter(workspace_id=workspace_id, channel__in=allowed_channels, deleted_at__isnull=True).filter(message__icontains=query)
    if channel_filter:
        messages = messages.filter(channel=channel_filter)
    if since:
        messages = messages.filter(created_at__date__gte=since)
    for message in messages.select_related('author').order_by('-created_at')[:limit_per_kind]:
        results.append({'kind': 'chat_message', 'id': message.id, 'title': f'#{message.channel}', 'snippet': message.message[:160], 'target_type': 'chat_channel', 'target_id': message.channel, 'meta': message.author.get_full_name() or message.author.email, 'message_id': message.id, 'created_at': message.created_at.isoformat()})

    direct_messages = DirectMessage.objects.filter(conversation__workspace_id=workspace_id, conversation__participants=request.user, deleted_at__isnull=True).filter(message__icontains=query)
    if channel_filter:
        # A channel filter is about channels, so it leaves direct chats out.
        direct_messages = direct_messages.none()
    if since:
        direct_messages = direct_messages.filter(created_at__date__gte=since)
    for message in direct_messages.select_related('author', 'conversation').order_by('-created_at')[:limit_per_kind]:
        results.append({'kind': 'direct_message', 'id': message.id, 'title': 'Direct message', 'snippet': message.message[:160], 'target_type': 'direct_conversation', 'target_id': message.conversation_id, 'meta': message.author.get_full_name() or message.author.email, 'message_id': message.id, 'created_at': message.created_at.isoformat()})

    check_ins = CheckIn.objects.filter(workspace_id=workspace_id).filter(
        Q(completed__icontains=query) | Q(next_steps__icontains=query) | Q(blockers__icontains=query)
    ).select_related('user').order_by('-date')[:limit_per_kind]
    for check_in in check_ins:
        snippet = check_in.completed or check_in.next_steps or check_in.blockers
        results.append({'kind': 'check_in', 'id': check_in.id, 'title': f'{check_in.user.get_full_name() or check_in.user.email} - {display_date(check_in.date)}', 'snippet': (snippet or '')[:160], 'target_type': 'check_in', 'target_id': check_in.id, 'meta': check_in.date.isoformat()})

    follow_ups = FollowUp.objects.filter(workspace_id=workspace_id).filter(note__icontains=query).order_by('-updated_at')[:limit_per_kind]
    for follow_up in follow_ups:
        results.append({'kind': 'follow_up', 'id': follow_up.id, 'title': follow_up.note[:80], 'snippet': follow_up.note[:160], 'target_type': 'follow_up', 'target_id': follow_up.id, 'meta': follow_up.status})

    if kinds:
        results = [result for result in results if result['kind'] in kinds]
    return JsonResponse({'results': results, 'query': query})


@require_http_methods(['GET'])
def report_summary(request, workspace_id):
    report_membership, error = require_permission(request, workspace_id, 'view_reports')
    if error:
        return error
    tasks = visible_tasks(Task.objects.filter(workspace_id=workspace_id), workspace_id, request.user, report_membership).exclude(state='archived')
    report_range = request.GET.get('range', 'all')
    shift_user_id = request.GET.get('shift_user_id')
    try:
        shift_page = max(int(request.GET.get('shift_page', 1)), 1)
    except ValueError:
        return JsonResponse({'error': 'shift_page must be an integer.'}, status=400)
    if shift_user_id is not None and not shift_user_id.isdigit():
        return JsonResponse({'error': 'shift_user_id must be an integer.'}, status=400)
    today = timezone.localdate()
    from .reporting import PROGRESSABLE_STATUSES, apply_report_period
    tasks = apply_report_period(tasks, report_range, today=today)
    status_counts = {item['status']: item['count'] for item in tasks.values('status').annotate(count=Count('id'))}
    overdue_count = tasks.filter(due_date__lt=today, status__in=PROGRESSABLE_STATUSES).count()
    due_this_week = tasks.filter(due_date__gte=today, due_date__lte=today + timedelta(days=6), status__in=PROGRESSABLE_STATUSES).count()
    unassigned_count = tasks.filter(assignee__isnull=True).exclude(status__in=['done', 'cancelled']).count()
    completed_count = status_counts.get('done', 0)
    workload = []
    for membership in Membership.objects.filter(workspace_id=workspace_id).select_related('user'):
        assigned = tasks.filter(assignee=membership.user)
        workload.append({
            'user_id': membership.user_id,
            'user_name': membership.user.get_full_name() or membership.user.email,
            'total': assigned.count(),
            'open': assigned.exclude(status='done').count(),
            'blocked': assigned.filter(status='blocked').count(),
        })
    check_in_total = CheckIn.objects.filter(workspace_id=workspace_id, date=today).count()
    member_total = Membership.objects.filter(workspace_id=workspace_id).count()
    time_clock = time_clock_summary(workspace_id, report_range, today, user_id=shift_user_id, page=shift_page)
    task_count = tasks.count()
    applicable_count = tasks.exclude(status='cancelled').count()
    return JsonResponse({'summary': {
        'total_tasks': task_count,
        'status_counts': status_counts,
        'overdue_tasks': overdue_count,
        'due_this_week': due_this_week,
        'unassigned_tasks': unassigned_count,
        'completion_rate': round((completed_count / applicable_count) * 100) if applicable_count else 0,
        'blocked_tasks': status_counts.get('blocked', 0),
        'check_ins_today': check_in_total,
        'members': member_total,
        'workload': workload,
        'time_clock': time_clock,
    }})


def time_clock_summary(workspace_id, report_range, today, user_id=None, page=1, page_size=10):
    """Aggregate work shifts for the Reports page over the same window the task report uses."""
    from .reporting import named_period_start
    # A forgotten clock-out would otherwise be counted up to this very moment.
    close_abandoned_shifts(workspace_id)
    shifts = WorkShift.objects.filter(workspace_id=workspace_id).select_related('user')
    period_start = named_period_start(report_range, today)
    if period_start is not None:
        shifts = shifts.filter(date__gte=period_start)
    if user_id is not None:
        shifts = shifts.filter(user_id=user_id)
    now = timezone.now()
    by_member = {}
    total_seconds = 0
    total_break_seconds = 0
    open_count = 0
    for shift in shifts:
        worked = shift.worked_seconds(now)
        breaks = shift.elapsed_break_seconds(now)
        total_seconds += worked
        total_break_seconds += breaks
        if shift.is_open:
            open_count += 1
        entry = by_member.setdefault(shift.user_id, {
            'user_id': shift.user_id,
            'user_name': shift.user.get_full_name() or shift.user.email,
            'worked_seconds': 0,
            'break_seconds': 0,
            'shift_count': 0,
            'days': set(),
        })
        entry['worked_seconds'] += worked
        entry['break_seconds'] += breaks
        entry['shift_count'] += 1
        entry['days'].add(shift.date)
    members = sorted(by_member.values(), key=lambda entry: entry['worked_seconds'], reverse=True)
    for entry in members:
        entry['day_count'] = len(entry.pop('days'))
    shift_total = sum(entry['shift_count'] for entry in members)
    paginator = Paginator(shifts, page_size)
    try:
        recent_page = paginator.page(page)
    except EmptyPage:
        recent_page = paginator.page(paginator.num_pages)
    return {
        'total_seconds': total_seconds,
        'break_seconds': total_break_seconds,
        'shift_count': shift_total,
        'open_shifts': open_count,
        'average_seconds': round(total_seconds / shift_total) if shift_total else 0,
        'by_member': members,
        'recent': [shift.as_dict() for shift in recent_page.object_list],
        'recent_pagination': {
            'page': recent_page.number,
            'page_size': page_size,
            'total_count': paginator.count,
            'total_pages': paginator.num_pages,
        },
    }


DONE_ARCHIVE_AFTER = timedelta(days=60)


def archive_old_done_tasks(workspace_id, now=None):
    """Move tasks finished more than 60 days ago to Archived, where they can still be
    viewed and restored. Keeps the Done list to recent work. Returns how many moved."""
    now = now or timezone.now()
    cutoff = now - DONE_ARCHIVE_AFTER
    old = Task.objects.filter(workspace_id=workspace_id, status='done').exclude(state='archived').filter(
        Q(completed_at__lt=cutoff) | Q(completed_at__isnull=True, updated_at__lt=cutoff),
    )
    return old.update(state='archived', archived_at=now)


@require_http_methods(['GET', 'POST'])
def task_list(request, workspace_id=None):
    auth_error = require_authenticated(request)
    if auth_error:
        return auth_error

    if workspace_id is not None:
        _, error = require_workspace_member(request, workspace_id)
    else:
        workspace_id, error = requested_workspace(request, request.user)
    if error:
        return error

    if request.method == 'GET':
        archive_old_done_tasks(workspace_id)
        tasks = Task.objects.filter(workspace_id=workspace_id).select_related('assignee', 'project_ref', 'workstream_ref', 'phase_ref').prefetch_related('supporters', 'assignee_links', 'blocked_by', 'blocks')
        tasks = visible_tasks(tasks, workspace_id, request.user, membership_for(request.user, workspace_id))
        today = timezone.localdate()
        scope = request.GET.get('scope', 'all')
        project_filter = request.GET.get('project') or request.GET.get('project_id')
        if scope == 'operations':
            tasks = tasks.filter(project_ref__isnull=True)
        elif scope not in ('', 'all'):
            project_filter = scope
        if project_filter:
            try:
                tasks = tasks.filter(project_ref_id=int(project_filter))
            except ValueError:
                return JsonResponse({'error': 'Project filter must be an integer.'}, status=400)
        # `owner` matches any assignee, not just the primary. Filtering the join
        # on one id cannot duplicate a task: the through table is unique per user.
        filter_map = {'owner': 'assignees__id', 'supporter': 'supporters__id', 'workstream': 'workstream_ref_id', 'phase': 'phase_ref_id', 'status': 'status', 'priority': 'priority'}
        for parameter, lookup in filter_map.items():
            value = request.GET.get(parameter)
            if value:
                if parameter in {'owner', 'supporter', 'workstream', 'phase'}:
                    try:
                        value = int(value)
                    except ValueError:
                        return JsonResponse({'error': f'{parameter} filter must be an integer.'}, status=400)
                tasks = tasks.filter(**{lookup: value})
        date_from, date_error = parse_iso_date(request.GET.get('date_from'), 'date_from')
        if date_error:
            return JsonResponse({'error': date_error}, status=400)
        date_to, date_error = parse_iso_date(request.GET.get('date_to'), 'date_to')
        if date_error:
            return JsonResponse({'error': date_error}, status=400)
        if date_from:
            tasks = tasks.filter(due_date__gte=date_from)
        if date_to:
            tasks = tasks.filter(due_date__lte=date_to)
        if request.GET.get('overdue', '').lower() in {'1', 'true', 'yes'}:
            tasks = tasks.filter(due_date__lt=today).exclude(status='done')
        if request.GET.get('due_soon', '').lower() in {'1', 'true', 'yes'}:
            days = 7
            if project_filter:
                project = Project.objects.filter(id=project_filter, workspace_id=workspace_id).first()
                if project:
                    days = project.due_soon_days
                tasks = tasks.filter(due_date__gte=today, due_date__lte=today + timedelta(days=days)).exclude(status='done')
            else:
                setting = getattr(Workspace.objects.get(id=workspace_id), 'settings', None)
                if setting:
                    days = setting.due_soon_days
                due_scope = Q(project_ref__isnull=True, due_date__lte=today + timedelta(days=days))
                for project_id, project_days in Project.objects.filter(workspace_id=workspace_id).values_list('id', 'due_soon_days'):
                    due_scope |= Q(project_ref_id=project_id, due_date__lte=today + timedelta(days=project_days))
                tasks = tasks.filter(due_date__gte=today).filter(due_scope).exclude(status='done')
        if request.GET.get('unassigned', '').lower() in {'1', 'true', 'yes'}:
            tasks = tasks.filter(assignee__isnull=True)
        archived = request.GET.get('archived', 'false').lower()
        if archived in {'true', '1', 'yes'}:
            tasks = tasks.filter(state='archived')
        elif archived != 'all':
            tasks = tasks.exclude(state='archived')
        summary_requested = request.GET.get('summary', '').lower() in {'1', 'true', 'yes'}
        summary = task_scope_summary(tasks, today) if summary_requested else None
        focus = request.GET.get('focus', '').strip()
        open_filter = ~Q(status__in=('done', 'cancelled'))
        focus_filters = {
            'overdue': open_filter & Q(due_date__lt=today),
            'blocked': Q(status='blocked'),
            'unassigned': open_filter & Q(assignee__isnull=True),
            'due-today': open_filter & Q(due_date=today),
        }
        if focus in focus_filters:
            tasks = tasks.filter(focus_filters[focus])
        elif focus:
            return JsonResponse({'error': 'Unsupported focus value.'}, status=400)
        search = request.GET.get('search', '').strip()
        if search:
            tasks = tasks.filter(Q(title__icontains=search) | Q(description__icontains=search) | Q(code__icontains=search) | Q(project_ref__name__icontains=search) | Q(workstream_ref__name__icontains=search) | Q(phase_ref__name__icontains=search))
        terminal = request.GET.get('terminal', 'all').strip().lower()
        if terminal in {'open', 'active'}:
            tasks = tasks.filter(open_filter)
        elif terminal not in {'', 'all'}:
            return JsonResponse({'error': 'Unsupported terminal value.'}, status=400)
        sort = request.GET.get('sort', 'default')
        sort_fields = {'default': ('status', 'due_date', '-created_at'), 'due_date': ('due_date', 'id'), '-due_date': ('-due_date', 'id'), 'created_at': ('created_at', 'id'), '-created_at': ('-created_at', 'id'), 'updated_at': ('updated_at', 'id'), '-updated_at': ('-updated_at', 'id'), 'priority': ('priority', 'id'), '-priority': ('-priority', 'id'), 'title': ('title', 'id'), '-title': ('-title', 'id'), 'task_code': ('code', 'id'), '-task_code': ('-code', 'id')}
        if sort not in sort_fields:
            if sort != 'attention':
                return JsonResponse({'error': 'Unsupported sort value.'}, status=400)
        if sort == 'attention':
            risk_score = (
                Case(When(status='blocked', then=Value(50)), default=Value(0), output_field=IntegerField())
                + Case(When(open_filter & Q(due_date__lt=today), then=Value(40)), default=Value(0), output_field=IntegerField())
                + Case(When(open_filter & Q(due_date__gte=today, due_date__lte=today + timedelta(days=3)), then=Value(20)), default=Value(0), output_field=IntegerField())
                + Case(When(open_filter & Q(assignee__isnull=True), then=Value(15)), default=Value(0), output_field=IntegerField())
                + Case(When(open_filter & Q(priority='urgent'), then=Value(10)), default=Value(0), output_field=IntegerField())
                + Case(When(open_filter & Q(priority='high'), then=Value(5)), default=Value(0), output_field=IntegerField())
            )
            tasks = tasks.annotate(_team_risk=risk_score).order_by('-_team_risk', 'due_date', 'title', 'id')
        else:
            tasks = tasks.order_by(*sort_fields[sort])
        tasks = tasks.distinct()
        try:
            page_size = min(max(int(request.GET.get('page_size', 100)), 1), 200)
            page_number = max(int(request.GET.get('page', 1)), 1)
        except ValueError:
            return JsonResponse({'error': 'page and page_size must be integers.'}, status=400)
        paginator = Paginator(tasks, page_size)
        try:
            page = paginator.page(page_number)
        except EmptyPage:
            page = paginator.page(paginator.num_pages)
        payload = {'tasks': [task.as_dict() for task in page.object_list], 'pagination': {'page': page.number, 'page_size': page_size, 'total_items': paginator.count, 'total_pages': paginator.num_pages, 'has_next': page.has_next(), 'has_previous': page.has_previous()}}
        if summary is not None:
            payload['summary'] = summary
        return JsonResponse(payload)

    _, permission_error = require_permission(request, workspace_id, 'create_tasks')
    if permission_error:
        return permission_error

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)

    create_fields = {'title', 'description', 'assignee_name', 'project', 'bucket', 'status', 'due_date', 'start_date', 'actual_completion_date', 'progress_percent', 'estimate_minutes', 'blocker_details', 'recurrence', 'priority', 'labels', 'assignee_id', 'assignee_ids', 'project_id', 'supporter_ids', 'workstream_id', 'phase_id', 'state'}
    unknown_fields = set(payload) - create_fields
    if unknown_fields:
        return JsonResponse({'error': f'Unsupported fields: {", ".join(sorted(unknown_fields))}.'}, status=400)

    title = str(payload.get('title', '')).strip()
    if not title:
        return JsonResponse({'error': 'Task title is required.'}, status=400)
    if len(title) > 200:
        return JsonResponse({'error': 'Task title must be 200 characters or fewer.'}, status=400)

    membership = Membership.objects.get(workspace_id=workspace_id, user=request.user)

    assignee = None
    if payload.get('assignee_id'):
        assignee_id, id_error = parse_int(payload['assignee_id'], 'Assignee')
        if id_error:
            return JsonResponse({'error': id_error}, status=400)
        assignee = User.objects.filter(id=assignee_id, workspace_memberships__workspace_id=workspace_id).first()
        if assignee is None:
            return JsonResponse({'error': 'Assignee was not found in this workspace.'}, status=404)
    if membership.role == 'member' and assignee is None:
        assignee = request.user
    # `assignee_ids` is the full set; `assignee_id` above stays supported and is
    # treated as a one-element list, so the AI action path and the importer are
    # unaffected. The first id is the primary.
    assignee_ids = None
    if 'assignee_ids' in payload:
        if not isinstance(payload['assignee_ids'], list):
            return JsonResponse({'error': 'assignee_ids must be a list.'}, status=400)
        try:
            assignee_ids = list(dict.fromkeys(int(value) for value in payload['assignee_ids']))
        except (TypeError, ValueError):
            return JsonResponse({'error': 'assignee_ids must contain valid user IDs.'}, status=400)
        chosen = {user.id: user for user in User.objects.filter(id__in=assignee_ids, workspace_memberships__workspace_id=workspace_id)}
        if len(chosen) != len(assignee_ids):
            return JsonResponse({'error': 'Every assignee must belong to this workspace.'}, status=404)
        assignee = chosen[assignee_ids[0]] if assignee_ids else None
    project_ref = None
    if payload.get('project_id'):
        project_id, id_error = parse_int(payload['project_id'], 'Project')
        if id_error:
            return JsonResponse({'error': id_error}, status=400)
        project_ref = Project.objects.filter(id=project_id, workspace_id=workspace_id).first()
        if project_ref is None:
            return JsonResponse({'error': 'Project was not found in this workspace.'}, status=404)
    due_date = None
    if payload.get('due_date'):
        try:
            due_date = date.fromisoformat(str(payload['due_date']))
        except ValueError:
            return JsonResponse({'error': 'Due date must use YYYY-MM-DD format.'}, status=400)
    recurrence = str(payload.get('recurrence', 'none')).strip()
    if recurrence not in {choice[0] for choice in Task.RECURRENCE_CHOICES}:
        return JsonResponse({'error': 'Invalid recurrence rule.'}, status=400)
    priority = str(payload.get('priority', 'normal')).strip()
    if priority not in {choice[0] for choice in Task.PRIORITY_CHOICES}:
        return JsonResponse({'error': 'Invalid task priority.'}, status=400)
    bucket = str(payload.get('bucket', 'Backlog')).strip()
    if not bucket or len(bucket) > 80:
        return JsonResponse({'error': 'Bucket must be between 1 and 80 characters.'}, status=400)
    named_buckets = PlanBucket.objects.filter(workspace_id=workspace_id, name=bucket, is_active=True)
    # The same name can exist in several scopes, so prefer the one in the scope
    # the task names; the first of them is only the fallback for an unscoped task.
    plan_bucket = None
    requested_workstream = payload.get('workstream_id')
    if isinstance(requested_workstream, int) and not isinstance(requested_workstream, bool):
        plan_bucket = named_buckets.filter(workstream_id=requested_workstream).first()
    if plan_bucket is None and project_ref is not None:
        plan_bucket = named_buckets.filter(project_id=project_ref.id).first()
    if plan_bucket is None:
        plan_bucket = named_buckets.first()
    if plan_bucket is None:
        # The lane this task names is missing or archived, and a task naming no
        # live lane renders in no planner column at all. Put the lane back rather
        # than filing the task somewhere it cannot be seen.
        plan_bucket = ensure_bucket_named(workspace_id, bucket)
    workstream_ref = None
    if payload.get('workstream_id'):
        workstream_id, id_error = parse_int(payload['workstream_id'], 'Workstream')
        if id_error:
            return JsonResponse({'error': id_error}, status=400)
        workstream_ref = LookupValue.objects.filter(id=workstream_id, workspace_id=workspace_id, kind='workstream').first()
        if workstream_ref is None:
            return JsonResponse({'error': 'Workstream was not found in this workspace.'}, status=404)
    if plan_bucket and plan_bucket.project_id:
        if project_ref is not None and project_ref.id != plan_bucket.project_id:
            return JsonResponse({'error': 'The selected bucket belongs to a different project.'}, status=400)
        if workstream_ref is not None:
            return JsonResponse({'error': 'A project bucket cannot be combined with a workstream.'}, status=400)
        project_ref = project_ref or plan_bucket.project
    elif plan_bucket and plan_bucket.workstream_id:
        if workstream_ref is not None and workstream_ref.id != plan_bucket.workstream_id:
            return JsonResponse({'error': 'The selected bucket belongs to a different workstream.'}, status=400)
        if project_ref is not None:
            return JsonResponse({'error': 'A workstream bucket cannot be combined with a project.'}, status=400)
        workstream_ref = workstream_ref or plan_bucket.workstream
    elif project_ref is not None and workstream_ref is not None and workstream_ref.project_id != project_ref.id:
        return JsonResponse({'error': 'Choose a project or an operations workstream, not both.'}, status=400)
    labels, labels_error = parse_task_labels(payload.get('labels'))
    if labels_error:
        return JsonResponse({'error': labels_error}, status=400)

    max_position = Task.objects.filter(workspace_id=workspace_id, bucket=bucket).aggregate(max_position=Max('position'))['max_position']
    restricted = {'assignee_id', 'assignee_ids', 'assignee_name', 'project_id', 'project', 'supporter_ids', 'workstream_id', 'phase_id', 'state'}
    if is_board_member(request.user, project_ref, workstream_ref):
        restricted = {'state', 'phase_id'}
    elif (project_ref is not None or workstream_ref is not None) and not is_leader(membership):
        return JsonResponse({'error': 'You can only add tasks to boards you belong to.'}, status=403)
    if not membership.has_permission('edit_team_tasks') and restricted & set(payload):
        return JsonResponse({'error': 'You do not have permission to set ownership, project, lookup, supporter, or lifecycle fields.'}, status=403)
    if ('assignee_id' in payload or 'assignee_ids' in payload) and not membership.has_permission('assign_tasks'):
        return JsonResponse({'error': 'You do not have permission to assign tasks.'}, status=403)
    start_date, date_error = parse_iso_date(payload.get('start_date'), 'Start date')
    if date_error:
        return JsonResponse({'error': date_error}, status=400)
    actual_date, date_error = parse_iso_date(payload.get('actual_completion_date'), 'Actual completion date')
    if date_error:
        return JsonResponse({'error': date_error}, status=400)
    try:
        progress = int(payload.get('progress_percent', 0))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Progress must be a whole number between 0 and 100.'}, status=400)
    status = payload.get('status', 'todo')
    if status not in {choice[0] for choice in Task.STATUS_CHOICES}:
        return JsonResponse({'error': 'Invalid task status.'}, status=400)
    estimate_minutes, estimate_error = parse_estimate_minutes(payload.get('estimate_minutes'))
    if estimate_error:
        return JsonResponse({'error': estimate_error}, status=400)
    if status == 'done':
        progress = 100
        actual_date = actual_date or timezone.localdate()
    with transaction.atomic():
        workspace = Workspace.objects.get(id=workspace_id)
        code = reserve_task_code(workspace)
        task = Task(
            workspace_id=workspace_id, code=code, assignee=assignee, project_ref=project_ref, workstream_ref=workstream_ref,
            title=title, description=str(payload.get('description', '')).strip(),
            assignee_name=str(payload.get('assignee_name', '')).strip(), project=str(payload.get('project', '')).strip(),
            recurrence=recurrence, priority=priority, due_date=due_date, start_date=start_date,
            actual_completion_date=actual_date, progress_percent=progress,
            estimate_minutes=estimate_minutes,
            blocker_details=str(payload.get('blocker_details', '') or '').strip(), status=status,
            state=payload.get('state', 'active'), bucket=bucket,
            position=(max_position + 1) if max_position is not None else 0, labels=labels or [],
        )
        if workstream_ref is not None:
            task.workstream = workstream_ref.name
        if payload.get('phase_id'):
            phase_id, id_error = parse_int(payload['phase_id'], 'Phase')
            if id_error:
                return JsonResponse({'error': id_error}, status=400)
            phase_ref = LookupValue.objects.filter(id=phase_id, workspace_id=workspace_id, kind='phase').first()
            if phase_ref is None:
                return JsonResponse({'error': 'Phase was not found in this workspace.'}, status=404)
            task.phase_ref = phase_ref
            task.phase = phase_ref.name
        try:
            task.full_clean()
        except ValidationError as validation_error:
            return validation_error_response(validation_error)
        task.save()
        TaskCodeRegistry.objects.create(workspace_id=workspace_id, code=code, task_id=task.id)
        supporter_error = set_task_supporters(task, payload.get('supporter_ids'), request.user)
        if supporter_error:
            transaction.set_rollback(True)
            return supporter_error
        assignee_error = set_task_assignees(task, assignee_ids if assignee_ids is not None else ([assignee.id] if assignee else []), request.user)
        if assignee_error:
            transaction.set_rollback(True)
            return assignee_error
        TaskChangeHistory.objects.create(task=task, task_code=task.code, workspace_id=workspace_id, actor=request.user, field='created', previous_value=None, new_value={'title': task.title, 'status': task.status})
    record_task_activity(task, request.user, 'task_created', f'{request.user.get_full_name() or request.user.email} created task {task.title}.')
    for recipient in task.assignees.exclude(id=request.user.id):
        create_notification(workspace_id, recipient, 'task_assigned', 'You were assigned a task.', task.title, target_type='task', target_id=task.id)
    notify_managers(workspace_id, request.user, 'created task', task.title, target_type='task', target_id=task.id, dedup_key=f'created_task:{task.id}')
    return JsonResponse({'task': task.as_dict()}, status=201)


@require_http_methods(['PATCH'])
def task_reorder(request, workspace_id):
    _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    columns = payload.get('columns')
    if not isinstance(columns, list) or not columns:
        return JsonResponse({'error': 'columns must be a non-empty list.'}, status=400)
    tasks = {task.id: task for task in visible_tasks(Task.objects.filter(workspace_id=workspace_id), workspace_id, request.user, membership_for(request.user, workspace_id)).exclude(state='archived').prefetch_related('supporters', 'assignee_links', 'blocked_by', 'blocks')}
    supplied_ids = []
    updates = []
    reorder_history = []
    for column in columns:
        if not isinstance(column, dict):
            return JsonResponse({'error': 'Each column must include a bucket and task_ids.'}, status=400)
        bucket = str(column.get('bucket', '')).strip()
        task_ids = column.get('task_ids')
        if not bucket or len(bucket) > 80 or not isinstance(task_ids, list):
            return JsonResponse({'error': 'Each column must include a valid bucket and task_ids list.'}, status=400)
        for position, task_id in enumerate(task_ids):
            try:
                task_id = int(task_id)
            except (TypeError, ValueError):
                return JsonResponse({'error': 'task_ids must contain valid task IDs.'}, status=400)
            task = tasks.get(task_id)
            if task is None or task_id in supplied_ids:
                return JsonResponse({'error': 'Tasks must belong to the workspace and appear only once.'}, status=400)
            permission_error = require_task_editor(request, task)
            if permission_error:
                return permission_error
            supplied_ids.append(task_id)
            previous_bucket = task.bucket
            previous_position = task.position
            task.bucket = bucket
            task.position = position
            updates.append(task)
            if previous_bucket != bucket:
                reorder_history.append(TaskChangeHistory(task=task, task_code=task.code, workspace_id=workspace_id, actor=request.user, field='bucket', previous_value=previous_bucket, new_value=bucket))
            if previous_position != position:
                reorder_history.append(TaskChangeHistory(task=task, task_code=task.code, workspace_id=workspace_id, actor=request.user, field='position', previous_value=previous_position, new_value=position))
    with transaction.atomic():
        Task.objects.bulk_update(updates, ['bucket', 'position'])
        TaskChangeHistory.objects.bulk_create(reorder_history)
    if reorder_history:
        changed_task_ids = {history.task_id for history in reorder_history}
        record_activity(
            workspace_id, request.user, 'task_reordered',
            f'{request.user.get_full_name() or request.user.email} reordered {len(changed_task_ids)} task(s).',
            target_type='workspace', target_id=workspace_id,
        )
    return JsonResponse({'tasks': [task.as_dict() for task in updates]})


@require_http_methods(['GET', 'POST'])
def plan_bucket_list(request, workspace_id):
    membership_check = require_workspace_leader if request.method == 'POST' else require_workspace_member
    _, error = membership_check(request, workspace_id)
    if error:
        return error
    scope_project_id = None
    scope_workstream_id = None
    if request.method == 'GET':
        try:
            if request.GET.get('project_id'):
                scope_project_id = int(request.GET['project_id'])
            if request.GET.get('workstream_id'):
                scope_workstream_id = int(request.GET['workstream_id'])
        except ValueError:
            return JsonResponse({'error': 'Project and workstream filters must be integers.'}, status=400)
        archived_only = request.GET.get('archived') == '1'
        buckets = visible_buckets(PlanBucket.objects.filter(workspace_id=workspace_id, is_active=not archived_only), workspace_id, request.user, membership_for(request.user, workspace_id))
        if scope_project_id:
            buckets = buckets.filter(project_id=scope_project_id, workstream__isnull=True)
        elif scope_workstream_id:
            buckets = buckets.filter(workstream_id=scope_workstream_id, project__isnull=True)
        # With no scope given, return every bucket, including the workspace-wide
        # default that has neither a project nor a workstream. The client fetches
        # once and narrows the list itself, so excluding unscoped buckets here
        # left a freshly created workspace reporting no buckets at all.
        return JsonResponse({'buckets': [bucket.as_dict() for bucket in buckets]})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    name = str(payload.get('name', '')).strip()
    if not name or len(name) > 80:
        return JsonResponse({'error': 'Bucket name must be between 1 and 80 characters.'}, status=400)
    project_id = payload.get('project_id')
    workstream_id = payload.get('workstream_id')
    if bool(project_id) == bool(workstream_id):
        return JsonResponse({'error': 'Choose exactly one project or workstream for this bucket.'}, status=400)
    if project_id:
        project = Project.objects.filter(id=project_id, workspace_id=workspace_id).first()
        if project is None:
            return JsonResponse({'error': 'Project was not found.'}, status=404)
        scope = {'project_id': project.id, 'workstream_id': None}
    else:
        workstream = LookupValue.objects.filter(id=workstream_id, workspace_id=workspace_id, kind='workstream', project__isnull=True, is_active=True).first()
        if workstream is None:
            return JsonResponse({'error': 'Operations workstream was not found.'}, status=404)
        scope = {'project_id': None, 'workstream_id': workstream.id}
    try:
        bucket = PlanBucket.objects.create(workspace_id=workspace_id, name=name, position=PlanBucket.objects.filter(workspace_id=workspace_id, **scope).count(), **scope)
    except IntegrityError:
        return JsonResponse({'error': 'A bucket with this name already exists.'}, status=409)
    record_activity(
        workspace_id, request.user, 'bucket_created',
        f'{request.user.get_full_name() or request.user.email} created the {name} bucket.',
        target_type='workspace', target_id=workspace_id,
    )
    return JsonResponse({'bucket': bucket.as_dict()}, status=201)


@require_http_methods(['PATCH'])
def plan_bucket_reorder(request, workspace_id):
    _, error = require_workspace_leader(request, workspace_id)
    if error:
        return error
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    order = payload.get('bucket_ids')
    if not isinstance(order, list) or not order:
        return JsonResponse({'error': 'bucket_ids must be a non-empty list.'}, status=400)
    if payload.get('across_scopes'):
        return _reorder_buckets_across_scopes(workspace_id, order)
    project_id = payload.get('project_id')
    workstream_id = payload.get('workstream_id')
    if project_id and workstream_id:
        return JsonResponse({'error': 'Choose one project or workstream for this bucket order.'}, status=400)
    if project_id:
        scope = {'project_id': project_id, 'workstream_id': None}
    elif workstream_id:
        scope = {'project_id': None, 'workstream_id': workstream_id}
    else:
        scope = {'project_id': None, 'workstream_id': None}
    backlog_requested = any(
        isinstance(value, str) and value.strip().lower() == 'backlog'
        for value in order
    )
    if backlog_requested and (project_id or workstream_id):
        return JsonResponse({'error': 'Backlog can only be reordered in the workspace scope.'}, status=400)
    if backlog_requested:
        ensure_bucket_named(workspace_id, 'Backlog')
    buckets = list(PlanBucket.objects.filter(workspace_id=workspace_id, is_active=True, **scope))
    by_id = {bucket.id: bucket for bucket in buckets}
    default_backlog = next((bucket for bucket in buckets if bucket.name == 'Backlog'), None)
    try:
        ids = [
            default_backlog.id
            if isinstance(value, str) and value.strip().lower() == 'backlog'
            else int(value)
            for value in order
        ]
    except (TypeError, ValueError):
        return JsonResponse({'error': 'bucket_ids must contain valid bucket IDs.'}, status=400)
    if backlog_requested and default_backlog is None:
        return JsonResponse({'error': 'The default Backlog bucket could not be resolved.'}, status=409)
    if set(ids) != set(by_id) or len(ids) != len(by_id):
        return JsonResponse({'error': 'The bucket order must include every workspace bucket exactly once.'}, status=400)
    for position, bucket_id in enumerate(ids):
        bucket = by_id[bucket_id]
        if bucket.position != position:
            bucket.position = position
            bucket.save(update_fields=['position'])
    return JsonResponse({'buckets': [bucket.as_dict() for bucket in PlanBucket.objects.filter(workspace_id=workspace_id, is_active=True, **scope)]})


def _reorder_buckets_across_scopes(workspace_id, order):
    """Order lanes that a single board shows from more than one scope.

    Daily operations and the unfiltered Planner draw workspace-level lanes
    alongside workstream and project ones. Their on-screen sequence is
    PlanBucket.position, which is a single column across the whole workspace, so
    an order that interleaves scopes can only be written by numbering all of them
    together. The scoped branch above renumbers one scope from zero, which cannot
    express "this workstream lane sits between those two workspace lanes".

    Lanes the board did not show keep their relative order and follow the ones it
    did. Position only decides the sequence within whatever subset a board draws,
    so moving them along changes no other board.
    """
    # Two kinds of sentinel name a lane that has no row yet: 'backlog', and
    # 'legacy-<name>' for a lane that exists only because a task names it. Both
    # are materialised before the order is written, or the position has nothing
    # to attach to and the lane keeps drifting back.
    resolved = []
    for value in order:
        if not isinstance(value, str):
            resolved.append(value)
            continue
        text = value.strip()
        if text.lower() == 'backlog':
            resolved.append(ensure_bucket_named(workspace_id, 'Backlog').id)
        elif text.startswith('legacy-') and text[len('legacy-'):].strip():
            resolved.append(ensure_bucket_named(workspace_id, text[len('legacy-'):].strip()[:80]).id)
        else:
            resolved.append(value)
    active = list(PlanBucket.objects.filter(workspace_id=workspace_id, is_active=True))
    by_id = {bucket.id: bucket for bucket in active}
    try:
        ids = [int(value) for value in resolved]
    except (TypeError, ValueError):
        return JsonResponse({'error': 'bucket_ids must contain valid bucket IDs.'}, status=400)
    if len(set(ids)) != len(ids):
        return JsonResponse({'error': 'The bucket order must not repeat a bucket.'}, status=400)
    if any(bucket_id not in by_id for bucket_id in ids):
        return JsonResponse({'error': 'The bucket order names a bucket this workspace does not have.'}, status=400)
    trailing = [bucket.id for bucket in active if bucket.id not in set(ids)]
    for position, bucket_id in enumerate(ids + trailing):
        bucket = by_id[bucket_id]
        if bucket.position != position:
            bucket.position = position
            bucket.save(update_fields=['position'])
    return JsonResponse({'buckets': [bucket.as_dict() for bucket in PlanBucket.objects.filter(workspace_id=workspace_id, is_active=True)]})


def ensure_bucket_named(workspace_id, name):
    """Return an active unscoped bucket with this name, reviving or creating it.

    A task whose bucket names no bucket renders in no planner column at all, so
    every path that could leave a task pointing at a missing lane has to put the
    lane back first - a delete that removes one, and a task created or moved into
    a name no bucket carries.

    Only an unscoped bucket can be guessed at: neither a project nor a workstream
    is recoverable from a name alone, and an unscoped lane is the one every
    planner mode can draw.
    """
    bucket = PlanBucket.objects.filter(workspace_id=workspace_id, name=name, project__isnull=True, workstream__isnull=True).first()
    if bucket is None:
        position = 0 if name == 'Backlog' else PlanBucket.objects.filter(workspace_id=workspace_id, project__isnull=True, workstream__isnull=True).count()
        return PlanBucket.objects.create(workspace_id=workspace_id, name=name, position=position)
    if not bucket.is_active:
        bucket.is_active = True
        bucket.save(update_fields=['is_active'])
    return bucket


def ensure_backlog_bucket(workspace_id):
    """Return the workspace's default unscoped Backlog bucket."""
    return ensure_bucket_named(workspace_id, 'Backlog')


def tasks_in_bucket_scope(workspace_id, name, project_id=None, workstream_id=None):
    """The tasks a bucket owns, found by the name they carry.

    A task records its bucket as a plain name and the planner pairs the two by
    name, so the name is the only link between them. That name is unique only
    within a scope, so a task carrying a scope of its own belongs to its own
    scope's bucket, while a task carrying no scope belongs to this bucket only
    when no other scope claims the name. A task's project lives in project_ref -
    its `project` is free text.
    """
    tasks = Task.objects.filter(workspace_id=workspace_id, bucket=name)
    if not project_id and not workstream_id:
        return tasks
    in_scope = Q(project_ref_id=project_id) if project_id else Q(workstream_ref_id=workstream_id)
    shared_name = PlanBucket.objects.filter(workspace_id=workspace_id, name=name, is_active=True).exclude(
        project_id=project_id, workstream_id=workstream_id,
    ).exists()
    if not shared_name:
        in_scope |= Q(project_ref__isnull=True, workstream_ref__isnull=True)
    return tasks.filter(in_scope)


@require_http_methods(['PATCH', 'DELETE'])
def plan_bucket_detail(request, workspace_id, bucket_id):
    _, error = require_workspace_leader(request, workspace_id)
    if error:
        return error
    bucket = PlanBucket.objects.filter(id=bucket_id, workspace_id=workspace_id).first()
    if bucket is None:
        return JsonResponse({'error': 'Bucket was not found.'}, status=404)
    if request.method == 'DELETE':
        if request.GET.get('permanent') == '1':
            destination_id = request.GET.get('destination_bucket_id')
            if destination_id and str(destination_id) == str(bucket.id):
                return JsonResponse({'error': 'Choose a different bucket to move affected tasks into.'}, status=400)
            destination = PlanBucket.objects.filter(id=destination_id, workspace_id=workspace_id, project_id=bucket.project_id, workstream_id=bucket.workstream_id, is_active=True).first() if destination_id else None
            if destination_id and destination is None:
                return JsonResponse({'error': 'Choose an active bucket in the same scope for affected tasks.'}, status=400)
            # Resolve the landing bucket after the delete, so deleting Backlog
            # itself revives a fresh one instead of filing tasks under the name
            # of the row we are about to remove.
            affected = tasks_in_bucket_scope(workspace_id, bucket.name, bucket.project_id, bucket.workstream_id)
            bucket.delete()
            affected.update(bucket=destination.name if destination else ensure_backlog_bucket(workspace_id).name, updated_at=timezone.now())
            record_activity(
                workspace_id, request.user, 'bucket_deleted',
                f'{request.user.get_full_name() or request.user.email} deleted the {bucket.name} bucket.',
                target_type='workspace', target_id=workspace_id,
            )
            return JsonResponse({'deleted': bucket_id})
        bucket.is_active = False
        bucket.save(update_fields=['is_active'])
        record_activity(
            workspace_id, request.user, 'bucket_archived',
            f'{request.user.get_full_name() or request.user.email} archived the {bucket.name} bucket.',
            target_type='workspace', target_id=workspace_id,
        )
        return JsonResponse({'archived': bucket_id})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    if set(payload) - {'name', 'position', 'is_active'}:
        return JsonResponse({'error': 'Unsupported bucket fields.'}, status=400)
    previous_name = bucket.name
    if 'name' in payload:
        name = str(payload['name']).strip()
        if not name or len(name) > 80:
            return JsonResponse({'error': 'Bucket name must be between 1 and 80 characters.'}, status=400)
        # Names only have to be unique within a scope. A project bucket and a
        # workstream bucket may share a name, as may two buckets in different
        # projects. Checking the whole workspace rejected renames the scoped
        # constraint would have accepted.
        if PlanBucket.objects.filter(workspace_id=workspace_id, name=name, is_active=True, project_id=bucket.project_id, workstream_id=bucket.workstream_id).exclude(id=bucket.id).exists():
            return JsonResponse({'error': 'A bucket with this name already exists.'}, status=409)
        bucket.name = name
    if 'position' in payload:
        try:
            bucket.position = max(int(payload['position']), 0)
        except (TypeError, ValueError):
            return JsonResponse({'error': 'position must be a non-negative integer.'}, status=400)
    if 'is_active' in payload:
        if not isinstance(payload['is_active'], bool):
            return JsonResponse({'error': 'is_active must be a boolean.'}, status=400)
        bucket.is_active = payload['is_active']
    try:
        bucket.save()
    except IntegrityError:
        # The scoped constraint is the authority when a name is taken by an
        # archived bucket, which the active-only check above does not see.
        return JsonResponse({'error': 'A bucket with this name already exists.'}, status=409)
    if bucket.name != previous_name:
        # Tasks store the bucket by name, so a rename that skips this leaves
        # them pointing at a bucket that no longer exists - and a task whose
        # bucket names nothing renders in no planner column.
        tasks_in_bucket_scope(workspace_id, previous_name, bucket.project_id, bucket.workstream_id).update(bucket=bucket.name, updated_at=timezone.now())
    record_activity(
        workspace_id, request.user, 'bucket_updated',
        f'{request.user.get_full_name() or request.user.email} updated the {bucket.name} bucket.',
        target_type='workspace', target_id=workspace_id,
    )
    return JsonResponse({'bucket': bucket.as_dict()})



@require_http_methods(['GET', 'POST'])
def project_resource_list(request, workspace_id, project_id):
    permission_check = require_workspace_member if request.method == 'GET' else require_workspace_leader
    _, error = permission_check(request, workspace_id)
    if error:
        return error
    project = Project.objects.filter(id=project_id, workspace_id=workspace_id).first()
    if project is None:
        return JsonResponse({'error': 'Project was not found.'}, status=404)
    if request.method == 'GET':
        resources = ProjectResource.objects.filter(project_id=project_id, is_active=True)
        return JsonResponse({'resources': [resource.as_dict() for resource in resources]})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    name = str(payload.get('name', '')).strip()
    if not name or len(name) > 160:
        return JsonResponse({'error': 'Resource name must be between 1 and 160 characters.'}, status=400)
    resource_type = payload.get('resource_type', 'person')
    if resource_type not in dict(ProjectResource.RESOURCE_TYPES):
        return JsonResponse({'error': 'Invalid resource type.'}, status=400)
    task_id, id_error = parse_int(payload.get('task_id'), 'Task')
    if id_error:
        return JsonResponse({'error': id_error}, status=400)
    task = Task.objects.filter(id=task_id, workspace_id=workspace_id, project_ref_id=project_id).first() if task_id else None
    if task_id and task is None:
        return JsonResponse({'error': 'Task was not found in this project.'}, status=404)
    for field in ('capacity_percent', 'allocation_percent'):
        if payload.get(field) not in (None, ''):
            try:
                value = int(payload[field])
            except (TypeError, ValueError):
                return JsonResponse({'error': f'{field} must be a whole percentage.'}, status=400)
            if value < 0 or value > 100:
                return JsonResponse({'error': f'{field} must be between 0 and 100.'}, status=400)
    resource = ProjectResource.objects.create(project_id=project_id, task=task, name=name, resource_type=resource_type, role=str(payload.get('role', '')).strip(), availability=str(payload.get('availability', '')).strip(), capacity_percent=payload.get('capacity_percent') or None, allocation_percent=payload.get('allocation_percent') or None, file_url=str(payload.get('file_url', '')).strip(), notes=str(payload.get('notes', '')).strip())
    record_activity(
        workspace_id, request.user, 'project_resource_created',
        f'{request.user.get_full_name() or request.user.email} added project resource {resource.name}.',
        target_type='project', target_id=project.id,
    )
    return JsonResponse({'resource': resource.as_dict()}, status=201)


@require_http_methods(['PATCH', 'DELETE'])
def project_resource_detail(request, workspace_id, project_id, resource_id):
    _, error = require_workspace_leader(request, workspace_id)
    if error:
        return error
    resource = ProjectResource.objects.filter(id=resource_id, project_id=project_id, project__workspace_id=workspace_id).first()
    if resource is None:
        return JsonResponse({'error': 'Resource was not found.'}, status=404)
    if request.method == 'DELETE':
        resource.is_active = False
        resource.save(update_fields=['is_active'])
        notify_project_change(workspace_id, request.user, resource.project, 'archived a project resource', resource.name)
        return JsonResponse({'archived': resource_id})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    if set(payload) - {'name', 'resource_type', 'role', 'availability', 'capacity_percent', 'allocation_percent', 'file_url', 'task_id', 'notes'}:
        return JsonResponse({'error': 'Unsupported resource fields.'}, status=400)
    if 'name' in payload:
        name = str(payload['name']).strip()
        if not name or len(name) > 160:
            return JsonResponse({'error': 'Resource name must be between 1 and 160 characters.'}, status=400)
        resource.name = name
    if 'resource_type' in payload:
        if payload['resource_type'] not in dict(ProjectResource.RESOURCE_TYPES):
            return JsonResponse({'error': 'Invalid resource type.'}, status=400)
        resource.resource_type = payload['resource_type']
    if 'availability' in payload:
        resource.availability = str(payload['availability']).strip()
    if 'role' in payload:
        resource.role = str(payload['role']).strip()
    if 'file_url' in payload:
        resource.file_url = str(payload['file_url']).strip()
    if 'task_id' in payload:
        task_id, id_error = parse_int(payload['task_id'], 'Task')
        if id_error:
            return JsonResponse({'error': id_error}, status=400)
        resource.task = Task.objects.filter(id=task_id, workspace_id=workspace_id, project_ref_id=project_id).first() if task_id else None
        if task_id and resource.task is None:
            return JsonResponse({'error': 'Task was not found in this project.'}, status=404)
    for field in ('capacity_percent', 'allocation_percent'):
        if field in payload:
            if payload[field] in (None, ''):
                setattr(resource, field, None)
                continue
            try:
                value = int(payload[field])
            except (TypeError, ValueError):
                return JsonResponse({'error': f'{field} must be a whole percentage.'}, status=400)
            if value < 0 or value > 100:
                return JsonResponse({'error': f'{field} must be between 0 and 100.'}, status=400)
            setattr(resource, field, value)
    if 'notes' in payload:
        resource.notes = str(payload['notes']).strip()
    resource.save()
    record_activity(
        workspace_id, request.user, 'project_resource_updated',
        f'{request.user.get_full_name() or request.user.email} updated project resource {resource.name}.',
        target_type='project', target_id=project_id,
    )
    return JsonResponse({'resource': resource.as_dict()})


@require_http_methods(['GET', 'POST'])
def project_stakeholder_list(request, workspace_id, project_id):
    _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    project = Project.objects.filter(id=project_id, workspace_id=workspace_id).first()
    if project is None:
        return JsonResponse({'error': 'Project was not found.'}, status=404)
    if request.method == 'GET':
        stakeholders = ProjectStakeholder.objects.filter(project_id=project_id, is_active=True)
        return JsonResponse({'stakeholders': [stakeholder.as_dict() for stakeholder in stakeholders]})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    name = str(payload.get('name', '')).strip()
    if not name or len(name) > 160:
        return JsonResponse({'error': 'Stakeholder name must be between 1 and 160 characters.'}, status=400)
    influence = payload.get('influence', 'medium')
    interest = payload.get('interest', 'medium')
    if influence not in dict(ProjectStakeholder.INFLUENCE_CHOICES) or interest not in dict(ProjectStakeholder.INTEREST_CHOICES):
        return JsonResponse({'error': 'Invalid influence or interest.'}, status=400)
    stakeholder = ProjectStakeholder.objects.create(project_id=project_id, name=name, role=str(payload.get('role', '')).strip(), email=str(payload.get('email', '')).strip(), influence=influence, interest=interest, notes=str(payload.get('notes', '')).strip())
    record_activity(
        workspace_id, request.user, 'project_stakeholder_created',
        f'{request.user.get_full_name() or request.user.email} added stakeholder {stakeholder.name}.',
        target_type='project', target_id=project.id,
    )
    return JsonResponse({'stakeholder': stakeholder.as_dict()}, status=201)


@require_http_methods(['PATCH', 'DELETE'])
def project_stakeholder_detail(request, workspace_id, project_id, stakeholder_id):
    _, error = require_workspace_leader(request, workspace_id)
    if error:
        return error
    stakeholder = ProjectStakeholder.objects.filter(id=stakeholder_id, project_id=project_id, project__workspace_id=workspace_id).first()
    if stakeholder is None:
        return JsonResponse({'error': 'Stakeholder was not found.'}, status=404)
    if request.method == 'DELETE':
        stakeholder.is_active = False
        stakeholder.save(update_fields=['is_active'])
        notify_project_change(workspace_id, request.user, stakeholder.project, 'archived a stakeholder', stakeholder.name)
        return JsonResponse({'archived': stakeholder_id})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    if set(payload) - {'name', 'role', 'email', 'influence', 'interest', 'notes'}:
        return JsonResponse({'error': 'Unsupported stakeholder fields.'}, status=400)
    if 'name' in payload:
        name = str(payload['name']).strip()
        if not name or len(name) > 160:
            return JsonResponse({'error': 'Stakeholder name must be between 1 and 160 characters.'}, status=400)
        stakeholder.name = name
    if 'role' in payload:
        stakeholder.role = str(payload['role']).strip()
    if 'email' in payload:
        stakeholder.email = str(payload['email']).strip()
    if 'influence' in payload and payload['influence'] not in dict(ProjectStakeholder.INFLUENCE_CHOICES):
        return JsonResponse({'error': 'Invalid influence.'}, status=400)
    if 'interest' in payload and payload['interest'] not in dict(ProjectStakeholder.INTEREST_CHOICES):
        return JsonResponse({'error': 'Invalid interest.'}, status=400)
    for field in ('role', 'email', 'influence', 'interest', 'notes'):
        if field in payload:
            setattr(stakeholder, field, payload[field])
    stakeholder.save()
    record_activity(
        workspace_id, request.user, 'project_stakeholder_updated',
        f'{request.user.get_full_name() or request.user.email} updated stakeholder {stakeholder.name}.',
        target_type='project', target_id=project_id,
    )
    return JsonResponse({'stakeholder': stakeholder.as_dict()})


@require_http_methods(['GET', 'POST'])
def project_expense_list(request, workspace_id, project_id):
    permission_check = require_workspace_member if request.method == 'GET' else require_workspace_leader
    _, error = permission_check(request, workspace_id)
    if error:
        return error
    project = Project.objects.filter(id=project_id, workspace_id=workspace_id).first()
    if project is None:
        return JsonResponse({'error': 'Project was not found.'}, status=404)
    if request.method == 'GET':
        expenses = ProjectExpense.objects.filter(project_id=project_id, is_active=True)
        return JsonResponse({'expenses': [expense.as_dict() for expense in expenses]})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    name = str(payload.get('name', '')).strip()
    if not name or len(name) > 160:
        return JsonResponse({'error': 'Expense name must be between 1 and 160 characters.'}, status=400)
    category = payload.get('category', 'other')
    if category not in dict(ProjectExpense.CATEGORY_CHOICES):
        return JsonResponse({'error': 'Invalid expense category.'}, status=400)
    amount, amount_error = parse_money_amount(payload.get('amount'), 'amount', allow_null=False)
    if amount_error:
        return JsonResponse({'error': amount_error}, status=400)
    incurred_on, date_error = parse_iso_date(payload.get('incurred_on'), 'incurred_on')
    if date_error:
        return JsonResponse({'error': date_error}, status=400)
    if not isinstance(payload.get('is_committed', False), bool):
        return JsonResponse({'error': 'is_committed must be a boolean.'}, status=400)
    expense = ProjectExpense.objects.create(project_id=project_id, name=name, category=category, amount=amount, is_committed=payload.get('is_committed', False), incurred_on=incurred_on, notes=str(payload.get('notes', '')).strip(), receipt_url=str(payload.get('receipt_url', '')).strip())
    # Money is the one project field the other leaders cannot reconstruct from
    # their own view of the plan, so it is reported on entry and on change.
    notify_project_change(workspace_id, request.user, project, 'recorded a project expense', f'{name} ({amount})')
    return JsonResponse({'expense': expense.as_dict()}, status=201)


@require_http_methods(['PATCH', 'DELETE'])
def project_expense_detail(request, workspace_id, project_id, expense_id):
    _, error = require_workspace_leader(request, workspace_id)
    if error:
        return error
    expense = ProjectExpense.objects.filter(id=expense_id, project_id=project_id, project__workspace_id=workspace_id).first()
    if expense is None:
        return JsonResponse({'error': 'Expense was not found.'}, status=404)
    if request.method == 'DELETE':
        expense.is_active = False
        expense.save(update_fields=['is_active'])
        notify_project_change(workspace_id, request.user, expense.project, 'archived a project expense', expense.name)
        return JsonResponse({'archived': expense_id})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    if set(payload) - {'name', 'category', 'amount', 'is_committed', 'incurred_on', 'notes', 'receipt_url'}:
        return JsonResponse({'error': 'Unsupported expense fields.'}, status=400)
    if 'name' in payload:
        name = str(payload['name']).strip()
        if not name or len(name) > 160:
            return JsonResponse({'error': 'Expense name must be between 1 and 160 characters.'}, status=400)
        expense.name = name
    if 'category' in payload:
        if payload['category'] not in dict(ProjectExpense.CATEGORY_CHOICES):
            return JsonResponse({'error': 'Invalid expense category.'}, status=400)
        expense.category = payload['category']
    if 'amount' in payload:
        amount, amount_error = parse_money_amount(payload['amount'], 'amount', allow_null=False)
        if amount_error:
            return JsonResponse({'error': amount_error}, status=400)
        expense.amount = amount
    if 'incurred_on' in payload:
        incurred_on, date_error = parse_iso_date(payload['incurred_on'], 'incurred_on')
        if date_error:
            return JsonResponse({'error': date_error}, status=400)
        expense.incurred_on = incurred_on
    if 'notes' in payload:
        expense.notes = str(payload['notes']).strip()
    if 'receipt_url' in payload:
        expense.receipt_url = str(payload['receipt_url']).strip()
    if 'is_committed' in payload:
        if not isinstance(payload['is_committed'], bool):
            return JsonResponse({'error': 'is_committed must be a boolean.'}, status=400)
        expense.is_committed = payload['is_committed']
    expense.save()
    notify_project_change(workspace_id, request.user, expense.project, 'changed a project expense', f'{expense.name} ({expense.amount})')
    return JsonResponse({'expense': expense.as_dict()})


@require_http_methods(['GET', 'POST'])
def task_template_list(request, workspace_id):
    _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    if request.method == 'GET':
        templates = TaskTemplate.objects.filter(workspace_id=workspace_id)
        page, pagination = paginate_response(request, templates)
        if page is None:
            return pagination
        return JsonResponse({'task_templates': [template.as_dict() for template in page.object_list], 'pagination': pagination})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    name = str(payload.get('name', '')).strip()
    title = str(payload.get('title', '')).strip()
    if not name or len(name) > 120:
        return JsonResponse({'error': 'Template name must be between 1 and 120 characters.'}, status=400)
    if not title or len(title) > 200:
        return JsonResponse({'error': 'Task title must be between 1 and 200 characters.'}, status=400)
    priority = payload.get('priority', 'normal')
    if priority not in dict(Task.PRIORITY_CHOICES):
        return JsonResponse({'error': 'Invalid task priority.'}, status=400)
    recurrence = payload.get('recurrence', 'none')
    if recurrence not in dict(Task.RECURRENCE_CHOICES):
        return JsonResponse({'error': 'Invalid recurrence.'}, status=400)
    project_id, id_error = parse_int(payload.get('project_id'), 'Project')
    if id_error:
        return JsonResponse({'error': id_error}, status=400)
    project = Project.objects.filter(id=project_id, workspace_id=workspace_id).first() if project_id else None
    if project_id and project is None:
        return JsonResponse({'error': 'Project was not found.'}, status=404)
    # Scoped to the workspace like every other assignee lookup - the id alone is
    # global, so an unfiltered lookup let a template name an outsider and then
    # assign a real in-workspace task to them when the template was applied.
    assignee = None
    if payload.get('assignee_id'):
        assignee_id, id_error = parse_int(payload['assignee_id'], 'Assignee')
        if id_error:
            return JsonResponse({'error': id_error}, status=400)
        assignee = User.objects.filter(id=assignee_id, workspace_memberships__workspace_id=workspace_id).first()
        if assignee is None:
            return JsonResponse({'error': 'Assignee was not found in this workspace.'}, status=404)
    labels = payload.get('labels')
    if labels is not None and not isinstance(labels, list):
        return JsonResponse({'error': 'labels must be a list.'}, status=400)
    template = TaskTemplate.objects.create(
        workspace_id=workspace_id,
        name=name,
        title=title,
        description=str(payload.get('description', '')).strip(),
        priority=priority,
        bucket=str(payload.get('bucket', 'Backlog')).strip() or 'Backlog',
        recurrence=recurrence,
        project=project,
        assignee=assignee,
        workstream=str(payload.get('workstream', '')).strip(),
        labels=labels or [],
        created_by=request.user,
    )
    record_activity(
        workspace_id, request.user, 'task_template_created',
        f'{request.user.get_full_name() or request.user.email} created task template {template.name}.',
        target_type='workspace', target_id=workspace_id,
    )
    return JsonResponse({'task_template': template.as_dict()}, status=201)


@require_http_methods(['DELETE'])
def task_template_detail(request, workspace_id, template_id):
    _, error = require_workspace_leader(request, workspace_id)
    if error:
        return error
    template = TaskTemplate.objects.filter(id=template_id, workspace_id=workspace_id).first()
    if template is None:
        return JsonResponse({'error': 'Task template was not found.'}, status=404)
    template.delete()
    record_activity(
        workspace_id, request.user, 'task_template_deleted',
        f'{request.user.get_full_name() or request.user.email} deleted task template {template.name}.',
        target_type='workspace', target_id=workspace_id,
    )
    return JsonResponse({'deleted': template_id})


@require_http_methods(['POST'])
def task_template_apply(request, workspace_id, template_id):
    membership, error = require_permission(request, workspace_id, 'create_tasks')
    if error:
        return error
    template = TaskTemplate.objects.filter(id=template_id, workspace_id=workspace_id).first()
    if template is None:
        return JsonResponse({'error': 'Task template was not found.'}, status=404)
    if template.assignee_id and not membership.has_permission('assign_tasks'):
        return JsonResponse({'error': 'You do not have permission to assign tasks.'}, status=403)
    with transaction.atomic():
        workspace = Workspace.objects.get(id=workspace_id)
        code = reserve_task_code(workspace)
        max_position = Task.objects.filter(workspace_id=workspace_id, bucket=template.bucket).aggregate(max_position=Max('position'))['max_position']
        task = Task(
            workspace_id=workspace_id,
            code=code,
            title=template.title,
            description=template.description,
            priority=template.priority,
            bucket=template.bucket,
            recurrence=template.recurrence,
            project_ref=template.project,
            assignee=template.assignee,
            assignee_name=template.assignee.get_full_name() or template.assignee.email if template.assignee else '',
            project=template.project.name if template.project else '',
            workstream=template.workstream,
            labels=template.labels or [],
            position=(max_position + 1) if max_position is not None else 0,
        )
        try:
            task.full_clean()
        except ValidationError as validation_error:
            return validation_error_response(validation_error)
        task.save()
        TaskCodeRegistry.objects.create(workspace_id=workspace_id, code=code, task_id=task.id)
        TaskChangeHistory.objects.create(task=task, task_code=task.code, workspace_id=workspace_id, actor=request.user, field='created', previous_value=None, new_value={'title': task.title, 'status': task.status})
    record_task_activity(task, request.user, 'task_created', f'{request.user.get_full_name() or request.user.email} created task {task.title} from template {template.name}.')
    # A blueprint can carry an assignee, so applying it hands someone work the
    # same way the task form does - and that assignment used to arrive silently.
    if task.assignee_id and task.assignee_id != request.user.id:
        create_notification(workspace_id, task.assignee, 'task_assigned', 'You were assigned a task.', task.title, target_type='task', target_id=task.id)
    actor_name = request.user.get_full_name() or request.user.email
    notify_workspace_members(
        workspace_id, request.user,
        f'{actor_name} created task {task.title} from template {template.name}.',
        target_type='task', target_id=task.id,
        exclude_user_ids={task.assignee_id} if task.assignee_id else None,
    )
    return JsonResponse({'task': task.as_dict()}, status=201)


@require_http_methods(['GET', 'POST'])
def project_template_list(request, workspace_id):
    _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    if request.method == 'GET':
        templates = ProjectTemplate.objects.filter(workspace_id=workspace_id)
        page, pagination = paginate_response(request, templates)
        if page is None:
            return pagination
        return JsonResponse({'project_templates': [template.as_dict() for template in page.object_list], 'pagination': pagination})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    name = str(payload.get('name', '')).strip()
    project_name = str(payload.get('project_name', '')).strip()
    if not name or len(name) > 120:
        return JsonResponse({'error': 'Template name must be between 1 and 120 characters.'}, status=400)
    if not project_name or len(project_name) > 160:
        return JsonResponse({'error': 'Project name must be between 1 and 160 characters.'}, status=400)
    try:
        due_days = int(payload.get('due_days', 14))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'due_days must be an integer.'}, status=400)
    if not 0 <= due_days <= 365:
        return JsonResponse({'error': 'due_days must be between 0 and 365.'}, status=400)
    template = ProjectTemplate.objects.create(
        workspace_id=workspace_id,
        name=name,
        project_name=project_name,
        description=str(payload.get('description', '')).strip(),
        due_days=due_days,
        created_by=request.user,
    )
    record_activity(
        workspace_id, request.user, 'project_template_created',
        f'{request.user.get_full_name() or request.user.email} created project template {template.name}.',
        target_type='workspace', target_id=workspace_id,
    )
    return JsonResponse({'project_template': template.as_dict()}, status=201)


@require_http_methods(['DELETE'])
def project_template_detail(request, workspace_id, template_id):
    _, error = require_workspace_leader(request, workspace_id)
    if error:
        return error
    template = ProjectTemplate.objects.filter(id=template_id, workspace_id=workspace_id).first()
    if template is None:
        return JsonResponse({'error': 'Project template was not found.'}, status=404)
    template.delete()
    record_activity(
        workspace_id, request.user, 'project_template_deleted',
        f'{request.user.get_full_name() or request.user.email} deleted project template {template.name}.',
        target_type='workspace', target_id=workspace_id,
    )
    return JsonResponse({'deleted': template_id})


@require_http_methods(['POST'])
def project_template_apply(request, workspace_id, template_id):
    _, error = require_workspace_leader(request, workspace_id)
    if error:
        return error
    template = ProjectTemplate.objects.filter(id=template_id, workspace_id=workspace_id).first()
    if template is None:
        return JsonResponse({'error': 'Project template was not found.'}, status=404)
    project = Project.objects.create(
        workspace_id=workspace_id,
        name=template.project_name,
        description=template.description,
        status='planning',
        due_date=date.today() + timedelta(days=template.due_days),
    )
    record_activity(workspace_id, request.user, 'project_created', f'{request.user.get_full_name() or request.user.email} created project {project.name} from template {template.name}.')
    # A new project changes the workspace's shape for everyone, not just for the
    # leader who applied the blueprint.
    actor_name = request.user.get_full_name() or request.user.email
    notify_workspace_members(
        workspace_id, request.user,
        f'{actor_name} created a project from a blueprint: {project.name}',
        target_type='project', target_id=project.id,
    )
    return JsonResponse({'project': project.as_dict()}, status=201)


@require_http_methods(['GET', 'POST'])
def saved_view_list(request, workspace_id):
    _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    if request.method == 'GET':
        views = SavedView.objects.filter(workspace_id=workspace_id).filter(Q(user=request.user) | Q(shared=True))
        return JsonResponse({'saved_views': [view.as_dict() for view in views]})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    name = str(payload.get('name', '')).strip()
    filter_value = str(payload.get('filter', 'all')).strip()
    search = str(payload.get('search', '')).strip()
    project_scope = str(payload.get('project_scope', 'all')).strip() or 'all'
    if not name or len(name) > 100:
        return JsonResponse({'error': 'Saved view name must be between 1 and 100 characters.'}, status=400)
    if len(filter_value) > 300 or len(search) > 200 or len(project_scope) > 80:
        return JsonResponse({'error': 'Saved view filters and searches are too long.'}, status=400)
    shared = payload.get('shared') is True
    view, _ = SavedView.objects.update_or_create(workspace_id=workspace_id, user=request.user, name=name, defaults={'filter_value': filter_value, 'search': search, 'project_scope': project_scope, 'shared': shared})
    return JsonResponse({'saved_view': view.as_dict()}, status=201)


@require_http_methods(['DELETE'])
def saved_view_detail(request, workspace_id, view_id):
    _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    view = SavedView.objects.filter(id=view_id, workspace_id=workspace_id, user=request.user).first()
    if view is None:
        return JsonResponse({'error': 'Saved view was not found.'}, status=404)
    view.delete()
    return JsonResponse({'deleted': view_id})


@require_http_methods(['GET', 'PATCH', 'DELETE'])
def task_detail(request, task_id):
    task = get_object_or_404(Task, id=task_id, workspace_id__in=user_workspace_ids(request.user)) if request.user.is_authenticated else None
    if task is None:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    membership = Membership.objects.filter(workspace_id=task.workspace_id, user=request.user).first()
    if membership is None:
        return JsonResponse({'error': 'You do not belong to this workspace.'}, status=403)
    if not task_is_visible(task, request.user, membership):
        return JsonResponse({'error': 'Task was not found.'}, status=404)

    if request.method == 'GET':
        return JsonResponse({'task': task.as_dict()})

    if request.method == 'DELETE':
        if membership.role not in {'owner', 'manager'}:
            return JsonResponse({'error': 'Only owners and managers can archive tasks.'}, status=403)
        hard_delete = request.GET.get('permanent', '').lower() in {'1', 'true', 'yes'}
        if hard_delete:
            if membership.role != 'owner':
                return JsonResponse({'error': 'Only workspace owners can permanently delete tasks.'}, status=403)
            task_title = task.title
            related_user_ids = task_activity_user_ids(task, include_commenters=True)
            TaskChangeHistory.objects.create(task=task, task_code=task.code, workspace_id=task.workspace_id, actor=request.user, field='permanently_deleted', previous_value={'title': task.title, 'state': task.state}, new_value=None)
            for attachment in task.attachments.all():
                attachment.file.delete(save=False)
            task.delete()
            record_activity(task.workspace_id, request.user, 'task_permanently_deleted', f'{request.user.get_full_name() or request.user.email} permanently deleted task {task_title}.', related_user_ids=related_user_ids)
            notify_managers(task.workspace_id, request.user, 'deleted task', task_title, target_type='task', target_id=task_id, immediate=True, dedup_key=f'deleted_task:{task_id}')
            return JsonResponse({'deleted': task_id, 'permanent': True})
        previous_state = task.state
        task.state = 'archived'
        task.archived_at = timezone.now()
        task.archived_by = request.user
        task.save(update_fields=['state', 'archived_at', 'archived_by', 'updated_at'])
        record_task_changes(task, request.user, {'state': previous_state}, ['state'])
        record_task_activity(task, request.user, 'task_archived', f'{request.user.get_full_name() or request.user.email} archived task {task.title}.')
        notify_managers(task.workspace_id, request.user, 'archived task', task.title, target_type='task', target_id=task.id, immediate=True, dedup_key=f'archived_task:{task.id}')
        return JsonResponse({'deleted': task_id, 'archived': True, 'task': task.as_dict()})

    # Someone added to the board the task sits on may edit it, whatever their role.
    board_editor = task_board_member(task, request.user)
    if not membership.has_permission('edit_team_tasks') and not board_editor:
        if not task_has_assignee(task, request.user.id):
            return JsonResponse({'error': 'You can only update tasks assigned to you.'}, status=403)
        if not membership.has_permission('edit_own_tasks'):
            return JsonResponse({'error': 'You do not have permission to edit tasks.'}, status=403)

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)

    allowed_fields = {'title', 'description', 'assignee_name', 'project', 'bucket', 'status', 'due_date', 'start_date', 'actual_completion_date', 'progress_percent', 'estimate_minutes', 'blocker_details', 'recurrence', 'priority', 'labels', 'assignee_id', 'assignee_ids', 'project_id', 'supporter_ids', 'workstream_id', 'phase_id', 'state', 'blocked_by_ids'}
    unknown_fields = set(payload) - allowed_fields
    if unknown_fields:
        return JsonResponse({'error': f'Unsupported fields: {", ".join(sorted(unknown_fields))}.'}, status=400)
    leader_fields = {'assignee_id', 'assignee_ids', 'assignee_name', 'project_id', 'project', 'supporter_ids', 'workstream_id', 'phase_id', 'state'}
    if board_editor:
        # Board members change the work itself; moving it to another board or archiving it stays with leaders.
        leader_fields = {'project_id', 'project', 'workstream_id', 'phase_id', 'state'}
    if not membership.has_permission('edit_team_tasks') and leader_fields & set(payload):
        return JsonResponse({'error': 'You do not have permission to change ownership, project, lookup, supporter, or lifecycle fields.'}, status=403)
    if ('assignee_id' in payload or 'assignee_ids' in payload) and not membership.has_permission('assign_tasks'):
        return JsonResponse({'error': 'You do not have permission to assign tasks.'}, status=403)

    material_fields = ['title', 'description', 'assignee_id', 'project_ref_id', 'bucket', 'status', 'due_date', 'start_date', 'actual_completion_date', 'progress_percent', 'estimate_minutes', 'blocker_details', 'recurrence', 'priority', 'labels', 'workstream_ref_id', 'phase_ref_id', 'state']
    previous_values = task_snapshot(task, material_fields)
    previous_supporters = list(task.supporters.values_list('id', flat=True))
    previous_assignee_ids = [user.id for user in task.assignee_users()]

    previous_title = task.title
    previous_status = task.status
    previous_priority = task.priority
    previous_due_date = task.due_date
    previous_recurrence = task.recurrence
    previous_bucket = task.bucket
    previous_labels = list(task.labels or [])
    previous_project = task.project_ref

    if 'title' in payload:
        title = str(payload['title']).strip()
        if not title or len(title) > 200:
            return JsonResponse({'error': 'Task title must be between 1 and 200 characters.'}, status=400)
        task.title = title

    if 'status' in payload:
        valid_statuses = {choice[0] for choice in Task.STATUS_CHOICES}
        if payload['status'] not in valid_statuses:
            return JsonResponse({'error': 'Invalid task status.'}, status=400)
        task.status = payload['status']
        task.completed_at = timezone.now() if task.status == 'done' else None
        if task.status == 'done':
            task.progress_percent = 100
            task.actual_completion_date = task.actual_completion_date or timezone.localdate()
        elif previous_status == 'done' and 'progress_percent' not in payload:
            task.progress_percent = 0
            task.actual_completion_date = None

    if 'recurrence' in payload:
        if payload['recurrence'] not in {choice[0] for choice in Task.RECURRENCE_CHOICES}:
            return JsonResponse({'error': 'Invalid recurrence rule.'}, status=400)
        task.recurrence = payload['recurrence']

    if 'priority' in payload:
        if payload['priority'] not in {choice[0] for choice in Task.PRIORITY_CHOICES}:
            return JsonResponse({'error': 'Invalid task priority.'}, status=400)
        task.priority = payload['priority']

    if 'labels' in payload:
        labels, labels_error = parse_task_labels(payload['labels'])
        if labels_error:
            return JsonResponse({'error': labels_error}, status=400)
        task.labels = labels

    if 'bucket' in payload:
        bucket = str(payload['bucket']).strip()
        if not bucket or len(bucket) > 80:
            return JsonResponse({'error': 'Bucket must be between 1 and 80 characters.'}, status=400)
        # Same reason as on create: a task naming no live lane is a task no
        # planner column draws, so the lane has to exist before the move.
        if not PlanBucket.objects.filter(workspace_id=task.workspace_id, name=bucket, is_active=True).exists():
            ensure_bucket_named(task.workspace_id, bucket)
        task.bucket = bucket

    if 'due_date' in payload and payload['due_date']:
        try:
            task.due_date = date.fromisoformat(str(payload['due_date']))
        except ValueError:
            return JsonResponse({'error': 'Due date must use YYYY-MM-DD format.'}, status=400)
    if 'due_date' in payload and not payload['due_date']:
        task.due_date = None

    for payload_field, model_field, label in (
        ('start_date', 'start_date', 'Start date'),
        ('actual_completion_date', 'actual_completion_date', 'Actual completion date'),
    ):
        if payload_field in payload:
            parsed, date_error = parse_iso_date(payload[payload_field], label)
            if date_error:
                return JsonResponse({'error': date_error}, status=400)
            setattr(task, model_field, parsed)
    if 'progress_percent' in payload:
        try:
            task.progress_percent = int(payload['progress_percent'])
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Progress must be a whole number between 0 and 100.'}, status=400)
    if 'estimate_minutes' in payload:
        estimate_minutes, estimate_error = parse_estimate_minutes(payload['estimate_minutes'])
        if estimate_error:
            return JsonResponse({'error': estimate_error}, status=400)
        task.estimate_minutes = estimate_minutes
    if 'blocker_details' in payload:
        task.blocker_details = str(payload['blocker_details'] or '').strip()

    if 'assignee_id' in payload:
        assignee_id, id_error = parse_int(payload['assignee_id'], 'Assignee')
        if id_error:
            return JsonResponse({'error': id_error}, status=400)
        task.assignee = User.objects.filter(id=assignee_id, workspace_memberships__workspace_id=task.workspace_id).first() if assignee_id else None
        if assignee_id and task.assignee is None:
            return JsonResponse({'error': 'Assignee was not found in this workspace.'}, status=404)
    if 'project_id' in payload:
        project_id, id_error = parse_int(payload['project_id'], 'Project')
        if id_error:
            return JsonResponse({'error': id_error}, status=400)
        task.project_ref = Project.objects.filter(id=project_id, workspace_id=task.workspace_id).first() if project_id else None
        if project_id and task.project_ref is None:
            return JsonResponse({'error': 'Project was not found in this workspace.'}, status=404)

    for payload_field, relation_field, legacy_field, kind in (
        ('workstream_id', 'workstream_ref', 'workstream', 'workstream'),
        ('phase_id', 'phase_ref', 'phase', 'phase'),
    ):
        if payload_field in payload:
            lookup_id, id_error = parse_int(payload[payload_field], kind.title())
            if id_error:
                return JsonResponse({'error': id_error}, status=400)
            lookup = LookupValue.objects.filter(id=lookup_id, workspace_id=task.workspace_id, kind=kind).first() if lookup_id else None
            if lookup_id and lookup is None:
                return JsonResponse({'error': f'{kind.title()} was not found in this workspace.'}, status=404)
            setattr(task, relation_field, lookup)
            setattr(task, legacy_field, lookup.name if lookup else '')

    if 'state' in payload:
        if payload['state'] not in {choice[0] for choice in Task.STATE_CHOICES}:
            return JsonResponse({'error': 'Invalid task lifecycle state.'}, status=400)
        task.state = payload['state']
        task.archived_at = timezone.now() if task.state == 'archived' else None
        task.archived_by = request.user if task.state == 'archived' else None

    for field in {'description', 'assignee_name', 'project'} & set(payload):
        setattr(task, field, str(payload[field] or '').strip())

    try:
        task.full_clean()
    except ValidationError as validation_error:
        return validation_error_response(validation_error)
    with transaction.atomic():
        task.save()
        supporter_error = set_task_supporters(task, payload.get('supporter_ids') if 'supporter_ids' in payload else None, request.user)
        if supporter_error:
            transaction.set_rollback(True)
            return supporter_error
        blocked_by_error = set_task_blocked_by(task, payload.get('blocked_by_ids') if 'blocked_by_ids' in payload else None)
        if blocked_by_error:
            transaction.set_rollback(True)
            return blocked_by_error
        # An `assignee_id`-only patch is a one-element set, so the link rows stay
        # in step with the FK that was written just above.
        if 'assignee_ids' in payload:
            requested_assignee_ids = payload['assignee_ids']
        elif 'assignee_id' in payload:
            requested_assignee_ids = [task.assignee_id] if task.assignee_id else []
        else:
            requested_assignee_ids = None
        assignee_error = set_task_assignees(task, requested_assignee_ids, request.user)
        if assignee_error:
            transaction.set_rollback(True)
            return assignee_error
        changed_fields = record_task_changes(task, request.user, previous_values, material_fields)
        if 'supporter_ids' in payload:
            new_supporters = list(task.supporters.values_list('id', flat=True))
            if sorted(previous_supporters) != sorted(new_supporters):
                TaskChangeHistory.objects.create(task=task, task_code=task.code, workspace_id=task.workspace_id, actor=request.user, field='supporter_ids', previous_value=previous_supporters, new_value=new_supporters)
        if 'assignee_ids' in payload:
            new_assignee_ids = list(task.assignee_links.order_by('position').values_list('user_id', flat=True))
            if previous_assignee_ids != new_assignee_ids:
                TaskChangeHistory.objects.create(task=task, task_code=task.code, workspace_id=task.workspace_id, actor=request.user, field='assignee_ids', previous_value=previous_assignee_ids, new_value=new_assignee_ids)
    completed = previous_status != 'done' and task.status == 'done'
    manager_changes = [field for field in changed_fields if field not in {'progress_percent', 'actual_completion_date'}]
    if completed:
        notify_managers(task.workspace_id, request.user, 'completed task', task.title, target_type='task', target_id=task.id, immediate=True, dedup_key=f'completed_task:{task.id}')
    elif manager_changes:
        notify_managers(task.workspace_id, request.user, 'updated task', task.title, target_type='task', target_id=task.id)
    actor_name = request.user.get_full_name() or request.user.email
    task_related_user_ids = task_activity_user_ids(task, include_commenters=True)
    if previous_status != task.status:
        record_activity(task.workspace_id, request.user, 'task_status', f'{actor_name} moved {task.title} to {task.get_status_display()}.', related_user_ids=task_related_user_ids)
        notify_task_activity(task, request.user, 'task_status', f'Task status changed: {task.title}', task.get_status_display(), immediate=True)
    if previous_title != task.title:
        record_activity(task.workspace_id, request.user, 'task_title', f'{actor_name} renamed task {previous_title} to {task.title}.', related_user_ids=task_related_user_ids)
    if previous_priority != task.priority:
        record_activity(task.workspace_id, request.user, 'task_priority', f'{actor_name} changed the priority of {task.title} to {task.get_priority_display()}.', related_user_ids=task_related_user_ids)
    if previous_due_date != task.due_date:
        due_label = display_date(task.due_date) if task.due_date else 'no due date'
        record_activity(task.workspace_id, request.user, 'task_due_date', f'{actor_name} changed the due date of {task.title} to {due_label}.', related_user_ids=task_related_user_ids)
    if previous_recurrence != task.recurrence:
        record_activity(task.workspace_id, request.user, 'task_recurrence', f'{actor_name} changed recurrence for {task.title} to {task.get_recurrence_display()}.', related_user_ids=task_related_user_ids)
    if previous_bucket != task.bucket:
        record_activity(task.workspace_id, request.user, 'task_bucket', f'{actor_name} moved {task.title} to the {task.bucket} bucket.', related_user_ids=task_related_user_ids)
    if previous_labels != list(task.labels or []):
        record_activity(task.workspace_id, request.user, 'task_labels', f'{actor_name} updated labels for {task.title}.', related_user_ids=task_related_user_ids)
    if previous_project != task.project_ref:
        if task.project_ref:
            record_activity(task.workspace_id, request.user, 'task_project', f'{actor_name} assigned {task.title} to project {task.project_ref.name}.', related_user_ids=task_related_user_ids)
        else:
            record_activity(task.workspace_id, request.user, 'task_project', f'{actor_name} removed {task.title} from its project.', related_user_ids=task_related_user_ids)
    added_assignees = [user for user in task.assignee_users() if user.id not in previous_assignee_ids and user.id != request.user.id]
    if added_assignees:
        names = ', '.join(user.get_full_name() or user.email for user in added_assignees)
        record_activity(task.workspace_id, request.user, 'task_assigned', f'{actor_name} assigned {task.title} to {names}.', related_user_ids=task_related_user_ids)
        for recipient in added_assignees:
            create_notification(task.workspace_id, recipient, 'task_assigned', 'You were assigned a task.', task.title, target_type='task', target_id=task.id)
    next_task = None
    if previous_status != 'done' and task.status == 'done' and task.recurrence != 'none':
        with transaction.atomic():
            next_code = reserve_task_code(task.workspace)
            next_task = Task.objects.create(
                workspace=task.workspace, code=next_code, assignee=task.assignee,
                project_ref=task.project_ref, title=task.title, description=task.description,
                assignee_name=task.assignee_name, project=task.project,
                workstream=task.workstream, phase=task.phase, workstream_ref=task.workstream_ref,
                phase_ref=task.phase_ref, bucket=task.bucket, labels=task.labels,
                due_date=next_recurrence_date(task.due_date, task.recurrence),
                recurrence=task.recurrence, priority=task.priority,
            )
            TaskCodeRegistry.objects.create(workspace=task.workspace, code=next_code, task_id=next_task.id)
            for link in task.supporter_links.all():
                TaskSupporter.objects.create(task=next_task, user_id=link.user_id, added_by=request.user)
            for link in task.assignee_links.all():
                TaskAssignee.objects.create(task=next_task, user_id=link.user_id, added_by=request.user, position=link.position)
            TaskChangeHistory.objects.create(task=next_task, task_code=next_code, workspace=task.workspace, actor=request.user, field='created_by_recurrence', previous_value=None, new_value={'source_task_id': task.id})
        record_activity(task.workspace_id, request.user, 'task_recurred', f'Created the next {task.recurrence} occurrence of {task.title}.', related_user_ids=task_related_user_ids)
    return JsonResponse({'task': task.as_dict(), 'next_task': next_task.as_dict() if next_task else None})


@require_http_methods(['GET', 'POST'])
def task_comment_list(request, task_id):
    auth_error = require_authenticated(request)
    if auth_error:
        return auth_error
    task = visible_task_or_none(request.user, task_id)
    if task is None:
        return JsonResponse({'error': 'Task was not found.'}, status=404)
    if request.method == 'GET':
        comments = TaskComment.objects.filter(task=task).select_related('author')
        return JsonResponse({'comments': [comment.as_dict() for comment in comments]})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    body = str(payload.get('body', '')).strip()
    if not body or len(body) > 4000:
        return JsonResponse({'error': 'Comment must be between 1 and 4000 characters.'}, status=400)
    comment = TaskComment.objects.create(task=task, author=request.user, body=body)
    record_task_activity(task, request.user, 'task_comment', f'{request.user.get_full_name() or request.user.email} commented on {task.title}.', include_commenters=True)
    notify_task_activity(task, request.user, 'task_comment', f'New comment on {task.title}', body[:120], immediate=True)
    notify_managers(task.workspace_id, request.user, 'commented on task', task.title, target_type='task', target_id=task.id)
    notify_mentions(task.workspace_id, request.user, body, 'task', task.id, exclude_user_ids={recipient.id for recipient in task_activity_recipients(task, request.user)})
    return JsonResponse({'comment': comment.as_dict()}, status=201)


@require_http_methods(['GET', 'POST'])
def task_subtask_list(request, task_id):
    auth_error = require_authenticated(request)
    if auth_error:
        return auth_error
    task = visible_task_or_none(request.user, task_id)
    if task is None:
        return JsonResponse({'error': 'Task was not found.'}, status=404)
    if request.method == 'POST':
        permission_error = require_task_editor(request, task)
        if permission_error:
            return permission_error
    if request.method == 'GET':
        subtasks = TaskSubtask.objects.filter(task=task).select_related('assignee')
        return JsonResponse({'subtasks': [subtask.as_dict() for subtask in subtasks]})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    title = str(payload.get('title', '')).strip()
    if not title or len(title) > 200:
        return JsonResponse({'error': 'Subtask title must be between 1 and 200 characters.'}, status=400)
    assignee = None
    if payload.get('assignee_id'):
        assignee_id, id_error = parse_int(payload['assignee_id'], 'Assignee')
        if id_error:
            return JsonResponse({'error': id_error}, status=400)
        assignee = User.objects.filter(id=assignee_id, workspace_memberships__workspace_id=task.workspace_id).first()
        if assignee is None:
            return JsonResponse({'error': 'Subtask assignee was not found in this workspace.'}, status=404)
    subtask = TaskSubtask.objects.create(task=task, title=title, assignee=assignee)
    record_task_activity(task, request.user, 'subtask_created', f'{request.user.get_full_name() or request.user.email} added a subtask to {task.title}.')
    return JsonResponse({'subtask': subtask.as_dict()}, status=201)


@require_http_methods(['PATCH', 'DELETE'])
def task_subtask_detail(request, subtask_id):
    auth_error = require_authenticated(request)
    if auth_error:
        return auth_error
    subtask = TaskSubtask.objects.filter(id=subtask_id, task__workspace_id__in=user_workspace_ids(request.user)).first()
    if subtask is None:
        return JsonResponse({'error': 'Subtask was not found.'}, status=404)
    permission_error = require_task_editor(request, subtask.task)
    if permission_error:
        return permission_error
    if request.method == 'DELETE':
        record_task_activity(subtask.task, request.user, 'subtask_deleted', f'{request.user.get_full_name() or request.user.email} deleted a subtask from {subtask.task.title}.')
        subtask.delete()
        return JsonResponse({'deleted': subtask_id})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    if set(payload) - {'title', 'completed'}:
        return JsonResponse({'error': 'Only title and completed can be updated.'}, status=400)
    if 'title' in payload:
        title = str(payload['title']).strip()
        if not title or len(title) > 200:
            return JsonResponse({'error': 'Subtask title must be between 1 and 200 characters.'}, status=400)
        subtask.title = title
    if 'completed' in payload:
        if not isinstance(payload['completed'], bool):
            return JsonResponse({'error': 'Completed must be true or false.'}, status=400)
        subtask.completed = payload['completed']
    subtask.save()
    record_task_activity(subtask.task, request.user, 'subtask_updated', f'{request.user.get_full_name() or request.user.email} updated a subtask on {subtask.task.title}.')
    return JsonResponse({'subtask': subtask.as_dict()})


@require_http_methods(['GET', 'POST'])
def task_attachment_list(request, task_id):
    auth_error = require_authenticated(request)
    if auth_error:
        return auth_error
    task = visible_task_or_none(request.user, task_id)
    if task is None:
        return JsonResponse({'error': 'Task was not found.'}, status=404)
    if request.method == 'GET':
        attachments = TaskAttachment.objects.filter(task=task).select_related('uploaded_by')
        return JsonResponse({'attachments': [attachment.as_dict() for attachment in attachments]})
    permission_error = require_task_editor(request, task)
    if permission_error:
        return permission_error
    uploaded_file = request.FILES.get('file')
    if uploaded_file is None:
        return JsonResponse({'error': 'A file is required.'}, status=400)
    if uploaded_file.size > 10 * 1024 * 1024:
        return JsonResponse({'error': 'Files must be 10 MB or smaller.'}, status=400)
    allowed_extensions = {'.pdf', '.png', '.jpg', '.jpeg', '.gif', '.webp', '.doc', '.docx', '.xls', '.xlsx', '.csv', '.txt', '.zip'}
    if Path(uploaded_file.name).suffix.lower() not in allowed_extensions:
        return JsonResponse({'error': 'This file type is not supported.'}, status=400)
    attachment = TaskAttachment.objects.create(task=task, uploaded_by=request.user, file=uploaded_file, original_name=uploaded_file.name[:255])
    asset = cloud_storage.upload_stored_file(attachment.file, f'task-attachments/{task.workspace_id}')
    if asset:
        attachment.cloudinary_asset = asset
        attachment.save(update_fields=['cloudinary_asset'])
    record_task_activity(task, request.user, 'task_attachment', f'{request.user.get_full_name() or request.user.email} attached {attachment.original_name} to {task.title}.')
    notify_task_activity(task, request.user, 'task_attachment', f'New attachment on {task.title}', attachment.original_name, immediate=True)
    return JsonResponse({'attachment': attachment.as_dict()}, status=201)


@require_http_methods(['DELETE'])
def task_attachment_detail(request, attachment_id):
    auth_error = require_authenticated(request)
    if auth_error:
        return auth_error
    attachment = TaskAttachment.objects.filter(id=attachment_id, task__workspace_id__in=user_workspace_ids(request.user)).first()
    if attachment is None:
        return JsonResponse({'error': 'Attachment was not found.'}, status=404)
    permission_error = require_task_editor(request, attachment.task)
    if permission_error:
        return permission_error
    record_task_activity(attachment.task, request.user, 'task_attachment_deleted', f'{request.user.get_full_name() or request.user.email} deleted {attachment.original_name} from {attachment.task.title}.')
    # The file is gone for good, and everyone on the task may have been relying
    # on it, so the alert names what was removed rather than just the task.
    for recipient in task_activity_recipients(attachment.task, request.user):
        create_notification(
            attachment.task.workspace_id, recipient, 'task_attachment_deleted', 'Task attachment removed',
            f'{request.user.get_full_name() or request.user.email} deleted {attachment.original_name} from {attachment.task.title}.',
            target_type='task', target_id=attachment.task_id,
        )
    cloud_storage.destroy(attachment.cloudinary_asset)
    attachment.file.delete(save=False)
    attachment.delete()
    return JsonResponse({'deleted': attachment_id})


@require_http_methods(['GET'])
def task_attachment_download(request, attachment_id):
    auth_error = require_authenticated(request)
    if auth_error:
        return auth_error
    attachment = TaskAttachment.objects.filter(id=attachment_id, task__workspace_id__in=user_workspace_ids(request.user)).first()
    if attachment is None:
        return JsonResponse({'error': 'Attachment was not found.'}, status=404)
    if attachment.file:
        try:
            attachment_file = attachment.file.open('rb')
        except (FileNotFoundError, OSError):
            # A redeploy wipes the container disk but not the row. Fall through to
            # the durable copy when the upload also reached Cloudinary.
            attachment_file = None
        if attachment_file is not None:
            return stored_file_response(request, attachment_file, attachment.original_name)
    cloud_redirect = cloud_download_redirect(request, attachment.cloudinary_asset, attachment.original_name)
    if cloud_redirect:
        return cloud_redirect
    return JsonResponse({'error': 'Attachment file is unavailable.'}, status=404)


def record_chat_read_watermark(workspace_id, user, target_type, target_id, read_at):
    """Advance the reader's high-water mark for the thread a notification named.

    Only the two chat targets carry one; a task or a check-in has no read state
    to keep. The conversation is re-checked for membership so a crafted target id
    cannot write a row for a thread the caller is not part of.
    """
    if target_type == 'chat_channel':
        ChannelReadState.objects.update_or_create(workspace_id=workspace_id, channel_name=target_id, user=user, defaults={'last_read_at': read_at})
        return
    if target_type == 'direct_conversation':
        conversation_id, _ = parse_int(target_id, 'Conversation')
        if conversation_id is None:
            return
        conversation = DirectConversation.objects.filter(id=conversation_id, workspace_id=workspace_id, participants=user).first()
        if conversation is not None:
            DirectConversationRead.objects.update_or_create(conversation=conversation, user=user, defaults={'last_read_at': read_at})


@require_http_methods(['GET', 'PATCH'])
def notification_list(request, workspace_id):
    membership, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    from .models import WorkspaceNotification
    if request.method == 'GET':
        deliver_due_reminders(workspace_id, request.user)
        everything = WorkspaceNotification.objects.filter(workspace_id=workspace_id, recipient=request.user)
        notifications = everything
        activity = everything.exclude(target_type__in=['chat_channel', 'direct_conversation'])
        exclude_chat = request.GET.get('exclude_chat') in {'1', 'true', 'yes'}
        only_conversation = request.GET.get('only_conversation') in {'1', 'true', 'yes'}
        if exclude_chat:
            notifications = notifications.exclude(target_type__in=['chat_channel', 'direct_conversation'])
        elif only_conversation:
            notifications = notifications.filter(target_type__in=['chat_channel', 'direct_conversation'])
        notification_filter = request.GET.get('filter', '').strip().lower()
        if notification_filter not in {'', 'all', 'unread', 'mentions'}:
            return JsonResponse({'error': 'Unsupported filter value.'}, status=400)
        unread_only = request.GET.get('unread') in {'1', 'true', 'yes'} or notification_filter == 'unread'
        if unread_only:
            notifications = notifications.filter(read_at__isnull=True)
        if notification_filter == 'mentions':
            notifications = notifications.filter(kind='mention')
        sort = request.GET.get('sort', '').strip()
        if sort == 'newest':
            # The history page is chronological even when it contains a mix of
            # read and unread rows. The default model ordering intentionally
            # keeps unread rows first for the bell and message popups.
            notifications = notifications.order_by('-created_at', '-id')
        elif sort:
            return JsonResponse({'error': 'Unsupported sort value.'}, status=400)
        # Unread totals are counted over every row, not over the page below.
        # The page is capped at 20, so a badge derived from it silently stops
        # counting once a workspace accumulates more unread alerts than that,
        # and the alerts that fall off the page are the oldest, not the least
        # important. Channels, chats and activity are counted separately so
        # each icon shows its own real total.
        unread_counts = everything.filter(read_at__isnull=True).aggregate(
            total=Count('id'),
            channel=Count('id', filter=Q(target_type='chat_channel')),
            direct=Count('id', filter=Q(target_type='direct_conversation')),
        )
        unread_channel = unread_counts['channel'] or 0
        unread_direct = unread_counts['direct'] or 0
        unread_total = unread_counts['total'] or 0
        summary_counts = activity.filter(read_at__isnull=True).aggregate(
            task_updates=Count('id', filter=Q(kind__in=P16_TASK_UPDATE_KINDS)),
            messages_mentions=Count('id', filter=Q(kind__in=P16_MESSAGE_KINDS)),
            risks_members=Count('id', filter=Q(kind__in=P16_RISK_MEMBER_KINDS)),
        )
        task_updates = summary_counts['task_updates'] or 0
        messages_mentions = summary_counts['messages_mentions'] or 0
        risks_members = summary_counts['risks_members'] or 0
        try:
            page_number = max(int(request.GET.get('page', 1)), 1)
        except ValueError:
            return JsonResponse({'error': 'page must be an integer.'}, status=400)
        try:
            page_size = max(min(int(request.GET.get('page_size', 20)), 100), 1)
        except ValueError:
            return JsonResponse({'error': 'page_size must be an integer.'}, status=400)
        # Keep the history endpoint bounded as a workspace accumulates years of
        # read notifications, while still retaining all entries for paging.
        paginator = Paginator(notifications, page_size)
        try:
            page = paginator.page(page_number)
        except EmptyPage:
            page = paginator.page(paginator.num_pages)
        return JsonResponse({
            'notifications': [notification.as_dict() for notification in page.object_list],
            'unread_count': notifications.filter(read_at__isnull=True).count(),
            'unread_counts': {
                'channel': unread_channel,
                'direct': unread_direct,
                'conversation': unread_channel + unread_direct,
                'activity': unread_total - unread_channel - unread_direct,
            },
            'summary': {
                'unread_count': activity.filter(read_at__isnull=True).count(),
                'weekly_total': activity.filter(created_at__gte=timezone.now() - timedelta(days=7)).count(),
                'categories': {
                    'task_updates': task_updates,
                    'messages_mentions': messages_mentions,
                    'risks_members': risks_members,
                },
            },
            'pagination': {
                'page': page.number,
                'page_size': page_size,
                'total_items': paginator.count,
                'total_pages': paginator.num_pages,
                'has_next': page.has_next(),
                'has_previous': page.has_previous(),
            },
        })
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    if payload.get('read_all') is True:
        unread = WorkspaceNotification.objects.filter(workspace_id=workspace_id, recipient=request.user, read_at__isnull=True)
        if payload.get('exclude_chat') is True:
            unread = unread.exclude(target_type__in=['chat_channel', 'direct_conversation'])
        unread.update(read_at=timezone.now())
        return JsonResponse({'updated': 'all'})
    target_type = str(payload.get('target_type', '')).strip()
    target_id = str(payload.get('target_id', '')).strip()
    if target_type and target_id:
        read_at = timezone.now()
        WorkspaceNotification.objects.filter(workspace_id=workspace_id, recipient=request.user, target_type=target_type, target_id=target_id, read_at__isnull=True).update(read_at=read_at)
        record_chat_read_watermark(workspace_id, request.user, target_type, target_id, read_at)
        return JsonResponse({'updated': 'target'})
    # A deep link is user supplied, so a non numeric id must be a 404 rather
    # than a ValueError raised out of the id lookup.
    try:
        notification_id = int(payload.get('notification_id'))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Notification was not found.'}, status=404)
    notification = WorkspaceNotification.objects.filter(id=notification_id, workspace_id=workspace_id, recipient=request.user).first()
    if notification is None:
        return JsonResponse({'error': 'Notification was not found.'}, status=404)
    notification.read_at = timezone.now()
    notification.save(update_fields=['read_at'])
    return JsonResponse({'notification': notification.as_dict()})


@require_http_methods(['GET', 'PATCH'])
def notification_preference_detail(request, workspace_id):
    _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    preference, _ = NotificationPreference.objects.get_or_create(workspace_id=workspace_id, user=request.user)
    if request.method == 'GET':
        return JsonResponse({'preferences': preference.as_dict()})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    fields = ['mentions', 'direct_messages', 'channel_messages', 'task_updates', 'calendar_reminders', 'notification_sound', 'notification_sound_name', 'notification_volume', 'manager_activity', 'quiet_start', 'quiet_end', 'quiet_timezone', 'reminders_snoozed_until']
    unknown_fields = sorted(set(payload) - set(fields))
    if unknown_fields:
        return JsonResponse({'error': f'Unsupported preference fields: {", ".join(unknown_fields)}.'}, status=400)
    quiet_start = payload.get('quiet_start', preference.quiet_start.strftime('%H:%M') if preference.quiet_start else None)
    quiet_end = payload.get('quiet_end', preference.quiet_end.strftime('%H:%M') if preference.quiet_end else None)
    if bool(quiet_start) != bool(quiet_end):
        return JsonResponse({'error': 'Quiet hours need both a start and an end time.'}, status=400)
    if quiet_start and quiet_start == quiet_end:
        return JsonResponse({'error': 'Quiet hours start and end must differ.'}, status=400)
    updated_fields = []
    for field in fields:
        if field in payload:
            value = payload[field]
            if field == 'notification_sound_name':
                allowed = {choice[0] for choice in NotificationPreference.NOTIFICATION_SOUND_CHOICES}
                if not isinstance(value, str) or value not in allowed:
                    return JsonResponse({'error': 'notification_sound_name must be one of: chime, bell, pop, pulse.'}, status=400)
            elif field == 'notification_volume':
                if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100:
                    return JsonResponse({'error': 'notification_volume must be an integer between 0 and 100.'}, status=400)
            elif field in {'quiet_start', 'quiet_end'}:
                if value is not None:
                    if not isinstance(value, str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', value):
                        return JsonResponse({'error': f'{field} must use HH:MM or null.'}, status=400)
                    value = datetime.strptime(value, '%H:%M').time()
            elif field == 'quiet_timezone':
                if not isinstance(value, str) or len(value) > 64:
                    return JsonResponse({'error': 'quiet_timezone must be a valid timezone.'}, status=400)
                try:
                    ZoneInfo(value)
                except (ZoneInfoNotFoundError, ValueError):
                    return JsonResponse({'error': 'quiet_timezone must be a valid timezone.'}, status=400)
            elif field == 'reminders_snoozed_until':
                if value is not None:
                    value = parse_datetime(value) if isinstance(value, str) else None
                    if value is None or timezone.is_naive(value) or not timezone.now() < value <= timezone.now() + timedelta(days=7):
                        return JsonResponse({'error': 'Snooze must end within the next 7 days.'}, status=400)
            elif not isinstance(value, bool):
                return JsonResponse({'error': f'{field} must be true or false.'}, status=400)
            setattr(preference, field, value)
            updated_fields.append(field)
    if updated_fields:
        preference.save(update_fields=updated_fields)
    return JsonResponse({'preferences': preference.as_dict()})


@require_http_methods(['GET', 'POST'])
def workspace_webhook_list(request, workspace_id):
    membership_check = require_workspace_leader if request.method == 'POST' else require_workspace_member
    _, error = membership_check(request, workspace_id)
    if error:
        return error
    if request.method == 'GET':
        hooks = WorkspaceWebhook.objects.filter(workspace_id=workspace_id)
        page, pagination = paginate_response(request, hooks)
        if page is None:
            return pagination
        return JsonResponse({'webhooks': [hook.as_dict() for hook in page.object_list], 'pagination': pagination})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    url = str(payload.get('url', '')).strip()
    kind = str(payload.get('kind', 'teams')).strip()
    label = str(payload.get('label', '')).strip()
    if kind not in {choice[0] for choice in WorkspaceWebhook.KIND_CHOICES}:
        return JsonResponse({'error': 'kind must be teams, slack, or generic.'}, status=400)
    if not url.startswith('https://') or len(url) > 500:
        return JsonResponse({'error': 'url must be an https link of 500 characters or fewer.'}, status=400)
    if len(label) > 120:
        return JsonResponse({'error': 'label must be 120 characters or fewer.'}, status=400)
    hook = WorkspaceWebhook.objects.create(workspace_id=workspace_id, kind=kind, url=url, label=label, created_by=request.user)
    record_activity(workspace_id, request.user, 'webhook_created', f'{request.user.get_full_name() or request.user.email} connected a {hook.get_kind_display()} webhook.')
    return JsonResponse({'webhook': hook.as_dict()}, status=201)


@require_http_methods(['PATCH', 'DELETE'])
def workspace_webhook_detail(request, workspace_id, webhook_id):
    _, error = require_workspace_leader(request, workspace_id)
    if error:
        return error
    hook = WorkspaceWebhook.objects.filter(id=webhook_id, workspace_id=workspace_id).first()
    if hook is None:
        return JsonResponse({'error': 'Webhook was not found.'}, status=404)
    if request.method == 'DELETE':
        hook_kind = hook.get_kind_display()
        hook.delete()
        record_activity(workspace_id, request.user, 'webhook_deleted', f'{request.user.get_full_name() or request.user.email} removed a {hook_kind} webhook.')
        return JsonResponse({'deleted': webhook_id})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    if set(payload) - {'is_active', 'label'}:
        return JsonResponse({'error': 'Unsupported webhook fields.'}, status=400)
    if 'is_active' in payload:
        if not isinstance(payload['is_active'], bool):
            return JsonResponse({'error': 'is_active must be a boolean.'}, status=400)
        hook.is_active = payload['is_active']
    if 'label' in payload:
        label = str(payload['label']).strip()
        if len(label) > 120:
            return JsonResponse({'error': 'label must be 120 characters or fewer.'}, status=400)
        hook.label = label
    hook.save()
    record_activity(workspace_id, request.user, 'webhook_updated', f'{request.user.get_full_name() or request.user.email} updated a {hook.get_kind_display()} webhook.')
    return JsonResponse({'webhook': hook.as_dict()})


@require_http_methods(['GET'])
def activity_list(request, workspace_id):
    membership, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    from .models import ActivityEvent
    events = ActivityEvent.objects.filter(workspace_id=workspace_id).select_related('actor')
    if membership.role == 'member':
        events = events.filter(Q(actor=request.user) | Q(related_users=request.user)).distinct()

    search = request.GET.get('search', '').strip()
    if search:
        events = events.filter(
            Q(message__icontains=search)
            | Q(kind__icontains=search)
            | Q(actor__first_name__icontains=search)
            | Q(actor__last_name__icontains=search)
            | Q(actor__email__icontains=search)
        )

    kind = request.GET.get('kind', '').strip()
    if kind:
        events = events.filter(kind=kind)

    actor_id = request.GET.get('actor_id', '').strip()
    if actor_id:
        if actor_id == 'system':
            events = events.filter(actor__isnull=True)
        else:
            try:
                events = events.filter(actor_id=int(actor_id))
            except ValueError:
                return JsonResponse({'error': 'actor_id must be an integer or system.'}, status=400)

    date_from = request.GET.get('date_from', '').strip()
    if date_from:
        try:
            events = events.filter(created_at__date__gte=date.fromisoformat(date_from))
        except ValueError:
            return JsonResponse({'error': 'date_from must use YYYY-MM-DD format.'}, status=400)

    date_to = request.GET.get('date_to', '').strip()
    if date_to:
        try:
            events = events.filter(created_at__date__lte=date.fromisoformat(date_to))
        except ValueError:
            return JsonResponse({'error': 'date_to must use YYYY-MM-DD format.'}, status=400)
    if date_from and date_to and date.fromisoformat(date_from) > date.fromisoformat(date_to):
        return JsonResponse({'error': 'date_from cannot be after date_to.'}, status=400)

    try:
        page_size = min(max(int(request.GET.get('page_size', 50)), 1), 500)
        page_number = max(int(request.GET.get('page', 1)), 1)
    except ValueError:
        return JsonResponse({'error': 'page and page_size must be integers.'}, status=400)
    paginator = Paginator(events, page_size)
    try:
        page = paginator.page(page_number)
    except EmptyPage:
        page = paginator.page(1 if paginator.num_pages == 0 else paginator.num_pages)

    include_filters = request.GET.get('include_filters', '1').lower() not in {'0', 'false', 'no'}
    include_summary = request.GET.get('include_summary', '1').lower() not in {'0', 'false', 'no'}
    actors = []
    if include_filters:
        actor_rows = (
            events
            .values('actor_id', 'actor__first_name', 'actor__last_name', 'actor__email')
            .annotate(event_count=Count('id'))
            .order_by('-event_count', 'actor__first_name', 'actor__email')
        )
        for row in actor_rows:
            name = ' '.join(filter(None, [row['actor__first_name'], row['actor__last_name']])).strip() or row['actor__email']
            actors.append({
                'id': str(row['actor_id']) if row['actor_id'] is not None else 'system',
                'name': name or 'System',
                'event_count': row['event_count'],
            })
    kinds = list(events.values_list('kind', flat=True).distinct().order_by('kind')) if include_filters else []
    summary = None
    if include_summary:
        today = timezone.localdate()
        summary = {
            'total_events': paginator.count,
            'today_events': events.filter(created_at__date=today).count(),
            'week_events': events.filter(created_at__date__gte=today - timedelta(days=6)).count(),
            'active_actors': events.filter(actor__isnull=False).values('actor_id').distinct().count(),
        }
    return JsonResponse({
        'activity': [event.as_dict() for event in page.object_list],
        'pagination': {
            'page': page.number,
            'page_size': page_size,
            'total_items': paginator.count,
            'total_pages': paginator.num_pages,
            'has_next': page.has_next(),
            'has_previous': page.has_previous(),
        },
        'filters': {'actors': actors, 'kinds': kinds},
        'summary': summary,
    })


@require_http_methods(['GET'])
def audit_log_list(request, workspace_id):
    _, error = require_workspace_leader(request, workspace_id)
    if error:
        return error
    logs = AuditLog.objects.filter(workspace_id=workspace_id).select_related('actor')[:100]
    return JsonResponse({'audit_logs': [log.as_dict() for log in logs]})


@require_http_methods(['GET'])
def member_list(request, workspace_id):
    _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    actor = Membership.objects.filter(workspace_id=workspace_id, user=request.user).first()
    members = Membership.objects.filter(workspace_id=workspace_id).select_related('user', 'user__profile').order_by('joined_at', 'id')
    page, pagination = paginate_response(request, members)
    if page is None:
        return pagination
    member_dicts = [member.as_dict() for member in page.object_list]
    # Only owners/managers see attendance detail (clocked-in, break status and
    # clock-in time); members still see everyone's presence and last-seen but
    # not each other's shift history.
    if actor is not None and actor.role in {'owner', 'manager'}:
        close_abandoned_shifts(workspace_id)
        user_ids = [member.user_id for member in page.object_list]
        open_shifts = WorkShift.objects.filter(workspace_id=workspace_id, user_id__in=user_ids, ended_at__isnull=True)
        shift_by_user = {shift.user_id: shift for shift in open_shifts}
        for member_dict in member_dicts:
            shift = shift_by_user.get(member_dict['id'])
            member_dict['clocked_in'] = shift is not None
            member_dict['on_break'] = bool(shift and shift.is_on_break)
            member_dict['clock_in_at'] = shift.started_at.isoformat() if shift else ''
    return JsonResponse({'members': member_dicts, 'pagination': pagination})


@require_http_methods(['GET', 'PATCH'])
def check_in_preference(request, workspace_id):
    """Whether the signed-in owner or manager checks in. Their own choice only.

    Members are expected to check in, so they cannot opt out; the page that offers
    this to leaders also leaves it out for them.
    """
    membership, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    can_opt_out = membership.role in {'owner', 'manager'}
    if request.method == 'GET':
        return JsonResponse({'skips_check_ins': membership.skips_check_ins, 'can_opt_out': can_opt_out})
    if not can_opt_out:
        return JsonResponse({'error': 'Only owners and managers can opt out of check-ins.'}, status=403)
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    if not isinstance(payload.get('skips_check_ins'), bool):
        return JsonResponse({'error': 'skips_check_ins must be true or false.'}, status=400)
    membership.skips_check_ins = payload['skips_check_ins']
    membership.save(update_fields=['skips_check_ins'])
    return JsonResponse({'skips_check_ins': membership.skips_check_ins, 'can_opt_out': True})


@require_http_methods(['PATCH', 'DELETE'])
def member_detail(request, workspace_id, user_id):
    actor, error = require_workspace_leader(request, workspace_id)
    if error:
        return error
    membership = Membership.objects.filter(workspace_id=workspace_id, user_id=user_id).select_related('user').first()
    if membership is None:
        return JsonResponse({'error': 'Workspace member was not found.'}, status=404)
    if membership.role == 'owner' and request.method == 'DELETE':
        return JsonResponse({'error': 'The workspace owner cannot be changed here.'}, status=403)
    if actor.role == 'manager' and membership.role != 'member':
        return JsonResponse({'error': 'Managers can only manage regular members.'}, status=403)
    if request.method == 'DELETE':
        removed_name = membership.user.get_full_name() or membership.user.email
        with transaction.atomic():
            membership.delete()
            _remove_workspace_member_from_direct_conversations(workspace_id, user_id)
        # Notify the remaining leaders. The removed user cannot be told in-app:
        # the notification list is workspace scoped, so once membership is gone
        # that row would be unreachable.
        notify_managers(workspace_id, request.user, 'removed a member', removed_name, target_type='workspace', target_id=workspace_id)
        return JsonResponse({'removed': user_id})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    if membership.role == 'owner' and (actor.user_id != membership.user_id or actor.role != 'owner'):
        return JsonResponse({'error': 'Only the owner can update their own working hours.'}, status=403)
    if 'weekly_capacity_minutes' in payload:
        return JsonResponse(
            {'error': 'Weekly capacity is calculated from daily hours and working days.'},
            status=400,
        )
    unknown_fields = set(payload) - {'role', 'permissions', 'daily_capacity_minutes', 'working_days', 'no_capacity'}
    if unknown_fields:
        return JsonResponse({'error': f'Unsupported fields: {", ".join(sorted(unknown_fields))}.'}, status=400)
    if membership.role == 'owner' and ({'role', 'permissions'} & set(payload)):
        return JsonResponse({'error': 'The workspace owner role and permissions cannot be changed here.'}, status=403)
    role_changed = False
    if 'role' in payload:
        if payload['role'] not in {'manager', 'member'}:
            return JsonResponse({'error': 'Role must be manager or member.'}, status=400)
        if payload['role'] == 'manager' and actor.role != 'owner':
            return JsonResponse({'error': 'Only the workspace owner can grant manager access.'}, status=403)
        role_changed = membership.role != payload['role']
        membership.role = payload['role']
    if 'permissions' in payload:
        # Only a manager's grants are configurable - members always get the
        # fixed minimal defaults, so a member target can never carry an override.
        if membership.role != 'manager':
            return JsonResponse({'error': 'Only a manager\'s permissions can be customised.'}, status=400)
        permissions = payload['permissions']
        if permissions is not None:
            if not isinstance(permissions, list) or not set(permissions).issubset(PERMISSION_KEYS):
                return JsonResponse({'error': f'permissions must be a list drawn from: {", ".join(PERMISSION_KEYS)}.'}, status=400)
        membership.permissions = permissions
    capacity_fields = (
        ('daily_capacity_minutes', 'Daily capacity', 1440),
    )
    for field, label, maximum in capacity_fields:
        if field not in payload:
            continue
        raw_value = payload[field]
        if isinstance(raw_value, bool):
            return JsonResponse({'error': f'{label} must be a whole number of minutes.'}, status=400)
        try:
            value = float(raw_value)
        except (TypeError, ValueError):
            return JsonResponse({'error': f'{label} must be a whole number of minutes.'}, status=400)
        if not value.is_integer() or value < 0 or value > maximum:
            return JsonResponse({'error': f'{label} must be between 0 and {maximum} minutes.'}, status=400)
        setattr(membership, field, int(value))
    if 'working_days' in payload:
        raw_working_days = payload['working_days']
        if not isinstance(raw_working_days, list):
            return JsonResponse({'error': 'Working days must be a list of weekdays.'}, status=400)
        working_days = []
        for raw_day in raw_working_days:
            if isinstance(raw_day, bool) or not isinstance(raw_day, int) or raw_day < 0 or raw_day > 6:
                return JsonResponse({'error': 'Working days must use whole numbers from 0 (Monday) to 6 (Sunday).'}, status=400)
            if raw_day in working_days:
                return JsonResponse({'error': 'Working days must not contain duplicates.'}, status=400)
            working_days.append(raw_day)
        membership.working_days = sorted(working_days)
    if 'no_capacity' in payload:
        if not isinstance(payload['no_capacity'], bool):
            return JsonResponse({'error': 'no_capacity must be true or false.'}, status=400)
        membership.no_capacity = payload['no_capacity']
    membership.weekly_capacity_minutes = membership.calculated_weekly_capacity_minutes()
    membership.save(update_fields=['role', 'permissions', 'daily_capacity_minutes', 'working_days', 'weekly_capacity_minutes', 'no_capacity'])
    if role_changed and membership.user_id != request.user.id:
        # Deliberately absent from NOTIFICATION_KIND_PREFERENCE so this is never
        # silenced: the target is still a member and needs to know their access
        # level changed.
        create_notification(
            workspace_id, membership.user, 'membership_change',
            f'Your role in this workspace is now {membership.role}',
            f'Changed by {actor.user.get_full_name() or actor.user.email}.',
            target_type='workspace', target_id=workspace_id,
        )
    return JsonResponse({'member': membership.as_dict()})


def _reassign_default_workspace(user, leaving_workspace_id):
    """If `user`'s default workspace is the one they just left/lost access to,
    fall back to another workspace they still belong to (or None) so the
    profile never points at a workspace they can no longer see."""
    profile = getattr(user, 'profile', None)
    if profile is None or profile.default_workspace_id != leaving_workspace_id:
        return
    fallback = Membership.objects.filter(user=user, workspace__status='active').exclude(workspace_id=leaving_workspace_id).select_related('workspace').order_by('joined_at').first()
    profile.default_workspace = fallback.workspace if fallback else None
    profile.save(update_fields=['default_workspace', 'updated_at'])


def _remove_workspace_member_from_direct_conversations(workspace_id, user_id):
    """Keep chat membership in step with workspace membership.

    Messages keep their original author, so removing somebody from the
    workspace must not erase history. If fewer than two active members remain,
    or the smaller participant set already has a chat, archive this thread
    rather than merging histories or deleting messages.
    """
    active_user_ids = set(
        Membership.objects.filter(workspace_id=workspace_id)
        .values_list('user_id', flat=True)
    )
    conversations = (
        DirectConversation.objects.filter(workspace_id=workspace_id, participants__id=user_id)
        .distinct()
    )
    for conversation in conversations:
        existing_user_ids = set(conversation.participants.values_list('id', flat=True))
        remaining_user_ids = sorted(existing_user_ids & active_user_ids)
        conversation.participants.set(User.objects.filter(id__in=remaining_user_ids))
        DirectConversationRead.objects.filter(conversation=conversation).exclude(
            user_id__in=remaining_user_ids
        ).delete()

        if len(remaining_user_ids) < 2:
            if conversation.archived_at is None:
                conversation.archived_at = timezone.now()
                conversation.save(update_fields=['archived_at', 'updated_at'])
            continue

        conversation_key = ':'.join(str(value) for value in remaining_user_ids)
        key_in_use = (
            DirectConversation.objects
            .filter(workspace_id=workspace_id, conversation_key=conversation_key)
            .exclude(id=conversation.id)
            .exists()
        )
        if key_in_use:
            if conversation.archived_at is None:
                conversation.archived_at = timezone.now()
                conversation.save(update_fields=['archived_at', 'updated_at'])
            continue

        conversation.conversation_key = conversation_key
        conversation.save(update_fields=['conversation_key', 'updated_at'])


@require_http_methods(['POST'])
def workspace_leave(request, workspace_id):
    membership, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    if membership.role == 'owner':
        return JsonResponse({'error': 'Owners cannot leave their own workspace. Archive or delete it instead.'}, status=403)
    workspace_name = membership.workspace.name
    with transaction.atomic():
        membership.delete()
        _remove_workspace_member_from_direct_conversations(workspace_id, request.user.id)
    _reassign_default_workspace(request.user, workspace_id)
    record_activity(workspace_id, request.user, 'member_left', f'{request.user.get_full_name() or request.user.email} left the workspace.')
    # The activity feed already recorded this, but a feed is only read by someone
    # already looking at it. Losing a teammate changes who can be assigned work,
    # so it reaches the leaders who have to re-plan around it.
    notify_managers(workspace_id, request.user, 'left the workspace', workspace_name, target_type='workspace', target_id=workspace_id)
    return JsonResponse({'left': workspace_id, 'workspace_name': workspace_name})


@require_http_methods(['POST'])
def workspace_archive(request, workspace_id):
    membership, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    if membership.role != 'owner':
        return JsonResponse({'error': 'Only the workspace owner can archive it.'}, status=403)
    workspace = membership.workspace
    if workspace.status == 'archived':
        return JsonResponse({'error': 'This workspace is already archived.'}, status=409)
    workspace.status = 'archived'
    workspace.archived_at = timezone.now()
    workspace.archived_by = request.user
    workspace.save(update_fields=['status', 'archived_at', 'archived_by'])
    # Recorded while the members are still here, so the entry is waiting in the
    # workspace if the archive is ever reversed. It is not pushed, because the
    # recipients are about to be moved off this workspace by the loop below.
    notify_managers(workspace_id, request.user, 'archived the workspace', workspace.name, target_type='workspace', target_id=workspace_id)
    for member_user_id in Membership.objects.filter(workspace_id=workspace_id).values_list('user_id', flat=True):
        member_user = User.objects.filter(id=member_user_id).select_related('profile').first()
        if member_user:
            _reassign_default_workspace(member_user, workspace_id)
    record_activity(workspace_id, request.user, 'workspace_archived', f'{request.user.get_full_name() or request.user.email} archived this workspace.')
    return JsonResponse({'workspace': {'id': workspace.id, 'status': workspace.status, 'archived_at': workspace.archived_at.isoformat()}})


@require_http_methods(['POST'])
def workspace_restore(request, workspace_id):
    membership, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    if membership.role != 'owner':
        return JsonResponse({'error': 'Only the workspace owner can restore it.'}, status=403)
    workspace = membership.workspace
    if workspace.status != 'archived':
        return JsonResponse({'error': 'This workspace is not archived.'}, status=409)
    workspace.status = 'active'
    workspace.archived_at = None
    workspace.archived_by = None
    workspace.save(update_fields=['status', 'archived_at', 'archived_by'])
    record_activity(workspace_id, request.user, 'workspace_restored', f'{request.user.get_full_name() or request.user.email} restored this workspace.')
    # Unlike the archive entry above, this one is readable the moment it lands:
    # the workspace is active again, so the bell for it loads.
    notify_managers(workspace_id, request.user, 'restored the workspace', workspace.name, target_type='workspace', target_id=workspace_id)
    return JsonResponse({'workspace': {'id': workspace.id, 'status': workspace.status}})


@require_http_methods(['DELETE'])
def workspace_delete(request, workspace_id):
    membership, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    if membership.role != 'owner':
        return JsonResponse({'error': 'Only the workspace owner can delete it.'}, status=403)
    workspace = membership.workspace
    # Deletion is permanent (cascades to every task, project, and message in
    # the workspace) so it is only reachable from the archived state - the
    # archive step is the confirmation / cooling-off period.
    if workspace.status != 'archived':
        return JsonResponse({'error': 'Archive this workspace before deleting it permanently.'}, status=409)
    workspace_name = workspace.name
    workspace.delete()
    return JsonResponse({'deleted': workspace_id, 'workspace_name': workspace_name})


PLACEHOLDER_WORKSPACE_NAME = 'My Workspace'


def workspace_needs_rename(workspace):
    """The signup workspace is called "My Workspace". It is fine for one person
    but means nothing to an invitee, so a workspace still carrying that name
    cannot invite anyone until a leader gives it a real one."""
    return ' '.join(workspace.name.split()).lower() == PLACEHOLDER_WORKSPACE_NAME.lower()


WORKSPACE_RENAME_REQUIRED_ERROR = 'Rename this workspace before inviting people. Open Settings, give the workspace a name, then send the invitation.'


@require_http_methods(['POST', 'PATCH'])
def workspace_rename(request, workspace_id):
    membership, error = require_workspace_leader(request, workspace_id)
    if error:
        return error
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    name = ' '.join(str(payload.get('name', '')).split())
    if not name:
        return JsonResponse({'error': 'Workspace name is required.'}, status=400)
    if len(name) > 120:
        return JsonResponse({'error': 'Workspace name must be 120 characters or fewer.'}, status=400)
    workspace = membership.workspace
    previous = workspace.name
    if name != previous:
        workspace.name = name
        workspace.save(update_fields=['name'])
        record_activity(workspace_id, request.user, 'workspace_renamed', f'{request.user.get_full_name() or request.user.email} renamed the workspace from {previous} to {name}.')
    return JsonResponse({'workspace': {'id': workspace.id, 'name': workspace.name}})


INVITATION_ACTOR_DAILY_LIMIT = 30
INVITATION_WORKSPACE_DAILY_LIMIT = 100


def _rate_limit_exceeded(key, limit):
    """Cache-backed fixed-window counter (no new dependency: django.core.cache,
    already used elsewhere in the project). Returns True once ``limit`` calls
    have been recorded against ``key`` within the current UTC day."""
    day_key = f'{key}-{timezone.now():%Y%m%d}'
    try:
        count = cache.incr(day_key)
    except ValueError:
        cache.set(day_key, 1, timeout=86400)
        count = 1
    return count > limit


@require_http_methods(['GET', 'POST'])
def invitation_list(request, workspace_id):
    membership_check = require_workspace_leader if request.method == 'POST' else require_workspace_member
    actor, error = membership_check(request, workspace_id)
    if error:
        return error
    if request.method == 'POST' and workspace_needs_rename(actor.workspace):
        return JsonResponse({'error': WORKSPACE_RENAME_REQUIRED_ERROR, 'code': 'workspace_rename_required'}, status=409)
    if request.method == 'POST' and actor.workspace.status != 'active':
        return JsonResponse({'error': 'An archived workspace cannot invite new members.'}, status=409)
    if request.method == 'GET':
        invitations = WorkspaceInvitation.objects.filter(workspace_id=workspace_id)
        page, pagination = paginate_response(request, invitations)
        if page is None:
            return pagination
        include_token = actor.role in {'owner', 'manager'}
        return JsonResponse({'invitations': [invitation.as_dict(include_token=include_token) for invitation in page.object_list], 'pagination': pagination})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    email = str(payload.get('email', '')).strip().lower()
    role = payload.get('role', 'member')
    if '@' not in email or len(email) > 254:
        return JsonResponse({'error': 'A valid email address is required.'}, status=400)
    if role not in {'manager', 'member'}:
        return JsonResponse({'error': 'Invitation role must be manager or member.'}, status=400)
    # A manager may only grant the role they themselves are limited to managing
    # (see member_detail's identical rule); only an owner may invite a manager.
    # No role can transfer ownership - 'owner' is not an accepted invite role.
    if actor.role == 'manager' and role != 'member':
        return JsonResponse({'error': 'Managers can only invite members.'}, status=403)
    if email == request.user.email.lower():
        return JsonResponse({'error': 'You cannot invite yourself.'}, status=400)
    if Membership.objects.filter(workspace_id=workspace_id, user__email__iexact=email).exists():
        return JsonResponse({'error': 'This user is already a workspace member.'}, status=409)
    if _rate_limit_exceeded(f'invite-rate-actor-{request.user.id}', INVITATION_ACTOR_DAILY_LIMIT):
        return JsonResponse({'error': 'You have sent too many invitations today. Try again tomorrow.'}, status=429)
    if _rate_limit_exceeded(f'invite-rate-workspace-{workspace_id}', INVITATION_WORKSPACE_DAILY_LIMIT):
        return JsonResponse({'error': 'This workspace has sent too many invitations today. Try again tomorrow.'}, status=429)

    existing = WorkspaceInvitation.objects.filter(workspace_id=workspace_id, email=email, status='pending').first()
    if existing is not None and not existing.is_expired():
        return JsonResponse({'error': 'An invitation is already pending for this address.', 'invitation': existing.as_dict(include_token=True)}, status=409)
    try:
        with transaction.atomic():
            if existing is not None:
                # The previous invitation lapsed - rotate its secret rather than
                # leaving the old emailed link able to resolve to a live invite.
                existing.role = role
                existing.invited_by = request.user
                existing.status = 'pending'
                existing.token = generate_invitation_token()
                existing.last_sent_at = timezone.now()
                existing.save(update_fields=['role', 'invited_by', 'status', 'token', 'last_sent_at'])
                invitation, created = existing, False
            else:
                invitation = WorkspaceInvitation.objects.create(workspace_id=workspace_id, email=email, role=role, invited_by=request.user)
                created = True
    except IntegrityError:
        return JsonResponse({'error': 'An invitation is already pending for this address.'}, status=409)
    send_invitation_email(invitation, request=request)
    notify_invitee_in_app(invitation, request.user)
    invitation_message = f'{request.user.get_full_name() or request.user.email} invited {invitation.email} as a {invitation.role}.'
    record_activity(workspace_id, request.user, 'invitation_sent', invitation_message)
    notify_workspace_members(
        workspace_id, request.user, invitation_message,
        target_type='workspace', target_id=workspace_id,
    )
    return JsonResponse({'invitation': invitation.as_dict(include_token=True), 'message': f'Invitation sent to {invitation.email}. They will gain access after accepting.'}, status=201 if created else 200)


@require_http_methods(['POST'])
def invitation_resend(request, workspace_id, invitation_id):
    actor, error = require_workspace_leader(request, workspace_id)
    if error:
        return error
    invitation = WorkspaceInvitation.objects.select_related('workspace').filter(id=invitation_id, workspace_id=workspace_id, status='pending').first()
    if invitation is None:
        return JsonResponse({'error': 'Pending invitation was not found.'}, status=404)
    if workspace_needs_rename(actor.workspace):
        return JsonResponse({'error': WORKSPACE_RENAME_REQUIRED_ERROR, 'code': 'workspace_rename_required'}, status=409)
    if not invitation.can_resend():
        return JsonResponse({'error': 'Please wait a few minutes before resending this invitation.', 'retry_at': invitation.resend_available_at().isoformat()}, status=429)
    if _rate_limit_exceeded(f'invite-rate-actor-{request.user.id}', INVITATION_ACTOR_DAILY_LIMIT):
        return JsonResponse({'error': 'You have sent too many invitations today. Try again tomorrow.'}, status=429)
    invitation.token = generate_invitation_token()
    invitation.last_sent_at = timezone.now()
    invitation.save(update_fields=['token', 'last_sent_at'])
    send_invitation_email(invitation, request=request)
    notify_invitee_in_app(invitation, request.user)
    invitation_message = f'{request.user.get_full_name() or request.user.email} resent an invitation to {invitation.email}.'
    record_activity(workspace_id, request.user, 'invitation_resent', invitation_message)
    notify_workspace_members(
        workspace_id, request.user, invitation_message,
        target_type='workspace', target_id=workspace_id,
    )
    return JsonResponse({'invitation': invitation.as_dict(include_token=True)})


@require_http_methods(['GET'])
def invitation_public_detail(request, token):
    invitation = WorkspaceInvitation.objects.select_related('workspace', 'invited_by').filter(token=token).first()
    if invitation is None:
        return JsonResponse({'error': 'Invitation was not found.'}, status=404)
    return JsonResponse({'invitation': invitation.public_dict()})


def _resolve_actionable_invitation(request, invitation_id):
    """Shared guard for the authenticated accept/decline endpoints: requires
    login, a still-live invitation, and an exact (case-insensitive) match
    between the invited address and the signed-in account's own email. Row is
    locked so a repeated or concurrent request cannot double-apply."""
    if not request.user.is_authenticated:
        return None, JsonResponse({'error': 'Authentication is required.'}, status=401)
    invitation = WorkspaceInvitation.objects.select_for_update().select_related('workspace').filter(id=invitation_id).first()
    if invitation is None:
        return None, JsonResponse({'error': 'Invitation was not found.'}, status=404)
    if invitation.status != 'pending' or invitation.is_expired():
        return None, JsonResponse({'error': f'This invitation is {invitation.effective_status()} and can no longer be actioned.', 'status': invitation.effective_status()}, status=409)
    if invitation.email.lower() != request.user.email.lower():
        return None, JsonResponse({'error': 'This invitation is for a different email address. Sign out and sign in with the invited address.'}, status=403)
    return invitation, None


@require_http_methods(['POST'])
def invitation_accept(request, invitation_id):
    with transaction.atomic():
        invitation, error = _resolve_actionable_invitation(request, invitation_id)
        if error:
            return error
        # Read before the membership row exists, because the get_or_create below
        # is what makes the account a member. An account that already belonged
        # somewhere keeps the default it picked for itself - switching stays its
        # own choice - while one that belonged nowhere lands on the workspace it
        # was just invited to, rather than on no workspace at all.
        had_no_workspace = not Membership.objects.filter(user=request.user).exists()
        membership, member_created = Membership.objects.get_or_create(workspace=invitation.workspace, user=request.user, defaults={'role': invitation.role})
        if had_no_workspace and invitation.workspace.status == 'active':
            profile, _ = UserProfile.objects.get_or_create(user=request.user)
            profile.default_workspace = invitation.workspace
            profile.save(update_fields=['default_workspace', 'updated_at'])
        invitation.status = 'accepted'
        invitation.save(update_fields=['status'])
    actor_name = request.user.get_full_name() or request.user.email
    record_activity(invitation.workspace_id, request.user, 'invitation_accepted', f'{actor_name} accepted an invitation to join as a {invitation.role}.')
    if invitation.invited_by_id and invitation.invited_by_id != request.user.id:
        create_notification(
            invitation.workspace_id, invitation.invited_by, 'invitation_response',
            f'{actor_name} accepted your invitation',
            f'{actor_name} joined {invitation.workspace.name} as a {invitation.role}.',
            target_type='workspace', target_id=invitation.workspace_id,
        )
    return JsonResponse({'workspace': {'id': invitation.workspace_id, 'name': invitation.workspace.name, 'slug': invitation.workspace.slug}, 'membership': membership.as_dict()})


@require_http_methods(['POST'])
def invitation_decline(request, invitation_id):
    with transaction.atomic():
        invitation, error = _resolve_actionable_invitation(request, invitation_id)
        if error:
            return error
        invitation.status = 'declined'
        invitation.save(update_fields=['status'])
    actor_name = request.user.get_full_name() or request.user.email
    record_activity(invitation.workspace_id, request.user, 'invitation_declined', f'{actor_name} declined an invitation to join.')
    if invitation.invited_by_id and invitation.invited_by_id != request.user.id:
        create_notification(
            invitation.workspace_id, invitation.invited_by, 'invitation_response',
            f'{actor_name} declined your invitation',
            f'{actor_name} declined to join {invitation.workspace.name}.',
            target_type='workspace', target_id=invitation.workspace_id,
        )
    return JsonResponse({'invitation': {'id': invitation.id, 'status': invitation.status}})


@require_http_methods(['DELETE'])
def invitation_detail(request, workspace_id, invitation_id):
    _, error = require_workspace_leader(request, workspace_id)
    if error:
        return error
    invitation = WorkspaceInvitation.objects.filter(id=invitation_id, workspace_id=workspace_id, status='pending').first()
    if invitation is None:
        return JsonResponse({'error': 'Pending invitation was not found.'}, status=404)
    invitation.status = 'cancelled'
    invitation.save(update_fields=['status'])
    invitation_message = f'{request.user.get_full_name() or request.user.email} cancelled an invitation for {invitation.email}.'
    record_activity(workspace_id, request.user, 'invitation_cancelled', invitation_message)
    notify_workspace_members(
        workspace_id, request.user, invitation_message,
        target_type='workspace', target_id=workspace_id,
    )
    return JsonResponse({'invitation': invitation.as_dict()})


@require_http_methods(['GET', 'POST'])
def project_list(request, workspace_id):
    if request.method == 'POST':
        _, error = require_permission(request, workspace_id, 'create_projects')
    else:
        _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    if request.method == 'GET':
        projects = visible_projects(workspace_id, request.user, membership_for(request.user, workspace_id))
        page, pagination = paginate_response(request, projects)
        if page is None:
            return pagination
        # The projects page used to work out health and the task counts itself,
        # from a hardcoded seven day due-soon window and with no notion of
        # on-hold or cancelled tasks, while the reports endpoint had its own
        # version driven by the workspace settings. The same project could
        # therefore read at-risk on one screen and on-track on another. The
        # canonical calculation is sent with the list so the page has one source.
        from .reporting import project_health_for_projects
        health = project_health_for_projects(workspace_id, page.object_list)
        payloads = []
        for project in page.object_list:
            entry = health[project.id]
            payloads.append({**project.as_dict(), 'health': entry['health'], 'metrics': entry['metrics']})
        return JsonResponse({'projects': payloads, 'pagination': pagination})

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    name = str(payload.get('name', '')).strip()
    if not name:
        return JsonResponse({'error': 'Project name is required.'}, status=400)
    if len(name) > 160:
        return JsonResponse({'error': 'Project name must be 160 characters or fewer.'}, status=400)
    if Project.objects.filter(workspace_id=workspace_id, name=name).exists():
        return JsonResponse({'error': 'A project with this name already exists in the workspace.'}, status=409)
    dates = {}
    for field in ('due_date', 'start_date', 'end_date', 'week_anchor_date'):
        dates[field], date_error = parse_iso_date(payload.get(field), field.replace('_', ' ').title())
        if date_error:
            return JsonResponse({'error': date_error}, status=400)
    if dates['start_date'] and dates['end_date'] and dates['end_date'] < dates['start_date']:
        return JsonResponse({'error': 'Project end date cannot precede start date.'}, status=400)
    project_timezone = str(payload.get('timezone', timezone.get_current_timezone_name())).strip()
    try:
        ZoneInfo(project_timezone)
    except ZoneInfoNotFoundError:
        return JsonResponse({'error': 'timezone must be a valid IANA timezone name.'}, status=400)
    configuration = payload.get('configuration', {})
    if not isinstance(configuration, dict):
        return JsonResponse({'error': 'configuration must be a JSON object.'}, status=400)
    try:
        due_soon_days = int(payload.get('due_soon_days', 7))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'due_soon_days must be an integer.'}, status=400)
    if not 0 <= due_soon_days <= 365:
        return JsonResponse({'error': 'due_soon_days must be between 0 and 365.'}, status=400)
    budget_amount, budget_error = parse_money_amount(payload.get('budget_amount'), 'budget_amount')
    if budget_error:
        return JsonResponse({'error': budget_error}, status=400)
    budget_currency = str(payload.get('budget_currency', 'USD')).strip().upper() or 'USD'
    if budget_currency not in dict(Project.CURRENCY_CHOICES):
        return JsonResponse({'error': 'Invalid budget currency.'}, status=400)
    try:
        project = Project.objects.create(workspace_id=workspace_id, name=name, description=str(payload.get('description', '')).strip(), timezone=project_timezone, due_soon_days=due_soon_days, configuration=configuration, budget_amount=budget_amount, budget_currency=budget_currency, created_by=request.user, is_private=payload.get('is_private') is True, **dates)
    except IntegrityError:
        return JsonResponse({'error': 'A project with this name already exists in the workspace.'}, status=409)
    project.members.add(request.user)
    record_activity(workspace_id, request.user, 'project_created', f'{request.user.get_full_name() or request.user.email} created project {project.name}.')
    actor_name = request.user.get_full_name() or request.user.email
    if not project.is_private:
        notify_workspace_members(
            workspace_id, request.user, f'{actor_name} created project: {project.name}',
            target_type='project', target_id=project.id,
        )
    return JsonResponse({'project': project.as_dict()}, status=201)


@require_http_methods(['PATCH', 'DELETE'])
def project_detail(request, workspace_id, project_id):
    _, error = require_permission(request, workspace_id, 'manage_projects')
    if error:
        return error
    project = Project.objects.filter(id=project_id, workspace_id=workspace_id).first()
    if project is None:
        return JsonResponse({'error': 'Project was not found.'}, status=404)
    if request.method == 'DELETE':
        project_name = project.name
        record_activity(workspace_id, request.user, 'project_deleted', f'{request.user.get_full_name() or request.user.email} deleted project {project_name}.')
        project.delete()
        actor_name = request.user.get_full_name() or request.user.email
        notify_workspace_members(
            workspace_id, request.user, f'{actor_name} deleted project: {project_name}',
            target_type='project', target_id=project_id, immediate=True,
        )
        return JsonResponse({'deleted': project_id})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    allowed_fields = {'name', 'description', 'status', 'due_date', 'start_date', 'end_date', 'timezone', 'week_anchor_date', 'due_soon_days', 'configuration', 'budget_amount', 'budget_currency'}
    unknown_fields = set(payload) - allowed_fields
    if unknown_fields:
        return JsonResponse({'error': f'Unsupported fields: {", ".join(sorted(unknown_fields))}.'}, status=400)
    if 'name' in payload:
        name = str(payload['name']).strip()
        if not name or len(name) > 160:
            return JsonResponse({'error': 'Project name must be between 1 and 160 characters.'}, status=400)
        if Project.objects.filter(workspace_id=workspace_id, name=name).exclude(id=project.id).exists():
            return JsonResponse({'error': 'A project with this name already exists in the workspace.'}, status=409)
        project.name = name
    if 'description' in payload:
        project.description = str(payload['description']).strip()
    if 'status' in payload:
        if payload['status'] not in {choice[0] for choice in Project.STATUS_CHOICES}:
            return JsonResponse({'error': 'Invalid project status.'}, status=400)
        project.status = payload['status']
    for field in ('due_date', 'start_date', 'end_date', 'week_anchor_date'):
        if field in payload:
            parsed, date_error = parse_iso_date(payload[field], field.replace('_', ' ').title())
            if date_error:
                return JsonResponse({'error': date_error}, status=400)
            setattr(project, field, parsed)
    if project.start_date and project.end_date and project.end_date < project.start_date:
        return JsonResponse({'error': 'Project end date cannot precede start date.'}, status=400)
    if 'timezone' in payload:
        try:
            ZoneInfo(str(payload['timezone']))
        except ZoneInfoNotFoundError:
            return JsonResponse({'error': 'timezone must be a valid IANA timezone name.'}, status=400)
        project.timezone = str(payload['timezone'])
    if 'due_soon_days' in payload:
        try:
            project.due_soon_days = int(payload['due_soon_days'])
        except (TypeError, ValueError):
            return JsonResponse({'error': 'due_soon_days must be an integer.'}, status=400)
        if not 0 <= project.due_soon_days <= 365:
            return JsonResponse({'error': 'due_soon_days must be between 0 and 365.'}, status=400)
    if 'configuration' in payload:
        if not isinstance(payload['configuration'], dict):
            return JsonResponse({'error': 'configuration must be a JSON object.'}, status=400)
        project.configuration = payload['configuration']
    if 'budget_amount' in payload:
        budget_amount, budget_error = parse_money_amount(payload['budget_amount'], 'budget_amount')
        if budget_error:
            return JsonResponse({'error': budget_error}, status=400)
        project.budget_amount = budget_amount
    if 'budget_currency' in payload:
        budget_currency = str(payload['budget_currency']).strip().upper()
        if budget_currency not in dict(Project.CURRENCY_CHOICES):
            return JsonResponse({'error': 'Invalid budget currency.'}, status=400)
        project.budget_currency = budget_currency
    project.save()
    record_activity(workspace_id, request.user, 'project_updated', f'{request.user.get_full_name() or request.user.email} updated project {project.name}.')
    actor_name = request.user.get_full_name() or request.user.email
    notify_workspace_members(
        workspace_id, request.user, f'{actor_name} updated project: {project.name}',
        target_type='project', target_id=project.id,
    )
    return JsonResponse({'project': project.as_dict()})


@require_http_methods(['GET', 'POST'])
def lookup_value_list(request, workspace_id):
    if request.method == 'POST':
        _, error = require_permission(request, workspace_id, 'create_workstreams')
    else:
        _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    values = LookupValue.objects.filter(workspace_id=workspace_id)
    if request.method == 'GET':
        # Phases are shared; workstreams follow the boards the person may see.
        values = values.filter(Q(kind='phase') | Q(id__in=visible_workstreams(workspace_id, request.user, membership_for(request.user, workspace_id)).values('id')))
        if request.GET.get('kind'):
            values = values.filter(kind=request.GET['kind'])
        if request.GET.get('project_id'):
            try:
                project_filter_id = int(request.GET['project_id'])
            except ValueError:
                return JsonResponse({'error': 'Project filter must be an integer.'}, status=400)
            values = values.filter(Q(project_id=project_filter_id) | Q(project__isnull=True))
        if request.GET.get('active', 'true').lower() != 'all':
            values = values.filter(is_active=request.GET.get('active', 'true').lower() not in {'false', '0', 'no'})
        return JsonResponse({'lookup_values': [value.as_dict() for value in values]})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    kind = payload.get('kind')
    name = str(payload.get('name', '')).strip()
    if kind not in {choice[0] for choice in LookupValue.KIND_CHOICES}:
        return JsonResponse({'error': 'kind must be workstream or phase.'}, status=400)
    if not name or len(name) > 120:
        return JsonResponse({'error': 'name must be between 1 and 120 characters.'}, status=400)
    project = None
    if payload.get('project_id'):
        project_id, id_error = parse_int(payload['project_id'], 'Project')
        if id_error:
            return JsonResponse({'error': id_error}, status=400)
        project = Project.objects.filter(id=project_id, workspace_id=workspace_id).first()
        if project is None:
            return JsonResponse({'error': 'Project was not found.'}, status=404)
    value_slug = slugify(name)[:140] or kind
    if LookupValue.objects.filter(workspace_id=workspace_id, project=project, kind=kind, slug=value_slug).exists():
        return JsonResponse({'error': 'This lookup value already exists in the selected scope.'}, status=409)
    try:
        position = max(int(payload.get('position', 0)), 0)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'position must be a non-negative integer.'}, status=400)
    value = LookupValue.objects.create(workspace_id=workspace_id, project=project, kind=kind, name=name, slug=value_slug, position=position, created_by=request.user, is_private=payload.get('is_private') is True and kind == 'workstream')
    value.members.add(request.user)
    record_activity(
        workspace_id, request.user, 'lookup_value_created',
        f'{request.user.get_full_name() or request.user.email} created {kind} {value.name}.',
        target_type='workstream' if kind == 'workstream' else 'workspace',
        target_id=value.id if kind == 'workstream' else workspace_id,
    )
    return JsonResponse({'lookup_value': value.as_dict()}, status=201)


@require_http_methods(['PATCH', 'DELETE'])
def lookup_value_detail(request, workspace_id, value_id):
    _, error = require_permission(request, workspace_id, 'manage_workstreams')
    if error:
        return error
    value = LookupValue.objects.filter(id=value_id, workspace_id=workspace_id).first()
    if value is None:
        return JsonResponse({'error': 'Lookup value was not found.'}, status=404)
    if request.method == 'DELETE':
        value.is_active = False
        value.save(update_fields=['is_active'])
        record_activity(
            workspace_id, request.user, 'lookup_value_archived',
            f'{request.user.get_full_name() or request.user.email} archived {value.kind} {value.name}.',
            target_type='workstream' if value.kind == 'workstream' else 'workspace',
            target_id=value.id if value.kind == 'workstream' else workspace_id,
        )
        return JsonResponse({'archived': value_id})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    if set(payload) - {'name', 'position', 'is_active'}:
        return JsonResponse({'error': 'Unsupported lookup value fields.'}, status=400)
    if 'name' in payload:
        name = str(payload['name']).strip()
        if not name or len(name) > 120:
            return JsonResponse({'error': 'name must be between 1 and 120 characters.'}, status=400)
        value.name = name
        value.slug = slugify(name)[:140] or value.kind
    if 'position' in payload:
        try:
            value.position = max(int(payload['position']), 0)
        except (TypeError, ValueError):
            return JsonResponse({'error': 'position must be a non-negative integer.'}, status=400)
    if 'is_active' in payload:
        if not isinstance(payload['is_active'], bool):
            return JsonResponse({'error': 'is_active must be a boolean.'}, status=400)
        value.is_active = payload['is_active']
    try:
        value.save()
    except IntegrityError:
        return JsonResponse({'error': 'This lookup value already exists in the selected scope.'}, status=409)
    if 'name' in payload and value.kind in {'workstream', 'phase'}:
        # Tasks also keep the name as text, which is what several views print.
        Task.objects.filter(**{f'{value.kind}_ref': value}).update(**{value.kind: value.name}, updated_at=timezone.now())
    record_activity(
        workspace_id, request.user, 'lookup_value_updated',
        f'{request.user.get_full_name() or request.user.email} updated {value.kind} {value.name}.',
        target_type='workstream' if value.kind == 'workstream' else 'workspace',
        target_id=value.id if value.kind == 'workstream' else workspace_id,
    )
    return JsonResponse({'lookup_value': value.as_dict()})


@require_http_methods(['GET'])
def task_history_list(request, task_id):
    task = visible_task_or_none(request.user, task_id) if request.user.is_authenticated else None
    if task is None:
        return JsonResponse({'error': 'Task was not found.'}, status=404 if request.user.is_authenticated else 401)
    history = task.change_history.select_related('actor')
    return JsonResponse({'history': [change.as_dict() for change in history]})


def validate_risk_issue_status(kind, status):
    allowed = {'risk': {'open', 'mitigated', 'closed'}, 'issue': {'open', 'in_progress', 'in progress', 'resolved'}}
    return status in allowed[kind]


def risk_issue_related_records(payload, workspace_id, project):
    task_id, id_error = parse_int(payload.get('task_id'), 'Task')
    if id_error:
        return None, None, JsonResponse({'error': id_error}, status=400)
    task = Task.objects.filter(id=task_id, workspace_id=workspace_id, project_ref=project).first() if task_id else None
    if task_id and task is None:
        return None, None, JsonResponse({'error': 'Task was not found in this project.'}, status=404)
    expense_id, id_error = parse_int(payload.get('expense_id'), 'Expense')
    if id_error:
        return None, None, JsonResponse({'error': id_error}, status=400)
    expense = ProjectExpense.objects.filter(id=expense_id, project=project, is_active=True).first() if expense_id else None
    if expense_id and expense is None:
        return None, None, JsonResponse({'error': 'Expense was not found in this project.'}, status=404)
    return task, expense, None


def validate_risk_scores(payload):
    for field in ('likelihood', 'impact'):
        if payload.get(field) in (None, ''):
            continue
        try:
            score = int(payload[field])
        except (TypeError, ValueError):
            return JsonResponse({'error': f'{field} must be a whole number from 1 to 5.'}, status=400)
        if score < 1 or score > 5:
            return JsonResponse({'error': f'{field} must be between 1 and 5.'}, status=400)
    return None


@require_http_methods(['GET', 'POST'])
def risk_issue_list(request, workspace_id):
    membership_check = require_workspace_leader if request.method == 'POST' else require_workspace_member
    _, error = membership_check(request, workspace_id)
    if error:
        return error
    records = RiskIssue.objects.filter(workspace_id=workspace_id).select_related('owner', 'project')
    if request.method == 'GET':
        if request.GET.get('project_id'):
            try:
                records = records.filter(project_id=int(request.GET['project_id']))
            except ValueError:
                return JsonResponse({'error': 'Project filter must be an integer.'}, status=400)
        if request.GET.get('scope') == 'workspace':
            records = records.filter(project__isnull=True)
        if request.GET.get('kind'):
            records = records.filter(kind=request.GET['kind'])
        if request.GET.get('archived', 'false').lower() in {'true', '1'}:
            records = records.filter(archived_at__isnull=False)
        else:
            records = records.filter(archived_at__isnull=True)
        return JsonResponse({'records': [record.as_dict() for record in records]})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    kind = payload.get('kind')
    title = str(payload.get('title', '')).strip()
    severity = payload.get('severity', 'medium')
    status = payload.get('status', 'open')
    if kind not in dict(RiskIssue.KIND_CHOICES) or not title or len(title) > 200:
        return JsonResponse({'error': 'A valid kind and title are required.'}, status=400)
    if severity not in dict(RiskIssue.SEVERITY_CHOICES) or not validate_risk_issue_status(kind, status):
        return JsonResponse({'error': 'Invalid severity or status for this record type.'}, status=400)
    project_id, id_error = parse_int(payload.get('project_id'), 'Project')
    if id_error:
        return JsonResponse({'error': id_error}, status=400)
    project = Project.objects.filter(id=project_id, workspace_id=workspace_id).first() if project_id else None
    if project_id and project is None:
        return JsonResponse({'error': 'Project was not found.'}, status=404)
    owner_id, id_error = parse_int(payload.get('owner_id'), 'Owner')
    if id_error:
        return JsonResponse({'error': id_error}, status=400)
    owner = User.objects.filter(id=owner_id, workspace_memberships__workspace_id=workspace_id).first() if owner_id else None
    if owner_id and owner is None:
        return JsonResponse({'error': 'Owner was not found in this workspace.'}, status=404)
    due_date, date_error = parse_iso_date(payload.get('due_date', payload.get('due')), 'Due date')
    if date_error:
        return JsonResponse({'error': date_error}, status=400)
    score_error = validate_risk_scores(payload)
    if score_error:
        return score_error
    task, expense, relation_error = risk_issue_related_records(payload, workspace_id, project)
    if relation_error:
        return relation_error
    record = RiskIssue.objects.create(workspace_id=workspace_id, project=project, kind=kind, title=title, detail=str(payload.get('detail', '') or '').strip(), severity=severity, likelihood=payload.get('likelihood') or None, impact=payload.get('impact') or None, mitigation=str(payload.get('mitigation', '') or '').strip(), escalation=str(payload.get('escalation', '') or '').strip(), status=status, owner=owner, owner_name=str(payload.get('owner', '') or '').strip(), due_date=due_date, task=task, expense=expense, created_by=request.user)
    record_activity(workspace_id, request.user, f'{kind}_created', f'{request.user.get_full_name() or request.user.email} created {kind} {record.title}.', related_user_ids={owner.id} if owner else None)
    actor_name = request.user.get_full_name() or request.user.email
    notify_workspace_members(
        workspace_id, request.user, f'{actor_name} created {kind}: {record.title}',
        target_type='risk_issue', target_id=record.id,
        exclude_user_ids={owner.id} if owner else None,
    )
    if owner is not None and owner.id != request.user.id:
        create_notification(
            workspace_id, owner, 'risk_issue_assigned',
            f'You own the {kind}: {record.title}',
            f'Assigned by {actor_name}.',
            target_type='risk_issue', target_id=record.id,
        )
    return JsonResponse({'record': record.as_dict()}, status=201)


@require_http_methods(['PATCH', 'DELETE'])
def risk_issue_detail(request, workspace_id, record_id):
    membership, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    record = RiskIssue.objects.filter(id=record_id, workspace_id=workspace_id).first()
    if record is None:
        return JsonResponse({'error': 'Risk or issue was not found.'}, status=404)
    if membership.role not in {'owner', 'manager'} and record.owner_id != request.user.id:
        return JsonResponse({'error': 'Only the record owner or a workspace leader can update it.'}, status=403)
    if request.method == 'DELETE':
        if membership.role not in {'owner', 'manager'}:
            return JsonResponse({'error': 'Only workspace leaders can archive risks and issues.'}, status=403)
        record.archived_at = timezone.now()
        record.save(update_fields=['archived_at', 'updated_at'])
        actor_name = request.user.get_full_name() or request.user.email
        notify_workspace_members(
            workspace_id, request.user, f'{actor_name} archived {record.kind}: {record.title}',
            target_type='risk_issue', target_id=record.id, immediate=True,
        )
        return JsonResponse({'archived': record_id})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    allowed = {'title', 'detail', 'severity', 'likelihood', 'impact', 'mitigation', 'escalation', 'status', 'owner_id', 'owner', 'due_date', 'due', 'task_id', 'expense_id'}
    if set(payload) - allowed:
        return JsonResponse({'error': 'Unsupported risk or issue fields.'}, status=400)
    if membership.role not in {'owner', 'manager'} and {'owner_id', 'owner'} & set(payload):
        return JsonResponse({'error': 'Only workspace leaders can change record ownership.'}, status=403)
    if 'status' in payload and not validate_risk_issue_status(record.kind, payload['status']):
        return JsonResponse({'error': 'Invalid status for this record type.'}, status=400)
    if 'severity' in payload and payload['severity'] not in dict(RiskIssue.SEVERITY_CHOICES):
        return JsonResponse({'error': 'Invalid severity.'}, status=400)
    score_error = validate_risk_scores(payload)
    if score_error:
        return score_error
    if 'title' in payload and (not str(payload['title']).strip() or len(str(payload['title']).strip()) > 200):
        return JsonResponse({'error': 'title must be between 1 and 200 characters.'}, status=400)
    for field in {'title', 'detail', 'severity', 'mitigation', 'escalation', 'status'} & set(payload):
        setattr(record, field, str(payload[field] or '').strip())
    for field in ('likelihood', 'impact'):
        if field in payload:
            setattr(record, field, int(payload[field]) if payload[field] not in (None, '') else None)
    previous_owner_id = record.owner_id
    if 'owner_id' in payload:
        owner_id, id_error = parse_int(payload['owner_id'], 'Owner')
        if id_error:
            return JsonResponse({'error': id_error}, status=400)
        record.owner = User.objects.filter(id=owner_id, workspace_memberships__workspace_id=workspace_id).first() if owner_id else None
        if owner_id and record.owner is None:
            return JsonResponse({'error': 'Owner was not found in this workspace.'}, status=404)
    if 'owner' in payload:
        record.owner_name = str(payload['owner'] or '').strip()
    if 'due_date' in payload or 'due' in payload:
        record.due_date, date_error = parse_iso_date(payload.get('due_date', payload.get('due')), 'Due date')
        if date_error:
            return JsonResponse({'error': date_error}, status=400)
    if 'task_id' in payload or 'expense_id' in payload:
        task, expense, relation_error = risk_issue_related_records({
            'task_id': payload.get('task_id', record.task_id),
            'expense_id': payload.get('expense_id', record.expense_id),
        }, workspace_id, record.project)
        if relation_error:
            return relation_error
        record.task = task
        record.expense = expense
    record.save()
    actor_name = request.user.get_full_name() or request.user.email
    notify_workspace_members(
        workspace_id, request.user, f'{actor_name} updated {record.kind}: {record.title}',
        target_type='risk_issue', target_id=record.id,
    )
    if record.owner_id != previous_owner_id and record.owner is not None and record.owner_id != request.user.id:
        actor_name = request.user.get_full_name() or request.user.email
        create_notification(
            workspace_id, record.owner, 'risk_issue_assigned',
            f'You own the {record.kind}: {record.title}',
            f'Assigned by {actor_name}.',
            target_type='risk_issue', target_id=record.id,
        )
    return JsonResponse({'record': record.as_dict()})


def parse_event_datetime(value, field_name):
    parsed = parse_datetime(str(value or ''))
    if parsed is None:
        return None, JsonResponse({'error': f'{field_name} must be a valid ISO datetime.'}, status=400)
    return parsed, None


@require_http_methods(['GET', 'POST'])
def calendar_event_list(request, workspace_id):
    _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    if request.method == 'GET':
        deliver_due_calendar_reminders(workspace_id)
        events = CalendarEvent.objects.filter(workspace_id=workspace_id).select_related('created_by')
        return JsonResponse({'events': [event.as_dict() for event in events]})

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)

    title = str(payload.get('title', '')).strip()
    if not title:
        return JsonResponse({'error': 'Event title is required.'}, status=400)
    if len(title) > 200:
        return JsonResponse({'error': 'Event title must be 200 characters or fewer.'}, status=400)
    start_at, error = parse_event_datetime(payload.get('start_at'), 'Start time')
    if error:
        return error
    end_at, error = parse_event_datetime(payload.get('end_at'), 'End time')
    if error:
        return error
    if end_at <= start_at:
        return JsonResponse({'error': 'End time must be after start time.'}, status=400)
    event_type = payload.get('event_type', 'meeting')
    if event_type not in {choice[0] for choice in CalendarEvent.EVENT_TYPES}:
        return JsonResponse({'error': 'Invalid event type.'}, status=400)
    reminder_minutes, reminder_error = parse_reminder_minutes(payload.get('reminder_minutes', 15))
    if reminder_error:
        return JsonResponse({'error': reminder_error}, status=400)
    event = CalendarEvent.objects.create(
        workspace_id=workspace_id,
        title=title,
        description=str(payload.get('description', '')).strip(),
        start_at=start_at,
        end_at=end_at,
        event_type=event_type,
        reminder_minutes=reminder_minutes,
        created_by=request.user,
    )
    record_activity(workspace_id, request.user, 'calendar_created', f'{request.user.get_full_name() or request.user.email} created calendar event {event.title}.')
    actor_name = request.user.get_full_name() or request.user.email
    notify_workspace_members(
        workspace_id, request.user, f'{actor_name} created event: {event.title}',
        target_type='calendar_event', target_id=event.id,
    )
    return JsonResponse({'event': event.as_dict()}, status=201)


@require_http_methods(['PATCH', 'DELETE'])
def calendar_event_detail(request, workspace_id, event_id):
    membership, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    event = CalendarEvent.objects.filter(id=event_id, workspace_id=workspace_id).first()
    if event is None:
        return JsonResponse({'error': 'Calendar event was not found.'}, status=404)
    if membership.role == 'member' and event.created_by_id != request.user.id:
        return JsonResponse({'error': 'Members can only manage their own calendar events.'}, status=403)
    if request.method == 'DELETE':
        event_title = event.title
        record_activity(workspace_id, request.user, 'calendar_deleted', f'{request.user.get_full_name() or request.user.email} deleted calendar event {event_title}.')
        event.delete()
        actor_name = request.user.get_full_name() or request.user.email
        notify_workspace_members(
            workspace_id, request.user, f'{actor_name} deleted event: {event_title}',
            target_type='calendar_event', target_id=event_id, immediate=True,
        )
        return JsonResponse({'deleted': event_id})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    allowed_fields = {'title', 'description', 'start_at', 'end_at', 'event_type', 'reminder_minutes'}
    if set(payload) - allowed_fields:
        return JsonResponse({'error': 'Unsupported calendar event fields.'}, status=400)
    start_at = event.start_at
    end_at = event.end_at
    if 'start_at' in payload:
        start_at, error = parse_event_datetime(payload['start_at'], 'Start time')
        if error:
            return error
    if 'end_at' in payload:
        end_at, error = parse_event_datetime(payload['end_at'], 'End time')
        if error:
            return error
    if end_at <= start_at:
        return JsonResponse({'error': 'End time must be after start time.'}, status=400)
    if 'title' in payload:
        title = str(payload['title']).strip()
        if not title or len(title) > 200:
            return JsonResponse({'error': 'Event title must be between 1 and 200 characters.'}, status=400)
        event.title = title
    if 'description' in payload:
        event.description = str(payload['description']).strip()
    if 'event_type' in payload:
        if payload['event_type'] not in {choice[0] for choice in CalendarEvent.EVENT_TYPES}:
            return JsonResponse({'error': 'Invalid event type.'}, status=400)
        event.event_type = payload['event_type']
    if 'reminder_minutes' in payload:
        reminder_minutes, reminder_error = parse_reminder_minutes(payload['reminder_minutes'])
        if reminder_error:
            return JsonResponse({'error': reminder_error}, status=400)
        event.reminder_minutes = reminder_minutes
    if {'start_at', 'end_at', 'reminder_minutes'} & set(payload):
        event.reminder_sent_at = None
    event.start_at = start_at
    event.end_at = end_at
    event.save()
    record_activity(workspace_id, request.user, 'calendar_updated', f'{request.user.get_full_name() or request.user.email} updated calendar event {event.title}.')
    actor_name = request.user.get_full_name() or request.user.email
    notify_workspace_members(
        workspace_id, request.user, f'{actor_name} updated event: {event.title}',
        target_type='calendar_event', target_id=event.id,
    )
    return JsonResponse({'event': event.as_dict()})


def ics_escape(value):
    return str(value).replace('\\', '\\\\').replace(';', '\\;').replace(',', '\\,').replace('\n', '\\n')


@require_http_methods(['GET'])
def calendar_ics(request, workspace_id):
    token = request.GET.get('token', '')
    if token:
        workspace = Workspace.objects.filter(id=workspace_id, calendar_feed_token=token).first()
        if workspace is None:
            return JsonResponse({'error': 'Invalid calendar feed link.'}, status=403)
    else:
        _, error = require_workspace_member(request, workspace_id)
        if error:
            return error
    events = CalendarEvent.objects.filter(workspace_id=workspace_id)
    lines = ['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//WorkSpace//Team Calendar//EN', 'CALSCALE:GREGORIAN', 'METHOD:PUBLISH', 'X-WR-CALNAME:WorkSpace', 'REFRESH-INTERVAL;VALUE=DURATION:PT1H']
    for event in events:
        start = event.start_at.astimezone(datetime_timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        end = event.end_at.astimezone(datetime_timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        lines.extend(['BEGIN:VEVENT', f'UID:workspace-event-{event.id}@workspace', f'DTSTAMP:{start}', f'DTSTART:{start}', f'DTEND:{end}', f'SUMMARY:{ics_escape(event.title)}', f'DESCRIPTION:{ics_escape(event.description)}', 'END:VEVENT'])
    lines.append('END:VCALENDAR')
    response = HttpResponse('\r\n'.join(lines) + '\r\n', content_type='text/calendar; charset=utf-8')
    if token:
        response['Content-Disposition'] = f'inline; filename="workspace-{workspace_id}.ics"'
    else:
        response['Content-Disposition'] = f'attachment; filename="workspace-{workspace_id}.ics"'
    return response


@require_http_methods(['GET', 'POST'])
def calendar_feed_token(request, workspace_id):
    membership, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    workspace = get_object_or_404(Workspace, id=workspace_id)
    if request.method == 'POST':
        if membership.role not in {'owner', 'manager'}:
            return JsonResponse({'error': 'Owner or manager access is required to reset the subscribe link.'}, status=403)
        workspace.calendar_feed_token = secrets.token_urlsafe(32)
        workspace.save(update_fields=['calendar_feed_token'])
    elif not workspace.calendar_feed_token:
        workspace.calendar_feed_token = secrets.token_urlsafe(32)
        workspace.save(update_fields=['calendar_feed_token'])
    return JsonResponse({'token': workspace.calendar_feed_token})


@require_http_methods(['GET', 'POST'])
def check_in_list(request, workspace_id):
    _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    if request.method == 'GET':
        check_ins = CheckIn.objects.filter(workspace_id=workspace_id).select_related('user')
        requested_date = request.GET.get('date')
        if requested_date:
            try:
                check_ins = check_ins.filter(date=date.fromisoformat(requested_date))
            except ValueError:
                return JsonResponse({'error': 'Date must use YYYY-MM-DD format.'}, status=400)
        return JsonResponse({'check_ins': [check_in.as_dict() for check_in in check_ins]})

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    try:
        check_in_date = date.fromisoformat(str(payload.get('date', date.today().isoformat())))
    except ValueError:
        return JsonResponse({'error': 'Date must use YYYY-MM-DD format.'}, status=400)

    completed, completed_error = parse_bounded_text(payload.get('completed'), 'Completed update')
    next_steps, next_steps_error = parse_bounded_text(payload.get('next_steps'), 'Next steps')
    blockers, blockers_error = parse_bounded_text(payload.get('blockers'), 'Blockers')
    if completed_error or next_steps_error or blockers_error:
        return JsonResponse({'error': completed_error or next_steps_error or blockers_error}, status=400)

    existing_check_in = CheckIn.objects.filter(
        workspace_id=workspace_id,
        user=request.user,
        date=check_in_date,
    ).first()
    previous_blockers = existing_check_in.blockers if existing_check_in else ''
    check_in, created = CheckIn.objects.update_or_create(
        workspace_id=workspace_id,
        user=request.user,
        date=check_in_date,
        defaults={
            'completed': completed,
            'next_steps': next_steps,
            'blockers': blockers,
        },
    )
    actor_name = request.user.get_full_name() or request.user.email
    action = 'submitted' if created else 'updated'
    check_in_message = f'{actor_name} {action} a daily check-in for {display_date(check_in.date)}.'
    record_activity(
        workspace_id, request.user, 'check_in_submitted', check_in_message,
        target_type='check_in', target_id=check_in.id,
    )
    # Daily check-ins are team updates, not manager-only oversight. Everyone
    # except the submitter gets the same alert whether the check-in is new or a
    # later edit changes it.
    notify_workspace_members(
        workspace_id, request.user, check_in_message,
        target_type='check_in', target_id=check_in.id,
        kind='check_in_submitted', immediate=created,
    )
    if created:
        # A receipt for the submitter. notify_managers never notifies the actor
        # and only targets owners and managers, so in a workspace with a single
        # leader a check-in produced no notification for anyone and the bell
        # stayed empty. Bell only, so it does not also push at the person who
        # just submitted it.
        create_notification(
            workspace_id, request.user, 'check_in_submitted',
            f'Check-in submitted for {display_date(check_in.date)}',
            'Your update is saved and visible to the team.',
            target_type='check_in', target_id=check_in.id,
            immediate=False,
        )
    if blockers != previous_blockers:
        leaders = Membership.objects.filter(workspace_id=workspace_id, role__in=['owner', 'manager']).exclude(user=request.user).select_related('user')
        for leader in leaders:
            if blockers:
                title = f'{actor_name} reported a blocker'
                body = blockers[:120]
            else:
                title = f'{actor_name} cleared a blocker'
                body = 'The blocker was removed from this check-in.'
            create_notification(
                workspace_id, leader.user, 'check_in_blocker', title, body,
                target_type='check_in', target_id=check_in.id,
                group_key=f'check_in:{check_in.id}',
            )
    return JsonResponse({'check_in': check_in.as_dict()}, status=201 if created else 200)


@require_http_methods(['GET', 'POST'])
def check_in_comment_list(request, workspace_id, check_in_id):
    membership, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    check_in = CheckIn.objects.filter(id=check_in_id, workspace_id=workspace_id).select_related('user').first()
    if check_in is None:
        return JsonResponse({'error': 'Check-in was not found.'}, status=404)
    if request.method == 'GET':
        comments = CheckInComment.objects.filter(check_in=check_in).select_related('author')
        return JsonResponse({'comments': [comment.as_dict() for comment in comments]})
    if not membership.has_permission('comment_check_ins'):
        return JsonResponse({'error': 'You do not have permission to comment on check-ins.'}, status=403)
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    body, body_error = parse_bounded_text(payload.get('body'), 'Comment', max_length=2000)
    if body_error:
        return JsonResponse({'error': body_error}, status=400)
    if not body:
        return JsonResponse({'error': 'Comment is required.'}, status=400)
    comment = CheckInComment.objects.create(check_in=check_in, author=request.user, body=body)
    actor_name = request.user.get_full_name() or request.user.email
    record_activity(workspace_id, request.user, 'check_in_comment', f'{actor_name} commented on {check_in.user.get_full_name() or check_in.user.email}\'s check-in.', related_user_ids={check_in.user_id})
    # Notify the check-in owner plus anyone else already in this comment thread
    # (not just the owner) so the discussion reaches the whole team, not one person.
    participant_ids = set(CheckInComment.objects.filter(check_in=check_in).exclude(author_id=request.user.id).values_list('author_id', flat=True))
    participant_ids.add(check_in.user_id)
    participant_ids.discard(request.user.id)
    recipients = User.objects.filter(id__in=participant_ids)
    comment_recipient_ids = set()
    for recipient in recipients:
        comment_recipient_ids.add(recipient.id)
        title = 'commented on your check-in' if recipient.id == check_in.user_id else 'commented on a check-in you replied to'
        create_notification(workspace_id, recipient, 'check_in_comment', f'{actor_name} {title}', body[:120], target_type='check_in', target_id=check_in.id)
    notify_mentions(workspace_id, request.user, body, 'check_in', check_in.id, exclude_user_ids=comment_recipient_ids - {check_in.user_id})
    return JsonResponse({'comment': comment.as_dict()}, status=201)


def accessible_chat_channels(workspace_id, user):
    return ChatChannel.objects.filter(workspace_id=workspace_id).filter(
        Q(is_private=False) | Q(created_by=user) | Q(members=user)
    ).distinct()


def ensure_workspace_channels(workspace_id, user):
    ChatChannel.objects.get_or_create(
        workspace_id=workspace_id,
        name='general',
        defaults={'description': 'Workspace-wide conversation', 'created_by': user},
    )
    existing_names = set(ChatChannel.objects.filter(workspace_id=workspace_id).values_list('name', flat=True))
    legacy_names = ChatMessage.objects.filter(workspace_id=workspace_id).values_list('channel', flat=True).distinct()
    for legacy_name in legacy_names:
        if legacy_name and legacy_name not in existing_names:
            ChatChannel.objects.get_or_create(workspace_id=workspace_id, name=legacy_name, defaults={'created_by': user})


def shared_chat_items(workspace_id, payload):
    document_ids = {int(value) for value in (payload.get('document_ids') or []) if str(value).isdigit()}
    file_ids = {int(value) for value in (payload.get('file_ids') or []) if str(value).isdigit()}
    documents = [document.as_dict() for document in WorkspaceDocument.objects.filter(workspace_id=workspace_id, id__in=document_ids)]
    files = [item.as_dict() for item in WorkspaceFile.objects.filter(workspace_id=workspace_id, id__in=file_ids)]
    return documents, files


def notify_mentions(workspace_id, actor, text, target_type, target_id, recipients=None, exclude_user_ids=None, message_id=None):
    tokens = {re.sub(r'[^a-z0-9]', '', token.lower()) for token in re.findall(r'@([A-Za-z0-9_.-]+)', text)}
    if not tokens:
        return
    excluded = set(exclude_user_ids or [])
    members = recipients or Membership.objects.filter(workspace_id=workspace_id).select_related('user')
    for member in members:
        email_name = member.user.email.split('@')[0].lower()
        aliases = {re.sub(r'[^a-z0-9]', '', alias) for alias in (email_name, member.user.first_name, member.user.last_name)}
        if ('channel' in tokens or tokens.intersection(aliases)) and member.user != actor and member.user.id not in excluded:
            create_notification(workspace_id, member.user, 'mention', f'{actor.get_full_name() or actor.email} mentioned you', text[:120], target_type=target_type, target_id=target_id, message_id=message_id)


def reaction_summary(reaction_model, message_ids, user):
    """Return compact, viewer-aware reaction rows without a query per message."""
    rows = reaction_model.objects.filter(message_id__in=message_ids).values('message_id', 'emoji').annotate(count=Count('id'))
    mine = set(reaction_model.objects.filter(message_id__in=message_ids, user=user).values_list('message_id', 'emoji'))
    grouped = {message_id: [] for message_id in message_ids}
    for row in rows:
        grouped[row['message_id']].append({'emoji': row['emoji'], 'count': row['count'], 'reacted': (row['message_id'], row['emoji']) in mine})
    return grouped


def starred_message_ids(star_model, message_ids, user):
    """Ids, out of message_ids, that this viewer has starred. One query."""
    return set(star_model.objects.filter(message_id__in=message_ids, user=user).values_list('message_id', flat=True))


def clean_message_text(value):
    text = str(value or '').strip()
    if not text:
        return None, 'Message is required.'
    if len(text) > 4000:
        return None, 'Message must be 4000 characters or fewer.'
    return text, None


# Mirrors PRESENCE_STALE_AFTER_MS in src/lib/workspace-format.js so both sides
# agree on who counts as around.
PRESENCE_STALE_AFTER = timedelta(minutes=10)


def online_user_ids(user_ids):
    """Ids of members who are currently around and have not set themselves offline.

    A missing or stale last_seen_at reads as offline whatever presence the member
    picked for themselves, matching effectivePresence on the client.
    """
    user_ids = list(user_ids)
    if not user_ids:
        return set()
    cutoff = timezone.now() - PRESENCE_STALE_AFTER
    fresh = dict(UserProfile.objects.filter(user_id__in=user_ids, last_seen_at__gte=cutoff).values_list('user_id', 'presence'))
    return {user_id for user_id, presence in fresh.items() if presence != 'offline'}


def read_through_at(watermarks, reader_ids):
    """The moment every reader had finished, or None while any of them has not.

    None is what holds a group or a channel short of the read tick until the last
    reader catches up. A thread with nobody else in it stays there too: with no
    other reader there is nobody who could have read the message.
    """
    if not reader_ids or any(reader_id not in watermarks for reader_id in reader_ids):
        return None
    return min(watermarks.values())


def watermark_context(watermarks, reader_ids, online_ids):
    return {
        'others_online': bool(online_ids & reader_ids),
        'read_through': read_through_at(watermarks, reader_ids),
    }


def direct_receipt_context(messages, user):
    """Who else has read, and who else is online, for one direct conversation."""
    conversation_id = messages[0].conversation_id
    reader_ids = set(DirectConversation.objects.filter(id=conversation_id).values_list('participants__id', flat=True)) - {user.id}
    watermarks = dict(DirectConversationRead.objects.filter(conversation_id=conversation_id, user_id__in=reader_ids).values_list('user_id', 'last_read_at'))
    return watermark_context(watermarks, reader_ids, online_user_ids(reader_ids))


def channel_receipt_context(messages, user):
    """The same, keyed by channel name, because one message list spans channels."""
    workspace_id = messages[0].workspace_id
    names = {message.channel for message in messages}
    channels = {channel.name: channel for channel in ChatChannel.objects.filter(workspace_id=workspace_id, name__in=names)}
    workspace_member_ids = set(Membership.objects.filter(workspace_id=workspace_id).values_list('user_id', flat=True))
    online_ids = online_user_ids(workspace_member_ids)
    contexts = {}
    for name in names:
        channel = channels.get(name)
        if channel is None:
            continue
        if channel.is_private:
            reader_ids = set(channel.members.values_list('id', flat=True)) | {channel.created_by_id}
        else:
            reader_ids = set(workspace_member_ids)
        reader_ids -= {user.id, None}
        watermarks = dict(ChannelReadState.objects.filter(workspace_id=workspace_id, channel_name=name, user_id__in=reader_ids).values_list('user_id', 'last_read_at'))
        contexts[name] = watermark_context(watermarks, reader_ids, online_ids)
    return contexts


def receipt_flags(message, user, context):
    """(delivered, read) for one message, and only ever for the author's own.

    Two flags carry three states: read is the blue pair, delivered is the grey
    pair, and neither leaves the message on the single tick that means the server
    has it. Everyone else's messages report false for both, so these fields cannot
    be read as a report on who else has seen somebody else's message. A tombstone
    reports false for both as well: there is no body left for a reader to reach.
    """
    if message.author_id != user.id or context is None or message.deleted_at:
        return False, False
    read_through = context['read_through']
    read = read_through is not None and message.created_at <= read_through
    return bool(read or context['others_online']), bool(read)


def serialize_chat_messages(messages, user):
    messages = list(messages)
    reactions = reaction_summary(ChatMessageReaction, [message.id for message in messages], user)
    starred = starred_message_ids(ChatMessageStar, [message.id for message in messages], user)
    receipts = channel_receipt_context(messages, user) if messages else {}
    payload = []
    for message in messages:
        delivered, read = receipt_flags(message, user, receipts.get(message.channel))
        payload.append({**message.as_dict(), 'reactions': reactions.get(message.id, []), 'starred': message.id in starred, 'delivered': delivered, 'read': read})
    return payload


def serialize_direct_messages(messages, user):
    messages = list(messages)
    reactions = reaction_summary(DirectMessageReaction, [message.id for message in messages], user)
    starred = starred_message_ids(DirectMessageStar, [message.id for message in messages], user)
    context = direct_receipt_context(messages, user) if messages else None
    payload = []
    for message in messages:
        delivered, read = receipt_flags(message, user, context)
        payload.append({**message.as_dict(), 'reactions': reactions.get(message.id, []), 'starred': message.id in starred, 'delivered': delivered, 'read': read})
    return payload


CHAT_HISTORY_PAGE_SIZE = 10
CHAT_HISTORY_MAX_PAGE_SIZE = 50


def message_history_page(queryset, params):
    """Return one stable id-cursor page for a channel or direct conversation.

    Id is the cursor rather than ``created_at`` because ids are unique and keep
    their order even when messages share a timestamp. Responses stay oldest to
    newest for rendering, while ``next_before`` always points at the oldest
    message currently returned so the client can request the page above it.
    """
    raw_limit = params.get('limit')
    if raw_limit in (None, ''):
        limit = CHAT_HISTORY_PAGE_SIZE
    else:
        limit, limit_error = parse_int(raw_limit, 'Limit', allow_null=False)
        if limit_error:
            return None, JsonResponse({'error': limit_error}, status=400)
        if limit < 1 or limit > CHAT_HISTORY_MAX_PAGE_SIZE:
            return None, JsonResponse({'error': f'Limit must be between 1 and {CHAT_HISTORY_MAX_PAGE_SIZE}.'}, status=400)

    raw_before = params.get('before')
    raw_around = params.get('around')
    if 'before' in params and not raw_before:
        return None, JsonResponse({'error': 'Before must be a message id.'}, status=400)
    if 'around' in params and not raw_around:
        return None, JsonResponse({'error': 'Around must be a message id.'}, status=400)
    before, before_error = parse_int(raw_before, 'Before', allow_null=False) if raw_before else (None, None)
    around, around_error = parse_int(raw_around, 'Around', allow_null=False) if raw_around else (None, None)
    if before_error:
        return None, JsonResponse({'error': before_error}, status=400)
    if around_error:
        return None, JsonResponse({'error': around_error}, status=400)
    if before is not None and around is not None:
        return None, JsonResponse({'error': 'Use either before or around, not both.'}, status=400)
    if before is not None and before < 1:
        return None, JsonResponse({'error': 'Before must be a positive message id.'}, status=400)
    if around is not None and around < 1:
        return None, JsonResponse({'error': 'Around must be a positive message id.'}, status=400)

    if around is not None:
        target = queryset.filter(id=around).first()
        if target is None:
            return None, JsonResponse({'error': 'Message was not found.'}, status=404)
        older_target = (limit - 1) // 2
        newer_target = limit - 1 - older_target
        older_messages = list(queryset.filter(id__lt=around).order_by('-id')[:older_target])
        newer_messages = list(queryset.filter(id__gt=around).order_by('id')[:newer_target])
        if len(older_messages) < older_target:
            fill = older_target - len(older_messages)
            newer_messages = list(queryset.filter(id__gt=around).order_by('id')[:newer_target + fill])
        if len(newer_messages) < newer_target:
            fill = newer_target - len(newer_messages)
            older_messages = list(queryset.filter(id__lt=around).order_by('-id')[:older_target + fill])
        messages = sorted([target, *older_messages, *newer_messages], key=lambda message: message.id)
        oldest_id = messages[0].id if messages else None
        has_more = bool(oldest_id and queryset.filter(id__lt=oldest_id).exists())
        next_before = oldest_id if has_more else None
    else:
        messages_query = queryset
        if before is not None:
            messages_query = messages_query.filter(id__lt=before)
        recent_messages = list(messages_query.order_by('-id')[:limit + 1])
        has_more = len(recent_messages) > limit
        messages = sorted(recent_messages[:limit], key=lambda message: message.id)
        next_before = messages[0].id if has_more and messages else None

    return {
        'messages': messages,
        'has_more': has_more,
        'next_before': next_before,
    }, None


@require_http_methods(['GET', 'POST'])
def chat_channel_list(request, workspace_id):
    membership, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    ensure_workspace_channels(workspace_id, request.user)
    if request.method == 'GET':
        channels = list(accessible_chat_channels(workspace_id, request.user))
        # One grouped count for every channel, rather than a COUNT per channel in the loop.
        counts = dict(
            ChatMessage.objects.filter(workspace_id=workspace_id, channel__in=[channel.name for channel in channels])
            .values_list('channel').annotate(total=Count('id'))
        )
        payload = []
        for channel in channels:
            item = channel.as_dict()
            item['message_count'] = counts.get(channel.name, 0)
            payload.append(item)
        return JsonResponse({'channels': payload})
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    name = slugify(str(data.get('name', '')).strip())
    description = str(data.get('description', '')).strip()
    is_private = bool(data.get('is_private', False))
    if not name or len(name) > 80:
        return JsonResponse({'error': 'Channel name must contain letters or numbers and be 80 characters or fewer.'}, status=400)
    if len(description) > 240:
        return JsonResponse({'error': 'Channel description must be 240 characters or fewer.'}, status=400)
    if ChatChannel.objects.filter(workspace_id=workspace_id, name=name).exists():
        return JsonResponse({'error': 'A channel with this name already exists.'}, status=409)
    channel = ChatChannel.objects.create(workspace_id=workspace_id, created_by=request.user, name=name, description=description, is_private=is_private)
    if is_private:
        requested_ids = {int(value) for value in data.get('member_ids', []) if str(value).isdigit()}
        valid_ids = set(Membership.objects.filter(workspace_id=workspace_id, user_id__in=requested_ids).values_list('user_id', flat=True))
        channel.members.add(request.user, *User.objects.filter(id__in=valid_ids))
    record_activity(
        workspace_id, request.user, 'chat_channel_created',
        f'{request.user.get_full_name() or request.user.email} created #{name}.',
        target_type='chat_channel', target_id=name,
    )
    return JsonResponse({'channel': {**channel.as_dict(), 'message_count': 0}}, status=201)


@require_http_methods(['PATCH', 'DELETE'])
def chat_channel_detail(request, channel_id):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    channel = ChatChannel.objects.filter(id=channel_id, workspace_id__in=user_workspace_ids(request.user)).first()
    if channel is None:
        return JsonResponse({'error': 'Channel was not found.'}, status=404)
    membership, error = require_workspace_member(request, channel.workspace_id)
    if error:
        return error
    if membership.role not in {'owner', 'manager'} and channel.created_by_id != request.user.id:
        return JsonResponse({'error': 'Only the channel creator or a workspace leader can manage it.'}, status=403)
    if request.method == 'DELETE':
        if channel.name == 'general':
            return JsonResponse({'error': 'The general channel cannot be deleted.'}, status=400)
        ChatMessage.objects.filter(workspace_id=channel.workspace_id, channel=channel.name).delete()
        channel_id_value = channel.id
        channel_name = channel.name
        channel.delete()
        record_activity(
            channel.workspace_id, request.user, 'chat_channel_deleted',
            f'{request.user.get_full_name() or request.user.email} deleted #{channel_name}.',
            target_type='chat_channel', target_id=channel_name,
        )
        return JsonResponse({'deleted': channel_id_value})
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    if 'description' in data:
        description = str(data.get('description', '')).strip()
        if len(description) > 240:
            return JsonResponse({'error': 'Channel description must be 240 characters or fewer.'}, status=400)
        channel.description = description
    if 'member_ids' in data and channel.is_private:
        requested_ids = {int(value) for value in data.get('member_ids', []) if str(value).isdigit()}
        valid_users = User.objects.filter(id__in=requested_ids, workspace_memberships__workspace_id=channel.workspace_id)
        channel.members.set([request.user, *valid_users])
    channel.save()
    record_activity(
        channel.workspace_id, request.user, 'chat_channel_updated',
        f'{request.user.get_full_name() or request.user.email} updated #{channel.name}.',
        target_type='chat_channel', target_id=channel.name,
    )
    return JsonResponse({'channel': channel.as_dict()})


@require_http_methods(['GET', 'POST'])
def chat_message_list(request, workspace_id):
    _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    ensure_workspace_channels(workspace_id, request.user)
    allowed_channels = set(accessible_chat_channels(workspace_id, request.user).values_list('name', flat=True))
    if request.method == 'GET':
        channel_filter = request.GET.get('channel', '').strip()
        if channel_filter and channel_filter not in allowed_channels:
            return JsonResponse({'error': 'Channel was not found.'}, status=404)
        messages_query = ChatMessage.objects.filter(workspace_id=workspace_id, channel__in=allowed_channels)
        if channel_filter:
            messages_query = messages_query.filter(channel=channel_filter)
        history, history_error = message_history_page(messages_query.select_related('author'), request.GET)
        if history_error:
            return history_error
        return JsonResponse({
            'messages': serialize_chat_messages(history['messages'], request.user),
            'has_more': history['has_more'],
            'next_before': history['next_before'],
        })
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    message_text = str(payload.get('message', '')).strip()
    channel = str(payload.get('channel', 'general')).strip()
    message_text, text_error = clean_message_text(message_text)
    if text_error:
        return JsonResponse({'error': text_error}, status=400)
    if not channel or len(channel) > 80:
        return JsonResponse({'error': 'Channel must be between 1 and 80 characters.'}, status=400)
    if channel not in allowed_channels:
        existing_channel = ChatChannel.objects.filter(workspace_id=workspace_id, name=channel).first()
        if existing_channel is not None:
            return JsonResponse({'error': 'Create or join this channel before posting to it.'}, status=403)
        # Preserve compatibility with older clients that created a public channel
        # by sending its first message. The current UI uses the dedicated endpoint.
        ChatChannel.objects.create(workspace_id=workspace_id, name=channel, created_by=request.user)
        allowed_channels.add(channel)
    parent = None
    if payload.get('parent_id'):
        parent_id, id_error = parse_int(payload['parent_id'], 'Parent message')
        if id_error:
            return JsonResponse({'error': id_error}, status=400)
        parent = ChatMessage.objects.filter(id=parent_id, workspace_id=workspace_id, channel=channel).first()
        if parent is None:
            return JsonResponse({'error': 'The parent message was not found in this channel.'}, status=404)
    shared_documents, shared_files = shared_chat_items(workspace_id, payload)
    message = ChatMessage.objects.create(workspace_id=workspace_id, author=request.user, channel=channel, parent=parent, message=message_text, shared_documents=shared_documents, shared_files=shared_files)
    record_activity(workspace_id, request.user, 'chat_message', f'{request.user.get_full_name() or request.user.email} posted in #{channel}.')
    channel_record = ChatChannel.objects.filter(workspace_id=workspace_id, name=channel).first()
    recipients = channel_record.members.all() if channel_record and channel_record.is_private else User.objects.filter(workspace_memberships__workspace_id=workspace_id)
    sender = request.user.get_full_name() or request.user.email
    for recipient in recipients.exclude(id=request.user.id).distinct():
        create_notification(workspace_id, recipient, 'channel_message', f'New message in #{channel}', f'{sender}: {message_text[:100]}', target_type='chat_channel', target_id=channel, message_id=message.id)
    notify_mentions(workspace_id, request.user, message_text, 'chat_channel', channel, message_id=message.id)
    return JsonResponse({'message': serialize_chat_messages([message], request.user)[0]}, status=201)


@require_http_methods(['GET', 'POST'])
def direct_conversation_list(request, workspace_id):
    _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    if request.method == 'GET':
        archived_view = request.GET.get('archived', '').lower() in {'1', 'true', 'yes'}
        conversations = DirectConversation.objects.filter(
            workspace_id=workspace_id,
            participants=request.user,
            archived_at__isnull=not archived_view,
        ).prefetch_related('participants')
        ordered = []
        for conversation in conversations:
            if archived_view:
                ordered.append((conversation, conversation.archived_at))
            else:
                latest_at = conversation.messages.order_by('-created_at').values_list('created_at', flat=True).first()
                ordered.append((conversation, latest_at or conversation.created_at))
        ordered.sort(key=lambda item: item[1], reverse=True)
        return JsonResponse({'conversations': [conversation.as_dict(request.user) for conversation, _ in ordered]})
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    participant_ids = data.get('participant_ids')
    if participant_ids is None:
        participant_ids = [data.get('recipient_id')] if data.get('recipient_id') is not None else []
    if not isinstance(participant_ids, list):
        return JsonResponse({'error': 'participant_ids must be a list of workspace member ids.'}, status=400)
    participant_ids = {int(value) for value in participant_ids if value is not None and str(value).isdigit()}
    if not participant_ids:
        return JsonResponse({'error': 'Choose one or more members from this workspace.'}, status=400)
    other_ids = participant_ids - {request.user.id}
    valid_ids = set(Membership.objects.filter(workspace_id=workspace_id, user_id__in=other_ids).values_list('user_id', flat=True))
    if valid_ids != other_ids:
        return JsonResponse({'error': 'Choose one or more members from this workspace.'}, status=400)
    all_ids = sorted(other_ids | {request.user.id})
    key = ':'.join(str(value) for value in all_ids)
    conversation, created = DirectConversation.objects.get_or_create(workspace_id=workspace_id, conversation_key=key)
    if created:
        conversation.participants.add(*User.objects.filter(id__in=all_ids))
    return JsonResponse({'conversation': conversation.as_dict(request.user)}, status=201 if created else 200)


@require_http_methods(['PATCH', 'DELETE'])
def direct_conversation_detail(request, conversation_id):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    conversation = DirectConversation.objects.filter(id=conversation_id, participants=request.user).prefetch_related('participants').first()
    if conversation is None:
        return JsonResponse({'error': 'Conversation was not found.'}, status=404)
    _, error = require_workspace_member(request, conversation.workspace_id)
    if error:
        return error

    if request.method == 'DELETE':
        archived_at = timezone.now()
        conversation.archived_at = archived_at
        conversation.archived_by = request.user
        conversation.save(update_fields=['archived_at', 'archived_by', 'updated_at'])
        # The bell should stop pointing at a chat the viewer just filed away.
        # Everyone else keeps their own notifications for it.
        WorkspaceNotification.objects.filter(
            workspace_id=conversation.workspace_id,
            recipient=request.user,
            target_type='direct_conversation',
            target_id=str(conversation.id),
            read_at__isnull=True,
        ).update(read_at=archived_at)
        return JsonResponse({'archived': conversation.id})

    if conversation.participants.count() <= 2:
        return JsonResponse({'error': 'Only group chats can have their participants edited.'}, status=400)
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    raw_participant_ids = data.get('participant_ids')
    if not isinstance(raw_participant_ids, list):
        return JsonResponse({'error': 'participant_ids must be a list of workspace member ids.'}, status=400)
    participant_ids = set()
    for value in raw_participant_ids:
        participant_id, id_error = parse_int(value, 'Participant', allow_null=False)
        if id_error:
            return JsonResponse({'error': id_error}, status=400)
        participant_ids.add(participant_id)
    participant_ids.discard(request.user.id)
    all_ids = sorted(participant_ids | {request.user.id})
    if len(all_ids) < 2:
        return JsonResponse({'error': 'A chat must keep at least two participants.'}, status=400)
    if len(':'.join(str(value) for value in all_ids)) > 255:
        return JsonResponse({'error': 'This group has too many participants.'}, status=400)
    valid_ids = set(Membership.objects.filter(workspace_id=conversation.workspace_id, user_id__in=participant_ids).values_list('user_id', flat=True))
    if valid_ids != participant_ids:
        return JsonResponse({'error': 'Choose group participants from this workspace.'}, status=400)
    conversation_key = ':'.join(str(value) for value in all_ids)
    if DirectConversation.objects.filter(workspace_id=conversation.workspace_id, conversation_key=conversation_key).exclude(id=conversation.id).exists():
        return JsonResponse({'error': 'Those people already have a chat. Open that one instead of changing this one.'}, status=409)

    previous_ids = set(conversation.participants.values_list('id', flat=True))
    with transaction.atomic():
        conversation.participants.set(User.objects.filter(id__in=all_ids))
        conversation.conversation_key = conversation_key
        conversation.save(update_fields=['conversation_key', 'updated_at'])
        DirectConversationRead.objects.filter(conversation=conversation, user_id__in=previous_ids - participant_ids).delete()
    conversation = DirectConversation.objects.prefetch_related('participants').get(id=conversation.id)
    return JsonResponse({'conversation': conversation.as_dict(request.user)})


@require_http_methods(['POST'])
def direct_conversation_restore(request, conversation_id):
    """Put an archived chat back in every participant's list.

    Any participant may call this. The archive is shared state rather than
    something the archiver owns, and this route is the only way a chat someone
    else filed away can be found and brought back.
    """
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    conversation = DirectConversation.objects.filter(id=conversation_id, participants=request.user).prefetch_related('participants').first()
    if conversation is None:
        return JsonResponse({'error': 'Conversation was not found.'}, status=404)
    _, error = require_workspace_member(request, conversation.workspace_id)
    if error:
        return error
    conversation.archived_at = None
    conversation.archived_by = None
    conversation.save(update_fields=['archived_at', 'archived_by', 'updated_at'])
    return JsonResponse({'conversation': conversation.as_dict(request.user)})


@require_http_methods(['DELETE'])
def direct_conversation_delete(request, conversation_id):
    """Permanently delete a conversation and every message in it.

    The existing DELETE route archives a chat so it can be restored. This route
    is deliberately separate and cascades through messages, reactions and read
    state for every participant.
    """
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    conversation = DirectConversation.objects.filter(id=conversation_id, participants=request.user).first()
    if conversation is None:
        return JsonResponse({'error': 'Conversation was not found.'}, status=404)
    _, error = require_workspace_member(request, conversation.workspace_id)
    if error:
        return error

    workspace_id = conversation.workspace_id
    target_id = str(conversation.id)
    with transaction.atomic():
        conversation.delete()
        WorkspaceNotification.objects.filter(
            workspace_id=workspace_id,
            target_type='direct_conversation',
            target_id=target_id,
        ).delete()
    return JsonResponse({'deleted': conversation_id})


@require_http_methods(['GET', 'POST'])
def direct_message_list(request, conversation_id):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    conversation = DirectConversation.objects.filter(id=conversation_id, participants=request.user).select_related('workspace').first()
    if conversation is None:
        return JsonResponse({'error': 'Conversation was not found.'}, status=404)
    if request.method == 'GET':
        history, history_error = message_history_page(conversation.messages.select_related('author'), request.GET)
        if history_error:
            return history_error
        read_at = timezone.now()
        WorkspaceNotification.objects.filter(workspace_id=conversation.workspace_id, recipient=request.user, target_type='direct_conversation', target_id=str(conversation.id), read_at__isnull=True).update(read_at=read_at)
        DirectConversationRead.objects.update_or_create(conversation=conversation, user=request.user, defaults={'last_read_at': read_at})
        return JsonResponse({
            'messages': serialize_direct_messages(history['messages'], request.user),
            'has_more': history['has_more'],
            'next_before': history['next_before'],
        })
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    message_text = str(data.get('message', '')).strip()
    message_text, text_error = clean_message_text(message_text)
    if text_error:
        return JsonResponse({'error': text_error}, status=400)
    parent = None
    if data.get('parent_id'):
        parent_id, id_error = parse_int(data['parent_id'], 'Parent message')
        if id_error:
            return JsonResponse({'error': id_error}, status=400)
        parent = DirectMessage.objects.filter(id=parent_id, conversation=conversation).first()
        if parent is None:
            return JsonResponse({'error': 'The parent message was not found in this conversation.'}, status=404)
    shared_documents, shared_files = shared_chat_items(conversation.workspace_id, data)
    message = DirectMessage.objects.create(conversation=conversation, author=request.user, parent=parent, message=message_text, shared_documents=shared_documents, shared_files=shared_files)
    sender = request.user.get_full_name() or request.user.email
    for participant in conversation.participants.exclude(id=request.user.id):
        create_notification(conversation.workspace_id, participant, 'direct_message', f'New message from {sender}', message_text[:120], target_type='direct_conversation', target_id=conversation.id, message_id=message.id)
    notify_mentions(conversation.workspace_id, request.user, message_text, 'direct_conversation', conversation.id, Membership.objects.filter(workspace_id=conversation.workspace_id, user__in=conversation.participants.all()).select_related('user'), message_id=message.id)
    return JsonResponse({'message': serialize_direct_messages([message], request.user)[0]}, status=201)


def apply_message_edit(request, message, serializer):
    """Rewrite a sent message's text and stamp it as edited. Author only."""
    if message.author_id != request.user.id:
        return JsonResponse({'error': 'You can only edit your own messages.'}, status=403)
    if message.deleted_at:
        return JsonResponse({'error': 'This message was deleted and can no longer be edited.'}, status=409)
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    message_text, text_error = clean_message_text(payload.get('message'))
    if text_error:
        return JsonResponse({'error': text_error}, status=400)
    message.message = message_text
    message.edited_at = timezone.now()
    message.save(update_fields=['message', 'edited_at'])
    return JsonResponse({'message': serializer([message], request.user)[0]})


def apply_message_delete(request, message, serializer, reaction_model, star_model):
    """Empty a message and leave a tombstone in its place. Author only.

    The row survives so the thread keeps its shape and any replies keep their
    parent, but the text, the attachments and the reactions go, so the tombstone
    is all that is left of the message. Deleting twice is not an error: the
    second call answers with the same tombstone.
    """
    if message.author_id != request.user.id:
        return JsonResponse({'error': 'You can only delete your own messages.'}, status=403)
    if message.deleted_at is None:
        message.message = ''
        message.shared_documents = []
        message.shared_files = []
        message.edited_at = None
        message.deleted_at = timezone.now()
        message.pinned_at = None
        message.pinned_by = None
        message.save(update_fields=['message', 'shared_documents', 'shared_files', 'edited_at', 'deleted_at', 'pinned_at', 'pinned_by'])
        reaction_model.objects.filter(message=message).delete()
        star_model.objects.filter(message=message).delete()
    return JsonResponse({'message': serializer([message], request.user)[0]})


@require_http_methods(['PATCH', 'DELETE'])
def chat_message_detail(request, message_id):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    message = ChatMessage.objects.filter(id=message_id, workspace_id__in=user_workspace_ids(request.user)).select_related('author').first()
    if message is None or not accessible_chat_channels(message.workspace_id, request.user).filter(name=message.channel).exists():
        return JsonResponse({'error': 'Message was not found.'}, status=404)
    if request.method == 'DELETE':
        return apply_message_delete(request, message, serialize_chat_messages, ChatMessageReaction, ChatMessageStar)
    return apply_message_edit(request, message, serialize_chat_messages)


@require_http_methods(['PATCH', 'DELETE'])
def direct_message_detail(request, message_id):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    message = DirectMessage.objects.filter(id=message_id, conversation__participants=request.user).select_related('author').first()
    if message is None:
        return JsonResponse({'error': 'Message was not found.'}, status=404)
    if request.method == 'DELETE':
        return apply_message_delete(request, message, serialize_direct_messages, DirectMessageReaction, DirectMessageStar)
    return apply_message_edit(request, message, serialize_direct_messages)


def toggle_message_reaction(request, message, reaction_model, serializer):
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    emoji = str(payload.get('emoji', '')).strip()
    if not emoji or len(emoji) > 32:
        return JsonResponse({'error': 'Choose a valid reaction.'}, status=400)
    if request.method == 'POST':
        reaction_model.objects.get_or_create(message=message, user=request.user, emoji=emoji)
    else:
        reaction_model.objects.filter(message=message, user=request.user, emoji=emoji).delete()
    return JsonResponse({'message': serializer([message], request.user)[0]})


@require_http_methods(['POST', 'DELETE'])
def chat_message_reaction(request, message_id):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    message = ChatMessage.objects.filter(id=message_id, workspace_id__in=user_workspace_ids(request.user)).first()
    if message is None:
        return JsonResponse({'error': 'Message was not found.'}, status=404)
    if not accessible_chat_channels(message.workspace_id, request.user).filter(name=message.channel).exists():
        return JsonResponse({'error': 'Message was not found.'}, status=404)
    return toggle_message_reaction(request, message, ChatMessageReaction, serialize_chat_messages)


@require_http_methods(['POST', 'DELETE'])
def direct_message_reaction(request, message_id):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    message = DirectMessage.objects.filter(id=message_id, conversation__participants=request.user).first()
    if message is None:
        return JsonResponse({'error': 'Message was not found.'}, status=404)
    return toggle_message_reaction(request, message, DirectMessageReaction, serialize_direct_messages)


def visible_chat_message(request, message_id):
    message = ChatMessage.objects.filter(id=message_id, workspace_id__in=user_workspace_ids(request.user)).select_related('author').first()
    if message is None or not accessible_chat_channels(message.workspace_id, request.user).filter(name=message.channel).exists():
        return None
    return message


def visible_direct_message(request, message_id):
    return DirectMessage.objects.filter(id=message_id, conversation__participants=request.user).select_related('author').first()


def apply_message_pin(request, message, serializer):
    """Pin (POST) or unpin (DELETE) a message for everyone in its conversation.

    Any member who can see the message may pin it, and a thread can hold any
    number of pins. A deleted message has nothing left to pin. Repeating either
    call is not an error: it answers with the state the message is already in.
    """
    if request.method == 'POST':
        if message.deleted_at:
            return JsonResponse({'error': 'A deleted message cannot be pinned.'}, status=400)
        if message.pinned_at is None:
            message.pinned_at = timezone.now()
            message.pinned_by = request.user
            message.save(update_fields=['pinned_at', 'pinned_by'])
    elif message.pinned_at is not None:
        message.pinned_at = None
        message.pinned_by = None
        message.save(update_fields=['pinned_at', 'pinned_by'])
    return JsonResponse({'message': serializer([message], request.user)[0]})


def apply_message_star(request, message, serializer, star_model):
    """Star (POST) or unstar (DELETE) a message for the signed-in member only."""
    if request.method == 'POST':
        if message.deleted_at:
            return JsonResponse({'error': 'A deleted message cannot be starred.'}, status=400)
        star_model.objects.get_or_create(message=message, user=request.user)
    else:
        star_model.objects.filter(message=message, user=request.user).delete()
    return JsonResponse({'message': serializer([message], request.user)[0]})


@require_http_methods(['POST', 'DELETE'])
def chat_message_pin(request, message_id):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    message = visible_chat_message(request, message_id)
    if message is None:
        return JsonResponse({'error': 'Message was not found.'}, status=404)
    return apply_message_pin(request, message, serialize_chat_messages)


@require_http_methods(['POST', 'DELETE'])
def direct_message_pin(request, message_id):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    message = visible_direct_message(request, message_id)
    if message is None:
        return JsonResponse({'error': 'Message was not found.'}, status=404)
    return apply_message_pin(request, message, serialize_direct_messages)


@require_http_methods(['POST', 'DELETE'])
def chat_message_star(request, message_id):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    message = visible_chat_message(request, message_id)
    if message is None:
        return JsonResponse({'error': 'Message was not found.'}, status=404)
    return apply_message_star(request, message, serialize_chat_messages, ChatMessageStar)


@require_http_methods(['POST', 'DELETE'])
def direct_message_star(request, message_id):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    message = visible_direct_message(request, message_id)
    if message is None:
        return JsonResponse({'error': 'Message was not found.'}, status=404)
    return apply_message_star(request, message, serialize_direct_messages, DirectMessageStar)


@require_http_methods(['GET'])
def chat_pinned_messages(request, workspace_id):
    """Every pinned message in one channel, newest pin first.

    The history feed is paged, so the pins bar cannot be built from whatever
    happens to be loaded; this answers it on its own.
    """
    _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    channel = request.GET.get('channel', '').strip()
    if not channel or not accessible_chat_channels(workspace_id, request.user).filter(name=channel).exists():
        return JsonResponse({'error': 'Channel was not found.'}, status=404)
    pinned = ChatMessage.objects.filter(workspace_id=workspace_id, channel=channel, pinned_at__isnull=False, deleted_at__isnull=True).select_related('author').order_by('-pinned_at', '-id')
    return JsonResponse({'messages': serialize_chat_messages(pinned, request.user)})


@require_http_methods(['GET'])
def direct_pinned_messages(request, conversation_id):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    conversation = DirectConversation.objects.filter(id=conversation_id, participants=request.user).first()
    if conversation is None:
        return JsonResponse({'error': 'Conversation was not found.'}, status=404)
    pinned = conversation.messages.filter(pinned_at__isnull=False, deleted_at__isnull=True).select_related('author').order_by('-pinned_at', '-id')
    return JsonResponse({'messages': serialize_direct_messages(pinned, request.user)})


@require_http_methods(['GET'])
def starred_messages(request, workspace_id):
    """The signed-in member's starred messages across channels and direct chats."""
    _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    allowed_channels = set(accessible_chat_channels(workspace_id, request.user).values_list('name', flat=True))
    channel_rows = list(
        ChatMessageStar.objects.filter(user=request.user, message__workspace_id=workspace_id, message__channel__in=allowed_channels, message__deleted_at__isnull=True)
        .select_related('message__author').order_by('-created_at', '-id')[:200]
    )
    direct_rows = list(
        DirectMessageStar.objects.filter(user=request.user, message__conversation__workspace_id=workspace_id, message__conversation__participants=request.user, message__deleted_at__isnull=True)
        .select_related('message__author', 'message__conversation').order_by('-created_at', '-id')[:200]
    )
    channel_payload = {item['id']: item for item in serialize_chat_messages([row.message for row in channel_rows], request.user)} if channel_rows else {}
    items = [
        {'kind': 'channel', 'starred_at': row.created_at, 'target_id': row.message.channel, 'message': channel_payload[row.message_id]}
        for row in channel_rows
    ]
    for conversation_id in {row.message.conversation_id for row in direct_rows}:
        rows = [row for row in direct_rows if row.message.conversation_id == conversation_id]
        title = rows[0].message.conversation.as_dict(request.user)['title']
        serialized = {item['id']: item for item in serialize_direct_messages([row.message for row in rows], request.user)}
        for row in rows:
            items.append({'kind': 'direct', 'starred_at': row.created_at, 'target_id': conversation_id, 'target_title': title, 'message': serialized[row.message_id]})
    items.sort(key=lambda item: item['starred_at'], reverse=True)
    for item in items:
        item['starred_at'] = item['starred_at'].isoformat()
    return JsonResponse({'items': items})


@require_http_methods(['GET', 'POST'])
def follow_up_list(request, workspace_id):
    _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    if request.method == 'GET':
        follow_ups = FollowUp.objects.filter(workspace_id=workspace_id)
        return JsonResponse({'follow_ups': [follow_up.as_dict() for follow_up in follow_ups]})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    note = str(payload.get('note', '')).strip()
    if not note:
        return JsonResponse({'error': 'Follow-up note is required.'}, status=400)
    if len(note) > 500:
        return JsonResponse({'error': 'Follow-up note must be 500 characters or fewer.'}, status=400)
    due_date = None
    if payload.get('due_date'):
        try:
            due_date = date.fromisoformat(str(payload['due_date']))
        except ValueError:
            return JsonResponse({'error': 'Due date must use YYYY-MM-DD format.'}, status=400)
    task = None
    if payload.get('task_id'):
        task_id, id_error = parse_int(payload['task_id'], 'Task')
        if id_error:
            return JsonResponse({'error': id_error}, status=400)
        task = Task.objects.filter(id=task_id, workspace_id=workspace_id).first()
        if task is None:
            return JsonResponse({'error': 'Task was not found in this workspace.'}, status=404)
    assigned_to = None
    if payload.get('assigned_to'):
        assigned_to_id, id_error = parse_int(payload['assigned_to'], 'Assignee')
        if id_error:
            return JsonResponse({'error': id_error}, status=400)
        assigned_to = User.objects.filter(id=assigned_to_id, workspace_memberships__workspace_id=workspace_id).first()
        if assigned_to is None:
            return JsonResponse({'error': 'Assignee was not found in this workspace.'}, status=404)
    follow_up = FollowUp.objects.create(workspace_id=workspace_id, task=task, created_by=request.user, assigned_to=assigned_to, note=note, due_date=due_date)
    record_follow_up_activity(follow_up, request.user, 'follow_up_created', f'{request.user.get_full_name() or request.user.email} created a follow-up.')
    if assigned_to and assigned_to != request.user:
        create_notification(workspace_id, assigned_to, 'follow_up_assigned', 'You were assigned a follow-up.', note, target_type='follow_up', target_id=follow_up.id)
    notify_managers(workspace_id, request.user, 'created a follow-up', note[:120], target_type='follow_up', target_id=follow_up.id, dedup_key=f'created_follow_up:{follow_up.id}')
    return JsonResponse({'follow_up': follow_up.as_dict()}, status=201)


@require_http_methods(['GET', 'POST'])
def follow_up_comment_list(request, follow_up_id):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    follow_up = FollowUp.objects.filter(id=follow_up_id, workspace_id__in=user_workspace_ids(request.user)).select_related('created_by').first()
    if follow_up is None:
        return JsonResponse({'error': 'Follow-up was not found.'}, status=404)
    _, error = require_workspace_member(request, follow_up.workspace_id)
    if error:
        return error
    if request.method == 'GET':
        comments = FollowUpComment.objects.filter(follow_up=follow_up).select_related('author')
        return JsonResponse({'comments': [comment.as_dict() for comment in comments]})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    body, body_error = parse_bounded_text(payload.get('body'), 'Comment', max_length=2000)
    if body_error:
        return JsonResponse({'error': body_error}, status=400)
    if not body:
        return JsonResponse({'error': 'Comment is required.'}, status=400)
    comment = FollowUpComment.objects.create(follow_up=follow_up, author=request.user, body=body)
    actor_name = request.user.get_full_name() or request.user.email
    record_follow_up_activity(follow_up, request.user, 'follow_up_comment', f'{actor_name} commented on a follow-up.', include_commenters=True)
    recipient_ids = set(FollowUpComment.objects.filter(follow_up=follow_up).exclude(author=request.user).values_list('author_id', flat=True))
    recipient_ids.add(follow_up.created_by_id)
    recipient_ids.discard(request.user.id)
    recipients = User.objects.filter(id__in=recipient_ids, workspace_memberships__workspace_id=follow_up.workspace_id).distinct()
    for recipient in recipients:
        create_notification(
            follow_up.workspace_id,
            recipient,
            'follow_up_comment',
            f'{actor_name} commented on a follow-up',
            body[:120],
            target_type='follow_up',
            target_id=follow_up.id,
        )
    notify_mentions(follow_up.workspace_id, request.user, body, 'follow_up', follow_up.id, exclude_user_ids=recipient_ids)
    return JsonResponse({'comment': comment.as_dict()}, status=201)


@require_http_methods(['PATCH', 'DELETE'])
def follow_up_detail(request, follow_up_id):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication is required.'}, status=401)
    follow_up = FollowUp.objects.filter(id=follow_up_id, workspace_id__in=user_workspace_ids(request.user)).first()
    if follow_up is None:
        return JsonResponse({'error': 'Follow-up was not found.'}, status=404)
    membership, error = require_workspace_member(request, follow_up.workspace_id)
    if error:
        return error
    if request.method == 'DELETE':
        if membership.role not in {'owner', 'manager'} and follow_up.created_by_id != request.user.id:
            return JsonResponse({'error': 'Only the follow-up creator or a workspace leader can delete it.'}, status=403)
        follow_up_note = follow_up.note
        record_follow_up_activity(follow_up, request.user, 'follow_up_deleted', f'{request.user.get_full_name() or request.user.email} deleted a follow-up.', include_commenters=True)
        follow_up.delete()
        notify_managers(follow_up.workspace_id, request.user, 'deleted a follow-up', follow_up_note[:120], target_type='follow_up', target_id=follow_up_id, immediate=True, dedup_key=f'deleted_follow_up:{follow_up_id}')
        return JsonResponse({'deleted': follow_up_id})
    previous_status = follow_up.status
    previous_assignee = follow_up.assigned_to
    previous_task = follow_up.task
    previous_due_date = follow_up.due_date
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    if set(payload) - {'status', 'note', 'due_date', 'assigned_to', 'task_id'}:
        return JsonResponse({'error': 'Only status, note, due date, assignee, and task can be updated.'}, status=400)
    permission_error = require_follow_up_editor(request, follow_up, set(payload))
    if permission_error:
        return permission_error
    if 'status' in payload:
        if payload['status'] not in {choice[0] for choice in FollowUp.STATUS_CHOICES}:
            return JsonResponse({'error': 'Invalid follow-up status.'}, status=400)
        follow_up.status = payload['status']
    if 'note' in payload:
        note = str(payload['note']).strip()
        if not note or len(note) > 500:
            return JsonResponse({'error': 'Follow-up note must be between 1 and 500 characters.'}, status=400)
        follow_up.note = note
    if 'due_date' in payload:
        try:
            follow_up.due_date = date.fromisoformat(str(payload['due_date'])) if payload['due_date'] else None
        except ValueError:
            return JsonResponse({'error': 'Due date must use YYYY-MM-DD format.'}, status=400)
    if 'assigned_to' in payload:
        assigned_to_id, id_error = parse_int(payload['assigned_to'], 'Assignee')
        if id_error:
            return JsonResponse({'error': id_error}, status=400)
        follow_up.assigned_to = User.objects.filter(id=assigned_to_id, workspace_memberships__workspace_id=follow_up.workspace_id).first() if assigned_to_id else None
        if assigned_to_id and follow_up.assigned_to is None:
            return JsonResponse({'error': 'Assignee was not found in this workspace.'}, status=404)
    if 'task_id' in payload:
        task_id, id_error = parse_int(payload['task_id'], 'Task')
        if id_error:
            return JsonResponse({'error': id_error}, status=400)
        follow_up.task = Task.objects.filter(id=task_id, workspace_id=follow_up.workspace_id).first() if task_id else None
        if task_id and follow_up.task is None:
            return JsonResponse({'error': 'Task was not found in this workspace.'}, status=404)
    follow_up.save()
    completed = previous_status != 'completed' and follow_up.status == 'completed'
    if completed:
        notify_managers(follow_up.workspace_id, request.user, 'completed a follow-up', follow_up.note[:120], target_type='follow_up', target_id=follow_up.id, immediate=True, dedup_key=f'completed_follow_up:{follow_up.id}')
    elif previous_status != follow_up.status or previous_assignee != follow_up.assigned_to or previous_task != follow_up.task or previous_due_date != follow_up.due_date or payload.get('note') is not None:
        notify_managers(follow_up.workspace_id, request.user, 'updated a follow-up', follow_up.note[:120], target_type='follow_up', target_id=follow_up.id)
    actor_name = request.user.get_full_name() or request.user.email
    if previous_status != follow_up.status:
        record_follow_up_activity(follow_up, request.user, 'follow_up_status', f'{actor_name} marked a follow-up {follow_up.status}.', include_commenters=True)
        if follow_up.status == 'completed' and follow_up.created_by != request.user:
            create_notification(follow_up.workspace_id, follow_up.created_by, 'follow_up_completed', 'Follow-up completed.', follow_up.note, target_type='follow_up', target_id=follow_up.id)
    if previous_assignee != follow_up.assigned_to:
        if follow_up.assigned_to:
            extra_user_ids = {previous_assignee.id} if previous_assignee else set()
            record_follow_up_activity(follow_up, request.user, 'follow_up_assigned', f'{actor_name} assigned a follow-up to {follow_up.assigned_to.get_full_name() or follow_up.assigned_to.email}.', extra_user_ids=extra_user_ids)
        else:
            extra_user_ids = {previous_assignee.id} if previous_assignee else set()
            record_follow_up_activity(follow_up, request.user, 'follow_up_assigned', f'{actor_name} unassigned a follow-up.', extra_user_ids=extra_user_ids)
            # The activity entry only reaches the previous assignee's feed. Losing
            # an assignment is the one follow-up change that needs to interrupt
            # them, because it means the work is no longer theirs to do.
            if previous_assignee and previous_assignee != request.user:
                create_notification(follow_up.workspace_id, previous_assignee, 'follow_up_unassigned', 'A follow-up was unassigned from you.', follow_up.note, target_type='follow_up', target_id=follow_up.id)
        if follow_up.assigned_to and follow_up.assigned_to != request.user:
            create_notification(follow_up.workspace_id, follow_up.assigned_to, 'follow_up_assigned', 'You were assigned a follow-up.', follow_up.note, target_type='follow_up', target_id=follow_up.id)
    if previous_due_date != follow_up.due_date:
        if follow_up.due_date:
            record_follow_up_activity(follow_up, request.user, 'follow_up_due_date', f'{actor_name} set the follow-up due date to {display_date(follow_up.due_date)}.')
        else:
            record_follow_up_activity(follow_up, request.user, 'follow_up_due_date', f'{actor_name} cleared the follow-up due date.')
    if previous_task != follow_up.task:
        record_follow_up_activity(follow_up, request.user, 'follow_up_task', f'{actor_name} linked a task to a follow-up.' if follow_up.task else f'{actor_name} removed a task link from a follow-up.')
    return JsonResponse({'follow_up': follow_up.as_dict()})


BREAK_PRESET_MINUTES = {0, 30, 60}


def format_worked_duration(seconds):
    hours, remainder = divmod(max(0, seconds), 3600)
    return f'{hours}h {remainder // 60:02d}m'


@require_http_methods(['GET', 'POST'])
def work_shift_list(request, workspace_id):
    _, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    # Someone who forgot to clock out yesterday is clocked in again by a fresh start,
    # not told they are already clocked in.
    close_abandoned_shifts(workspace_id)

    if request.method == 'GET':
        requested_date = request.GET.get('date')
        if requested_date:
            try:
                shift_date = date.fromisoformat(requested_date)
            except ValueError:
                return JsonResponse({'error': 'Date must use YYYY-MM-DD format.'}, status=400)
        else:
            shift_date = timezone.localdate()
        shifts = WorkShift.objects.filter(workspace_id=workspace_id).select_related('user').filter(
            Q(date=shift_date) | Q(user=request.user, ended_at__isnull=True)
        ).distinct()
        if request.GET.get('mine') == '1':
            shifts = shifts.filter(user=request.user)
        return JsonResponse({'work_shifts': [shift.as_dict() for shift in shifts]})

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)

    action = str(payload.get('action') or '').strip()
    if action not in {'clock_in', 'clock_out', 'start_break', 'end_break'}:
        return JsonResponse({'error': 'Action must be clock_in, clock_out, start_break, or end_break.'}, status=400)

    note, note_error = parse_bounded_text(payload.get('note'), 'Note', max_length=255)
    if note_error:
        return JsonResponse({'error': note_error}, status=400)

    break_minutes = payload.get('minutes', 0)
    if action == 'start_break':
        if break_minutes in (None, ''):
            break_minutes = 0
        if break_minutes not in BREAK_PRESET_MINUTES:
            return JsonResponse({'error': 'Break length must be 30 or 60 minutes, or 0 for an open break.'}, status=400)

    now = timezone.now()
    actor_name = request.user.get_full_name() or request.user.email

    with transaction.atomic():
        open_shift = WorkShift.objects.select_for_update().filter(
            workspace_id=workspace_id, user=request.user, ended_at__isnull=True
        ).first()

        if action == 'clock_in':
            if open_shift is not None:
                return JsonResponse({'error': 'You are already clocked in.'}, status=409)
            shift = WorkShift.objects.create(
                workspace_id=workspace_id,
                user=request.user,
                date=timezone.localdate(),
                started_at=now,
                note=note,
            )
            record_activity(
                workspace_id, request.user, 'clocked_in', f'{actor_name} clocked in.',
                target_type='workspace', target_id=workspace_id,
            )
            status_code = 201
        else:
            if open_shift is None:
                return JsonResponse({'error': 'You are not clocked in.'}, status=409)
            shift = open_shift
            if action == 'start_break':
                if shift.break_started_at is not None:
                    return JsonResponse({'error': 'You are already on a break.'}, status=409)
                shift.break_started_at = now
                shift.break_plan_minutes = break_minutes
                shift.save(update_fields=['break_started_at', 'break_plan_minutes', 'updated_at'])
                record_activity(
                    workspace_id, request.user, 'break_started',
                    f'{actor_name} started a break.',
                    target_type='workspace', target_id=workspace_id,
                )
            elif action == 'end_break':
                if shift.break_started_at is None:
                    return JsonResponse({'error': 'You are not on a break.'}, status=409)
                shift.break_seconds += int((now - shift.break_started_at).total_seconds())
                shift.break_started_at = None
                shift.break_plan_minutes = 0
                shift.save(update_fields=['break_seconds', 'break_started_at', 'break_plan_minutes', 'updated_at'])
                record_activity(
                    workspace_id, request.user, 'break_ended',
                    f'{actor_name} returned from a break.',
                    target_type='workspace', target_id=workspace_id,
                )
            else:
                if shift.break_started_at is not None:
                    shift.break_seconds += int((now - shift.break_started_at).total_seconds())
                    shift.break_started_at = None
                shift.break_plan_minutes = 0
                shift.ended_at = now
                if note:
                    shift.note = note
                shift.save(update_fields=['break_seconds', 'break_started_at', 'break_plan_minutes', 'ended_at', 'note', 'updated_at'])
                record_activity(
                    workspace_id, request.user, 'clocked_out',
                    f'{actor_name} clocked out after {format_worked_duration(shift.worked_seconds(now))}.',
                    target_type='workspace', target_id=workspace_id,
                )
            status_code = 200

    return JsonResponse({'work_shift': shift.as_dict()}, status=status_code)


@require_http_methods(['GET', 'POST'])
def workspace_location(request, workspace_id):
    membership, error = require_workspace_member(request, workspace_id)
    if error:
        return error
    if membership.role != 'owner':
        return JsonResponse({'error': 'Only the workspace owner can change the location.'}, status=403)
    if request.method == 'GET':
        location = membership.workspace.location
        return JsonResponse({'workspace': {'id': workspace_id, 'location': location if location else None}})
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    location = str(payload.get('location', '')).strip()
    if not location:
        return JsonResponse({'error': 'Location is required.'}, status=400)
    if len(location) > 120:
        return JsonResponse({'error': 'Location must be 120 characters or fewer.'}, status=400)
    workspace = membership.workspace
    workspace.location = location
    workspace.save(update_fields=['location'])
    return JsonResponse({'workspace': {'id': workspace.id, 'location': workspace.location}})
